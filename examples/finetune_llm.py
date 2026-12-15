"""Fine-tune a small LLM with LoRA, on spot GPUs that can be taken back mid-run.

    python examples/finetune_llm.py                       # submit, wait, then try the result
    python examples/finetune_llm.py --steps 2000 --no-wait
    python examples/finetune_llm.py --attach call-…       # come back to a run, from any process
    ncpt run --detach examples/finetune_llm.py            # or let it run while your laptop is closed

Qwen2.5-0.5B-Instruct is tuned on Dolly 15k instructions. It fits a 16 GB GPU (a T4).

Shows:

* volumes with a source, built where the job runs and cached by providers that can:
  a model from the Hugging Face Hub, and a tokenized dataset made by a function;
* a writable volume (``/runs``) for the adapter, in your home, which you download afterwards;
* ``spot=True`` with ``nc.checkpoint.autosave``: when a spot machine is taken back, the
  call moves to another machine (any provider) and carries on from the last save;
* ``checkpoint.attempt()``, ``spawn``, ``FunctionCall.from_id``, ``logs``, ``Volume.download``.

``spot=True`` means spot machines only (RunPod, Vast.ai, GCP, Lightning). With ``free_only``
on (the default), those run only on free credit (GCP trial, Lightning).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import neocompute as nc

BASE = "Qwen/Qwen2.5-0.5B-Instruct"

image = nc.Image.python().pip_install("torch>=2.4", "transformers>=4.56", "peft>=0.13", "numpy")
app = nc.App("finetune", image=image)

model = nc.Volume("qwen2.5-0.5b-instruct", source=f"hf://{BASE}")


def tokenize(dest: Path) -> None:
    """Runs inside a job, once per provider that keeps builds. Its source code is the cache key."""
    import json

    import numpy as np
    from huggingface_hub import hf_hub_download
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained("Qwen/Qwen2.5-0.5B-Instruct")
    path = hf_hub_download("databricks/databricks-dolly-15k", "databricks-dolly-15k.jsonl", repo_type="dataset")
    ids: list[int] = []
    for line in open(path, encoding="utf-8"):
        row = json.loads(line)
        prompt = row["instruction"] + (f"\n\n{row['context']}" if row["context"] else "")
        chat = [{"role": "user", "content": prompt}, {"role": "assistant", "content": row["response"]}]
        ids += tokenizer.apply_chat_template(chat, tokenize=True, return_dict=True)["input_ids"] + [tokenizer.eos_token_id]
    blocks = np.array(ids[: len(ids) // 512 * 512], dtype=np.int32).reshape(-1, 512)
    np.save(dest / "blocks.npy", blocks)
    print(f"tokenized into {len(blocks)} blocks of 512 tokens")


tokens = nc.Volume("dolly-15k-qwen-512", source=tokenize)
runs = nc.Volume("finetune-runs")


@app.function(
    gpu=nc.GPU(min_vram=16),
    memory=16,
    timeout=3 * 3600,
    spot=True,  # cheaper machines; losing one costs at most the work since the last save
    volumes={"/model": model, "/tokens": tokens, "/runs": runs},
)
def finetune(name: str, steps: int = 600, batch: int = 8, lr: float = 2e-4) -> dict:
    import numpy as np
    import torch
    from peft import (
        LoraConfig,
        get_peft_model,
        get_peft_model_state_dict,
        set_peft_model_state_dict,
    )
    from transformers import AutoModelForCausalLM

    cuda = torch.cuda.is_available()
    device = "cuda" if cuda else "cpu"
    base = AutoModelForCausalLM.from_pretrained(nc.resolve_path("/model"), dtype=torch.float32).to(device)
    lora = LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05, target_modules="all-linear", task_type="CAUSAL_LM")
    net = get_peft_model(base, lora)
    optimizer = torch.optim.AdamW((p for p in net.parameters() if p.requires_grad), lr=lr)
    scaler = torch.amp.GradScaler(enabled=cuda)
    blocks = np.load(nc.resolve_path("/tokens/blocks.npy"))

    # On a later attempt (machine lost, or taken back), pick up where the last one saved.
    state = nc.checkpoint.load(default=None)
    start, losses = 0, []
    if state is not None:
        set_peft_model_state_dict(net, state["lora"])
        optimizer.load_state_dict(state["optimizer"])
        scaler.load_state_dict(state["scaler"])
        start, losses = state["step"], state["losses"]
        print(f"attempt {nc.checkpoint.attempt()}: resuming at step {start}", flush=True)

    net.train()
    for step in range(start, steps):
        rows = np.random.default_rng(step).choice(len(blocks), batch, replace=False)  # same batches after a resume
        x = torch.from_numpy(blocks[rows]).long().to(device)
        with torch.autocast(device, dtype=torch.float16, enabled=cuda):
            loss = net(input_ids=x, labels=x).loss
        scaler.scale(loss).backward()
        scaler.step(optimizer)
        scaler.update()
        optimizer.zero_grad(set_to_none=True)
        losses.append(loss.item())
        if step % 20 == 0:
            print(f"step {step:5d}  loss {np.mean(losses[-20:]):.3f}", flush=True)
        # Saves every 5 minutes, and at once (then stops this attempt) if the machine is being taken back.
        nc.checkpoint.autosave(
            lambda: {
                "step": step + 1,
                "losses": losses,
                "lora": {k: v.cpu() for k, v in get_peft_model_state_dict(net).items()},
                "optimizer": optimizer.state_dict(),
                "scaler": scaler.state_dict(),
            },
            every=300,
        )

    out = nc.resolve_path("/runs") / name
    net.save_pretrained(out)  # the writable volume is saved to your home when the function returns
    return {"adapter": f"finetune-runs/{name}", "steps": steps, "final_loss": float(np.mean(losses[-50:])), "attempts": nc.checkpoint.attempt()}


@app.function(gpu=1, timeout=900, volumes={"/model": model, "/runs": runs})
def generate(name: str, prompts: list[str]) -> list[tuple[str, str]]:
    """Answer each prompt with the base model and with the fine-tuned one."""
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    device = "cuda" if torch.cuda.is_available() else "cpu"
    path = nc.resolve_path("/model")
    tokenizer = AutoTokenizer.from_pretrained(path)
    net = PeftModel.from_pretrained(AutoModelForCausalLM.from_pretrained(path).to(device), nc.resolve_path("/runs") / name)

    def answer(prompt: str) -> str:
        chat = [{"role": "user", "content": prompt}]
        ids = tokenizer.apply_chat_template(chat, add_generation_prompt=True, return_dict=True, return_tensors="pt")["input_ids"].to(device)
        out = net.generate(ids, max_new_tokens=120, do_sample=False)
        return tokenizer.decode(out[0, ids.shape[1] :], skip_special_tokens=True)

    pairs = []
    for prompt in prompts:
        with net.disable_adapter():
            before = answer(prompt)
        pairs.append((before, answer(prompt)))
    return pairs


PROMPTS = ["Give me three tips for writing a cover letter.", "What is the difference between a lake and a pond?"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", default="dolly-lora")
    parser.add_argument("--steps", type=int, default=600)
    parser.add_argument("--attach", metavar="CALL_ID", help="wait for a run started earlier, instead of a new one")
    parser.add_argument("--no-wait", action="store_true", help="submit and return; come back with --attach")
    parser.add_argument("--download", metavar="DIR", default="adapters", help="where to put the adapter")
    args = parser.parse_args()

    call = nc.FunctionCall.from_id(args.attach) if args.attach else finetune.spawn(args.name, steps=args.steps)
    print(f"{call.call_id} on {call.handle.provider} (attempt {call.attempt})")
    if args.no_wait:
        print(f"Come back with: python {sys.argv[0]} --attach {call.call_id}   (or: ncpt logs {call.call_id})")
        return
    result = call.get()  # keeps the run going across lost machines while it waits
    print(result)
    print(call.logs()[-600:])

    files = runs.download(Path(args.download) / args.name, path=args.name)
    print(f"downloaded {files} adapter files to {Path(args.download) / args.name}")
    for prompt, (before, after) in zip(PROMPTS, generate.remote(args.name, PROMPTS)):
        print(f"\n> {prompt}\n-- base:\n{before}\n-- fine-tuned:\n{after}")


if __name__ == "__main__":
    main()
