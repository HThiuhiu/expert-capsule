"""Shared helpers for the GPU scripts (needs torch, transformers, peft, trl)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

BASE = os.environ.get("TUNE_BASE", "Qwen/Qwen2.5-1.5B-Instruct")


def cap_gpu_memory() -> None:
    """The GPU is shared with other services: never take more than TUNE_GPU_GB of it."""
    if torch.cuda.is_available():
        gb = float(os.environ.get("TUNE_GPU_GB", "5.5"))
        total = torch.cuda.get_device_properties(0).total_memory / 2**30
        torch.cuda.set_per_process_memory_fraction(min(1.0, gb / total), 0)


def load_tokenizer(name: str = BASE):
    tok = AutoTokenizer.from_pretrained(name)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    return tok


def load_model(name: str = BASE):
    return AutoModelForCausalLM.from_pretrained(name, dtype=torch.bfloat16, device_map={"": 0},
                                                attn_implementation="sdpa")


def read_jsonl(path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def chat_ids(tok, messages: list[dict], **kw) -> list[int]:
    """Token ids of a chat. return_dict=False matters: transformers 5 otherwise returns a BatchEncoding,
    whose len() is its number of keys, not tokens."""
    return list(tok.apply_chat_template(messages, tokenize=True, return_dict=False, **kw))


def n_tokens(tok, prompt: list[dict], answer: list[dict]) -> int:
    return len(chat_ids(tok, prompt + answer))


def fits(tok, row: dict, max_len: int) -> bool:
    answers = [row[k] for k in ("completion", "chosen", "rejected") if k in row]
    return all(n_tokens(tok, row["prompt"], a) <= max_len for a in answers)


def load_split(tok, path: Path, max_len: int, keep=("prompt", "completion", "chosen", "rejected")):
    rows = read_jsonl(path)
    kept = [{k: r[k] for k in keep if k in r} | {"_tier": r.get("tier")} for r in rows if fits(tok, r, max_len)]
    print(f"{path.name}: {len(kept)}/{len(rows)} rows fit in {max_len} tokens")
    return kept
