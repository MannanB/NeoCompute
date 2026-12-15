# NeoCompute

NeoCompute runs Python functions on GPU providers you already have accounts with: Modal, Kaggle, Colab, Hugging Face Jobs, Lightning AI, Google Cloud, Thunder Compute, RunPod, Vast.ai, any machine you can SSH into, or your own machine. The API is modeled on Modal's. You decorate a function and call `.remote()`, and a scheduler picks a provider for it.

By default it only uses free compute (Kaggle's weekly GPU hours, Modal's monthly credit and so on) and refuses to run anything that would cost money.

NeoCompute is alpha. Expect API changes before 1.0.

## Quickstart

### 1. Install

```bash
pip install 'neocompute[modal]'
```

This needs Python 3.11 or newer. The `[modal]` extra adds the Modal provider used in step 3. Other providers have their own extras (`[kaggle]`, `[huggingface]`, ...), or use `[all]`.

### 2. Run a function on your own machine

Save this as `hello.py`:

```python
import neocompute as nc

app = nc.App("hello")

@app.function()
def square(x: int) -> int:
    return x * x

if __name__ == "__main__":
    print(square.remote(4))          # run it and wait for the result
    print(square.map(range(5)))      # run it on many inputs in parallel
```

```bash
python hello.py
```

With no configuration, functions run in a subprocess on your machine. This is a good way to check that your code works before you use a GPU.

### 3. Run it on a GPU

This example uses Modal, which gives you $30 of free credit a month.

```bash
modal token new                          # log in to Modal (opens a browser)
ncpt init                                # create ~/.neocompute/config.toml
ncpt home modal://neocompute-home        # where neocompute keeps its files
```

The "home" is storage that every provider's jobs can reach. Volumes and checkpoints are kept there, so a job can move to another provider without losing them. Here it's a Modal Volume; an S3, GCS or Hugging Face bucket works too.

Now ask for a GPU:

```python
@app.function(gpu="T4", timeout=600)
def square(x: int) -> int:
    return x * x
```

Run `python hello.py` again. `ncpt init` set `provider = "auto"`, so neocompute looks at every provider you're logged in to. Your machine has no T4, so the job goes to Modal, paid for by the free credit. To see where a job would go, and why other offers were skipped, run `ncpt plan --gpu T4`.

### 4. Look at what ran

```bash
ncpt jobs                     # recent jobs
ncpt logs <job-id>            # what a job printed
ncpt spend                    # what it cost, and which credit paid
```

To add more providers, run `ncpt login` to see them all, then `ncpt login kaggle` (for example). `free_only = true` is on by default: a job that no free offer can cover fails instead of costing you money.

## How a provider is chosen

Each provider reports offers: hardware, an hourly price, and which free credit (if any) pays for it. Offers that don't fit the request are dropped. The rest are sorted by cost tier (free hardware, then free credit, then paid), then by the smallest machine that fits, then by price. With `free_only`, paid offers and offers with an unknown price are excluded, and a credit has to cover the job's whole timeout.

`ncpt plan --gpu 1 --timeout 900` prints this ranking and the reason each rejected offer was turned down.

If a machine is lost, the call is resubmitted to the next offer and can resume from its last `nc.checkpoint`. With `spot=True`, functions can run on spot instances (RunPod, Vast.ai, GCP, Lightning) and move elsewhere when one is reclaimed.

## Providers

| Provider | Free tier | GPUs | Login |
| --- | --- | --- | --- |
| `local` | your machine | whatever it has | none |
| `ssh` | your machines | whatever they have | `ncpt login ssh` |
| `kaggle` | ~30 GPU hours/week | 2× T4 | `ncpt login kaggle` |
| `modal` | $30/month credit | T4 to B200 | `modal token new` |
| `huggingface` | plan credits | HF Jobs flavors | `ncpt login huggingface` |
| `lightning` | monthly credit | T4 to H100 | `ncpt login lightning` |
| `gcp` | trial credit | T4, L4, A100 | `gcloud auth application-default login` |
| `colab` | none (compute units) | T4 to H100 | browser sign-in |
| `thunder` | none | T4, A100, H100 | `ncpt login thunder` |
| `runpod` | none | what's in stock | `ncpt login runpod` |
| `vast` | none | what's on the market | `ncpt login vast` |

Details, limits and options for each are in [docs/providers.md](docs/providers.md).

## CLI

```bash
ncpt jobs                    # recent jobs
ncpt logs -f <job>           # follow a job's output
ncpt spend --by function     # what jobs cost and what paid for them
ncpt prices A100             # compare prices across your providers
ncpt run --detach sweep.py   # run a script on another machine so you can shut this one off
ncpt dashboard               # the same information in a browser
```

Job history is stored locally in SQLite. There is no server or account.

## Coming from Modal

`import neocompute.modal as modal` covers most of Modal's API: classes with `@modal.enter`, `@modal.concurrent` and `@modal.batched`, generators, secrets, retries, `Dict`/`Queue`, web endpoints, deploys and schedules. Anything that depends on Modal's servers raises an error explaining why. See [docs/modal.md](docs/modal.md).

## Documentation

- [Python library](docs/lib.md)
- [CLI](docs/cli.md)
- [Providers](docs/providers.md)
- [Dashboard](docs/dashboard.md)
- [Coming from Modal](docs/modal.md)
- [Examples](examples/): a hyperparameter sweep, LLM fine-tuning on spot GPUs, semantic search, an LLM server

## Development

```bash
git clone https://github.com/MannanB/NeoCompute && cd NeoCompute
uv venv && uv pip install -e '.[dev]'
.venv/bin/python -m pytest
```

The unit tests never touch real accounts. Every provider passes a shared conformance suite (`tests/contract.py`) against a fake. Most providers haven't been run against live accounts yet. To test against your own accounts with `free_only` on:

```bash
.venv/bin/python scripts/live_test.py                # list providers with credentials
.venv/bin/python scripts/live_test.py modal kaggle   # run the suite on them
```

To add a provider, subclass `neocompute.providers.base.Provider` ([guide](docs/providers.md#writing-a-provider)).

## License

MIT
