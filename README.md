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

NeoCompute is a local-first Python library with a Modal-style API. Decorate a function, call `.remote()`, and it runs on Kaggle, Modal, Hugging Face Jobs, Lightning AI, Google Cloud, Colab, Thunder Compute, RunPod, Vast.ai, your own machine, or any machine you can SSH into. The scheduler picks the cheapest provider that fits, drawing on free allowances and credits before anything that costs money. **It never spends money unless you turn that on.**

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

- **Free first.** Offers are ranked free → free allowance → free credit → paid. With `free_only` (the default), paid offers and offers whose price is unknown are never used, and a job runs only if the allowance covers its **entire** timeout.
- **One API, many providers.** The same function runs locally, on a Kaggle kernel, a Modal container or a Cloud Batch VM. Each provider states what it can't do, and the scheduler routes around it instead of quietly doing something different.
- **Failover.** If a machine dies or a job vanishes, the call is resubmitted to the next best offer. Your code resumes from its last `nc.checkpoint`. Errors in your own code are never retried.
- **Volumes that follow the job.** Datasets and models are built where the job runs (from Hugging Face, a URL, a local folder or a function). Writable volumes are shared through storage you own (`s3://`, `gs://` or `hf://buckets/`).
- **Your machine is the control plane.** Job history lives in local SQLite. There's no server to run and no account to create: a CLI and a local dashboard show every job, attempt, quota and volume.

## Quickstart

**1. Install**

```bash
pip install neocompute                       # core + local provider, CLI and dashboard
pip install 'neocompute[kaggle,modal]'       # add the providers you use (or [all])
```

**2. Log in to a provider or two**

```bash
ncpt init                 # writes a config, shows every provider and whether you're logged in
ncpt login kaggle         # paste your API token when asked
ncpt login ssh            # or use a machine of your own over SSH (keys or a password)
modal token new           # Modal, Google Cloud and Colab use their own sign-in
```

**3. Let neocompute choose**

`ncpt init` wrote `~/.neocompute/config.toml` (or run `ncpt config init`). Name the providers it may pick from:

```toml
# ~/.neocompute/config.toml
provider = "auto"
auto_providers = ["local", "kaggle", "modal"]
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
ncpt overview                   # jobs, spend, free allowances and failures at a glance (--watch)
ncpt plan --gpu 1 --timeout 900 # where it would run, and why not elsewhere
ncpt prices A100 --hours 10     # compare one GPU's price across your providers
ncpt jobs                       # recent jobs (--watch)
ncpt logs -f job-…              # follow output
ncpt dashboard                  # everything in the browser
```

The CLI is `ncpt` (`python -m neocompute` works too).

## Providers

| Provider | Free compute | GPUs | Cancel | Volumes kept between jobs | Writable volumes and checkpoints | Login |
| --- | --- | --- | --- | --- | --- | --- |
| `local` | your machine | whatever it has | ✅ | ✅ | ✅ | none |
| `ssh` | any machine you can SSH into | whatever it has | ✅ | ✅ kept on the machine | ✅ | `ncpt login ssh` |
| `kaggle` | CPU; ~30 GPU-h/week | 2× T4 | ❌ | ❌ rebuilt each job | ❌ | `ncpt login kaggle` |
| `modal` | $30/month credit | T4 to B200 | ✅ | ✅ Modal Volume | ✅ | `modal token new` |
| `huggingface` | plan credits (if set) | HF Jobs flavors | ✅ | ✅ your HF bucket | ✅ | `ncpt login huggingface` |
| `lightning` | monthly credit | T4, L4, L40S, A100, H100 | ✅ | ❌ rebuilt each job | needs a home | `ncpt login lightning` |
| `gcp` | ~$300 trial credit | T4, L4, A100 (paid account) | ✅ | ✅ if the home is `gs://` | needs a home | `gcloud auth application-default login` |
| `colab` | none: your compute units | T4, L4, G4, A100, H100 | ✅ | ❌ rebuilt each job | needs a home | `colab usage` (browser sign-in) |
| `thunder` | none: paid hourly | T4, A100, H100 | ✅ | ❌ rebuilt each job | needs a home | `ncpt login thunder` |
| `runpod` | none: paid hourly | whatever is in stock, secure or community cloud | ✅ | ✅ with a network volume | needs a home | `ncpt login runpod` |
| `vast` | none: paid hourly | whatever is on the market, secure or community cloud | ✅ | ✅ with a volume (pins jobs to its machine) | needs a home | `ncpt login vast` |

`remote`, `spawn`, `map`, failover, logs and `nc.plan` work everywhere. A *home* is storage you own (`Config.home`) that carries writable volumes, checkpoints and job files. Lightning, GCP, Colab, Thunder, RunPod and Vast.ai need one to run at all. Limits, options, pricing rules and login details for each provider are in [docs/providers.md](docs/providers.md).

## How it decides where to run

1. Each provider lists **offers**: hardware, price per hour, and the allowance it draws from.
2. Offers that can't meet the request (GPU type and count, VRAM, CPU, memory, timeout, required capabilities) are dropped.
3. The rest are ranked by **cost tier**, then by the smallest hardware that fits, then by whether the provider already holds the job's data, then by price and your provider order.
4. With `free_only`, the paid tier is excluded and **unknown prices count as paid**. An allowance must cover the job's full timeout, and running jobs hold their share in reserve.

`ncpt plan` and `nc.plan(...).explain()` print the ranking and the reason each rejected offer was turned down.

## Documentation

| | |
| --- | --- |
| [Python library](docs/lib.md) | `App`, functions, `Image`, `Volume`, checkpoints, failover, configuration, errors |
| [Providers](docs/providers.md) | each provider in depth: capabilities, costs, limits, options and how to log in |
| [CLI](docs/cli.md) | every `ncpt` command |
| [Dashboard](docs/dashboard.md) | the local web dashboard |

## Project status

Alpha. The local provider is fully tested. The remote adapters are written against each provider's current SDK or API and tested with fakes that run the real generated job scripts, but most have not yet run against live accounts. Opt-in integration tests run them for real (see [Development](#development)). APIs may change before 1.0.

## Development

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
