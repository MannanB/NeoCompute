<div align="center">

<img src="neocompute.svg" alt="NeoCompute" width="180">

# NeoCompute

**Run Python functions on any GPU provider through one API, using free compute first.**

![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-6258E8)
![Platform](https://img.shields.io/badge/platform-linux%20%7C%20macOS%20%7C%20windows-lightgrey)
![Status](https://img.shields.io/badge/status-alpha-orange)
![License](https://img.shields.io/badge/license-MIT-green)

[Quickstart](#quickstart) · [Providers](#providers) · [Python library](docs/lib.md) · [CLI](docs/cli.md) · [Dashboard](docs/dashboard.md) · [Provider guide](docs/providers.md)

</div>

---

**Modal's API, running on your own accounts.** NeoCompute is a local-first Python library: decorate a function, call `.remote()`, and it runs on your machine, any machine you can SSH into, Modal, Kaggle, Colab, Hugging Face Jobs, Lightning AI, Google Cloud, Thunder Compute, RunPod or Vast.ai. The scheduler picks the cheapest one that fits, using free hardware and credits before anything that costs money. **It never spends money unless you turn that on.**

Everything that must outlive a job (writable volumes and checkpoints) lives in **one bucket you own**, your *home*. So the same code behaves the same way on every provider, and a job that loses its machine resumes on another one.

```python
import neocompute as nc

app = nc.App("research")

@app.function(gpu="T4", timeout=1800)
def train(lr: float) -> float:
    import torch
    ...
    return loss

print(train.remote(3e-4))          # runs on the best free GPU you have access to
```

## Why NeoCompute

- **Free first.** Offers are ranked free → free credit → paid. With `free_only` (the default), paid offers and offers whose price is unknown are never used, and a job runs only if the credit covers its **entire** timeout.
- **See where the money goes.** `ncpt spend` and the dashboard show what every job cost, by provider, function and GPU, and whether you, a free credit or nobody paid for it. The same place compares live prices across providers.
- **One contract, many providers.** Every provider runs the same conformance suite: results, logs, exceptions, cancel, writable volumes and checkpoints. Code that works on one works on the next.
- **One home.** Writable volumes and checkpoints live in your bucket (`s3://`, `gs://` or `hf://buckets/`), never inside one provider. Switch providers and nothing is lost.
- **Failover.** If a machine dies or a job vanishes, the call is resubmitted to the next best offer. Your code resumes from its last `nc.checkpoint`, on any provider. Errors in your own code are never retried.
- **Spot machines without the pain.** `spot=True` runs on spot capacity from RunPod, Vast.ai, Google Cloud and Lightning. When a machine is taken back, the job saves, moves to the next best offer on any provider and resumes from its checkpoint. It falls back to on-demand if spot runs out.
- **Datasets that follow the job.** Source volumes are built where the job runs (from Hugging Face, a URL, a local folder or a function) and cached by providers that can keep them.
- **No server, and you can still close your laptop.** Job history lives in local SQLite; there's nothing to host and no account to create. `ncpt run --detach script.py` runs the script itself on a small machine that stays on, and its jobs show up in your history when you're back.

## Quickstart

**1. Install**

```bash
pip install neocompute                       # core + local provider, CLI and dashboard
pip install 'neocompute[modal,s3]'           # add the providers you use (or [all])
```

**2. Set your home and log in to a provider or two**

```bash
ncpt init                              # writes a config, shows every provider and whether you're logged in
ncpt home s3://my-bucket/neocompute    # the bucket for volumes and checkpoints (or gs://, hf://buckets/)
ncpt login ssh                         # a machine of your own over SSH (keys or a password)
modal token new                        # Modal and Google Cloud use their own sign-in
```

Local jobs work without a home; every remote provider needs one.

**3. Let neocompute choose**

`ncpt init` wrote `~/.neocompute/config.toml`. With `provider = "auto"`, the scheduler picks from every provider you're logged in to. To narrow it, name them:

```toml
# ~/.neocompute/config.toml
provider = "auto"
home = "s3://my-bucket/neocompute"
auto_providers = ["local", "ssh", "kaggle", "modal"]
free_only = true
```

**4. Run something**

```python
import neocompute as nc

app = nc.App("hello")
image = nc.Image.python().pip_install("numpy")

@app.function(image=image, gpu=1, timeout=900)
def matmul(n: int) -> float:
    import numpy as np
    a = np.random.rand(n, n)
    return float((a @ a).sum())

if __name__ == "__main__":
    print(matmul.remote(2048))                 # run and wait
    call = matmul.spawn(4096)                  # submit, come back later
    print(call.get())
    print(matmul.map([256, 512, 1024]))        # in parallel, results in order
```

**5. Watch it**

```bash
ncpt overview                   # jobs, spend, free credits and failures at a glance (--watch)
ncpt spend --by function        # what it all cost, and who paid
ncpt plan --gpu 1 --timeout 900 # where it would run, and why not elsewhere
ncpt prices A100 --hours 10     # compare one GPU's price across your providers
ncpt jobs                       # recent jobs (--watch)
ncpt logs -f job-…              # follow output
ncpt dashboard                  # everything in the browser
```

The CLI is `ncpt` (`python -m neocompute` works too).

**6. Walk away**

```bash
ncpt run --detach sweep.py --lr 3e-4    # the script runs elsewhere; close this machine
ncpt logs call-…                        # later: what it printed
ncpt status call-…                      # and the jobs it started
```

Jobs on a provider never need your machine. The script that starts them does: it waits, collects results and moves jobs whose machine is lost. `--detach` runs that script as a small CPU job too, on a box of yours or a provider. See [Detached runs](docs/lib.md#detached-runs).

## Providers

| Provider | Free compute | GPUs | Login |
| --- | --- | --- | --- |
| `local` | your machine | whatever it has | none |
| `ssh` | any machine you can SSH into | whatever it has | `ncpt login ssh` |
| `kaggle` | CPU, and about 30 GPU hours a week | 2× T4 | `ncpt login kaggle` |
| `modal` | $30/month credit | T4 to B200 | `modal token new` |
| `huggingface` | plan credits (if set) | HF Jobs flavors | `ncpt login huggingface` |
| `lightning` | monthly credit | T4, L4, L40S, A100, H100 | `ncpt login lightning` |
| `gcp` | ~$300 trial credit | T4, L4, A100 (paid account) | `gcloud auth application-default login` |
| `colab` | none: your compute units | T4 to H100 | `colab usage` (browser sign-in) |
| `thunder` | none: paid hourly | T4, A100, H100 | `ncpt login thunder` |
| `runpod` | none: paid hourly | whatever is in stock | `ncpt login runpod` |
| `vast` | none: paid hourly | whatever is on the market | `ncpt login vast` |

Every provider keeps [the contract](docs/providers.md#the-contract): custom images, code mounts, volumes, secrets, cancel and logs all work, and writable volumes and checkpoints live in your home.

Limits, options, pricing rules and login details for each provider are in [docs/providers.md](docs/providers.md).

## How it decides where to run

1. Each provider lists **offers**: hardware, price per hour, and the credit it draws from. A remote provider whose jobs can't reach your home is skipped.
2. Offers that can't meet the request (GPU type and count, VRAM, CPU, memory, timeout, required capabilities) are dropped.
3. The rest are ranked by **cost tier**, then by the smallest hardware that fits, then by whether the provider already holds the job's data, then by price and your provider order. Spot offers take part only if the function allows them (`spot=True`), and rank lower after being taken back.
4. With `free_only`, the paid tier is excluded and **unknown prices count as paid**. A credit must cover the job's full timeout, and running jobs hold their share in reserve.

`ncpt plan` and `nc.plan(...).explain()` print the ranking and the reason each rejected offer was turned down.

## Documentation

| | |
| --- | --- |
| [Python library](docs/lib.md) | `App`, functions, `Image`, `Volume`, checkpoints, failover, detached runs, configuration, errors |
| [Providers](docs/providers.md) | each provider in depth: capabilities, costs, limits, options and how to log in |
| [CLI](docs/cli.md) | every `ncpt` command |
| [Dashboard](docs/dashboard.md) | the local web dashboard |
| [Examples](examples/) | a sweep, LLM fine-tuning on spot GPUs, embedding and search, an LLM server |

## Project status

Alpha. Every provider passes the conformance suite (`tests/contract.py`) against a fake that runs the real generated job scripts, but most have not yet run against live accounts. `scripts/live_test.py` runs the same suite for real (see [Development](#development)). APIs may change before 1.0.

## Development

```text
neocompute/
  api/         App, functions, images, volumes: what your code imports
  engine/      choosing an offer, following a call through failures, detached runs
  providers/   one adapter per provider
  core/        jobs, offers, credits, the SQLite history
  runtime/     the part that runs on the remote machine (standard library + cloudpickle)
  storage/     the home: S3, GCS, Hugging Face buckets, a directory
  admin/       what the CLI and dashboard show: jobs, spend, prices, setup
  cli/  dashboard/
```

```bash
git clone https://github.com/MannanB/NeoCompute && cd NeoCompute
uv venv && uv pip install -e '.[dev]'
.venv/bin/python -m pytest                    # unit tests; never touch real accounts
```

Live tests use your own accounts and keep `free_only` on. A provider without free room is skipped, never billed:

```bash
NEOCOMPUTE_INTEGRATION=1 NEOCOMPUTE_INTEGRATION_PROVIDERS=local,kaggle,modal \
NEOCOMPUTE_INTEGRATION_STORAGE=s3://bucket/prefix \
.venv/bin/python -m pytest tests/integration -v
```

To test several providers from one `.env` (copy `.env.example`), use the runner. It runs nothing unless you name providers, and skips any provider without credentials:

```bash
.venv/bin/python scripts/live_test.py                 # show which providers have credentials
.venv/bin/python scripts/live_test.py modal kaggle    # live-test these
.venv/bin/python scripts/live_test.py all --paid      # also allow paid offers (asks first)
```

New providers subclass `neocompute.providers.base.Provider`; see [docs/providers.md](docs/providers.md#writing-a-provider).

## License

[MIT](LICENSE)
