#!/usr/bin/env bash
# Full run on a GPU box: SFT -> merge -> DPO -> eval. Data and runs/ stay on the box (private chat data).
#   TUNE_BASE=Qwen/Qwen2.5-1.5B-Instruct TUNE_GPU_GB=5.5 MAXLEN=1536 bash tune/run.sh
set -euo pipefail
cd "$(dirname "$0")"
PY=${PY:-python}
L=${MAXLEN:-1536}
$PY train_sft.py --data ../data/tune --out ../runs/sft --max-len "$L"
$PY train_dpo.py --data ../data/tune --sft ../runs/sft/merged --out ../runs/dpo --max-len "$L"
$PY eval_pref.py --data ../data/tune --sft ../runs/sft/merged --dpo ../runs/dpo/adapter --out ../runs/eval.json --max-len "$L"
