"""Stage 1: LoRA SFT of a small Qwen model on answers the user accepted, then merge the adapter.

    python tune/train_sft.py --data data/tune --out runs/sft
"""
import argparse
from pathlib import Path

from datasets import Dataset
from peft import LoraConfig
from trl import SFTConfig, SFTTrainer

from common import BASE, cap_gpu_memory, load_model, load_split, load_tokenizer

LORA_TARGETS = ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/tune")
    ap.add_argument("--out", default="runs/sft")
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--max-len", type=int, default=1024)
    ap.add_argument("--epochs", type=float, default=2)
    ap.add_argument("--lr", type=float, default=2e-4)
    ap.add_argument("--rank", type=int, default=16)
    a = ap.parse_args()

    cap_gpu_memory()
    tok = load_tokenizer(a.base)
    keep = ("prompt", "completion")
    train = Dataset.from_list([{k: r[k] for k in keep} for r in load_split(tok, Path(a.data) / "sft_train.jsonl", a.max_len, keep)])
    dev = Dataset.from_list([{k: r[k] for k in keep} for r in load_split(tok, Path(a.data) / "sft_dev.jsonl", a.max_len, keep)])

    cfg = SFTConfig(
        output_dir=a.out, num_train_epochs=a.epochs, learning_rate=a.lr, lr_scheduler_type="cosine",
        warmup_ratio=0.05, per_device_train_batch_size=1, gradient_accumulation_steps=8,
        per_device_eval_batch_size=1, gradient_checkpointing=True, bf16=True, max_length=a.max_len,
        completion_only_loss=True, eval_strategy="epoch", save_strategy="no", logging_steps=10,
        report_to="none", seed=0,
    )
    lora = LoraConfig(r=a.rank, lora_alpha=2 * a.rank, lora_dropout=0.05, target_modules=LORA_TARGETS,
                      task_type="CAUSAL_LM")
    trainer = SFTTrainer(model=load_model(a.base), args=cfg, train_dataset=train, eval_dataset=dev,
                         processing_class=tok, peft_config=lora)
    trainer.train()
    print("dev:", trainer.evaluate())

    trainer.model.save_pretrained(Path(a.out) / "adapter")
    merged = trainer.model.merge_and_unload()
    merged.save_pretrained(Path(a.out) / "merged")
    tok.save_pretrained(Path(a.out) / "merged")
    print("saved", Path(a.out) / "merged")


if __name__ == "__main__":
    main()
