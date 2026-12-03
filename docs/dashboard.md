# Dashboard

A local web page showing your jobs, attempts, free allowances, providers and volumes.

```bash
ncpt dashboard               # starts the server and opens your browser
ncpt dashboard --no-open     # just print the URL
ncpt dashboard --port 0      # pick a free port (default 8765)
```

It reads the same state directory and config file as the CLI, so it shows jobs started from any Python process on this machine. Stop it with Ctrl-C. Your jobs keep running without it.

## What's on it

**Overview tiles**
- jobs in the last 30 days
- jobs running now
- success rate
- compute used, at list price (before free credit is applied)

**Activity**
- jobs per day for the last 14 days, split by outcome
- a table view of the same data

**Free allowances**
- one meter per quota (Kaggle GPU hours, Modal credit, GCP trial credit, Colab units, ...)
- each meter shows what's used, what running jobs hold in reserve, and what's left, with the reset or expiry time

**Jobs**
- the job list, filterable by state, provider and free text
- click a job to see:
  - its details and failure kind
  - every failover attempt of its call
  - the remote traceback, if your function raised
  - live output
  - a **Cancel** button

**Providers**
- readiness (or why a provider isn't usable)
- capabilities
- offers with prices (expand to see all)

**Volumes**
- writable volumes with their file counts and sizes

## Refreshing

| What | When |
| --- | --- |
| jobs and job output | every 3 seconds |
| provider offers and quotas | every minute, or when you press **Refresh** |

Offers and quotas can call provider APIs, so they're fetched only for providers in `auto_providers`, or for the default provider.

## Links and theme

- Adding `&job=<job id>` to the URL (after the token) opens that job's details directly.
- The page follows your system's light or dark theme. The moon button switches it.

## Security

The dashboard can cancel jobs, so it's locked to you:

- The server listens on `127.0.0.1` only.
- Every API request must carry a random token. The token is part of the URL the command prints and opens. It sits after `#`, so it never reaches server logs or `Referer` headers.
- Requests whose `Host` header isn't the server itself are refused. This blocks DNS-rebinding attacks, so other web pages open in your browser can't read or cancel your jobs.

Don't pass `--host 0.0.0.0` unless you trust every machine that can reach yours: anyone with the URL can see and cancel your jobs.
