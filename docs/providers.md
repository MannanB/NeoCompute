# Providers

A provider is somewhere neocompute can run a job. Each one describes its **offers** (hardware, price, which allowance it draws from) and its **capabilities** (GPU, custom images, volumes, secrets, cancel, logs, maximum timeout). The scheduler matches a job against both. If a job needs something a provider can't do, the provider is skipped, with the reason shown in `ncpt plan`. It never quietly does something different.

```bash
ncpt providers          # usable here? if not, why
ncpt providers --offers # plus hardware and prices
ncpt login              # credentials for each provider
```

## Contents

- [At a glance](#at-a-glance)
- [How costs are decided](#how-costs-are-decided)
- [Logging in](#logging-in)
- [Home storage](#home-storage)
- Providers: [local](#local) · [ssh](#ssh) · [kaggle](#kaggle) · [modal](#modal) · [huggingface](#huggingface) · [lightning](#lightning) · [gcp](#gcp) · [colab](#colab) · [thunder](#thunder) · [runpod](#runpod) · [vast](#vast)
- [Not yet supported](#not-yet-supported)
- [Writing a provider](#writing-a-provider)

## At a glance

| | local | ssh | kaggle | modal | huggingface | lightning | gcp | colab | thunder | runpod | vast |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **Free compute** | yes | yes (your machine) | CPU + ~30 GPU-h/week | $30/month credit | plan credits, if set | monthly credit, if set | trial credit | — | — | — | — |
| **Cost tier** | free | free | free quota | credits | credits / paid | credits / paid | credits | paid (units, hard limit) | paid | paid | paid |
| **GPUs** | local | the machine's (`nvidia-smi`) | 2× T4 | T4, L4, A10G, A100, L40S, H100, H200, B200, RTX PRO 6000 | HF flavors | T4, L4, L40S, A100, H100 | T4, L4, A100 | T4, L4, G4, A100, H100 | T4, A100, H100 | the live catalog | the live market |
| **`Image.pip_install`** | Docker mode | yes (`uv`) | yes (needs internet) | yes | yes | yes | yes | yes | yes | yes | yes |
| **Python version** | this interpreter (any in Docker) | any (`uv`) | fixed by Kaggle | any | any | any | any | any | any | any | any |
| **Code mounts** | yes | yes (inlined) | yes (inlined) | yes | yes | yes | yes | yes | yes | yes | yes |
| **Source volumes** | kept | kept | rebuilt | kept | kept | rebuilt | kept if home is `gs://` | rebuilt | rebuilt | kept with a network volume | kept with a volume |
| **Writable volumes / checkpoints** | yes | yes (on the machine) | **no** | yes | yes | with a home | with a home | with a home | with a home | with a home | with a home |
| **Secrets** | yes | yes | **no** | yes | yes | as env vars | as env vars | yes (uploaded) | yes | yes | yes |
| **Cancel** | yes | yes | **no** | yes | yes | yes | yes | yes | yes | yes | yes |
| **Logs** | yes | yes | yes | yes | yes | yes | yes | yes | yes | yes | yes |
| **Max timeout** | none | none | 12 h | 24 h | none | none | 7 days | 24 h | none | none | none |
| **Needs a home** | no | no | no | no | no | **yes** | **yes** | **yes** | **yes** | **yes** | **yes** |
| **Usage known from** | — | — | local tracking | Modal billing API | local tracking | local tracking | local tracking | Colab balance (live) | — | — | — |
| **Install** | built in | built in (`ssh`) | `[kaggle]` | `[modal]` | `[huggingface]` | `[lightning]` | `[gcp]` | Colab CLI | built in (`ssh`) | built in | built in |

"Kept" means the provider has storage of its own: a source volume built there is reused by later jobs on that provider. "Rebuilt" means it's built again in every job.

## How costs are decided

Every offer has a price per hour, or no price when it's unknown. Each offer falls into a tier:

1. **free**: costs nothing (local).
2. **free quota**: costs nothing, but uses an allowance (Kaggle GPU hours).
3. **credits**: has a list price that a free credit covers (Modal's monthly credit, GCP trial credit, Lightning or HF plan credits).
4. **paid**: costs money, or the price is unknown.

With `free_only = true` (the default):

- **Paid offers never run, and unknown prices count as paid.** This applies even against a credit balance.
- **An allowance must cover the job's full timeout**, not just its expected runtime. While a job runs, that amount is held in reserve. When the job ends, only the real runtime is charged.
- **A credit that expires** (GCP trial) must also outlast the timeout.

Colab is the exception: its allowance is *hard*. A job runs only if the compute unit balance covers it, even with `free_only` off, because Colab must never drop to the free tier mid-job (see [colab](#colab)).

Allowances that the provider doesn't report are tracked locally from the jobs neocompute ran. `ncpt quotas` shows them and says which numbers come from the provider and which from local tracking.

## Logging in

`ncpt login PROVIDER` asks for what's needed and saves it where the provider's own SDK looks, so the provider's own CLI sees it too. `nc.login(provider, **values)` does the same from Python ([library docs](lib.md#logging-in)). Every file is written with mode 0600.

| Provider | `ncpt login` asks for | Python | Saved to | Also read from |
| --- | --- | --- | --- | --- |
| `local` | nothing | — | — | — |
| `ssh` | address, user (optional), password (optional: keys work) | `host=`, `user=`, `password=` | `~/.neocompute/credentials.json` | `NEOCOMPUTE_SSH_HOST`, `_USER`, `_PORT`, `_PASSWORD`, `_KEY`; the `host` option |
| `kaggle` | API token, or the contents of `kaggle.json` | `token=` or `username=, key=` | `~/.kaggle/access_token` or `~/.kaggle/kaggle.json` | `KAGGLE_API_TOKEN`, `KAGGLE_USERNAME` + `KAGGLE_KEY`, `$KAGGLE_CONFIG_DIR` |
| `huggingface` | access token (checked with the Hub first) | `token=` | `huggingface_hub`'s token file | `HF_TOKEN`, `hf auth login` |
| `lightning` | service-account API key (`lit_sa_…`) | `api_key=` | `~/.neocompute/credentials.json`* | `LIGHTNING_API_KEY`, `lightning login` |
| `thunder` | API token | `token=` | `~/.thunder/token` | `TNR_API_TOKEN`, `tnr login`, the `token` option |
| `runpod` | API key | `api_key=` | `~/.neocompute/credentials.json` | `RUNPOD_API_KEY`, the `api_key` option |
| `vast` | API key | `api_key=` | `~/.config/vastai/vast_api_key` (the `vastai` CLI's file) | `VAST_API_KEY`, `vastai set api-key`, `~/.vast_api_key`, the `api_key` option |
| `modal` | — run `modal token new` | — | `~/.modal.toml` | `MODAL_TOKEN_ID` + `MODAL_TOKEN_SECRET` |
| `gcp` | — run `gcloud auth application-default login` | — | gcloud's ADC file | `GOOGLE_APPLICATION_CREDENTIALS` |
| `colab` | — run `colab usage` once and sign in | — | the Colab CLI's own store | `auth` option (`oauth2` or `adc`) |

\* Lightning's SDK reads API keys only from the environment. neocompute keeps the key in its state directory and sets `LIGHTNING_API_KEY` when it uses Lightning. A key or token already in your environment wins.

## Home storage

Some providers can't hand files back to your machine directly, and writable data must be shared between providers. Both go through your **home**: storage you own, set as `home` in the config.

```toml
home = "hf://buckets/me/neocompute"   # Hugging Face bucket
# home = "s3://my-bucket/neocompute"  # any S3-compatible service (pip install 'neocompute[s3]')
# home = "gs://my-bucket/neocompute"  # Google Cloud Storage; only gcp and local jobs can reach it
```

The home holds:

- writable volumes
- checkpoints, so a failover to any provider can resume
- job bundles for providers that fetch their files from storage (Lightning, GCP, Colab, Thunder, RunPod, Vast.ai)

Its credentials go to a job only as a secret, or as environment variables on providers that have no secrets (stated below).

---

## local

Runs jobs on this machine.

- **subprocess** (default): uses the current Python and environment. It can't install packages, so a job whose `pip_install` packages are missing fails before it starts. Code mounts and volumes go inside the job directory when their real paths can't be created; read them with `nc.resolve_path("/data")`.
- **docker**: runs `python:<version>-slim`, installs packages on each run, and mounts code and volumes at their real paths.

On Windows, mounts always go inside the job directory (a path like `/data` would otherwise land at `C:\data`), so use `nc.resolve_path` there too.

A separate launcher process supervises each job. Status lives in files under the job directory, so `FunctionCall.from_id(...)` works from a new Python process. Source volume builds are kept in `<state_dir>/store`.

| Option | Default | |
| --- | --- | --- |
| `mode` | `"subprocess"` | or `"docker"` |
| `python` | current interpreter | subprocess mode |
| `docker_image` | `python:<version>-slim` | docker mode |
| `max_concurrency` | CPU count | |
| `root` | `<state_dir>/local` | job directories |

## ssh

Runs jobs on a machine of your own that you can reach over SSH: a home server, a workstation with a GPU, a lab box. It's free, so `auto` prefers it over paid providers once it's set up.

- **Login**: `ncpt login ssh` asks for the address (`host`, `user@host`, `host:port` or an `~/.ssh/config` alias), the user and a password. Leave the password empty to use your SSH keys and agent. Or set `NEOCOMPUTE_SSH_HOST`, `NEOCOMPUTE_SSH_USER`, `NEOCOMPUTE_SSH_PORT`, `NEOCOMPUTE_SSH_PASSWORD` and `NEOCOMPUTE_SSH_KEY`.
- **Passwords** reach `ssh` through `SSH_ASKPASS` in the environment, never on a command line or in a file. Password login needs OpenSSH 8.4 or later on a macOS or Linux client; on Windows use a key.
- **The machine** needs a POSIX shell (Linux or macOS) and, the first time, internet access to install `uv`, which then installs the requested Python. Set `python` to use an interpreter that's already there instead.
- **No home needed.** Each job is sent over SSH as one bootstrap script (runtime, inputs and code mounts inline) into `<workdir>/jobs/<job_id>/`, and its result is read back over SSH. Secrets go into a private file that the job deletes as it starts. Writable volumes, checkpoints and source volume builds live in `<workdir>/store` on the machine.
- **Offers** come from the machine: CPU count, memory and any GPUs `nvidia-smi` lists. CPU and memory are the whole machine's and are not reserved, so keep `max_concurrency` low on a shared box.
- **Timeouts** use `timeout` where the machine has it (Linux). Otherwise the client stops the job once it's two minutes past its timeout.

```toml
[providers.ssh]
host = "me@192.168.1.20"
# key_file = "~/.ssh/id_ed25519"
```

| Option | Default |
| --- | --- |
| `host`, `user`, `port`, `password`, `key_file` | from `NEOCOMPUTE_SSH_*` or `ncpt login ssh` |
| `workdir` | `"~/.neocompute-ssh"` |
| `python` | `uv` installs the job's version |
| `max_concurrency` | `1` |
| `probe_ttl` | `600` (seconds between hardware checks) |
| `ssh_binary` | `"ssh"` |
| `ssh_options` | `[]` (extra `-o` values) |
| `multiplex` | `true` (reuse one connection; not on Windows) |

## kaggle

Free CPU sessions and a weekly GPU allowance (about 30 hours on 2× T4). Each job becomes a private script kernel, `neocompute-<job_id>`, with everything inlined: payload, runtime and code mounts. The result comes back as kernel output.

**Limits**
- **Python is fixed by Kaggle.** Pickled functions need the same minor version on both sides, so `python_version` (default `"3.12"`) must match yours, or the job is rejected before it's pushed.
- **No cancel.** Kaggle's API cancels by session id, and a push doesn't return one. `ncpt cleanup` deletes the kernel.
- **No secrets**, so there's no way to give a job storage credentials. Writable volumes and checkpoints are off on Kaggle. Source volumes work, and are rebuilt each job.
- **The GPU allowance isn't in the API.** neocompute counts its own jobs over a rolling 7 days, which never undercounts against Kaggle's weekly reset. Lower `gpu_hours_per_week` if you also use Kaggle GPUs by hand.
- **Kernels queue.** Time a kernel spends waiting in Kaggle's queue isn't counted as GPU hours, cost or allowance: usage starts when Kaggle reports it running, or, if it finished between two checks, from the last timestamp in its log. Queued jobs still hold a reservation for their full timeout, so a batch can't overrun the allowance.
- Installing packages needs internet access, which Kaggle gives only to phone-verified accounts.
- The generated script is capped at 1 MB, so large arguments or code mounts are rejected.

**Login**: `ncpt login kaggle`, then paste a token from <https://www.kaggle.com/settings/api>.

| Option | Default |
| --- | --- |
| `python_version` | `"3.12"` |
| `gpu_hours_per_week` | `30` |
| `max_concurrency` | `2` |
| `enable_internet` | `true` |
| `accelerator` | `"NvidiaTeslaT4"` |
| `gpu_count` | `2` |
| `max_session_hours` | `12` |
| `max_script_bytes` | `1000000` |

## modal

Serverless containers with a wide range of GPUs. For each distinct environment (Python, packages, GPU, CPU, memory, timeout, secrets), neocompute deploys one small app, `neocompute-<hash>`. Each call spawns its function. Deployed apps scale to zero, so idle ones cost nothing, and the call id makes jobs reattachable from any process.

**Costs**
- Prices come from your workspace's live billing rates.
- The monthly free credit ($30 on Starter) is the allowance, and usage comes from the workspace billing summary.
- Billing data lags, so recently finished jobs are counted twice rather than not at all.
- If anything was billed this month, the credit is treated as used up.
- Modal reports how much credit covered this month's bill, not how much is left. With credit beyond the plan's (a grant or promo), set `monthly_credits_usd` to it so `free_only` can use it.

**Storage**: source volume builds are kept in a Modal Volume named `neocompute-store`. Without a home, writable volumes and checkpoints live there too.

GPUs: T4, L4, A10G, A100-40GB, A100-80GB, L40S, H100, H200, B200 and RTX-PRO-6000, 1 to 8 per container (A10G up to 4).

**Login**: run `modal token new`. `ncpt login modal` only tells you this.

| Option | Default | |
| --- | --- | --- |
| `monthly_credits_usd` | `30` | your plan's included credit |
| `environment` | default | Modal environment |
| `max_concurrency` | `10` | Starter plan GPU concurrency |
| `app_prefix` | `"neocompute"` | |

## huggingface

Hugging Face Jobs run `python:<version>` on a chosen hardware flavor, billed per minute. There's no free tier: the Hub needs a positive credit balance. The monthly compute credits of PRO, Team and Enterprise plans count toward it. Set `monthly_credits_usd` to your plan's credit so jobs can run under `free_only`. Without it, every offer is paid. The balance isn't reported by the Hub, so it's tracked locally.

Job files go through your home if it's reachable, otherwise through a private bucket, `<namespace>/neocompute`. That bucket also keeps source volume builds, under `store/`. Your HF token reaches the job as an encrypted job secret.

**Login**: `ncpt login huggingface`, then paste a token from <https://huggingface.co/settings/tokens>. Use a write token, because it creates the bucket and jobs.

| Option | Default |
| --- | --- |
| `namespace` | your user |
| `image` | `python:<version>` |
| `monthly_credits_usd` | `0` |
| `max_concurrency` | `8` |
| `token` | the saved token |

## lightning

Lightning AI Jobs on CPU, T4, L4, L40S, A100 or H100 machines. Prices come from your teamspace's machine list. Lightning gives free monthly credits, but the SDK doesn't report a personal teamspace's balance. Set `monthly_credits_usd`, and neocompute tracks spending against it. With the default of 0, every offer is paid.

**Needs a home** (`s3://` or `hf://buckets/`): job files travel through it.

**Limits**
- **No per-job secrets.** Storage credentials are passed as job environment variables, which members of your teamspace can see.
- **No exit code.** The time limit is a `timeout` wrapper, and a timeout is recognised from the run time.
- CPU and memory sizes per machine are approximate.
- Lightning's own retries are turned off; neocompute does the failover.

**Login**: `ncpt login lightning`, then paste a service-account key (`lit_sa_…`). Or run `lightning login` to sign in with a browser.

| Option | Default | |
| --- | --- | --- |
| `teamspace` | your default | `owner/name` |
| `monthly_credits_usd` | `0` | |
| `machines` | `CPU, T4, L4, L40S, A100, H100` | |
| `interruptible` | `false` | cheaper, may be preempted |
| `max_concurrency` | `4` | |

## gcp

Google Cloud Batch, paid for **only** with Google Cloud's free trial credit (about $300 for 90 days for new accounts).

> **Trial accounts can't use GPUs.** Upgrading to a paid account (this needs a card) keeps the remaining credit until its original expiry date. Then request GPU quota per region under *IAM & Admin → Quotas*, for example `NVIDIA_T4_GPUS` and `GPUS_ALL_REGIONS`.

Each job is one Batch job, with one task on one VM. Batch installs GPU drivers and deletes the VM when the task ends. The job's timeout becomes Batch's `max_run_duration`, so the VM stops even if your client goes away.

| Machine | Type | GPU |
| --- | --- | --- |
| `cpu` | e2-standard-4 | — |
| `t4` | n1-standard-4 | 1× T4, 16 GB |
| `l4` | g2-standard-4 | 1× L4, 24 GB |
| `a100` | a2-highgpu-1g | 1× A100, 40 GB |

**How it avoids spending money**
- Google has no API for the trial balance, so the credit is tracked locally. Copy the balance and expiry date from *Billing → Credits* into `credit_usd`, `credit_as_of` and `credit_expires`, and refresh them now and then: anything else in the project spends the same credit.
- Without all three, every offer counts as paid.
- Prices come from the Cloud Billing catalog (vCPU, memory and GPU SKUs for the region), times `price_margin` (1.15) to cover disk, start-up and logging. A SKU that doesn't match exactly one catalog entry makes the price unknown, and that offer isn't used.
- A job runs only if the remaining credit covers its full timeout and the credit outlasts it.
- An offer with no GPU quota in the region shows as unavailable, with the reason.
- **Once the credit is used up or expires, a paid account bills your card.** Set a budget alert in Google Cloud as a second safeguard.

**Needs a home.** A `gs://` home is reached with the VM's service account, so no key is sent anywhere, and source volume builds are kept there. A `gs://` home only works for gcp and local jobs: other providers would need a key file sent to them, which neocompute doesn't do.

**Setup**
1. `gcloud auth application-default login`
2. Set the project: the `project` option, or `GOOGLE_CLOUD_PROJECT`.
3. Enable the Batch, Compute Engine, Cloud Billing and Cloud Logging APIs.
4. Give the VM's service account access to the bucket and permission to write logs.

```toml
home = "gs://my-bucket/neocompute"

[providers.gcp]
project = "my-project"
region = "us-central1"
credit_usd = 287.40            # from Billing → Credits
credit_as_of = "2026-12-03"
credit_expires = "2027-02-28"
# spot = true                  # cheaper, may be preempted (then retried elsewhere)
```

| Option | Default |
| --- | --- |
| `project` | `GOOGLE_CLOUD_PROJECT` or the ADC project |
| `region` | `"us-central1"` |
| `credit_usd`, `credit_as_of`, `credit_expires` | unset (all three needed) |
| `machines` | all |
| `spot` | `false` |
| `prices` | catalog (machine → USD/hour replaces it) |
| `price_margin` | `1.15` |
| `boot_disk_gb` | `50` |
| `service_account` | Compute default |
| `max_concurrency` | `4` |

## colab

Paid Google Colab runtimes, driven by Google's official [Colab CLI](https://github.com/googlecolab/google-colab-cli).

Colab's FAQ restricts remote control, use without the notebook UI and "running distributed computing workers" only on runtimes "running free of charge, without a positive Colab compute unit balance". So neocompute runs jobs **only on compute units** (Pay As You Go, Pro or Pro+), never on a free runtime:

- The balance is read from Colab (`colab usage`), and read again right before each job starts.
- A job starts only if the balance covers its full timeout, minus what neocompute's other running Colab jobs could still use. This holds even with `free_only` off, so the account can't fall to the free tier mid-job.
- With no units, or a balance that can't be read, nothing runs on Colab.

Each job gets its own runtime: `cpu`, `t4`, `l4`, `g4` (RTX PRO 6000), `a100` or `h100`, depending on your plan. A runtime the account can't get (for example H100 without Pro+) is skipped for a day. The runtime is stopped as soon as neocompute sees the job end, and on cancel and cleanup. **A runtime bills while it exists**: if no client was watching when a job ended, run `ncpt cleanup` or `colab stop`.

**Rates**: Colab doesn't publish how many units an hour each runtime uses. The defaults are user measurements, rounded up:

| Runtime | cpu | T4 | L4 | G4 | A100 | H100 |
| --- | --- | --- | --- | --- | --- | --- |
| units per hour | 0.1 | 1.5 | 2 | 10 | 9 | 20 |

When a job runs alone on the account, neocompute records the rate Colab reports and uses it from then on if it's higher. A unit costs about $0.10, which is how units appear as prices and in the `colab_compute_units` quota.

**Secrets** reach the runtime as an uploaded file, which is deleted when the job starts. They're never put in executed code, because the CLI saves executed code in its history.

**Needs a home.**

**Setup**: install the CLI with `uv tool install google-colab-cli` (Python 3.12+, Linux or macOS; the CLI doesn't support Windows, so neither does this provider). Then run `colab usage` once and finish the browser sign-in; it should show your balance. neocompute keeps its own CLI session state, separate from yours.

| Option | Default | |
| --- | --- | --- |
| `binary` | `"colab"` | |
| `auth` | CLI default | `"oauth2"` or `"adc"` |
| `runtimes` | all | e.g. `["t4", "l4", "a100"]` |
| `units_per_hour` | table above | replaces the defaults |
| `usd_per_unit` | `0.1` | |
| `max_concurrency` | `2` | |
| `workdir` | `"/content/neocompute"` | |

## thunder

Thunder Compute rents GPU VMs (`t4`, `a100`, `a100xl`, `h100`) by the hour. It has no job API, so **each job gets its own instance**:

1. neocompute creates the instance from the `base` template.
2. It starts the bootstrap over SSH (`uv` installs the requested Python) and polls for the exit code.
3. It **deletes the instance** when the job ends, on cancel and on cleanup.

Billing runs while the instance exists. If no client was watching when the job ended, the instance shuts itself down, which stops compute but may still bill storage until `ncpt cleanup` deletes it.

**Paid only.** Thunder has no price API, so set `prices` yourself. Without them the cost is unknown, and offers are rejected even with `free_only` off, unless `allow_unknown_prices` is set.

**Needs a home.** Its credentials are written to the instance over SSH.

**Login**: `ncpt login thunder`, then paste an API token from the Thunder console.

```toml
free_only = false
home = "s3://my-bucket/neocompute"

[providers.thunder]
# USD per hour per GPU type; copy the current numbers from Thunder's pricing page
# prices = { t4 = ..., a100 = ..., h100 = ... }
```

| Option | Default |
| --- | --- |
| `token` | `TNR_API_TOKEN` or `~/.thunder/token` |
| `prices` | none |
| `allow_unknown_prices` | `false` |
| `gpus` | all |
| `cpu_cores` | `4` |
| `disk_size_gb` | `100` |
| `template` | `"base"` |
| `max_concurrency` | `2` |
| `ssh_binary` | `"ssh"` |

## runpod

RunPod rents GPU pods by the hour from two pools:

- **Secure Cloud**: RunPod's own datacenter hardware.
- **Community Cloud**: machines run by individual hosts. Cheaper, less predictable.

Every offer names its cloud (`secure/NVIDIA GeForce RTX 4090`, `community/NVIDIA GeForce RTX 4090:2`), and the Prices page and `ncpt prices` tag it.

**What's in stock.** RunPod's GPU catalog says, for each GPU type, cloud and GPU count, the price and how much is free right now. neocompute reads it every time it plans (cached for 30 seconds):

- `HIGH`, `MEDIUM` or `LOW` become the offer's stock: *plenty free*, *some free* or *few free*.
- `NONE` makes the offer unavailable ("none free in RunPod's secure cloud right now"), so the scheduler skips it. `ncpt prices --all` and the Prices page's *Include unavailable* show it anyway.
- Stock can still run out between planning and renting. RunPod then refuses the pod, and the job fails over to the next offer.

**Community cloud is off by default.** A job's container receives your storage credentials and secrets, and community machines are run by people you don't know. Community offers are listed with their prices, but they're unavailable until you allow them:

```toml
free_only = false
home = "s3://my-bucket/neocompute"

[providers.runpod]
clouds = ["secure", "community"]
```

**How a job runs.** Each job gets its own pod, started from the stock `python:X.Y-slim` image so Python matches yours:

1. A small wrapper runs the job, copies its output to your home every 30 seconds (so logs work while it runs) and stops it at its timeout.
2. When the job ends, the wrapper writes the exit code to your home and asks RunPod to delete its own pod.
3. The client deletes the pod as soon as it sees the job end, on cancel and on `ncpt cleanup`. A pod bills while it exists.

**Paid only**, at the catalog's price, so `free_only` must be off. **Needs a home**: job files and the result travel through it.

**Network volume (optional).** Without one, source volumes (datasets, models) are rebuilt in every pod. Set `volume_datacenter`, and neocompute creates a network volume there named `neocompute` the first time it's needed:

- The volume is `volume_gb` in size, 50 GB by default. RunPod bills it per GB-month while it exists (about $0.07/GB-month at the time of writing).
- To use a volume you already have, also set `volume_id`.
- It's mounted at `/neocompute-store` in every pod and becomes RunPod's own store. Source volumes are built there once and kept. Writable volumes and checkpoints live there when you have no home.

A network volume lives in one datacenter and only works in Secure Cloud. With one set:

- every pod runs in that datacenter;
- stock is that datacenter's, read from the same catalog;
- community offers are unavailable.

```toml
[providers.runpod]
volume_datacenter = "US-KS-2"
volume_gb = 100
```

Delete the volume in the RunPod console when you no longer want it. neocompute never deletes it.

**Login**: `ncpt login runpod`, then paste an API key from the RunPod console (Settings > API Keys).

| Option | Default |
| --- | --- |
| `api_key` | `RUNPOD_API_KEY` or `ncpt login runpod` |
| `clouds` | `["secure"]` |
| `gpu_counts` | `[1, 2, 4, 8]` |
| `gpus` | all (RunPod GPU type ids, e.g. `["NVIDIA GeForce RTX 4090"]`) |
| `image` | `"python:{python}-slim"` (`{python}` is your Python version) |
| `disk_gb` | `40` |
| `max_concurrency` | `2` |
| `volume_datacenter` | none: no network volume |
| `volume_id` | none: create one named `neocompute` |
| `volume_gb` | `50` |

## vast

Vast.ai is a GPU marketplace: every offer is one machine a host has listed, rentable until someone takes it.

- **Secure Cloud**: machines in certified datacenters (Tier 2/3 or ISO 27001).
- **Community**: every other machine. neocompute only uses verified hosts with reliability of at least `min_reliability`.

**What's on the market.** neocompute searches the market every time it plans (cached for 30 seconds) and groups machines by cloud, GPU model and GPU count. Each group becomes one offer:

- **Price and specs** are the cheapest machine's.
- **Stock** comes from how many machines offer it: *plenty free* (10 or more), *some free* (3 or more) or *few free*.

When a job starts, neocompute searches again for machines that fit it (vCPUs, memory, GPU memory), cheapest first. If one is rented by someone else first, it tries the next. If none are left, the job fails over to the next offer.

**Community is off by default**, for the same reason as RunPod. Turn it on with `clouds = ["secure", "community"]`.

**Volume (optional), and what it costs you in choice.** Vast.ai volumes are local: a volume lives on one machine, and only instances on that machine can mount it.

- Set `volume_gb`, and the first job creates a volume on the machine it rents, from space that machine's host sells. It's billed by that host per GB-month while it exists.
- To use a volume you already have, set `volume_id` instead.
- From then on the volume is mounted at `/neocompute-store` and becomes Vast.ai's own store, as on RunPod.
- **Every job then runs on that one machine.** Offers become that machine's, and while it's rented out or offline, Vast.ai has nothing to offer and jobs fail over to other providers.
- To go back to the whole market, delete the volume in the Vast.ai console and remove `~/.neocompute/vast/volume.json`.

**How a job runs**: the same as RunPod. Each job gets its own instance, which the client deletes when the job ends, on cancel and on `ncpt cleanup`, and which tries to delete itself when its job ends. Paid only; needs a home.

**Login**: `ncpt login vast`, then paste an API key from https://cloud.vast.ai/manage-keys/. It's saved where the `vastai` CLI reads it, so a key you set with `vastai set api-key` works too.

```toml
free_only = false
home = "s3://my-bucket/neocompute"

[providers.vast]
clouds = ["secure"]
min_reliability = 0.95
```

| Option | Default |
| --- | --- |
| `api_key` | `VAST_API_KEY` or the `vastai` CLI's key file |
| `clouds` | `["secure"]` |
| `gpu_counts` | `[1, 2, 4, 8]` |
| `min_reliability` | `0.95` |
| `image` | `"python:{python}-slim"` |
| `disk_gb` | `40` |
| `max_concurrency` | `2` |
| `volume_gb` | none: no volume |
| `volume_id` | none |

---

## Not yet supported

Other services with free tiers or trial credit (AWS and Azure trial credits, SageMaker Studio Lab, Paperspace) haven't been evaluated. Each needs the same checks before an adapter is written:

- its current free allowance
- whether automated use is allowed
- an API that can start, observe, cancel and clean up a job
- a way to measure usage

## Writing a provider

Subclass `neocompute.providers.base.Provider` and register it:

```python
from neocompute.providers import register_provider

register_provider("mycloud", "mypackage.mycloud:MyCloudProvider")
```

**Required**: `capabilities`, `offers`, `submit`, `status`, `logs`, `fetch_outputs`, `cancel` and `cleanup`.

**Optional**: `availability` (why it can't be used here), `quota_policies`, `live_usage`, and `store` (the provider's own storage, for kept volumes).

**Rules**
- A provider must find a job again from its `JobHandle` alone, in a new process.
- Raise `UnsupportedCapabilityError` for anything it can't do, rather than doing it differently.
- Report failures as infrastructure failures (eligible for failover) only when the user's code didn't cause them.
- Never start something that costs money unless an offer with a known price was chosen for it.

Remote providers usually upload `bundle.job_files(workload)` to storage and run the script from `bootstrap.render(...)`. The Hugging Face adapter is the shortest example.
