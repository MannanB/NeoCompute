<div align="center">

<img src="neocompute.svg" alt="NeoCompute" width="180">

# NeoCompute

A Python library for running functions on remote GPUs from several cloud providers.

![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-6258E8)
![Platform](https://img.shields.io/badge/platform-linux%20%7C%20macOS%20%7C%20windows-lightgrey)
![Status](https://img.shields.io/badge/status-alpha-orange)
![License](https://img.shields.io/badge/license-MIT-green)

[Quickstart](#quickstart) · [Providers](#providers) · [Python library](docs/lib.md) · [CLI](docs/cli.md) · [Dashboard](docs/dashboard.md) · [Provider guide](docs/providers.md)

</div>

NeoCompute is a Python library for running functions on remote machines. It supports your own machine, servers over SSH, Modal, Kaggle, Colab, Hugging Face Jobs, Lightning AI, Google Cloud, Thunder Compute, RunPod and Vast.ai, and its API is similar to Modal's. For each call, a scheduler picks the cheapest machine that fits from the providers you're logged in to. By default it only picks machines that are free to use.

```python
import neocompute as nc

app = nc.App("research")

@app.function(gpu="T4", timeout=1800)
def train(lr: float) -> float:
    ...

train.remote(3e-4)
```

## Highlights

- Offers are ranked free hardware, then free credits, then paid. With `free_only` (the default), paid offers are never used. See [how it decides](#how-it-decides-where-to-run).
- The cost of every job is recorded. `ncpt spend` breaks it down by provider, function or GPU, and `ncpt prices` compares current prices across providers.
- Volumes and checkpoints are stored in a bucket you own, not on a provider. See [volumes](docs/lib.md#volumes).
- If a machine fails, the call is resubmitted to the next offer and can resume from its last checkpoint. See [failover](docs/lib.md#failover).
- Functions can run on spot instances on RunPod, Vast.ai, Google Cloud and Lightning. With `spot=True`, only spot instances are used. See [spot machines](docs/lib.md#spot-machines).
- `ncpt run --detach` runs a script on another machine, so it keeps going after you shut yours down. See [detached runs](docs/lib.md#detached-runs).
- Job history is kept in a local SQLite file. There is no server to run.

## Installation

```bash
pip install 'neocompute[modal,s3]'
```

NeoCompute requires Python 3.11+ and runs on Linux, macOS and Windows. Each provider and storage backend is an optional extra (`modal`, `kaggle`, `huggingface`, `gcp`, `lightning`, `s3`), or `all` for everything. The core package includes the local provider, the `ncpt` CLI and the dashboard.

## Quickstart

This walks through running a function on your own machine, then on a GPU on Modal, paid for by Modal's free monthly credit.

### 1. Run a function on your machine

Save this as `hello.py`:

```python
import neocompute as nc

app = nc.App("hello")

@app.function()
def square(x: int) -> int:
    return x * x

if __name__ == "__main__":
    print(square.remote(4))         # one call, waits for the result
    print(square.map(range(5)))     # one call per input, run in parallel

    call = square.spawn(10)         # starts the call and returns right away
    print(call.get())               # waits for it
```

```console
$ python hello.py
16
[0, 1, 4, 9, 16]
100
```

`@app.function()` turns `square` into something that runs as a separate job. Each call is pickled, run elsewhere, and its result (or exception) is sent back. Until you configure a provider, jobs run in a subprocess on your machine, which is a quick way to check your code before paying for or waiting on a GPU.

### 2. Log in to a provider

NeoCompute runs jobs on your own provider accounts, so you need at least one. Modal is the easiest to start with:

```bash
modal token new     # opens a browser to log in to Modal
ncpt init           # creates ~/.neocompute/config.toml
```

`ncpt init` writes a config with `provider = "auto"`, which lets the scheduler choose among every provider you're logged in to, and `free_only = true`, which stops it from using anything that would cost money. It then lists every provider and whether you're logged in to it. Most of the others log in with `ncpt login <provider>`, for example `ncpt login kaggle`.

### 3. Set up a home bucket

Remote jobs need storage they can all reach for their input files, writable volumes and checkpoints. NeoCompute calls this your home, and it's a bucket you own rather than storage inside one provider, so jobs can move between providers. With AWS credentials in your environment:

```bash
export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...
ncpt home s3://my-bucket/neocompute
```

`ncpt home` saves the URL to your config, writes and reads back a test file, and shows which providers' jobs can reach the bucket. Any S3-compatible service works (R2, B2, MinIO; set `storage_options = {endpoint_url = "..."}`), as do Hugging Face buckets (`hf://buckets/<you>/neocompute`) and, for jobs on Google Cloud only, `gs://`. The credentials are passed to jobs as secrets, so use a key that can only access this bucket.

### 4. Run on a GPU

Save this as `gpu.py`:

```python
import neocompute as nc

app = nc.App("gpu-test")
image = nc.Image.python().pip_install("torch")

@app.function(image=image, gpu="T4", timeout=600)
def device() -> str:
    import torch
    return torch.cuda.get_device_name(0)

if __name__ == "__main__":
    print(device.remote())
```

`image` lists the packages to install in the job; your local Python version is used by default. `gpu` and `timeout` are what the scheduler matches against offers. The timeout matters with `free_only`: a job only goes to a free credit if the credit can cover the whole timeout.

To see where the job would go before running it:

```bash
ncpt plan --gpu T4 --timeout 600
```

This prints the offers that fit, in the order they'd be tried, and why each of the others was rejected. Your own machine has no T4, so Modal should come first. Then run it:

```bash
python gpu.py
```

The first run takes a few minutes while Modal builds the image. Later runs reuse it.

### 5. See what ran

```bash
ncpt jobs                  # recent jobs and their status
ncpt logs <job-id>         # what a job printed (-f to follow)
ncpt spend                 # what jobs cost, and which credit paid for them
ncpt dashboard             # the same information in a browser
```

From here, the [library docs](docs/lib.md) cover [volumes](docs/lib.md#volumes) for datasets and models, [checkpoints](docs/lib.md#checkpoints) and [failover](docs/lib.md#failover) for long jobs, [spot machines](docs/lib.md#spot-machines), and [detached runs](docs/lib.md#detached-runs) for scripts that should keep going after you shut your machine down. The [examples](examples/) are complete scripts: a sweep, LLM fine-tuning on spot GPUs, semantic search and an LLM server.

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
| `colab` | none (uses compute units) | T4 to H100 | `colab usage` (browser sign-in) |
| `thunder` | none | T4, A100, H100 | `ncpt login thunder` |
| `runpod` | none | whatever is in stock | `ncpt login runpod` |
| `vast` | none | whatever is on the market | `ncpt login vast` |

Limits, options and pricing rules for each provider are in the [provider guide](docs/providers.md).

## How it decides where to run

Each provider lists offers: hardware, an hourly price, and the free credit (if any) that pays for it. Offers that can't meet the request are dropped. The rest are ranked by cost tier (free, then free credit, then paid), then by the smallest hardware that fits, then by whether the provider already holds the job's data, then by price.

With `free_only`, paid offers and offers with an unknown price are excluded, and a free credit has to cover the job's whole timeout. `ncpt plan` and `nc.plan(...).explain()` print the ranking and why each rejected offer was turned down.

## Documentation

- [Python library](docs/lib.md): apps, functions, images, volumes, checkpoints, failover, spot, detached runs, configuration
- [CLI](docs/cli.md): every `ncpt` command
- [Providers](docs/providers.md): each provider's capabilities, costs, limits and login
- [Dashboard](docs/dashboard.md): the local web dashboard
- [Examples](examples/): a sweep, LLM fine-tuning on spot GPUs, semantic search, an LLM server

## Status

NeoCompute is alpha, and the API may change before 1.0. Every provider passes the conformance suite (`tests/contract.py`) against a fake that runs the real generated job scripts, but most have not been run against live accounts yet.

## Contributing

```bash
git clone https://github.com/MannanB/NeoCompute && cd NeoCompute
uv venv && uv pip install -e '.[dev]'
.venv/bin/python -m pytest            # unit tests never touch real accounts
```

`scripts/live_test.py` runs the conformance suite against your own accounts with `free_only` on; run it with no arguments to see which providers have credentials. New providers subclass `neocompute.providers.base.Provider` (see [writing a provider](docs/providers.md#writing-a-provider)).

## License

[MIT](LICENSE)
