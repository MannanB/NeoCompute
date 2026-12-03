# neocompute

Run decorated Python functions on any compute provider through one API,
using free compute first and never spending money unless you allow it.

```python
import neocompute as nc

app = nc.App("research")
image = nc.Image.python("3.12").pip_install("numpy").add_local_dir("./src", "/app/src")
data = nc.Volume("research")

@app.function(image=image, gpu=nc.GPU(count=1, min_vram=16), volumes={"/data": data}, timeout=3600)
def train(config):
    state = nc.checkpoint.load(default={"step": 0})   # resume after a failover
    ...

result = train.remote(config)        # run and wait
call = train.spawn(config)           # submit, get a FunctionCall
result = call.get()
results = train.map(configs)         # parallel, results in input order
```

Every blocking method also has an async variant: `remote_async`,
`spawn_async`, `map_async` and `FunctionCall.get_async`.

```bash
neocompute dashboard        # or: ncpt dashboard, nc dashboard
```

## Install

```bash
pip install neocompute                                # local provider, CLI, dashboard
pip install 'neocompute[kaggle,modal,huggingface,lightning,gcp,s3]'   # provider SDKs as needed
pip install 'neocompute[all]'
```

Python 3.10 or newer, on Linux or macOS. Installing adds three identical
commands: `neocompute`, `ncpt` and `nc`. (`nc` is also netcat on many
systems; whichever is first on your `PATH` wins, so use `ncpt` if that
matters.)

From a checkout: `pip install .`, or `python -m build` to produce a wheel
and an sdist in `dist/`.

## Status

| Step | State |
| --- | --- |
| 1. Core abstractions, local provider, function execution | done |
| 2. Worker runtime, serialization, remote artifact storage | done |
| 3. Modal, Hugging Face Jobs, Kaggle adapters | done; tested against fake SDK clients |
| 4. Resource matching, quota tracking, automatic scheduling | done |
| 5. Volumes across providers, checkpointing, failover | done |
| 6. Lightning AI and Thunder Compute adapters, Colab investigation, CLI, docs, integration tests | done; new adapters tested against fakes |
| 7. Dashboard | done |
| 8. Google Cloud (Batch) adapter, spending trial credit | done; tested against a fake API |

The remote adapters are written against each provider's current SDK or API
and tested with fakes that run the real generated scripts. They have not yet
run against live accounts. `tests/integration` runs them for real when you
opt in (see Development).

## Configuration

```python
nc.configure(
    provider="auto",           # or a provider name; apps and functions can override it
    auto_providers=["local", "kaggle", "modal"],  # candidates for "auto", in preference order
    free_only=True,            # never spend money (see below)
    state_dir="~/.neocompute", # SQLite job store and local job data
    storage="s3://bucket/neocompute",  # where volumes, checkpoints and remote job files go
    max_attempts=3,            # failover after infrastructure failures
    providers={
        "kaggle": {"gpu_hours_per_week": 30},
        "modal": {"monthly_credits_usd": 30},
    },
)

nc.plan(provider="auto", gpu=1, timeout=1800).explain()  # where would this run, and why not elsewhere
nc.quotas()                                               # free allowances left
```

The same keys can go in `~/.neocompute/config.toml`, which the CLI and the
dashboard read too (`neocompute config init` writes a template). The
environment variables `NEOCOMPUTE_PROVIDER`, `NEOCOMPUTE_FREE_ONLY`,
`NEOCOMPUTE_STATE_DIR` and `NEOCOMPUTE_STORAGE` override the file, and
`configure` overrides both.

### Automatic scheduling and `free_only`

Offers that meet the requirements are ranked by tier, then by smallest
sufficient hardware, then by price, then by provider order:

