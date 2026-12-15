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
- [Secrets](#secrets)
- [Retries](#retries)
- [Classes](#classes)
- [Warm containers](#warm-containers)
- [Generators](#generators)
- [Web endpoints and tunnels](#web-endpoints-and-tunnels)
- [Dict and Queue](#dict-and-queue)
- [Deploying](#deploying)
- [Schedules](#schedules)
- [Modal compatibility](#modal-compatibility)
- [Volumes](#volumes)
- [Checkpoints](#checkpoints)
- [Failover](#failover)
- [Spot machines](#spot-machines)
- [Detached runs](#detached-runs)
- [Errors](#errors)
- [Configuration](#configuration)
- [Logging in](#logging-in)
- [Planning and credits](#planning-and-credits)
- [Paths](#paths)
- [How a call runs](#how-a-call-runs)

## Apps and functions

```python
app = nc.App("research", image=nc.Image.python().pip_install("torch"), provider="auto")

@app.function(
    gpu="A100",              # or a list in order of preference; see Resources
    cpu=8,                   # cores, or a (request, limit) pair
    memory=64,               # GB, or a (request, limit) pair
    timeout=3600,            # seconds; hard limit, and what credits must cover
    image=None,              # overrides the app's image
    volumes={"/data": data}, # mount path -> nc.Volume, added to the app's
    env={"WANDB_MODE": "offline"},
    secrets=[nc.Secret.from_name("wandb")],  # added to the app's; see Secrets
    provider=None,           # overrides the app's and the config's provider
    max_attempts=None,       # overrides Config.max_attempts; 1 disables failover
    retries=None,            # int or nc.Retries: run again when the function raises; see Retries
    spot=None,               # True, "only" or False; None means Config.spot. See Spot machines
    nonpreemptible=False,    # True is spot=False
    max_containers=None,     # at most this many of its calls at once
    min_containers=None,     # these two make it a warm pool; see Warm containers
    scaledown_window=None,
    schedule=None,           # nc.Cron / nc.Period, once deployed; see Schedules
)
def train(cfg: dict) -> dict:
    ...
```

`App(name, *, image=None, provider=None, secrets=(), volumes=None)` groups functions and classes. Its name prefixes job tags (`research.train`). `@app.function` with no arguments works too.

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
| `add.starmap([(1, 2), (3, 4)])` | like `map`, each item a tuple of arguments |
| `train.for_each(cfgs)` | like `map`, for side effects; returns nothing |
| `train.spawn_map(cfgs)` | submits one call per input, returns the `FunctionCall`s |
| `squares.remote_gen(n)` | a generator function: yields its items as they are made ([Generators](#generators)) |

```python
results = train.map(configs, max_concurrency=4)
results = train.map(xs, ys)                          # several iterables zip, like map()
results = train.map(configs, return_exceptions=True) # exceptions in the list instead of raised
results = train.map(configs, order_outputs=False)    # as they finish
results = train.map(configs, kwargs={"seed": 1})     # the same keyword arguments for every call
results = nc.FunctionCall.gather(*train.spawn_map(configs))
other = train.with_options(gpu="H100", timeout=7200) # a copy with other settings
```

Every blocking method has an async form, Modal style: `await train.remote.aio(cfg)`, `await train.map.aio(cfgs)` (or `async for r in train.map.aio(cfgs)`), `await call.get.aio()`. The older `remote_async`, `spawn_async`, `map_async`, ... stay.

`async def` functions work: the job awaits them. A function may call other functions (`other.remote(...)` inside it) where the job can submit jobs itself: on the local provider, where it inherits your configuration, and in [detached runs](#detached-runs).

`with nc.enable_output():` (or `with app.run():`) prints what remote calls print while they run.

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

`call.get_web_url()` and `call.tunnels()` give the addresses of [ports it forwarded](#web-endpoints-and-tunnels). Inside a job, `nc.current_function_call_id()` is the call id and `nc.is_local()` is `False`.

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
| `["H100", "A100:2", "L40S"]` | any of these; within a cost tier an earlier one ranks first |

GPU types match loosely: `"A100"` matches `A100-40GB` and `A100-80GB`. Within the same cost tier, the smallest sufficient hardware wins: fewer GPUs first, then less VRAM.

`cpu` is a core count, `memory` is in GB, and `timeout` is in seconds (default 3600). The timeout is a hard limit. Free credits must cover all of it. `cpu=(2, 4)` and `memory=(8, 16)` are (request, limit) pairs: the request picks the hardware, and providers that enforce limits (Modal, local Docker) get the limit.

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

More builders, with Modal's names:

```python
image = (
    nc.Image.from_registry("nvidia/cuda:12.4.1-devel-ubuntu22.04")  # or Image.debian_slim()
    .apt_install("ffmpeg", "git")
    .run_commands("git clone https://github.com/org/repo /repo")
    .uv_pip_install("vllm")                       # uv where the machine has it
    .pip_install_from_requirements("requirements.txt")
    .pip_install_from_pyproject("pyproject.toml", optional_dependencies=["gpu"])
    .add_local_python_source("mylib")             # a local package, importable by name in the job
    .workdir("/repo")                             # where calls start
)

with image.imports():  # import errors are ignored here, not inside jobs
    import torch
```

There is no separate build step: a fresh machine sets the image up when the job starts. `apt_install` and `run_commands` run once per machine, before pip installs, as root or through `sudo -n`. Modal is the exception: neocompute builds a real Modal image from all of this, and Modal caches it.

Not every provider can do everything, and the scheduler skips those that can't:

| Builder | Where |
| --- | --- |
| `apt_install`, `run_commands` | providers whose jobs have root: not the local provider in subprocess mode, not your SSH machine |
| `from_registry` | providers that run a container you choose: Modal, Hugging Face, RunPod, Vast.ai, local Docker. The image needs Python of your minor version (Modal adds it). |

## Secrets

```python
@app.function(secrets=[
    nc.Secret.from_name("openai"),             # stored on this machine: ncpt secret create openai OPENAI_API_KEY=...
    nc.Secret.from_env("HF_TOKEN"),            # from this process's environment, read now
    nc.Secret.from_dotenv(),                   # ./.env
    nc.Secret.from_dict({"API_URL": "https://..."}),
])
def ask(prompt): ...
```

Secrets become environment variables in the job. They reach it through the provider's own secret mechanism (a Modal Secret, a Hugging Face job secret, an encrypted blob for Kaggle, the process environment elsewhere), never through job files, the job database or the home. Named secrets live in `<state_dir>/secrets.json`, readable only by you (`nc.Secret.create`, `.list()`, `.delete()`, or `ncpt secret`). They are looked up for each call, so a changed secret takes effect on the next one, and a call reattached with `FunctionCall.from_id` in a new process can still be moved elsewhere. Values from the other constructors exist only in the process that made them.

## Retries

```python
@app.function(retries=3)                    # 1 s, 2 s, 4 s apart
@app.function(retries=nc.Retries(max_retries=5, initial_delay=10, backoff_coefficient=2, max_delay=300,
                                 retry_on=(ConnectionError,)))
```

A retry runs the call again, on the best offer, when the function raises or runs past its timeout. It is separate from [failover](#failover), which moves a call whose machine crashed or was lost and doesn't use up retries. `retry_on` limits retries to those exception types; a cancelled call is never retried. Generator calls are never retried.

## Classes

```python
@app.cls(gpu="L4", scaledown_window=300)
class Model:
    name: str = nc.parameter(default="Qwen/Qwen2.5-0.5B-Instruct")

    @nc.enter()
    def load(self):
        from transformers import pipeline
        self.pipe = pipeline("text-generation", self.name, device=0)

    @nc.method()
    def generate(self, prompt: str) -> str:
        return self.pipe(prompt)[0]["generated_text"]

    @nc.exit()
    def close(self): ...

Model().generate.remote("Hi")
Model(name="other/model").generate.map(prompts)
Model.with_options(gpu="A100")().generate.remote("Hi")
Model().generate.local("Hi")   # an instance made here
```

`@app.cls` takes `@app.function`'s arguments. Methods marked `@nc.method()` are functions (`remote`, `spawn`, `map`, `remote_gen`, ...). `nc.parameter()` declares what an instance is made with; instances with different parameters never share a container. Without [pool settings](#warm-containers) every call is its own job, so `@nc.enter` runs for each call; with them, once per container.

## Warm containers

```python
@app.function(gpu="L4", scaledown_window=300, max_containers=4)
@nc.concurrent(max_inputs=8)
def embed(text): ...

@app.function(scaledown_window=60)
@nc.batched(max_batch_size=32, wait_ms=100)
def classify(texts: list[str]) -> list[str]: ...   # called with single values

embed.keep_warm(1)       # start one now, and keep it until its time limit
embed.stop_containers()
```

`min_containers`, `scaledown_window`, `@nc.concurrent` or `@nc.batched` turn a function (or class) into a pool of warm containers: long-lived jobs that take many calls each, so the model loads once. A new container starts when every running one is full, up to `max_containers` (default 10). One stops after `scaledown_window` idle seconds (default 60); `min_containers` keeps that many running regardless. With `@nc.batched` the function takes a list per parameter and returns a list; callers pass single values and calls are grouped for up to `wait_ms`.

Calls reach containers through their inboxes in your home (`pools/` there), so another process, or `Function.from_name` on another machine, uses the same containers. Limits that come from there being no server:

- Each call costs a round trip to your bucket; expect tens of milliseconds of extra latency on S3, less on a local home.
- A container lives at most `max(timeout, 1 hour)` seconds (`PoolSettings.lifetime`). Starting new containers needs a client running: your process, a detached run, or `ncpt deploy` for `min_containers`.
- A call in a container that is lost (crash, spot machine taken back) goes to another, so it can run twice. A pooled call lives in the process that made it: `FunctionCall.from_id` doesn't find it.

## Generators

```python
@app.function()
def tokens(prompt):
    for token in generate(prompt):
        yield token

for token in tokens.remote_gen("Hi"):
    print(token, end="")

async for token in tokens.remote_gen.aio("Hi"): ...
```

Items travel through your home as they are made (`streams/` there, removed afterwards). Generator calls are not retried or moved, since items may already have been used.

## Web endpoints and tunnels

```python
@app.web_server(8000, timeout=4 * 3600)
def ui():
    import subprocess
    subprocess.Popen(["python", "-m", "http.server", "8000"])

@app.asgi_app(gpu="L4", timeout=3600)
def api():
    from fastapi import FastAPI
    web = FastAPI()

    @web.get("/")
    def root():
        return {"ok": True}

    return web

call = api.spawn()
print(call.get_web_url())   # https://<random>.trycloudflare.com
call.cancel()
```

Or from the shell: `ncpt serve app.py::api` (prints the address; Ctrl+C stops it).

A web endpoint is a job that starts your server, waits for its port, and opens a Cloudflare quick tunnel to it (no account needed; cloudflared is downloaded if missing). It runs until cancelled or until its `timeout`. There is no scaling to zero between requests, so you pay for the time it is up. The address is random and changes on every start. Quick tunnels are for development and demos: Cloudflare limits them (no Server-Sent Events, up to 200 requests in flight), and anyone with the address reaches the server, so put authentication in front of anything private. `@app.asgi_app` adds `uvicorn` to the image.

Inside any job, `nc.forward(port)` does the same for a port of your own:

```python
with nc.forward(8888) as tunnel:
    print(tunnel.url)
    run_jupyter(port=8888)
```

## Dict and Queue

```python
progress = nc.Dict.from_name("progress")        # create_if_missing=True by default
progress["step"] = 10
progress.get("step"), "step" in progress, progress.keys(), len(progress)

work = nc.Queue.from_name("work")
work.put_many(range(100))
item = work.get(timeout=5)                      # None after 5 s without one
batch = work.get_many(8, partition="gpu")
```

Both live in your home, so they work the same from your machine and from jobs on any provider. Each entry is one object in the bucket: fine for coordination and small values, not for high rates. A `Dict` keeps the last write. A `Queue` gives items in the order they were put. Taking one is atomic on a local home; on object stores two consumers taking at the same moment can both get it, so make consumers idempotent. `nc.Dict.ephemeral()` and `nc.Queue.ephemeral()` are deleted when their `with` block ends. Every method has `.aio`.

## Deploying

```bash
ncpt deploy app.py
```

```python
embed = nc.Function.from_name("search", "embed")   # on any machine with the same home
embed.remote("hello")
Model = nc.Cls.from_name("search", "Model")
```

Deploying publishes the app's functions and classes (pickled, code included) to `deployments/` in your home. It also starts what should be running: `min_containers` warm containers and web endpoints (the previous deployment's are stopped). It records schedules too. There is no server: whoever calls `from_name` submits the job. So the caller needs the Python minor version the app was deployed with. Secrets must be `nc.Secret.from_name`: only the names are published, and each caller looks them up on its own machine. `ncpt apps` lists deployments; `ncpt apps stop NAME` stops and removes one.

## Schedules

```python
@app.function(schedule=nc.Cron("0 6 * * mon-fri", timezone="Europe/Berlin"))
def report(): ...

@app.function(schedule=nc.Period(hours=6))
def refresh(): ...
```

A schedule takes effect once the app is deployed and something runs `ncpt schedule tick` regularly:

- `ncpt schedule install` adds a line to your crontab that ticks every minute;
- `ncpt schedule run` keeps ticking (on a machine of yours, in tmux);
- `ncpt schedule run --detach` does the same as a [detached run](#detached-runs), for up to its `--timeout`.

What has run is recorded in your home, so tickers on different machines don't start the same run twice (they check the record before starting, though two starting in the same instant could both see it unclaimed). A missed slot is made up once, not once per missed slot. `ncpt schedule list` shows the next runs.

## Modal compatibility

```python
import neocompute.modal as modal
```

Code written for Modal runs with that one line changed. Arguments mean what they mean in Modal (`memory` in MiB, `timeout` 300 s by default, `concurrency_limit`, `keep_warm`, `container_idle_timeout`, `allow_concurrent_inputs`, `"A100-80GB"`, `"H100!"`), and `modal.exception` has Modal's exception names. What can't work here raises an error that says why, except performance-only settings (`buffer_containers`, `enable_memory_snapshot`, `region`, ...), which are ignored with a warning. See [modal.md](modal.md) for the full mapping and the differences.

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
- Providers with storage of their own cache the build, so later jobs there reuse it:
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
- **Local data** goes straight to a provider's cache when this machine can reach it, otherwise through your home.
- **Gated Hugging Face repos** need `HF_TOKEN` in the job's environment (`env=` or `Image.env`).
- **If a source function raises**, that's an error in your code: the call fails with your exception and isn't retried elsewhere.
- **The scheduler prefers a provider that already holds the build**, within the same cost tier and hardware size. Data never moves a job from free to paid.

### Writable volumes (no source)

- **They live in your home** (`Config.home`), shared by every provider. Every remote provider reaches the home, so a volume written on one is there on the next.
- **Without a configured home**, only local jobs run, and their volumes live in `~/.neocompute/storage`.
- **Writes are saved** in the background every 30 seconds, when the function ends (even if it raised), and on `commit()`.
- **Many jobs can write the same volume at once.** Each commit records only the files that job changed, so writers never undo each other. For the same file, the later commit wins.

```python
@app.function(volumes={"/runs": runs})
def step(i):
    Path(nc.resolve_path("/runs"), f"step-{i}.json").write_text("...")
    runs.commit()     # save now; returns False if nothing changed
    runs.reload()     # save local changes, then take in other jobs' changes
```

**From your machine**:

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

### Keeping a volume in a provider's storage

A writable volume can live in one provider's own storage instead of your home. Jobs on that provider then reach it inside its own network, and jobs elsewhere still use it.

```python
ckpts = nc.Volume("ckpts", on="modal")            # the Modal Volume "neocompute-volumes"
ckpts = nc.Volume("ckpts", on="huggingface")      # your private bucket <you>/neocompute
ckpts = nc.Volume("ckpts", on="s3://other/nc")    # or any storage URL (modal://<volume>, gs://, a path)
ckpts = nc.Volume("ckpts", on="home")             # the home, even when volumes_on is set
nc.configure(volumes_on="modal")                  # the default for every writable volume
```

- **On that provider**, jobs reach it without any login of yours. For example, Modal containers use their own identity.
- **On any other provider**, jobs reach it with your login for the owning provider, sent as a job secret: `MODAL_TOKEN_ID`/`MODAL_TOKEN_SECRET` or `HF_TOKEN`. If that login can't be sent, the job goes to another provider.
- **The data never moves.** If you switch providers, jobs keep reading and writing the same copy.
- **The scheduler prefers the owner.** Among offers of the same tier (free before paid) and the same GPU, the owning provider comes first, even if another is cheaper. When the owner has no fitting offer, the job runs elsewhere and still reaches the volume.
- **The format is the same** as in the home (blobs and a log), so many jobs can write at once. A Modal volume is read and written through Modal's API, so every write is visible at once with no `commit`/`reload` on Modal's side.
- **From your machine**, `ls`, `upload`, `download` and the rest work the same way. Use `nc.list_volumes(on="modal")` to list them.

Checkpoints and job files always stay in the home. The home itself can also be a Modal Volume: `ncpt home modal://neocompute-home`.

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
| `autosave(state, name="latest", every=60)` | call once per step: saves when the last save is `every` seconds old, and at once when a [spot machine](#spot-machines) is being taken back |
| `interrupted()` | `True` once the machine is being taken back, for loops that save their own way |
| `save_dir(path, name="dir")` / `load_dir(path, name="dir")` | a whole directory, for a framework's checkpoint folder |
| `attempt()` | 1 on the first attempt, 2 after the first failover or preemption, ... |
| `call_id()` | this call's id, or `None` outside a job |

**Where they're stored**: in your home, under `checkpoints/<call_id>/`, so a failover to any provider can resume. Outside a job, `save` warns once and does nothing and `load` returns the default, so the same code runs everywhere.

They're deleted when the call succeeds, unless `Config.keep_checkpoints` is set.

## Failover

A call is retried on another offer after an **infrastructure** failure:

- the process crashed or was killed
- the machine disappeared
- the environment couldn't be set up
- no result came back

Application errors, timeouts and cancellations are **not** retried.

**How it works**
- `Config.max_attempts` (default 3) limits attempts per call. Losing a [spot machine](#spot-machines) doesn't count. `@app.function(max_attempts=1)` turns failover off for one function.
- Every (provider, offer) pair that failed the call is excluded from its later attempts. With `"auto"` the call moves to the next best provider; with a fixed provider it can only move to another of that provider's offers.
- **Process state is never migrated.** A new attempt starts the function from the beginning, and resuming is up to your code, through [checkpoints](#checkpoints).
- If no other offer is eligible, the original `InfrastructureError` is raised, with a note explaining why there was no failover.
- `ncpt status <call_id>` and the dashboard show every attempt.

## Spot machines

Spot machines (RunPod spot, Vast.ai and Lightning interruptible, Google Cloud Spot) are spare capacity at a lower price. The catch is that the provider can take one back at any moment. Let a function use them and neocompute handles that part:

```python
@app.function(gpu="A100", timeout=6 * 3600, spot=True)
def train(steps):
    state = nc.checkpoint.load(default={"step": 0, "weights": None})
    weights = state["weights"]
    for step in range(state["step"], steps):
        weights = train_step(weights)
        nc.checkpoint.autosave(lambda: {"step": step + 1, "weights": weights}, every=300)
    return weights
```

| `spot=` | Runs on |
| --- | --- |
| `False` (default) | never spot |
| `True` | spot or on-demand, whichever ranks first; on-demand is the fallback when spot runs out |
| `"only"` | spot, or hardware that costs nothing. Never pays an on-demand price |

Set `spot = true` in the config (or `NEOCOMPUTE_SPOT=1`) to make it the default for every function. Spot offers cost money, so `free_only` still applies: they run on credits (GCP, Lightning) or with `free_only = false`.

**When a machine is taken back**

1. The job is told, if the provider gives notice (see below). `autosave` saves at once and ends the attempt. A function that uses neither `autosave` nor `interrupted()` is stopped where it is.
2. Writable volumes are committed.
3. The call moves to the best offer left, on any provider, and your function starts again from its last checkpoint. The offer that was taken back is still allowed, but ranks 50% more expensive for each time that happened in the last hour, so a busy market gives way to the next cheapest.
4. If nothing can take the call, neocompute keeps trying for `spot_wait` seconds (default 1800).

This has its own limit: `max_preemptions` (default 10) per call, separate from `max_attempts`. After that, `spot=True` finishes on on-demand machines and `spot="only"` raises `PreemptedError`.

**How much notice you get**

| | Notice | |
| --- | --- | --- |
| `gcp` | up to 30 s | read from the VM's metadata server |
| `runpod`, `vast`, `lightning` | none documented | if the container gets SIGTERM first, it's used |

Notice is never guaranteed. **What you can lose is the work since the last save**, so choose `every` by how much you're willing to repeat. Saving takes time too: after notice, a function that uses `autosave` gets about 15 seconds to reach its next call.

**Frameworks that write their own checkpoints**: write them to a writable volume, and check `interrupted()` between steps:

```python
if nc.checkpoint.interrupted():
    trainer.save_checkpoint("/runs/last.ckpt")
    raise nc.checkpoint.Interrupted      # ends the attempt; the next one starts on another machine
```

**Good to know**
- **Something has to be waiting.** A call resumes only while `.get()`, `.remote()`, `.map()` or `ncpt result <call_id>` is waiting for it. If you want to close your laptop, start the script with [`ncpt run --detach`](#detached-runs), or run `ncpt result` when you're back and the call carries on from its checkpoint.
- Each attempt gets the full `timeout`.
- A process killed for using too much memory counts as a failure, not a preemption, when the provider can tell them apart.
- `ncpt prices A100` shows spot next to on-demand, with the saving. `ncpt plan --gpu A100 --spot yes` shows the ranking.

## Detached runs

A job on a provider doesn't need your machine. The script that started it does: it waits, uses the results, and moves calls whose machine is lost. To close your laptop in the middle, run the script somewhere else:

```bash
ncpt run --detach train.py --lr 3e-4
```

The script runs as a small CPU job (half a core, 1 GB) with your configuration and logins, and works as it does at home. When it ends, calls it spawned without waiting are seen through to their end. From any time on:

```bash
ncpt logs call-…      # what the script prints
ncpt status call-…    # the run, and the jobs it started
ncpt cancel call-…    # stop it and its jobs
```

Nothing about your code changes, and there's no server to set up. If you have a machine that's always on, `ncpt login ssh` makes it the place detached scripts run, for free.

**Where it runs.** A machine of yours (`ssh`) if there is one, else the cheapest of `modal`, `huggingface`, `gcp` and `lightning` that you're logged in to and `free_only` allows. `--on` picks one yourself. The script holds your logins, so a marketplace machine is never picked for you. On `ssh` it takes one of the machine's `max_concurrency` slots (1 by default) for as long as it runs; raise that if the machine should run other jobs too.

**What goes with it**
- The directory you're in, without `.git`, virtual environments and `.env` files, up to 50 MB. Keep data in a [volume](#volumes).
- Packages from the script's `# /// script` block ([inline metadata](https://packaging.python.org/en/latest/specifications/inline-script-metadata/)), and any you name with `--with`.
- Shell variables you name with `--env`. Nothing else from your environment.
- Your logins for the providers in `auto_providers`, as a secret of the job. `--provider` limits which. Google and Colab sign-ins, and SSH keys, stay on your machine, so a detached script can't use those providers (an SSH password login works). The command lists what was sent.

**Your history.** The run keeps a copy of its job history in your home, encrypted with a key that only your machine has. `ncpt` and the dashboard read it, so its jobs are listed and priced like any others. While the run is alive it alone manages its jobs; cancel the run to cancel them.

**When it ends, or its machine dies,** your machine takes over whatever is still running the next time you use `ncpt`: jobs go on, and `ncpt result call-…` picks one up. The script itself isn't restarted.

**Limits**
- `--timeout` is for the whole script, 24 hours by default. Modal allows no more than that; SSH has no limit.
- A default provider of `"local"` becomes `"auto"` there. A function with `provider="local"` runs on the small machine the script is on.
- The script can't ask you anything: its input is empty.

## Errors

| What happened | Raised | Failover? |
| --- | --- | --- |
| Your function raised | **the same exception**, with the remote traceback attached as a note | no |
| …and it can't be unpickled here | `RemoteError` (`.exc_type`, `.remote_traceback`) | no |
| A volume's source function raised | the same exception | no |
| Crash, kill, lost machine, setup failure, no result | `InfrastructureError` | yes |
| A spot machine was taken back, and the call ran out of ways to continue | `PreemptedError` (an `InfrastructureError`) | already tried |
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
    home="s3://my-bucket/neocompute",         # required for remote providers; or gs://..., hf://buckets/...
    storage_options={},                       # fsspec options, e.g. {"endpoint_url": ...} for S3-compatible
    volumes_on=None,                          # where writable volumes live: "modal", "huggingface", a URL; None = home
    state_dir="~/.neocompute",                # SQLite job store and local data
    max_attempts=3,                           # failover limit per call
    spot=False,                               # default for functions: True, "only" or False
    max_preemptions=10,                       # times a call may lose a spot machine and go back to spot
    spot_wait=1800,                           # seconds to keep looking for a machine after losing one
    keep_checkpoints=False,
    poll_interval=1.0,                        # longest delay between status polls, seconds
    providers={                               # per-provider options; see providers.md
        "kaggle": {"max_concurrency": 2},
        "modal": {"monthly_credits_usd": 30},
    },
)
nc.get_config()                               # the effective, frozen Config
```

The same keys go in `~/.neocompute/config.toml` (or `$NEOCOMPUTE_CONFIG`), which the CLI and dashboard read too. Precedence, lowest first:

1. defaults
2. the config file
3. `NEOCOMPUTE_PROVIDER`, `NEOCOMPUTE_FREE_ONLY`, `NEOCOMPUTE_SPOT`, `NEOCOMPUTE_STATE_DIR`, `NEOCOMPUTE_HOME`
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

## Planning and credits

```python
plan = nc.plan(gpu="T4", timeout=1800)       # also cpu=, memory=, provider=, spot=
print(plan.explain())                        # ranked candidates, then every rejected offer and why
best = plan.candidates[0]                    # .provider, .offer, .tier, .hourly_cost

for q in nc.quotas():                        # or nc.quotas("modal")
    print(q.provider, q.name, q.used, q.reserved, q.limit, q.resets_at, q.source)
```

`nc.plan` submits nothing. `nc.quotas` lists free credits, in USD; `reserved` is what running jobs hold against one. `source` is `"provider"` when the number comes from the provider's API, or `"local"` when neocompute tracks it.

## Paths

```python
root = nc.resolve_path("/data")
```

This returns where a mount path really is in the current job. On container providers it returns the path unchanged. On the local provider in subprocess mode, paths like `/data` can't be created, so mounts go inside the job directory and this function finds them. Use it whenever code must also run locally.

## How a call runs

1. **Serialize.** The function and arguments are pickled with cloudpickle and become a `Workload`: the command (`python -m neocompute.runtime.worker`), input files, environment, code mounts, volumes and a `ResourceSpec`.
2. **Schedule.** The scheduler checks each provider's offers and capabilities against the workload and the cost policy. It records the job in local SQLite before submitting it.
3. **Submit.** The provider runs the workload and returns a serializable `JobHandle`. Remote providers get a job bundle (payload, manifest, context, code archives). Modal gets it as call arguments, SSH inside the script it runs, and the others through your home. A small bootstrap checks the Python version, installs packages, puts the neocompute runtime on `sys.path` and starts the worker.
4. **Run.** The worker mounts volumes, runs the function, saves writable volumes and writes `result.pkl`.
5. **Collect.** The client reads the result back and returns the value or re-raises the exception. Infrastructure failures go to [failover](#failover).
