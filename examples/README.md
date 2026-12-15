# Examples

Each one is a script you can run as is. Together they use most of neocompute.

| Example | What it does | Hardware |
| --- | --- | --- |
| [`hello.py`](hello.py) | `remote`, `spawn` and `map` on a function that squares a number | any CPU |
| [`sweep.py`](sweep.py) | a hyperparameter sweep: dozens of scikit-learn trials in parallel | CPUs |
| [`finetune_llm.py`](finetune_llm.py) | LoRA fine-tuning of Qwen2.5-0.5B on Dolly 15k, on spot GPUs, then before/after answers | one 16 GB GPU |
| [`semantic_search.py`](semantic_search.py) | embed 120k news articles (or your own notes) on GPUs in parallel, then search them | GPUs, then a CPU |
| [`serve_llm.py`](serve_llm.py) | vLLM behind an OpenAI-compatible URL, with a key, until you press Ctrl-C | one L4 (or a T4) |

```bash
pip install 'neocompute[modal]'          # or whichever providers you use
ncpt home s3://my-bucket/neocompute      # every remote provider needs one
python examples/sweep.py --plan          # where it would run, and what credit is left
python examples/sweep.py
```

Nothing to install here beyond neocompute: each function installs its own packages remotely. `sweep.py` also runs on this machine (`provider = "local"`) if scikit-learn is installed.

**Cost.** With `free_only` on (the default), nothing here costs money: jobs run on free hardware or free credit, or don't run at all and say why. `serve_llm.py` uses Modal by default (its $30 monthly credit covers roughly 30 hours of an L4); pass `--provider` to choose another.

## Which example shows what

| Feature | Where |
| --- | --- |
| `remote`, `spawn`, `map` | hello, sweep, semantic_search |
| `map(return_exceptions=True, max_concurrency=…)` | sweep |
| `nc.plan(...).explain()`, `nc.quotas()` | sweep `--plan` |
| `Image.pip_install`, `env=` | all; `env` in semantic_search |
| GPU requests: type, count, `nc.GPU(min_vram=…)` | finetune_llm, serve_llm |
| Volume from the Hugging Face Hub (model, dataset) | finetune_llm, semantic_search |
| Volume built by a function (`source=tokenize`) | finetune_llm |
| Volume from a folder on this machine | semantic_search `--docs` |
| Writable volume: `commit()`, `reload()`, `ls()`, `download()`, `info()` | semantic_search, finetune_llm, serve_llm |
| Many jobs writing one volume at once | semantic_search |
| Checkpoints: `autosave`, `load`, `attempt()`, `call_id()` | finetune_llm, serve_llm |
| Spot machines (`spot=True`) and resuming elsewhere | finetune_llm |
| `max_attempts` (more, or none) | sweep, serve_llm |
| Pinning a function to one provider (`provider=`) | serve_llm |
| `FunctionCall.from_id`, `status`, `logs`, `cancel` | finetune_llm `--attach`, serve_llm |
| Running the whole script elsewhere: `ncpt run --detach` | finetune_llm |
| `nc.resolve_path`, so the same code runs locally | all with volumes |
| What it cost: `ncpt spend` | sweep |

Not shown here: code mounts (`Image.add_local_dir`, see [the library docs](../docs/lib.md#images)) and `spot="only"` (see [Spot machines](../docs/lib.md#spot-machines)).

## Good to know

- **finetune_llm.py** should take roughly 20 minutes on a T4 for the default 600 steps (an estimate: it was checked on CPU, not timed on a T4). Run it with `--no-wait`, close your laptop, and come back with `--attach call-…`; or use `ncpt run --detach examples/finetune_llm.py`. On a spot machine that's taken back, it resumes from its last save (every 5 minutes).
- **semantic_search.py** embeds in 8 jobs. Run it again and finished shards are skipped. Point `--docs` at a folder of `.txt` or `.md` files to search your own notes.
- **serve_llm.py** is a job, not an endpoint: it serves until you stop it or `--hours` runs out, and nothing restarts it. The address is a public Cloudflare quick tunnel, so the key is what keeps others out. Free notebook services (Kaggle, Colab) aren't meant to host public servers, which is why it doesn't let neocompute pick unless you pass `--provider auto`.
