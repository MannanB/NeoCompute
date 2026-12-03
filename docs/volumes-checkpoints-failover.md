# Volumes, checkpoints and failover

## Volumes

A volume is a named directory that outlives jobs and moves between
providers. It is stored as **snapshots** in `Config.storage` (without it,
in the state directory, which only the local provider can reach).

```python
data = nc.Volume("experiments")

@app.function(volumes={"/data": data})
def train():
    path = nc.resolve_path("/data/model.pt")   # the real location on this provider
    ...
```

- Before the function runs, the worker downloads the latest snapshot and
  extracts it at the mount path. If that path cannot be created (for
  example `/data` on your laptop), it goes inside the job directory, and
  `nc.resolve_path` returns where it actually is.
- When the function returns and the contents changed, a new snapshot is
  uploaded as the next version. Read-only mounts and unchanged volumes are
  not uploaded.
- `nc.Volume("experiments").commit()` inside the job uploads immediately,
  for example after each epoch, so progress survives a later crash.
- The last 5 snapshots are kept; `Volume.download(dir, version=n)` reads an
  older one.

**One writer at a time.** A job that mounts a volume writable waits to
start while another running job writes the same volume. Mount it
read-only to run many readers in parallel:

```python
@app.function(volumes={"/data": data.read_only()})
def evaluate(split): ...
```

The lock is local to this machine's job store. If the volume changes in
storage while a job runs (someone else wrote it), the job's commit fails
with `nc.VolumeConflictError` instead of overwriting. Object stores have no
compare-and-swap, so this check narrows the window but cannot close it:
don't write one volume from two machines at once.

There is no shared filesystem and no merging. Each snapshot is the whole
directory, so volumes suit datasets, weights and results up to a few
gigabytes, not large trees that change constantly.

From a client or the CLI:

```python
data.upload("./local_dir")     # replace contents; returns the new version
data.download("./out")         # latest version
data.files(), data.info(), data.history(), data.delete()
```

```bash
neocompute volumes list
neocompute volumes upload experiments ./local_dir
neocompute volumes download experiments ./out --version 3
```

## Checkpoints

Checkpoints belong to the **call**, not to one attempt. After a failover,
the new attempt sees what the old one saved:

```python
@app.function(gpu=1)
def train(steps):
    state = nc.checkpoint.load(default={"step": 0, "weights": None})
    for step in range(state["step"], steps):
        ...
        if step % 100 == 0:
            nc.checkpoint.save({"step": step + 1, "weights": weights})
    return weights
```

- `save(obj, name="latest")` / `load(name="latest", default=None)` pickle
  objects; `save_dir(path)` / `load_dir(path)` store a whole directory
  (for a framework's checkpoint folder).
- `nc.checkpoint.attempt()` is 1 on the first attempt, 2 after the first
  failover, and so on.
- They live under `<storage>/checkpoints/<call_id>/` and are deleted when
  the call succeeds (set `keep_checkpoints=True` to keep them).
- Without storage the job can reach (or outside a job), `save` warns once
  and does nothing and `load` returns the default, so the same code runs
  everywhere.

Process state is never migrated. A new attempt starts the function from
the beginning; resuming is up to the function, through checkpoints.

## Failover

A call is retried on another offer after an **infrastructure** failure:
the process crashed or was killed, the machine disappeared, the
environment could not be set up, or no result came back. Application
errors (your function raised), timeouts, cancellations and volume
conflicts are not retried.

- `Config.max_attempts` (default 3) limits attempts per call;
  `@app.function(max_attempts=1)` turns failover off for one function.
- Every (provider, offer) pair that failed the call is excluded from its
  next attempts. With `provider="auto"` the call moves to the next best
  provider; with a fixed provider it can only move to another of that
  provider's offers.
- `call.call_id` stays the same across attempts and `call.job_id` names
  the current one. `FunctionCall.from_id(call_id)` reattaches from a new
  process and continues failing over. To allow that, the call's workload
  (without secrets) is kept in `<state_dir>/calls/` until the call ends.
- `neocompute status <call_id>` and the dashboard show every attempt.

If no other offer is eligible, the original `InfrastructureError` is raised
with a note explaining why there was no failover.
