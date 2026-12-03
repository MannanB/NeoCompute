# Command line and dashboard

The command is installed three times: `neocompute`, and the short aliases
`ncpt` and `nc`. They are identical. `python -m neocompute` also works.

> `nc` is also the name of netcat, which many systems ship. Whichever comes
> first on your `PATH` wins; use `ncpt` if `nc` already means netcat to you.

## Configuration

The command line and the dashboard run in their own process, so they never
see `nc.configure(...)` calls in your code. They read the config file
instead (`neocompute config path`; `~/.neocompute/config.toml` by default,
or `$NEOCOMPUTE_CONFIG`). Your code reads it too, so put shared settings
there:

```bash
neocompute config init      # writes a commented template
neocompute config show      # the effective configuration, credentials masked
```

Precedence, lowest first: defaults, config file, `NEOCOMPUTE_*` environment
variables, `nc.configure(...)`. Global options `--state-dir` and
`--provider` override both for one command.

## Commands

| Command | What it does |
| --- | --- |
| `jobs [--state S] [--provider P] [-n N] [--json]` | recent jobs (refreshes unfinished ones first) |
| `status ID` | one job, refreshed, with every attempt of its call |
| `logs ID [-f]` | a job's output; `-f` follows until it ends |
| `result ID [--timeout S]` | wait for a call and print its return value |
| `cancel ID` | cancel a job |
| `cleanup [ID] [--older-than DAYS] [--forget] [-y]` | release provider resources (job files, kernels, instances) of finished jobs |
| `providers [--offers]` | which providers are usable here, and why not |
| `quotas` | free allowances: used, held by running jobs, left, reset time |
| `plan [--gpu G] [--cpu C] [--memory GB] [--timeout S]` | where a job would run, and why not elsewhere |
| `volumes list / files / upload / download / delete` | manage volumes |
| `config show / path / init` | configuration |
| `dashboard [--port P] [--no-open]` | open the dashboard |
| `version` | the installed version |

`ID` is a job id (`job-…`) or a call id (`call-…`, meaning its latest attempt).
Most listing commands take `--json`.

## Dashboard

```bash
neocompute dashboard
```

This starts a local server and opens the dashboard in your browser:

- overview tiles: jobs in the last 30 days, jobs running now, success
  rate, and compute at list price (before free credit);
- jobs per day for the last 14 days, by outcome, with a table view;
- free allowances as meters, showing what is used, what running jobs hold,
  and what is left;
- the job list, filterable by state, provider and text. Click a job for its
  details, every failover attempt, the remote traceback, live output and a
  cancel button;
- providers, with readiness, capabilities and offers (expand to see all),
  plus volumes and their versions.

It follows your system's light or dark theme; the moon button switches it.
Jobs refresh every 3 seconds. Provider offers and quotas, which may call
provider APIs, refresh every minute or with **Refresh**. Offers are fetched
only for providers in `auto_providers` or the default provider.

**Security.** The server listens on 127.0.0.1 only. Every API request must
carry a random token, which is in the URL the command prints and opens
(after `#`, so it never reaches server logs). Requests whose `Host` header
is not the server itself are refused, which blocks DNS-rebinding attacks.
Other web pages open in your browser cannot read or cancel your jobs. Do
not pass `--host 0.0.0.0` unless you trust every machine that can reach
yours: anyone with the URL can cancel jobs.

`#job=<id>` added to the URL opens that job's details directly.
