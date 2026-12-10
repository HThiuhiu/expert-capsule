"""SFT/DPO dataset builder: time split, preference tiers, dedup, no leakage across splits."""
import json

from pc.tune.pairs import build, dpo_rows, sft_rows, time_split


def _sessions(n):
    return [{"session_id": f"s{i}", "created_at": f"2026-01-{i + 1:02d}T00:00:00Z"} for i in range(n)]


def _event(i, sid, outcome, req="q", rej="bad", rev="good"):
    return {"event_id": f"e{i}", "session_id": sid, "outcome": outcome,
            "task": {"request_text": req, "task_type": "t"}, "rejected_text": rej, "revised_text": rev}


def test_time_split_is_ordered_by_creation_time():
    sessions = list(reversed(_sessions(10)))  # input order must not matter
    sp = time_split(sessions)
    assert [sp[f"s{i}"] for i in range(10)] == ["train"] * 7 + ["dev"] + ["test"] * 2


def test_dpo_tiers_and_filters():
    sp = {"a": "train", "b": "test"}
    ev = [
        _event(1, "a", "accepted_implicit"),
        _event(2, "a", "corrected_again", req="q2"),
        _event(3, "a", "abandoned", req="q3"),           # no preference signal
        _event(4, "a", "accepted_explicit", rev="bad"),  # chosen == rejected
        _event(5, "a", "accepted_implicit"),             # duplicate of e1
        _event(6, "zzz", "accepted_implicit", req="q6"), # session not in split
        _event(7, "b", "accepted_explicit", req="q7"),
    ]
    rows = dpo_rows(ev, sp)
    assert [(r["id"], r["tier"], r["split"]) for r in rows] == [
        ("e1", "strong", "train"), ("e2", "weak", "train"), ("e7", "strong", "test")]
    assert rows[0]["chosen"] == [{"role": "assistant", "content": "good"}]
    assert rows[0]["rejected"] == [{"role": "assistant", "content": "bad"}]
    assert [r["id"] for r in dpo_rows(ev, sp, include_weak=False)] == ["e1", "e7"]


def test_sft_uses_firstshot_and_only_strong_revisions():
    sp = {"a": "train"}
    dpo = dpo_rows([_event(1, "a", "accepted_implicit"), _event(2, "a", "corrected_again", req="q2")], sp)
    fs = [{"session_id": "a", "request_text": "hi", "answer_text": "hello", "answer_turn": "t1"},
          {"session_id": "a", "request_text": "hi", "answer_text": "hello", "answer_turn": "t2"}]  # dup
    rows = sft_rows(dpo, fs, sp)
    assert [(r["source"], r["completion"][0]["content"]) for r in rows] == [
        ("firstshot", "hello"), ("accepted_revision", "good")]


def test_build_writes_disjoint_splits(tmp_path):
    interim = tmp_path / "interim"
    interim.mkdir()
    sessions = _sessions(10)
    (interim / "sessions.jsonl").write_text("\n".join(json.dumps(s) for s in sessions), encoding="utf-8")
    ev = [_event(i, f"s{i}", "accepted_implicit", req=f"q{i}") for i in range(10)]
    (interim / "events.jsonl").write_text("\n".join(json.dumps(e) for e in ev), encoding="utf-8")
    (interim / "accepted_firstshot.jsonl").write_text("", encoding="utf-8")
    stats = build(interim, tmp_path / "out")
    assert {s: stats["dpo"][s]["n"] for s in ("train", "dev", "test")} == {"train": 7, "dev": 1, "test": 2}
    seen = {}
    for s in ("train", "dev", "test"):
        for line in (tmp_path / "out" / f"dpo_{s}.jsonl").read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            assert r["prompt"][0]["content"] not in seen
            seen[r["prompt"][0]["content"]] = s
