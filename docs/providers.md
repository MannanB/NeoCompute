# Providers

`neocompute providers` shows which providers are usable on this machine and,
if not, why. `neocompute providers --offers` also lists their hardware and
prices.

| Provider | Free compute | Usage known from | Cancel | Volumes / checkpoints | Install |
| --- | --- | --- | --- | --- | --- |
| `local` | CPU, plus any local GPU | n/a | yes | yes, always | built in |
| `kaggle` | CPU; about 30 GPU-hours a week on 2× T4 | local tracking, rolling 7 days | **no** | **no** (no secrets) | `neocompute[kaggle]` |
| `modal` | $30/month credit (Starter plan) | live billing summary | yes | with remote storage | `neocompute[modal]` |
| `huggingface` | none; needs a credit balance | local tracking, if `monthly_credits_usd` is set | yes | with remote storage | `neocompute[huggingface]` |
| `lightning` | monthly free credit (set `monthly_credits_usd`) | local tracking | yes | with remote storage | `neocompute[lightning]` |
| `gcp` | trial credit (about $300, 90 days); GPUs only after upgrading | local tracking (set `credit_usd`) | yes | with remote storage (`gs://` works) | `neocompute[gcp]` |
| `thunder` | none: paid per hour | n/a | yes (deletes the instance) | with remote storage | built in (HTTP + `ssh`) |
| `colab` | not supported | – | – | – | – |

"With remote storage" means `Config.storage` is an `s3://` or
`hf://buckets/...` URL that jobs can reach (`gs://` too, but only for
`gcp` jobs). Remote job files for Lightning, GCP and Thunder also go
through it, so those need it to run at all.

## How costs are decided

Every offer has a price per hour, or `None` when the price is unknown.
With `free_only` on (the default), only these can run:

- offers that cost nothing (local);
- offers that cost nothing but draw on a free allowance (Kaggle GPU hours),
  if the allowance has room for the job's **full timeout**;
- offers with a list price covered by a free credit (Modal, Lightning,
  Hugging Face with `monthly_credits_usd`), if the remaining credit
  covers the full timeout at that price;
- offers paid from a credit that expires (GCP), only if the job's timeout
  ends before the credit expires.

An unknown price is never treated as free, including against a credit
balance. Thunder Compute has no price API, so its offers need the `prices`
option and are always paid.

## local

Runs jobs on this machine as subprocesses (default) or in Docker
(`mode = "docker"`). Subprocess mode uses the current Python environment
and fails early if an image's `pip_install` packages are missing. Docker
mode installs them in `python:<version>-slim` on every run.

Options: `mode`, `python`, `max_concurrency`, `docker_image`, `root`.

## kaggle

Each job becomes a private script kernel `neocompute-<job_id>` with
everything inlined (payload, runtime, code mounts); the result comes back
as kernel output.

- Kaggle's Python version is fixed. Pickled functions need the same minor
  version on both sides, so `python_version` (default `"3.12"`) must match
  your client, or the job is rejected before it is pushed.
- There is no cancel: the public API cancels by session id, which a push
  does not return. `neocompute cleanup <job>` deletes the kernel.
- No secrets, so no access to private storage: volumes and checkpoints are
  off on Kaggle.
- The GPU allowance is not in the API. neocompute counts its own jobs over
  a rolling 7 days; lower `gpu_hours_per_week` if you also use Kaggle GPUs
  by hand.
- Installing packages needs a phone-verified account (internet access).

Credentials: `~/.kaggle/kaggle.json` or `KAGGLE_USERNAME`/`KAGGLE_KEY`.

## modal

One small app is deployed per distinct environment (Python, packages,
GPU, resources, secrets), named `neocompute-<hash>`; deployed apps scale
to zero. Prices come from the workspace's live billing rates and usage from
its billing summary, so the free credit is tracked live. Billing data lags,
so jobs that finished in the last few hours count twice rather than not
at all.

Options: `monthly_credits_usd` (30), `environment`, `max_concurrency`, `app_prefix`.

## huggingface

Hugging Face Jobs run `python:<version>` with the bootstrap script,
billed per minute on the chosen hardware flavor. There is no free tier;
set `monthly_credits_usd` to your plan's included credit to use it with
`free_only`. Job files go through `Config.storage`, or else a private
bucket `<you>/neocompute`.

Options: `namespace`, `image`, `monthly_credits_usd` (0), `max_concurrency`, `token`.

## lightning

Lightning AI jobs (`lightning_sdk.Job.run`) on machines such as `CPU`,
`T4`, `L4`, `L40S`, `A100` and `H100`. Prices come from your teamspace's
machine list. Lightning gives free monthly credits, but the SDK does not
report a personal teamspace's balance, so set `monthly_credits_usd`;
neocompute tracks spending against it locally.

- There are no per-job secrets on Lightning, so storage credentials are
  passed as job environment variables, which your teamspace can see.
- The SDK reports no exit code; the hard time limit is a `timeout`
  wrapper, and a timeout is recognised from the run time.
- CPU and memory sizes per machine are approximate (the SDK reports only
  the accelerator count).

Options: `teamspace`, `monthly_credits_usd` (0), `machines`, `interruptible`, `max_concurrency`.
Credentials: `lightning login`, or `LIGHTNING_API_KEY` and `LIGHTNING_USER_ID`.