1. **free**: costs nothing (local);
2. **free quota**: costs nothing but uses an allowance (Kaggle GPU hours);
3. **credits**: list price, covered by free credit (Modal's monthly credit);
4. **paid**: costs money, or the cost is unknown. Never used when `free_only` is on.

An allowance must have room for the job's **full timeout**. Running jobs
hold that much in reserve until they finish, and then only their real
runtime is charged. If a submission fails, or a provider cannot run the
workload, the next candidate is tried. When every candidate is at its
concurrency limit, `spawn` waits for a slot.

### Providers

| Provider | Free compute | Notes |
| --- | --- | --- |
| `local` | CPU, plus any local GPU | subprocess or Docker |
| `kaggle` | CPU; about 30 GPU-hours/week on 2× T4 | no cancel, no secrets, Python fixed at Kaggle's version |
| `modal` | $30/month credit (Starter) | live prices and usage from the billing API |
| `huggingface` | none; needs a credit balance | set `monthly_credits_usd` to use plan credits |
| `lightning` | monthly free credit | set `monthly_credits_usd`; needs remote storage |
| `gcp` | trial credit (about $300 / 90 days) | Cloud Batch; GPUs need an upgraded account and quota; set `credit_usd`, `credit_as_of`, `credit_expires` |
| `thunder` | none (paid per hour) | one VM per job, deleted when it ends; needs `prices` and `free_only=False` |
| `colab` | investigated, **not supported** | Colab's terms forbid remote workers on free runtimes |

Details, limits and options for each: [docs/providers.md](docs/providers.md).

## Volumes, checkpoints and failover

- **Volumes** are snapshot directories in `Config.storage`. A job
  downloads the latest snapshot and uploads a new version when it returns.
  One job writes a volume at a time; read-only mounts run in parallel.
- **Checkpoints** (`nc.checkpoint.save/load`) belong to the call, so an
  attempt after a failover resumes where the last one saved.
- **Failover**: after an infrastructure failure (crash, lost machine, no
  result), the call is resubmitted to the next best offer that has not
  failed it, up to `max_attempts`. Application errors are not retried.

See [docs/volumes-checkpoints-failover.md](docs/volumes-checkpoints-failover.md).

## Command line and dashboard

```bash
neocompute jobs                       # recent jobs
neocompute status call-…              # one call and all its attempts
neocompute logs -f job-…              # follow output
neocompute quotas                     # free allowances left
neocompute plan --gpu T4 --timeout 1800
neocompute providers --offers
neocompute volumes list
neocompute cleanup --older-than 7
neocompute dashboard                  # local web dashboard
```

The dashboard is a local page (127.0.0.1, token-protected) with job
history, live output, failover attempts, quota meters, providers and
volumes. See [docs/cli-and-dashboard.md](docs/cli-and-dashboard.md).

## How it works

1. The call is serialized with cloudpickle. Functions and classes from your
   own modules are pickled by value, so the remote side doesn't need your
   source tree. The remote Python minor version must match yours.
2. It becomes a `Workload`, a command (`python -m neocompute.runtime.worker`)
   plus input files, environment, mounts, volumes and a `ResourceSpec`.
3. The scheduler checks the provider's `ComputeOffer`s against the
   requirements and the free-only policy, and checks its `Capabilities`.
   It records the job in SQLite before submitting it.
4. The provider runs the workload and returns a serializable `JobHandle`.
5. The worker syncs volumes, runs the function and writes `result.pkl`.
   The client reads it back and returns the value or re-raises the
   original exception.

Remote providers receive a **job bundle**: `payload.pkl`, a
`manifest.json` (environment variables and code mounts), a `context.json`
(call id, attempt, volumes, checkpoint location) and one deterministic
archive per code mount. Modal receives it as call arguments, Kaggle inlined
in the generated script, and the others through storage. A small bootstrap
script checks the Python version, installs missing requirements, puts the
neocompute runtime zip on `sys.path` and runs the worker. Storage is any
fsspec URL: a local path, `s3://` (any S3-compatible service) or
`hf://buckets/...`.

### Failure types

| What happened | Raised | Failover? |
| --- | --- | --- |
| Your function raised | the same exception, with the remote traceback attached as a note | no |
| Process crashed or killed, no result written, or environment setup failed | `InfrastructureError` | yes |
| Timeout exceeded | `FunctionTimeoutError` | no |
| Cancelled | `JobCancelledError` | no |
| Volume changed in storage while the job ran | `VolumeConflictError` | no |

### Local provider

- **subprocess** (the default) uses the current interpreter and
  environment. It can't install packages, so it fails early if
  `pip_install` packages are missing. Code mounts and volumes go inside the
  job directory when their paths can't be created; read them through
  `nc.resolve_path("/data/...")`, which returns the path unchanged on
  container providers.
- **docker** runs `python:<version>-slim`, installs packages on each run,
  and mounts code and volumes at their real paths.

Jobs are supervised by a separate launcher process, so
`FunctionCall.from_id(...)` works from a new Python process.

## Development

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/python -m pytest                     # unit tests; never touch real accounts
```

Live tests against your own accounts are opt-in and keep `free_only` on
(a provider without free room is skipped, never billed):

```bash
NEOCOMPUTE_INTEGRATION=1 NEOCOMPUTE_INTEGRATION_PROVIDERS=local,kaggle,modal \
NEOCOMPUTE_INTEGRATION_STORAGE=s3://bucket/prefix \
.venv/bin/python -m pytest tests/integration -v
```

No license has been chosen yet; add one before publishing the package.
