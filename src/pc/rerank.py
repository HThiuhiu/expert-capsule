"""Cross-encoder re-ranking (default Qwen/Qwen3-Reranker-0.6B) on the GPU server over SSH.

Score = P("yes") that the document answers the query under an instruction, read from the last-token logits.
Scores are cached on disk by sha1(model, instruction, query, document), so re-runs are free and reproducible.
Password from env `GPU_PW`; host, port, user, python from `config.local.yaml: gpu`.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

MAX_DOC = 1500  # chars; documents are clipped here instead of truncating tokens (that would cut the suffix)

REMOTE_SCRIPT = r'''
import json, sys, torch
from transformers import AutoModelForCausalLM, AutoTokenizer
src, dst, model = sys.argv[1], sys.argv[2], sys.argv[3]
rows = [json.loads(l) for l in open(src, encoding="utf-8")]
tok = AutoTokenizer.from_pretrained(model, padding_side="left")
m = AutoModelForCausalLM.from_pretrained(model, dtype=torch.float16).cuda().eval()
yes, no = tok.convert_tokens_to_ids("yes"), tok.convert_tokens_to_ids("no")
P = ("<|im_start|>system\nJudge whether the Document meets the requirements based on the Query and the Instruct "
     "provided. Note that the answer can only be \"yes\" or \"no\".<|im_end|>\n<|im_start|>user\n")
S = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
texts = [P + f"<Instruct>: {r['i']}\n<Query>: {r['q']}\n<Document>: {r['d']}" + S for r in rows]
order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
out = [0.0] * len(texts)
with torch.no_grad():
    for b in range(0, len(order), 16):
        ix = order[b:b + 16]
        enc = tok([texts[i] for i in ix], padding=True, return_tensors="pt").to("cuda")
        lg = m(**enc).logits[:, -1, :].float()
        p = torch.stack([lg[:, no], lg[:, yes]], 1).log_softmax(1)[:, 1].exp()
        for i, v in zip(ix, p.tolist()):
            out[i] = v
json.dump(out, open(dst, "w"))
print("ok", len(out), torch.cuda.get_device_name(0))
'''


def _key(model: str, inst: str, q: str, d: str) -> str:
    return hashlib.sha1("\x1f".join((model, inst, q, d)).encode("utf-8")).hexdigest()


class Reranker:
    def __init__(self, cache_dir: Path, gpu: dict, model: str = "Qwen/Qwen3-Reranker-0.6B"):
        self.path = Path(cache_dir) / (model.replace("/", "__") + ".json")
        self.gpu, self.model = gpu, model
        self.cache: dict[str, float] = json.loads(self.path.read_text("utf-8")) if self.path.exists() else {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cache), encoding="utf-8")
        tmp.replace(self.path)

    def score(self, inst: str, pairs: list[tuple[str, str]], log=print) -> list[float]:
        """pairs: [(query, document)] -> P(yes) each. Missing scores are computed in one GPU job."""
        pairs = [(q, d[:MAX_DOC]) for q, d in pairs]
        keys = [_key(self.model, inst, q, d) for q, d in pairs]
        need = {k: p for k, p in zip(keys, pairs) if k not in self.cache}
        if need:
            if not self.gpu:
                raise RuntimeError("Re-ranking needs `gpu` in config.local.yaml (and env GPU_PW).")
            log(f"rerank: {len(need)} pairs -> GPU {self.gpu['host']}")
            rows = [{"i": inst, "q": q, "d": d} for q, d in need.values()]
            for k, s in zip(need, remote_score(rows, self.gpu, self.model)):
                self.cache[k] = float(s)
            self._save()
        return [self.cache[k] for k in keys]


def remote_score(rows: list[dict], gpu: dict, model: str) -> list[float]:
    import paramiko

    pw = os.environ.get("GPU_PW")
    if not pw:
        raise RuntimeError("Missing env GPU_PW (SSH password of the GPU server)")
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(gpu["host"], port=int(gpu["port"]), username=gpu["user"], password=pw, timeout=30,
              allow_agent=False, look_for_keys=False)
    try:
        wd = gpu.get("workdir", "pc_gpu")
        c.exec_command(f"mkdir -p {wd}")[1].channel.recv_exit_status()
        sftp = c.open_sftp()
        tag = hashlib.sha1(json.dumps(rows[:20]).encode()).hexdigest()[:10]
        with tempfile.TemporaryDirectory() as td:
            src, scr, dst = Path(td) / "in.jsonl", Path(td) / "rerank.py", Path(td) / "out.json"
            src.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
            scr.write_text(REMOTE_SCRIPT, encoding="utf-8")
            sftp.put(str(src), f"{wd}/rr_{tag}.jsonl")
            sftp.put(str(scr), f"{wd}/rerank.py")
            _, out, err = c.exec_command(f"cd {wd} && HF_HUB_OFFLINE=1 {gpu['python']} rerank.py rr_{tag}.jsonl "
                                         f"rr_{tag}.json {model}")
            code = out.channel.recv_exit_status()
            if code != 0:
                raise RuntimeError(f"GPU rerank failed ({code}): {err.read().decode()[-2000:]}")
            sftp.get(f"{wd}/rr_{tag}.json", str(dst))
            c.exec_command(f"rm -f {wd}/rr_{tag}.jsonl {wd}/rr_{tag}.json")[1].channel.recv_exit_status()
            scores = json.loads(dst.read_text())
        if len(scores) != len(rows):
            raise RuntimeError("GPU returned the wrong number of scores")
        return scores
    finally:
        c.close()
