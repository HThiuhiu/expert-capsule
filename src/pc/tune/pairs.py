"""Build SFT and DPO datasets from mined chat events.

Input (all from the Deep-mode ingest, already PII-scrubbed, never committed):
  data/interim/sessions.jsonl          session_id, created_at
  data/interim/events.jsonl            request -> rejected answer -> user feedback -> revised answer, + outcome
  data/interim/accepted_firstshot.jsonl  request -> answer the user built on without correcting

Output (data/tune/, gitignored):
  sft_{train,dev,test}.jsonl   {"prompt": [user msg], "completion": [assistant msg], ...}
  dpo_{train,dev,test}.jsonl   {"prompt": [user msg], "chosen": [...], "rejected": [...], ...}
  stats.json

Preference signal: after the user corrected an answer, the revised answer is preferred to the rejected one.
"strong" pairs are those whose revision the user then accepted; "weak" ones were corrected again
(the revision is still better than the original, but not what the user wanted).

Split is by session time (oldest 70% train, next 10% dev, newest 20% test), so the model is always
tested on conversations that happen after everything it learned from.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Iterable

STRONG = {"accepted_implicit", "accepted_explicit"}
WEAK = {"corrected_again"}
SPLITS = ("train", "dev", "test")


def read_jsonl(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_jsonl(path: Path, rows: Iterable[dict]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            n += 1
    return n


def time_split(sessions: list[dict], ratios=(0.7, 0.1, 0.2)) -> dict[str, str]:
    """session_id -> split, cutting the sessions sorted by created_at (ties broken by id)."""
    order = sorted(sessions, key=lambda s: (s.get("created_at") or "", s["session_id"]))
    n = len(order)
    a = round(n * ratios[0])
    b = round(n * (ratios[0] + ratios[1]))
    out = {}
    for i, s in enumerate(order):
        out[s["session_id"]] = "train" if i < a else ("dev" if i < b else "test")
    return out


def _clean(t) -> str:
    return (t or "").strip()


def _msg(role: str, text: str) -> list[dict]:
    return [{"role": role, "content": text}]


def dpo_rows(events: list[dict], split_of: dict[str, str], include_weak: bool = True) -> list[dict]:
    rows, seen = [], set()
    for e in events:
        tier = "strong" if e.get("outcome") in STRONG else ("weak" if e.get("outcome") in WEAK else None)
        if tier is None or (tier == "weak" and not include_weak):
            continue
        req = _clean((e.get("task") or {}).get("request_text"))
        chosen, rejected = _clean(e.get("revised_text")), _clean(e.get("rejected_text"))
        if not req or not chosen or not rejected or chosen == rejected:
            continue
        split = split_of.get(e["session_id"])
        if split is None:
            continue
        key = (req, chosen, rejected)
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "id": e["event_id"], "split": split, "tier": tier,
            "task_type": (e.get("task") or {}).get("task_type"),
            "prompt": _msg("user", req),
            "chosen": _msg("assistant", chosen),
            "rejected": _msg("assistant", rejected),
        })
    return rows


def sft_rows(dpo: list[dict], firstshot: list[dict], split_of: dict[str, str]) -> list[dict]:
    """Answers the user accepted: first-shot answers plus revisions they accepted (strong DPO chosen)."""
    rows, seen = [], set()
    for f in firstshot:
        req, ans = _clean(f.get("request_text")), _clean(f.get("answer_text"))
        split = split_of.get(f["session_id"])
        if not req or not ans or split is None or (req, ans) in seen:
            continue
        seen.add((req, ans))
        rows.append({"id": "fs:" + f["answer_turn"], "split": split, "source": "firstshot",
                     "prompt": _msg("user", req), "completion": _msg("assistant", ans)})
    for d in dpo:
        if d["tier"] != "strong":
            continue
        req, ans = d["prompt"][0]["content"], d["chosen"][0]["content"]
        if (req, ans) in seen:
            continue
        seen.add((req, ans))
        rows.append({"id": "rev:" + d["id"], "split": d["split"], "source": "accepted_revision",
                     "prompt": d["prompt"], "completion": d["chosen"]})
    return rows


def build(interim: Path, out: Path, include_weak: bool = True) -> dict:
    sessions = read_jsonl(interim / "sessions.jsonl")
    split_of = time_split(sessions)
    dpo = dpo_rows(read_jsonl(interim / "events.jsonl"), split_of, include_weak)
    sft = sft_rows(dpo, read_jsonl(interim / "accepted_firstshot.jsonl"), split_of)
    stats = {"sessions": Counter(split_of.values()), "dpo": {}, "sft": {}}
    for s in SPLITS:
        d = [r for r in dpo if r["split"] == s]
        stats["dpo"][s] = {"n": write_jsonl(out / f"dpo_{s}.jsonl", d), "tiers": Counter(r["tier"] for r in d)}
        stats["sft"][s] = write_jsonl(out / f"sft_{s}.jsonl", (r for r in sft if r["split"] == s))
    (out / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    return stats


def main(argv=None) -> None:
    import argparse
    ap = argparse.ArgumentParser(description="Build SFT/DPO datasets from mined chat events")
    ap.add_argument("--interim", default="data/interim")
    ap.add_argument("--out", default="data/tune")
    ap.add_argument("--strong-only", action="store_true", help="drop pairs whose revision was corrected again")
    a = ap.parse_args(argv)
    print(json.dumps(build(Path(a.interim), Path(a.out), not a.strong_only), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
