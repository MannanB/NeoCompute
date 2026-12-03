# Command line

Installing neocompute adds three identical commands: `neocompute`, `ncpt` and `nc`. `python -m neocompute` works too. These docs use `nc`. If `nc` is netcat on your system (whichever comes first on `PATH` wins), use `ncpt`.

```text
nc [--state-dir PATH] [--provider NAME] COMMAND [ARGS]
```

| Global option | |
| --- | --- |
| `--state-dir PATH` | state directory for this command (default `~/.neocompute`) |
| `--provider`, `-p NAME` | default provider for this command |

`ID` below is a job id (`job-…`) or a call id (`call-…`). A call id means the call's latest attempt. Most commands that list things accept `--json`.

## Contents

- [Configuration](#configuration): `config init`, `config show`, `config path`
- [Logging in](#logging-in): `login`
- [Jobs](#jobs): `jobs`, `status`, `logs`, `result`, `cancel`, `cleanup`
- [Providers and quotas](#providers-and-quotas): `providers`, `quotas`, `plan`
- [Volumes](#volumes): `volumes list`, `ls`, `upload`, `download`, `rm`, `delete`
- [Dashboard](#dashboard): `dashboard`
- [Other](#other): `version`

## Configuration

The CLI and the dashboard run in their own process, so they never see `nc.configure(...)` calls in your code. They read the config file instead, and so does your code, so shared settings belong there.

```bash
nc config init [--force]   # write a commented template
nc config show             # the effective configuration as JSON, credentials masked
nc config path             # where the file is read from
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
nc login                     # every provider: logged in or not, and how to log in
nc login PROVIDER [--force]  # save credentials for one provider
```

`nc login kaggle` (or `huggingface`, `lightning`, `thunder`) tells you where to get the token, then asks you to paste it. Input is hidden. If credentials already exist it asks before replacing them; `--force` skips the question. After saving, it warns you if the provider still isn't usable, for example because its SDK isn't installed.

For `modal`, `gcp` and `colab`, `nc login` only prints the command to run: those providers sign in with their own tools through a browser.

```text
$ nc login
 PROVIDER     LOGGED IN               HOW
 local        not needed              -
 huggingface  huggingface_hub token   nc login huggingface
 kaggle       no                      nc login kaggle
 lightning    no                      nc login lightning
 thunder      no                      nc login thunder
 modal        ~/.modal.toml           modal token new
 gcp          no                      gcloud auth application-default login
 colab        no                      colab usage
```

What each provider asks for and where it's saved: [providers.md](providers.md#logging-in).

## Jobs

### `nc jobs`

Lists recent jobs, newest first. It asks providers about unfinished jobs before printing.

| Option | |
| --- | --- |
| `--state S` | only jobs in this state: `pending`, `running`, `succeeded`, `failed`, `cancelled` |
| `--provider P` | only jobs on this provider |
| `--function F` | only this function, as `app.function` |
| `-n`, `--limit N` | how many (default 25) |
| `--no-refresh` | don't ask providers first |
| `--json` | machine-readable output |

### `nc status ID [--json]`

Shows one job, refreshed from its provider: state, provider, offer, timings, failure kind and message. It also lists every attempt of its call, so you can see where a failover went.

### `nc logs ID [-f]`

Prints a job's output. `-f`/`--follow` keeps printing until the job ends.

### `nc result ID [--timeout S]`

Waits for a call to finish and prints its return value. Failover still happens if an attempt hits an infrastructure failure. If the function raised, it prints the exception and exits with status 1; if `--timeout` runs out, it exits with status 2.

### `nc cancel ID`

Cancels a job. Kaggle has no cancel API, so for Kaggle jobs this prints a link to stop it by hand.

### `nc cleanup [ID] [--older-than DAYS] [--forget] [-y]`

Releases provider resources held by finished jobs: job files, remote bundles, Kaggle kernels, Thunder instances and Colab runtimes.

| Option | |
| --- | --- |
| `ID` | clean only this job or call |
| `--older-than DAYS` | finished jobs older than this (default 7) |
| `--forget` | also remove them from the job history |
| `-y`, `--yes` | don't ask for confirmation |

Run it after jobs that ended while no client was watching. A Thunder instance or Colab runtime keeps billing until it's deleted.

## Providers and quotas

### `nc providers [--offers] [--json]`

Shows each provider, whether it's usable on this machine and, if not, why (not installed, no credentials, no home, ...). It also shows whether each one supports GPUs, volumes and cancel. `--offers` lists each provider's hardware and price per hour; this calls provider APIs.

### `nc quotas [--json]`

Shows free allowances (Kaggle GPU hours, Modal credit, GCP trial credit, Colab units, ...): the limit, what's used, what running jobs hold in reserve, what's left, and when it resets or expires. Each row says whether the numbers come from the provider or from local tracking.

### `nc plan [--gpu G] [--cpu C] [--memory GB] [--timeout S] [--provider P] [--json]`

Shows where a job with these requirements would run, without submitting anything: the eligible offers ranked best first, then every rejected offer with its reason.

```bash
nc plan --gpu T4 --timeout 1800
nc plan --gpu A100:2 --memory 64
nc plan --gpu 1 --provider modal
```

`--gpu` accepts a count (`1`), a type (`T4`) or both (`A100:2`). `--timeout` matters because an allowance must cover the whole timeout.

## Volumes

These commands manage **writable** volumes: the copy in your home, or this machine's copy if you have no home. See [volumes in the library docs](lib.md#volumes).

```bash
nc volumes list [--json]               # name, files, size, last change
nc volumes ls NAME [PATH]              # files, optionally under PATH
nc volumes upload NAME SRC [PATH]      # add a file or directory at PATH (replaces same-named files)
nc volumes download NAME DEST [PATH]   # copy the volume, or PATH in it, into DEST
nc volumes rm NAME PATH...             # delete files
nc volumes delete NAME [-y]            # delete the whole volume and its history
```

## Dashboard

```bash
nc dashboard [--port 8765] [--no-open] [--host 127.0.0.1]
```

Starts the local web dashboard and opens it in your browser. `--port 0` picks a free port. See [dashboard.md](dashboard.md), and read its security notes before changing `--host`.

## Other

```bash
nc version     # the installed version
nc --help      # every command; `nc COMMAND --help` for one
```

Errors from neocompute print as `error: …` and exit with status 1.
