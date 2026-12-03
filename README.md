# neocompute

Run decorated Python functions on any compute provider through one API,
preferring free quotas.

```python
import neocompute as nc

app = nc.App("research")
image = nc.Image.python("3.12").pip_install("numpy").add_local_dir("./src", "/app/src")
volume = nc.Volume("research")

@app.function(image=image, gpu=nc.GPU(count=1, min_vram=16), volumes={"/data": volume}, timeout=3600)
def train(config):
    ...

result = train.remote(config)        # run and wait
call = train.spawn(config)           # submit, get a FunctionCall
result = call.get()
results = train.map(configs)         # parallel, results in input order
```

Every blocking method also has an async variant: `remote_async`,
`spawn_async`, `map_async` and `FunctionCall.get_async`.

## Status

Milestone 1 is done: core abstractions, the local provider, and function
execution. Modal, Hugging Face, Kaggle and the other providers, remote
artifact storage, quota tracking, failover and the CLI are not built yet.

## Configuration

```python
nc.configure(
    provider="local",          # default provider; apps and functions can override it
    free_only=True,            # reject offers that cost money or have unknown cost
    state_dir="~/.neocompute", # SQLite job store and local job data
    providers={"local": {"mode": "subprocess"}},  # or "docker"
)
```

The environment variables `NEOCOMPUTE_PROVIDER`, `NEOCOMPUTE_FREE_ONLY` and
`NEOCOMPUTE_STATE_DIR` set the starting values.

The provider is chosen in this order: `@app.function(provider=...)`, then
`App(provider=...)`, then the global config.

## How it works

1. The call is serialized with cloudpickle. Functions and classes from your
   own modules are pickled by value, so the remote side doesn't need your
   source tree.
2. It becomes a `Workload`, a command (`python -m neocompute.runtime.worker`)
   plus input files, environment, mounts, volumes and a `ResourceSpec`.
3. The scheduler checks the provider's `ComputeOffer`s against the
   requirements and the free-only policy, and checks its `Capabilities`.
   It records the job in SQLite before submitting it.
4. The provider runs the workload and returns a serializable `JobHandle`.
5. The worker writes `result.pkl`. The client reads it back and returns the
   value or re-raises the original exception.

### Failure types

| What happened | Raised |
| --- | --- |
| Your function raised | the same exception, with the remote traceback attached as a note |
| Process crashed or killed, no result written | `InfrastructureError` (can be retried elsewhere) |
| Timeout exceeded | `FunctionTimeoutError` |
| Cancelled | `JobCancelledError` |

### Local provider

- **subprocess** (the default) uses the current interpreter and
  environment. It can't install packages, so it fails early if
  `pip_install` packages are missing. Code mounts are copied into the job
  directory when the job is submitted, and volumes are directories under
  the state dir. Read both through `nc.resolve_path("/data/...")`, which
  returns the path unchanged on container providers.
- **docker** runs `python:<version>-slim`, installs packages on each run,
  and mounts code and volumes at their real paths.

Jobs are supervised by a separate launcher process, so
`FunctionCall.from_id(job_id)` works from a new Python process.

## Development

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/python -m pytest
```
