"""Evaluate base vs SFT vs SFT+DPO on held-out (later) conversations.

Metrics, on the time-split test set:
  pref_acc     share of test pairs where the model gives the revised answer a higher mean per-token
               log-prob than the rejected one (length-normalised, so long answers are not penalised)
  reward_acc   DPO-style: share where the model raised log p(revised) more than log p(rejected),
               both measured against the base model (undefined for the base itself)
  sft_nll      mean per-token negative log-likelihood of answers the user accepted (lower = closer)
Each accuracy comes with a 95% Wilson interval; the test set is small, so read the intervals.

    python tune/eval_pref.py --data data/tune --sft runs/sft/merged --dpo runs/dpo/adapter --out runs/eval.json
"""
import argparse
import json
import math
from pathlib import Path

import torch
from peft import PeftModel

from common import BASE, cap_gpu_memory, chat_ids, load_model, load_split, load_tokenizer


def wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return [None, None]
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(c - h, 3), round(c + h, 3)]


@torch.no_grad()
def answer_logp(model, tok, prompt, answer):
    """(sum log-prob, n tokens) of the answer tokens given the prompt."""
    p_ids = chat_ids(tok, prompt, add_generation_prompt=True)
    f_ids = chat_ids(tok, prompt + answer)
    assert f_ids[:len(p_ids)] == p_ids, "chat template must extend the prompt"
    ids = torch.tensor([f_ids], device=model.device)
    logits = model(ids).logits[0, :-1].float()
    lp = torch.log_softmax(logits, -1).gather(1, ids[0, 1:, None])[:, 0]
    ans = lp[len(p_ids) - 1:]
    return ans.sum().item(), ans.numel()


def score(model, tok, pairs, sft_rows):
    out = []
    for r in pairs:
        c, nc = answer_logp(model, tok, r["prompt"], r["chosen"])
        j, nj = answer_logp(model, tok, r["prompt"], r["rejected"])
        out.append({"c": c, "nc": nc, "r": j, "nr": nj, "tier": r["_tier"]})
    nll, ntok = 0.0, 0
    for r in sft_rows:
        s, n = answer_logp(model, tok, r["prompt"], r["completion"])
        nll -= s
        ntok += n
    return out, nll / max(ntok, 1)


def summarise(scores, base_scores=None):
    res = {}
    for tier in ("strong", "weak", "all"):
        idx = [i for i, s in enumerate(scores) if tier == "all" or s["tier"] == tier]
        n = len(idx)
        k = sum(scores[i]["c"] / scores[i]["nc"] > scores[i]["r"] / scores[i]["nr"] for i in idx)
        row = {"n": n, "pref_acc": round(k / n, 3) if n else None, "pref_ci": wilson(k, n)}
        if base_scores is not None:
            kr = sum((scores[i]["c"] - base_scores[i]["c"]) > (scores[i]["r"] - base_scores[i]["r"]) for i in idx)
            row |= {"reward_acc": round(kr / n, 3) if n else None, "reward_ci": wilson(kr, n)}
        res[tier] = row
    return res


@torch.no_grad()
def samples(model, tok, rows, k, max_new):
    out = []
    for r in rows[:k]:
        ids = tok.apply_chat_template(r["prompt"], add_generation_prompt=True, return_tensors="pt", return_dict=True).to(model.device)
        g = model.generate(**ids, max_new_tokens=max_new, do_sample=False)
        out.append(tok.decode(g[0, ids["input_ids"].shape[1]:], skip_special_tokens=True))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/tune")
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--sft", default="runs/sft/merged")
    ap.add_argument("--dpo", default="runs/dpo/adapter")
    ap.add_argument("--max-len", type=int, default=1024)
    ap.add_argument("--out", default="runs/eval.json")
    ap.add_argument("--samples", type=int, default=6)
    a = ap.parse_args()

    cap_gpu_memory()
    tok = load_tokenizer(a.base)
    pairs = load_split(tok, Path(a.data) / "dpo_test.jsonl", a.max_len)
    sft_rows = load_split(tok, Path(a.data) / "sft_test.jsonl", a.max_len)
    report, gens = {}, {}

    def run(name, model, base_scores=None):
        model.eval()
        sc, nll = score(model, tok, pairs, sft_rows)
        report[name] = {"pairs": summarise(sc, base_scores), "sft_nll": round(nll, 4)}
        gens[name] = samples(model, tok, sft_rows, a.samples, 256)
        print(name, json.dumps(report[name]))
        return sc

    m = load_model(a.base)
    base_sc = run("base", m)
    del m
    m = load_model(a.sft)
    run("sft", m, base_sc)
    if a.dpo and Path(a.dpo).exists():
        m = PeftModel.from_pretrained(m, a.dpo)
        run("sft+dpo", m, base_sc)

    report["_meta"] = {"base": a.base, "test_pairs": len(pairs), "test_sft": len(sft_rows), "max_len": a.max_len}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    # generations contain the user's real prompts: keep them next to the private run outputs only
    Path(a.out).with_name("samples.json").write_text(json.dumps(
        [{"prompt": r["prompt"][0]["content"][:500], **{k: v[i] for k, v in gens.items()}} for i, r in enumerate(sft_rows[:a.samples])],
        ensure_ascii=False, indent=1), encoding="utf-8")
    print("wrote", a.out)


if __name__ == "__main__":
    main()
