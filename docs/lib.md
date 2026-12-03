# Python library

```python
import neocompute as nc
```

## Contents

- [Apps and functions](#apps-and-functions)
- [Running a function](#running-a-function)
- [Function calls](#function-calls)
- [Resources](#resources)
- [Images](#images)
- [Volumes](#volumes)
- [Checkpoints](#checkpoints)
- [Failover](#failover)
- [Errors](#errors)
- [Configuration](#configuration)
- [Logging in](#logging-in)
- [Planning and quotas](#planning-and-quotas)
- [Paths](#paths)
- [How a call runs](#how-a-call-runs)

## Apps and functions

```python
app = nc.App("research", image=nc.Image.python().pip_install("torch"), provider="auto")

@app.function(
    gpu="A100",              # see Resources
    cpu=8,                   # cores
    memory=64,               # GB
    timeout=3600,            # seconds; hard limit, and what quotas must cover
    image=None,              # overrides the app's image
    volumes={"/data": data}, # mount path -> nc.Volume
    env={"WANDB_MODE": "offline"},
    provider=None,           # overrides the app's and the config's provider
    max_attempts=None,       # overrides Config.max_attempts; 1 disables failover
)
def train(cfg: dict) -> dict:
    ...
```

`App(name, *, image=None, provider=None)` groups functions. Its name prefixes job tags (`research.train`). `@app.function` with no arguments works too.

Which provider a function uses comes from the first of these that's set:

1. the function's `provider`
2. the app's `provider`
3. `Config.provider` (default `"local"`)

`"auto"` lets the scheduler choose among `Config.auto_providers`.

The function and its arguments are pickled with cloudpickle. Functions and classes from your own modules are pickled by value, so the remote side doesn't need your source tree. The remote Python **minor version must match yours**, which `Image.python()` does by default.

## Running a function

| Call | Returns |
| --- | --- |
| `train(cfg)` or `train.local(cfg)` | runs here, in this process |
| `train.remote(cfg)` | runs on a provider, waits, returns the value or re-raises the exception |
| `train.spawn(cfg)` | submits and returns a [`FunctionCall`](#function-calls) right away |
| `train.map(cfgs)` | runs one call per input in parallel; results in input order |

```python
results = train.map(configs, max_concurrency=4)
results = train.map(xs, ys)                          # several iterables zip, like map()
results = train.map(configs, return_exceptions=True) # exceptions in the list instead of raised
```

Every blocking method has an async twin: `remote_async`, `spawn_async`, `map_async`, plus `FunctionCall.get_async`, `status_async`, `cancel_async` and `logs_async`.

## Function calls

```python
call = train.spawn(cfg)
call.call_id          # stable across failover attempts: "call-…"
call.job_id           # the current attempt: "job-…"
call.attempt          # 1, 2, ...
call.get(timeout=60)  # wait; raises TimeoutError if still running after 60 s
call.status()         # JobStatus(state, failure, message, exit_code, ...)
call.logs()           # output so far
call.cancel()

same = nc.FunctionCall.from_id("call-…")   # from any process, even after a restart
```

`from_id` takes a call id (it attaches to the latest attempt) or a job id. A reattached call keeps failing over if needed. Job states: `pending`, `running`, `succeeded`, `failed`, `cancelled`.

## Resources

`gpu` accepts:

| Value | Meaning |
| --- | --- |
| `None` / `False` | no GPU (default) |
| `True` or `1` | one GPU of any type |
| `2` | two GPUs of any type |
| `"T4"`, `"A100"`, `"H100"` | one GPU of that type |
| `"A100:2"` | two A100s |
| `nc.GPU(count=1, type="A100", min_vram=80)` | full control; `min_vram` in GB |

GPU types match loosely: `"A100"` matches `A100-40GB` and `A100-80GB`. Within the same cost tier, the smallest sufficient hardware wins: fewer GPUs first, then less VRAM.

`cpu` is a core count, `memory` is in GB, and `timeout` is in seconds (default 3600). The timeout is a hard limit. Free allowances must cover all of it.

## Images

```python
image = (
    nc.Image.python("3.12")                 # default: your Python version
    .pip_install("torch==2.5.1", "datasets")
    .env({"HF_HUB_ENABLE_HF_TRANSFER": "1"})
    .add_local_dir("./src", "/app/src")     # snapshot at submit time
    .add_local_file("./config.yaml", "/app/config.yaml")
)
```

Images are immutable: each method returns a new one.

- `add_local_dir` skips `.git`, `__pycache__`, `*.pyc`, `.venv`, `node_modules` and `.DS_Store` by default; pass `ignore=` (glob patterns) to change that.
- Code mounts are snapshotted when the job is submitted, so later edits don't affect a running job.
- Packages are installed when the job starts, except where the provider caches environments (Modal deploys one app per distinct image).
- The local provider in subprocess mode can't install packages, so it checks they're already installed.

## Volumes

There's one type, `nc.Volume(name, source=None)`. Inside the function a volume is a plain directory.

```python
data  = nc.Volume("chat",   source="hf://datasets/org/chat@9f2c1e")  # Hugging Face dataset at a revision
model = nc.Volume("llama",  source="hf://meta-llama/Llama-3.1-8B")   # Hugging Face model
raw   = nc.Volume("raw",    source="s3://bucket/raw/")                # any URL fsspec can read
mine  = nc.Volume("labels", source="./labels")                        # data on this machine
toks  = nc.Volume("chat-tok", source=tokenize)                        # tokenize(dest: Path) runs in the job
runs  = nc.Volume("runs")                                             # no source: writable

@app.function(gpu="A100", volumes={"/data": toks, "/model": model, "/runs": runs})
def finetune(cfg):
    ...
```

### Volumes with a source: read-only, built where the job runs

**Where builds live**
- Providers with storage of their own keep the build, so later jobs there reuse it:
  - local: `<state_dir>/store`
  - Modal: a Volume named `neocompute-store`
  - Hugging Face: your private bucket
  - GCP: a `gs://` home
- Other providers build it again in every job. Nothing is copied from one provider to another.

**When a build is redone**

A build is identified by its **pinned** source:

| Source | Pinned to |
| --- | --- |
| a Hugging Face branch | its current commit |
| a local directory | a hash of its contents |
| a function | its source code |

A new commit, edited files or an edited function means a new build. Changes to things the function reads that aren't in its source don't count; rename the volume to force a rebuild.

**Other rules**
- **Local data** goes straight to a provider's storage when this machine can reach it. Otherwise it goes through your home, or inside the job bundle if it's under 64 MB packed.
- **Gated Hugging Face repos** need `HF_TOKEN` in the job's environment (`env=` or `Image.env`).
- **If a source function raises**, that's an error in your code: the call fails with your exception and isn't retried elsewhere.
- **The scheduler prefers a provider that already holds the build**, within the same cost tier and hardware size. Data never moves a job from free to paid.

### Writable volumes (no source)

- **With a home** (`Config.home`), the volume lives there and every provider that can reach the home shares it.
- **Without one**, each provider with storage of its own keeps a separate copy, and jobs aren't sent to providers that have neither.
- **Writes are saved** in the background every 30 seconds, when the function ends (even if it raised), and on `commit()`.
- **Many jobs can write the same volume at once.** Each commit records only the files that job changed, so writers never undo each other. For the same file, the later commit wins.

```python
@app.function(volumes={"/runs": runs})
def step(i):
    Path(nc.resolve_path("/runs"), f"step-{i}.json").write_text("...")
    runs.commit()     # save now; returns False if nothing changed
    runs.reload()     # save local changes, then take in other jobs' changes
```

**From your machine** (the home, or the local copy without one):

```python
runs.ls("sub/dir")                  # file paths
runs.download("./out")              # returns the file count
runs.upload("./results", "eval/")   # replaces files with the same names
runs.remove("old.txt")
runs.info()                         # VolumeInfo(name, files, bytes, updated_at, url)
runs.delete()                       # the whole volume and its history
nc.list_volumes()

toks.download("./tokens")           # a source volume is built here
```

**Storage format**: readable without neocompute.

```text
volumes/<name>/blobs/ab/<sha256>            file contents
volumes/<name>/log/<time>-<id>.json         {"changes": {path: {"sha", "size", "mode"} or null}}
volumes/<name>/snapshots/<time>-<id>.json   {"covers": [log entries], "files": {path: entry}}
```

The current state is the newest snapshot, plus the log entries it doesn't cover, applied in name order.

## Checkpoints

Checkpoints belong to the **call**, not to one attempt. After a failover, the new attempt sees what the previous one saved.

```python
@app.function(gpu=1, timeout=6 * 3600)
def train(steps):
    state = nc.checkpoint.load(default={"step": 0, "weights": None})
    for step in range(state["step"], steps):
        ...
        if step % 100 == 0:
            nc.checkpoint.save({"step": step + 1, "weights": weights})
    return weights
```

| Function | |
| --- | --- |
| `save(obj, name="latest")` | pickle `obj`; returns `False` if checkpoints are unavailable |
| `load(name="latest", default=None)` | the saved object, or `default` |
| `exists(name="latest")`, `names()` | what's saved |
| `save_dir(path, name="dir")` / `load_dir(path, name="dir")` | a whole directory, for a framework's checkpoint folder |
| `attempt()` | 1 on the first attempt, 2 after the first failover, ... |
| `call_id()` | this call's id, or `None` outside a job |

**Where they're stored**
- **With a home**, checkpoints live under `checkpoints/<call_id>/`, so a failover to any provider can resume.
- **Without a home**, they stay in the provider's own storage, and only a retry on the same provider resumes.
- **With neither** (Kaggle without a home), or outside a job, `save` warns once and does nothing and `load` returns the default, so the same code runs everywhere.

They're deleted when the call succeeds, unless `Config.keep_checkpoints` is set.

## Failover

A call is retried on another offer after an **infrastructure** failure:

- the process crashed or was killed
- the machine disappeared or was preempted
- the environment couldn't be set up
- no result came back

Application errors, timeouts and cancellations are **not** retried.

**How it works**
- `Config.max_attempts` (default 3) limits attempts per call. `@app.function(max_attempts=1)` turns failover off for one function.
- Every (provider, offer) pair that failed the call is excluded from its later attempts. With `"auto"` the call moves to the next best provider; with a fixed provider it can only move to another of that provider's offers.
- **Process state is never migrated.** A new attempt starts the function from the beginning, and resuming is up to your code, through [checkpoints](#checkpoints).
- If no other offer is eligible, the original `InfrastructureError` is raised, with a note explaining why there was no failover.
- `ncpt status <call_id>` and the dashboard show every attempt.

## Errors

| What happened | Raised | Failover? |
| --- | --- | --- |
| Your function raised | **the same exception**, with the remote traceback attached as a note | no |
| …and it can't be unpickled here | `RemoteError` (`.exc_type`, `.remote_traceback`) | no |
| A volume's source function raised | the same exception | no |
| Crash, kill, lost machine, setup failure, no result | `InfrastructureError` | yes |
| Timeout exceeded | `FunctionTimeoutError` | no |
| Cancelled | `JobCancelledError` | no |
| No offer meets the requirements and cost policy | `NoEligibleOfferError` (lists the reasons) | — |
| The provider can't do something the job needs | `UnsupportedCapabilityError` | — |
| Bad or missing configuration | `ConfigError` | — |
| Unknown job or call id | `JobNotFoundError` | — |

All of these derive from `nc.ComputeError`. Job failures also derive from `JobError` and carry `.job_id`.

## Configuration

```python
nc.configure(
    provider="auto",                          # default provider; "auto" picks across providers
    auto_providers=["local", "kaggle", "modal"],  # what "auto" may use, in preference order (None = all set up)
    free_only=True,                           # never spend money
    home="hf://buckets/me/neocompute",        # or gs://..., s3://...; alias of `storage`
    storage_options={},                       # fsspec options, e.g. {"endpoint_url": ...} for S3-compatible
    state_dir="~/.neocompute",                # SQLite job store and local data
    max_attempts=3,                           # failover limit per call
    keep_checkpoints=False,
    poll_interval=1.0,                        # longest delay between status polls, seconds
    providers={                               # per-provider options; see providers.md
        "kaggle": {"gpu_hours_per_week": 30},
        "modal": {"monthly_credits_usd": 30},
    },
)
nc.get_config()                               # the effective, frozen Config
```

The same keys go in `~/.neocompute/config.toml` (or `$NEOCOMPUTE_CONFIG`), which the CLI and dashboard read too. Precedence, lowest first:

1. defaults
2. the config file
3. `NEOCOMPUTE_PROVIDER`, `NEOCOMPUTE_FREE_ONLY`, `NEOCOMPUTE_STATE_DIR`, `NEOCOMPUTE_HOME`
4. `configure(...)`

Each `configure` call updates the current config, keeping keys you don't pass.

## Logging in

```python
nc.login("huggingface", token="hf_...")
nc.login("kaggle", token="KGAT_...")          # or username="...", key="..."
nc.login("lightning", api_key="lit_sa_...")
nc.login("thunder", token="...")
```

- It saves credentials where each provider's SDK reads them and returns `LoginResult(provider, message, saved_to)`. It never prompts.
- Missing or empty values raise `ValueError`; a field the provider doesn't take raises `TypeError`.
- It raises `ConfigError` when Hugging Face rejects the token, and for Modal, GCP and Colab, which sign in with their own tools (the message says which command to run).

Details per provider: [providers.md](providers.md#logging-in).

## Planning and quotas

```python
plan = nc.plan(gpu="T4", timeout=1800)       # also cpu=, memory=, provider=
print(plan.explain())                        # ranked candidates, then every rejected offer and why
best = plan.candidates[0]                    # .provider, .offer, .tier, .hourly_cost

for q in nc.quotas():                        # or nc.quotas("kaggle")
    print(q.provider, q.name, q.used, q.reserved, q.limit, q.unit, q.resets_at, q.source)
```

`nc.plan` submits nothing. `reserved` is what running jobs hold against a quota. `source` is `"provider"` when the number comes from the provider's API, or `"local"` when neocompute tracks it.

## Paths

```python
root = nc.resolve_path("/data")
```

This returns where a mount path really is in the current job. On container providers it returns the path unchanged. On the local provider in subprocess mode, paths like `/data` can't be created, so mounts go inside the job directory and this function finds them. Use it whenever code must also run locally.

## How a call runs

1. **Serialize.** The function and arguments are pickled with cloudpickle and become a `Workload`: the command (`python -m neocompute.runtime.worker`), input files, environment, code mounts, volumes and a `ResourceSpec`.
2. **Schedule.** The scheduler checks each provider's offers and capabilities against the workload and the cost policy. It records the job in local SQLite before submitting it.
3. **Submit.** The provider runs the workload and returns a serializable `JobHandle`. Remote providers get a job bundle (payload, manifest, context, code archives). Modal gets it as call arguments, Kaggle inlined in the script, and the others through storage. A small bootstrap checks the Python version, installs packages, puts the neocompute runtime on `sys.path` and starts the worker.
4. **Run.** The worker mounts volumes, runs the function, saves writable volumes and writes `result.pkl`.
5. **Collect.** The client reads the result back and returns the value or re-raises the exception. Infrastructure failures go to [failover](#failover).
