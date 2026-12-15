# Coming from Modal

```python
import neocompute.modal as modal   # instead of: import modal
```

`neocompute.modal` has Modal's names, and arguments mean what they mean in Modal: `memory` is in MiB, `timeout` defaults to 300 seconds, and the old names (`concurrency_limit`, `keep_warm`, `container_idle_timeout`, `allow_concurrent_inputs`) still work. Your functions then run wherever neocompute's scheduler puts them: your machine, Kaggle, Colab, Modal itself, RunPod, and so on (see the [providers](providers.md)). The plain `import neocompute as nc` API is the same, with `memory` in GB and a 3600-second default timeout.

There is no neocompute server. Whatever Modal's control plane does is done either by your own process or by files in your home bucket. Most differences below come from that.

## What maps to what

| Modal | neocompute | Notes |
| --- | --- | --- |
| `App`, `@app.function`, `.remote/.spawn/.map/.starmap/.for_each/.spawn_map/.local` | same | `map` returns a list instead of a generator; iterating it works the same |
| `.aio` (`f.remote.aio`, `f.map.aio`, `call.get.aio`) | same | `map.aio` can be awaited or used with `async for` |
| `FunctionCall.get/cancel/from_id/gather` | same | pooled calls (warm containers) can't be found with `from_id` |
| `gpu="A100-80GB"`, `"H100!"`, `"any"`, `["H100", "A100"]` | same | a list is an order of preference within a cost tier |
| `cpu=(1, 4)`, `memory=(1024, 4096)` | same | the request places the job, the limit goes to providers that enforce one |
| `retries=3`, `modal.Retries(...)` | same | plus `retry_on=` to retry only some exceptions |
| `nonpreemptible=True` | same | spot machines are opt-in here anyway (`spot=True`) |
| `Secret.from_name/from_dict/from_dotenv/from_local_environ` | same, plus `from_env` | named secrets live on your machine: `ncpt secret create` |
| `Image.debian_slim/from_registry/pip_install/uv_pip_install/apt_install/run_commands/env/workdir/add_local_dir/add_local_file/add_local_python_source/pip_install_from_requirements/pip_install_from_pyproject/imports` | same | set up on each fresh machine (Modal builds a cached image); not every provider can do `apt_install` or `from_registry`, and the scheduler skips those that can't |
| `Volume.from_name(..., create_if_missing=True)`, `.commit()`, `.reload()` | same | the volume lives in your home; `on="modal"` keeps it in a Modal Volume (neocompute's format, not plain files) |
| `Dict`, `Queue` | same | kept in your home; see the notes below |
| `@app.cls`, `modal.parameter`, `@modal.enter/exit/method`, `Cls.with_options` | same | `@enter` runs once per call, or once per container with warm-container settings |
| `min_containers`, `max_containers`, `scaledown_window`, `@modal.concurrent`, `@modal.batched` | same | warm containers, see below |
| generators, `.remote_gen` | same | items travel through your home |
| `@modal.web_server`, `@modal.asgi_app` | same | a quick-tunnel address, see below |
| `modal.forward(port)` | same | HTTPS only |
| `modal deploy`, `Function.from_name`, `Cls.from_name` | `ncpt deploy`, same | see below |
| `schedule=modal.Cron/Period` | same | needs `ncpt schedule` running somewhere |
| `@app.local_entrypoint`, `modal run file.py::fn --arg x` | `ncpt run` | same argument parsing from the signature |
| `with app.run():`, `modal.enable_output()` | same | prints remote output while inside |
| `modal.is_local()`, `current_function_call_id()`, `current_input_id()` | same | |
| `modal.exception.*` | same names | mapped to neocompute's exceptions |

## What differs

**Warm containers.** A pool's containers take calls through inboxes in your home bucket. Each call costs a round trip to the bucket: tens of milliseconds on S3, more than Modal's internal queue. Containers stop themselves after `scaledown_window`. Starting new ones needs a client running: your process, a detached run, or `ncpt deploy` for `min_containers`. A container lives at most `max(timeout, 1 hour)`. A call held by a container that is lost goes to another, so it can run twice.

**Web endpoints** are jobs behind a Cloudflare quick tunnel. The address is random and changes on every start, and the endpoint runs until cancelled or until its `timeout`: there's no scaling to zero between requests. Quick tunnels are meant for development and demos. They have no SSE and allow at most 200 requests in flight. `custom_domains`, `requires_proxy_auth`, `fastapi_endpoint` and `wsgi_app` raise errors; return a FastAPI app from an `asgi_app` function instead.

**Deployed functions** are definitions in your home, not running services: `Function.from_name` loads one and your process submits the job. The caller needs the same Python minor version as the deployer. Secrets must be named ones (`Secret.from_name`), and each caller needs them on its own machine.

**Schedules** need something to tick: `ncpt schedule install` (your crontab), `ncpt schedule run` on a machine that stays on, or `ncpt schedule run --detach`.

**Dict and Queue** are files in your bucket: right for coordination and small values, not for high rates. On object stores, two consumers taking a queue item at the same moment can both get it.

**Not supported** (you get an error saying so): `network_file_systems`, `proxy`, `i6pn`, `block_network`, clusters and RDMA, `max_inputs` (single-use containers), `Image.run_function`, `from_dockerfile`, `dockerfile_commands`, conda images, sandboxes, private registry images. Performance-only settings (`buffer_containers`, `enable_memory_snapshot`, `region`, `cloud`, `ephemeral_disk`, ...) are ignored with a warning.

**Nested calls** (a function calling `.remote()` on another) work where the job can submit jobs itself: on the local provider and in detached runs. Elsewhere the job has no provider logins, so call the second function from your own code.