## gcp

Google Cloud Batch jobs, paid for with Google Cloud's free trial credit.
New accounts get about $300 that lasts 90 days. **Trial accounts cannot use
GPUs.** Upgrading to a paid account (this needs a card) keeps the remaining
credit until the original expiry date. GPU quota then has to be requested
per region under *IAM & Admin > Quotas*, for example `NVIDIA_T4_GPUS` and
`GPUS_ALL_REGIONS`.

Each job is one Batch job with one task on one VM. Batch installs the GPU
drivers and deletes the VM when the task ends. The job's timeout becomes
Batch's `max_run_duration`, so the VM stops even if this client goes away.

| Machine | Type | GPU |
| --- | --- | --- |
| `cpu` | e2-standard-4 | none |
| `t4` | n1-standard-4 + 1× T4 | 16 GB |
| `l4` | g2-standard-4 | 1× L4, 24 GB |
| `a100` | a2-highgpu-1g | 1× A100, 40 GB |

**How it avoids spending money:**

- Google has no API for the trial balance, so the credit is tracked here.
  Copy the balance and its expiry date from *Billing > Credits*, and update
  them now and then: anything else in the project spends the same credit.
- Prices come from the Cloud Billing catalog (vCPU, memory and GPU SKUs for
  the region), times `price_margin` (1.15) to cover the disk, start-up and
  logging. A SKU that does not match exactly one catalog entry makes the
  price unknown, and the offer is never used under `free_only`.
- A job runs only if the credit left covers its full timeout and the credit
  outlasts that timeout.
- Without `credit_usd`, every offer counts as paid.
- **Once the credit is used up or expires, a paid account bills your
  card.** Set a budget alert in Google Cloud as a second safeguard.

```toml
storage = "gs://my-bucket/neocompute"   # reached with the VM's service account

[providers.gcp]
project = "my-project"
region = "us-central1"
credit_usd = 287.40                     # from Billing > Credits
credit_as_of = "2026-12-03"
credit_expires = "2027-02-28"
# spot = true                           # cheaper, but can be preempted (then retried elsewhere)
```

Credentials: `gcloud auth application-default login`. Enable the Batch,
Compute Engine, Cloud Billing and Cloud Logging APIs. The VM's service
account needs access to the bucket and to write logs. A `gs://` bucket is
used only by `gcp` jobs (and local ones): other providers would need a key
file sent to them, which neocompute does not do.

Options: `project`, `region`, `credit_usd`, `credit_as_of`,
`credit_expires`, `machines`, `spot`, `prices` (machine -> USD/hour,
replaces the catalog), `price_margin`, `boot_disk_gb` (50),
`service_account`, `max_concurrency` (4).

## thunder

Thunder Compute rents GPU virtual machines by the hour. It has no job
API, so each job gets **its own instance**: neocompute creates it with the
`base` template, starts the bootstrap over SSH (installing the requested
Python with `uv`), polls for the exit code and **deletes the instance**
when it sees the job end, on cancel, and on `cleanup`.

Billing runs while the instance exists. If no client is polling when the
job ends, the instance shuts itself down, which stops compute but may still
bill storage until you run `neocompute cleanup`. Use it only with
`free_only = false` and `prices` set, for example:

```toml
free_only = false
storage = "s3://my-bucket/neocompute"

[providers.thunder]
# USD per hour per GPU type; copy the current numbers from Thunder's pricing page.
# prices = { t4 = ..., a100 = ... }
```

Options: `token` (or `TNR_API_TOKEN` / `tnr login`), `prices`,
`allow_unknown_prices`, `gpus`, `cpu_cores`, `disk_size_gb`, `template`,
`max_concurrency`, `ssh_binary`.

## colab: investigated, not supported

Google now ships a Colab command-line client that can run code without the
notebook UI. Using free Colab runtimes as a job backend would still break
Colab's terms: its FAQ disallows, on runtimes used without a paid compute
unit balance, "remote control such as SSH shells, remote desktops",
"bypassing the notebook UI to interact primarily via a web UI" and
"running distributed computing workers". A neocompute worker is all of
those, so the provider is registered only to explain this, and is never
used. Paid Colab runtimes are not automated either, because the terms for
unattended use could not be confirmed.

## Not yet investigated

Other services with free tiers or trial credit (for example AWS and Azure
trial credits, SageMaker Studio Lab, Paperspace) were not evaluated. Each needs
the same checks before an adapter is written: current free allowance,
whether automated use is allowed, an API that can start, observe, cancel
and clean up a job, and how usage can be measured.

## Writing a provider

Subclass `neocompute.providers.base.Provider` and register it:

```python
from neocompute.providers import register_provider
register_provider("mycloud", "mypackage.mycloud:MyCloudProvider")
```

Implement `capabilities`, `offers`, `submit`, `status`, `logs`,
`fetch_outputs`, `cancel` and `cleanup`; optionally `availability`,
`quota_policies` and `live_usage`. A provider must find a job again from
its `JobHandle` alone, in a new process. Raise `UnsupportedCapabilityError`
for anything it cannot do, rather than doing it differently. Remote
providers usually upload `bundle.job_files(workload)` to storage and run
`bootstrap.render(...)`; see the Hugging Face adapter for the shortest
example.
