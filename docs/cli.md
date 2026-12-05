# Command line

Installing neocompute adds the `ncpt` command. `python -m neocompute` does the same.

```text
ncpt [--state-dir PATH] [--provider NAME] COMMAND [ARGS]
```

| Global option | |
| --- | --- |
| `--state-dir PATH` | state directory for this command (default `~/.neocompute`) |
| `--provider`, `-p NAME` | default provider for this command |

`ID` below is a job id (`job-…`) or a call id (`call-…`). A call id means the call's latest attempt. Most commands that list things accept `--json`.

## Contents

- [Getting started](#getting-started): `init`
- [Configuration](#configuration): `config init`, `config show`, `config path`
- [Logging in](#logging-in): `login`
- [At a glance](#at-a-glance): `overview`, `usage`
- [Jobs](#jobs): `jobs`, `status`, `logs`, `result`, `cancel`, `cleanup`
- [Providers, prices and quotas](#providers-prices-and-quotas): `providers`, `prices`, `quotas`, `plan`
- [Volumes](#volumes): `volumes list`, `ls`, `upload`, `download`, `rm`, `delete`
- [Dashboard](#dashboard): `dashboard`
- [Other](#other): `version`

## Getting started

```bash
ncpt init
```

Shows the neocompute mark, writes `~/.neocompute/config.toml` from the commented template if there is no config file yet (an existing one is left alone), lists every provider and whether you're logged in, and suggests what to run next. Run it again any time to see where you stand.

## Configuration

The CLI and the dashboard run in their own process, so they never see `nc.configure(...)` calls in your code. They read the config file instead, and so does your code, so shared settings belong there.

```bash
ncpt config init [--force] # write a commented template
ncpt config show           # the effective configuration as JSON, credentials masked
ncpt config path           # where the file is read from
```

The file is `~/.neocompute/config.toml`, or `$NEOCOMPUTE_CONFIG`. Precedence, lowest first:

1. defaults
2. the config file
3. `NEOCOMPUTE_PROVIDER`, `NEOCOMPUTE_FREE_ONLY`, `NEOCOMPUTE_STATE_DIR`, `NEOCOMPUTE_HOME`
4. `nc.configure(...)` in Python, or `--provider` / `--state-dir` on the command line

```toml
provider = "auto"
auto_providers = ["local", "kaggle", "modal"]
free_only = true
home = "hf://buckets/me/neocompute"     # or gs://..., s3://...
max_attempts = 3

[providers.kaggle]
gpu_hours_per_week = 30

[providers.modal]
monthly_credits_usd = 30
```

The keys are those of `nc.Config` ([library docs](lib.md#configuration)). Per-provider options are listed in [providers.md](providers.md).

## Logging in

```bash
ncpt login                   # every provider: logged in or not, and how to log in
ncpt login PROVIDER [--force]  # save credentials for one provider
```

`ncpt login kaggle` (or `huggingface`, `lightning`, `thunder`, `runpod`, `vast`) tells you where to get the token, then asks you to paste it. `ncpt login ssh` asks for a machine's address (`host`, `user@host`, `host:port` or an `~/.ssh/config` alias), the user and an optional password; leave the password empty to use your SSH keys. Input is hidden. If credentials already exist it asks before replacing them; `--force` skips the question. After saving, it warns you if the provider still isn't usable, for example because its SDK isn't installed.

For `modal`, `gcp` and `colab`, `ncpt login` only prints the command to run: those providers sign in with their own tools through a browser.

```text
$ ncpt login
 PROVIDER     LOGGED IN               HOW
 local        not needed              -
 ssh          no                      ncpt login ssh
 huggingface  huggingface_hub token   ncpt login huggingface
 kaggle       no                      ncpt login kaggle
 lightning    no                      ncpt login lightning
 thunder      no                      ncpt login thunder
 runpod       no                      ncpt login runpod
 vast         no                      ncpt login vast
 modal        ~/.modal.toml           modal token new
 gcp          no                      gcloud auth application-default login
 colab        no                      colab usage
```

What each provider asks for and where it's saved: [providers.md](providers.md#logging-in).

## At a glance

### `ncpt overview [--days N] [--watch] [--json]`

The dashboard's overview in the terminal. `ncpt status` with no ID shows the same thing.

- one line of settings: default provider, `free_only`
- jobs, success rate, GPU hours, spend at list price (and what was actually paid), and jobs running now, over the last `--days` (default 14)
- jobs per day as a sparkline, with the days that had failures marked
- usage per provider (see `ncpt usage`)
- free allowances with meters
- running jobs and the last few failures

`--watch` (`-w`) redraws it every `--interval` seconds (default 5) until Ctrl+C. Provider billing APIs are still asked at most once a minute.

### `ncpt usage [--days N] [--json]`

Per provider, over the last `--days` calendar days (default 30, today included): jobs, running, failed, hours, GPU hours, cost at list price and the part actually paid (outside free allowances). Then each provider's free allowances. When a provider's credits are still covering the whole bill (Modal reports this), the allowance row says so instead of showing an empty meter.

## Jobs

### `ncpt jobs`

Lists recent jobs, newest first, with what each cost at list price. It asks providers about unfinished jobs before printing.

| Option | |
| --- | --- |
| `--state S` | only jobs in this state: `pending`, `running`, `succeeded`, `failed`, `cancelled` |
| `--provider P` | only jobs on this provider |
| `--function F` | only this function, as `app.function` |
| `-n`, `--limit N` | how many (default 25) |
| `--no-refresh` | don't ask providers first |
| `-w`, `--watch` | keep the list on screen, redrawn every `--interval` seconds (default 3), until Ctrl+C |
| `--json` | machine-readable output |

### `ncpt status [ID] [--json]`

Without an ID, the same as `ncpt overview`. With one, shows one job, refreshed from its provider: state, provider, offer, timings, failure kind and message. It also lists every attempt of its call, so you can see where a failover went.

### `ncpt logs ID [-f]`

Prints a job's output. `-f`/`--follow` keeps printing until the job ends.

### `ncpt result ID [--timeout S]`

Waits for a call to finish and prints its return value. Failover still happens if an attempt hits an infrastructure failure. If the function raised, it prints the exception and exits with status 1; if `--timeout` runs out, it exits with status 2.

### `ncpt cancel ID`

Cancels a job. Kaggle has no cancel API, so for Kaggle jobs this prints a link to stop it by hand.

### `ncpt cleanup [ID] [--older-than DAYS] [--forget] [-y]`

Releases provider resources held by finished jobs: job files, remote bundles, Kaggle kernels, Thunder instances, RunPod pods, Vast.ai instances and Colab runtimes.

| Option | |
| --- | --- |
| `ID` | clean only this job or call |
| `--older-than DAYS` | finished jobs older than this (default 7) |
| `--forget` | also remove them from the job history |
| `-y`, `--yes` | don't ask for confirmation |

Run it after jobs that ended while no client was watching. A Thunder instance, RunPod pod, Vast.ai instance or Colab runtime keeps billing until it's deleted.

## Providers, prices and quotas

### `ncpt providers [--offers] [--json]`

Shows each provider, whether it's usable on this machine and, if not, why (not installed, no credentials, no home, ...). It also shows whether each one supports GPUs, volumes and cancel. `--offers` lists each provider's hardware and price per hour; this calls provider APIs.

### `ncpt prices [GPU] [options]`

Compares the price of one kind of hardware across every provider that's set up here, cheapest first.

```bash
ncpt prices                      # every GPU model on offer, with the cheapest price per GPU-hour
ncpt prices T4                   # every T4 offer
ncpt prices A100 --count 2       # only 2×A100 machines
ncpt prices A100 --hours 10      # and what 10 hours would cost you after free allowances
ncpt prices cpu --cpu 8 --memory 32
```

`GPU` is a model name. Memory variants and vendor prefixes don't matter: `A100` matches `A100-40GB`, `A100-80GB` and `Nvidia A100`, and `A10` matches `A10G`. `cpu` compares CPU-only machines.

| Option | |
| --- | --- |
| `-c`, `--count N` | only offers with exactly N GPUs |
| `--cpu N`, `--memory GB` | minimums; usage-billed offers (Modal) are also priced for these |
| `-H`, `--hours H` | price a run this long (default 1) |
| `--sort` | `auto` (per GPU-hour for GPUs, per hour for CPU), `hour`, `gpu-hour` or `yours` |
| `--all` | include offers that are unavailable right now (no quota in the region, allowance used up) |
| `--json` | machine-readable output |

Each row shows the list price per hour and per GPU-hour, the list cost of `--hours`, and **you pay**: the cost after your remaining free allowances and credits. An allowance covers hours until it runs out, then list price applies. A free allowance that can't be paid past (Kaggle hours, Colab units) shows `only Nh` when it can't cover the whole run. Notes mark free offers, allowances, credits, offers `free_only` would block, and providers outside `auto_providers`.

Unlike `ncpt providers --offers`, this asks *every* ready provider for offers, not only those in `auto_providers`, so it calls their APIs. Providers that aren't set up are listed at the end; their prices can't be read without credentials. An unknown model exits with status 1 and lists what's on offer.

### `ncpt quotas [--json]`

Shows free allowances (Kaggle GPU hours, Modal credit, GCP trial credit, Colab units, ...) as meters: what's left, the limit, what running jobs hold in reserve, and when it resets or expires. Each row says whether the numbers come from the provider or from local tracking.

### `ncpt plan [--gpu G] [--cpu C] [--memory GB] [--timeout S] [--provider P] [--json]`

Shows where a job with these requirements would run, without submitting anything: the eligible offers ranked best first, then every rejected offer with its reason.

```bash
ncpt plan --gpu T4 --timeout 1800
ncpt plan --gpu A100:2 --memory 64
ncpt plan --gpu 1 --provider modal
```

`--gpu` accepts a count (`1`), a type (`T4`) or both (`A100:2`). `--timeout` matters because an allowance must cover the whole timeout.

## Volumes

These commands manage **writable** volumes: the copy in your home, or this machine's copy if you have no home. See [volumes in the library docs](lib.md#volumes).

```bash
ncpt volumes list [--json]             # name, files, size, last change
ncpt volumes ls NAME [PATH]            # files, optionally under PATH
ncpt volumes upload NAME SRC [PATH]    # add a file or directory at PATH (replaces same-named files)
ncpt volumes download NAME DEST [PATH] # copy the volume, or PATH in it, into DEST
ncpt volumes rm NAME PATH...           # delete files
ncpt volumes delete NAME [-y]          # delete the whole volume and its history
```

## Dashboard

```bash
ncpt dashboard [--port 8765] [--no-open] [--host 127.0.0.1]
```

Starts the local web dashboard and opens it in your browser. `--port 0` picks a free port. See [dashboard.md](dashboard.md), and read its security notes before changing `--host`.

## Other

```bash
ncpt version   # the installed version (with the logo in a terminal; a plain line when piped)
ncpt          # the logo and every command
ncpt --help    # every command; `ncpt COMMAND --help` for one
```

Errors from neocompute print as `error: …` and exit with status 1.
