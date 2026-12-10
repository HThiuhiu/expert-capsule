# Fine-tuning a small model on your own corrections (SFT + DPO)

The Lite pipeline turns your chat history into written rules (a skill). This folder tries the other route:
teach the rules to a small open model's weights, using the same mined corrections as training data.

## Data

`python -m pc.tune.pairs` (run from the repo root, `PYTHONPATH=src`) reads the Deep-mode ingest output
in `data/interim/` and writes `data/tune/` (gitignored: it is your real chat history, PII-scrubbed).

| File | One row | Source |
|---|---|---|
| `sft_*.jsonl` | prompt → answer you accepted | first-shot answers you built on, plus revisions you accepted |
| `dpo_*.jsonl` | prompt, chosen, rejected | after you corrected an answer: revised (chosen) vs. original (rejected) |

- `tier: strong` = you accepted the revision; `tier: weak` = you corrected it again (still better than
  the original, but not right). `--strong-only` drops weak pairs.
- **Split by time**: sessions sorted by creation date, oldest 70% train, next 10% dev, newest 20% test.
  The model is always tested on conversations that came after everything it learned from.

## Training (GPU)

```bash
pip install torch transformers peft trl datasets accelerate
TUNE_BASE=Qwen/Qwen2.5-1.5B-Instruct TUNE_GPU_GB=5.5 MAXLEN=1536 bash tune/run.sh
```

1. `train_sft.py`: LoRA (r=16, all attention and MLP projections) on accepted answers, loss on the answer
   only; the adapter is then merged into the base.
2. `train_dpo.py`: LoRA DPO (beta 0.1) on chosen/rejected pairs, starting from the merged SFT model, which
   is also the reference model (adapter switched off, so no second copy in memory).
3. `eval_pref.py`: base vs. SFT vs. SFT+DPO on the test split.

Rows longer than `MAXLEN` tokens are dropped, not truncated. `TUNE_GPU_GB` caps the process's GPU memory
so the job can share a card with other services.

## Evaluation

On held-out (later) pairs, for each model:

- `pref_acc`: share of pairs where the model gives the revised answer a higher mean per-token log-prob
  than the rejected one.
- `reward_acc`: DPO-style, relative to the base model: did the model raise log p(revised) more than
  log p(rejected)?
- `sft_nll`: mean per-token negative log-likelihood of answers you accepted (lower = closer to them).

Each accuracy comes with a 95% Wilson interval; the test set has a few dozen pairs, so read the intervals.
`runs/samples.json` holds a few greedy generations per model next to the prompt (private, not committed).

## Results (2026-12-10)

One user's history, Qwen2.5-1.5B-Instruct, RTX 3060 (capped at 5.5 GB), `MAXLEN=1536`. After the length
filter: SFT 467 train rows, DPO 600 train pairs; test = 87 pairs (24 strong, 63 weak) and 59 SFT rows.

| Model | pref_acc (all) | reward_acc (all) | sft_nll |
|---|---|---|---|
| base | 0.425 [0.327, 0.530] | n/a | 2.682 |
| SFT | 0.437 [0.337, 0.541] | 0.483 [0.381, 0.586] | **2.561** |
| SFT + DPO (lr 5e-6) | 0.437 [0.337, 0.541] | 0.506 [0.403, 0.608] | 2.562 |
| SFT + DPO (lr 5e-5) | 0.437 [0.337, 0.541] | 0.506 [0.403, 0.608] | 2.585 |

- **SFT works**: NLL on later accepted answers drops from 2.68 to 2.56.
- **DPO at lr 5e-6 learned nothing** (dev loss 0.691 ≈ ln 2, reward margin ≈ 0.04). The default is now 5e-5.
- **DPO at lr 5e-5 learns on dev** (dev loss 0.568, reward accuracy 0.64, margin 0.42 on 53 dev pairs)
  **but does not carry over to the test chats**: every test interval still contains 0.5. With under a hundred
  test pairs, a preference shift this small cannot be measured; more pairs (or more users) are needed.
