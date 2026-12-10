"""Stage 2: LoRA DPO on (revised > rejected) pairs, starting from the merged SFT model.

The reference model is the SFT model itself (the adapter switched off), so no second copy is loaded.

    python tune/train_dpo.py --data data/tune --sft runs/sft/merged --out runs/dpo
"""
import argparse
from pathlib import Path

from datasets import Dataset
from peft import LoraConfig
from trl import DPOConfig, DPOTrainer

from common import cap_gpu_memory, load_model, load_split, load_tokenizer
from train_sft import LORA_TARGETS


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/tune")
    ap.add_argument("--sft", default="runs/sft/merged")
    ap.add_argument("--out", default="runs/dpo")
    ap.add_argument("--max-len", type=int, default=1024)
    ap.add_argument("--epochs", type=float, default=2)
    ap.add_argument("--lr", type=float, default=5e-5)
    ap.add_argument("--beta", type=float, default=0.1)
    ap.add_argument("--rank", type=int, default=16)
    ap.add_argument("--strong-only", action="store_true")
    a = ap.parse_args()

    cap_gpu_memory()
    tok = load_tokenizer(a.sft)
    keep = ("prompt", "chosen", "rejected")

    def ds(name):
        rows = load_split(tok, Path(a.data) / name, a.max_len, keep)
        if a.strong_only:
            rows = [r for r in rows if r["_tier"] == "strong"]
        return Dataset.from_list([{k: r[k] for k in keep} for r in rows])

    cfg = DPOConfig(
        output_dir=a.out, num_train_epochs=a.epochs, learning_rate=a.lr, lr_scheduler_type="cosine",
        warmup_ratio=0.1, beta=a.beta, per_device_train_batch_size=1, gradient_accumulation_steps=8,
        per_device_eval_batch_size=1, gradient_checkpointing=True, bf16=True, max_length=a.max_len,
        eval_strategy="epoch", save_strategy="no", logging_steps=10, report_to="none", seed=0,
    )
    lora = LoraConfig(r=a.rank, lora_alpha=2 * a.rank, lora_dropout=0.05, target_modules=LORA_TARGETS,
                      task_type="CAUSAL_LM")
    trainer = DPOTrainer(model=load_model(a.sft), ref_model=None, args=cfg, train_dataset=ds("dpo_train.jsonl"),
                         eval_dataset=ds("dpo_dev.jsonl"), processing_class=tok, peft_config=lora)
    trainer.train()
    print("dev:", trainer.evaluate())
    trainer.model.save_pretrained(Path(a.out) / "adapter")
    print("saved", Path(a.out) / "adapter")


if __name__ == "__main__":
    main()
