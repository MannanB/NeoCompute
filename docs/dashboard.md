# Dashboard

A local web page showing your jobs, where your money goes, free credits, a price comparison across providers, and your providers and volumes.

```bash
ncpt dashboard               # starts the server and opens your browser
ncpt dashboard --no-open     # just print the URL
ncpt dashboard --port 0      # pick a free port (default 8765)
```

It reads the same state directory and config file as the CLI, so it shows jobs started from any Python process on this machine. Stop it with Ctrl-C. Your jobs keep running without it.

## Pages

The sidebar switches pages. Each page has its own URL (`#/jobs`, `#/prices?gpu=A100&hours=10`, ...), so the browser's back button, bookmarks and reloads work. On a narrow window the sidebar folds into the menu button.

### Overview

- a range picker (7, 14, 30 or 90 days) that scopes everything below it
- tiles: jobs, success rate (cancelled jobs don't count), GPU hours, spend at list price and the part actually paid, jobs running now, and your tightest free credit
- activity per day, as jobs by outcome, GPU hours, hours or spend. Hover a day, or focus the chart and use the arrow keys, for its figures
- free credit meters (Modal, GCP trial, Colab units, ...): what's left and when it resets or expires. Hover for what's used and what running jobs hold. When a provider's credits are still covering the whole bill (Modal reports this, not the balance left), it shows what they covered this month instead
- spend by provider: jobs, failures, hours, GPU hours, list cost and paid. Click a row to see that provider's jobs
- needs attention: running jobs and recent failures

### Jobs

- filter by state, provider and function, or search function names, job and call ids and messages
- sort by any column; page through 25 to 250 rows at a time; a compact mode fits more rows
- jobs waiting in a provider's queue (Kaggle) show `queued 5m` instead of a duration. Queue time isn't counted as usage or cost anywhere
- click a job for its details drawer:
  - **Output**: live output (follow, wrap, download)
  - **Details**: provider, rate, cost so far, duration against its timeout, credit used, failure kind, exit code
  - **Attempts**: every failover attempt of its call
  - **Jobs it started**: for a [detached run](lib.md#detached-runs), its jobs and their state
  - **Error**: the remote traceback, if your function raised (opened first for failed jobs)
  - **Cancel job** (asks first), and a button to copy a link to the job

### Spend

What your jobs cost over 7, 14, 30 or 90 days, and who paid:

- tiles: what **you** paid this month, what free credits covered, what running jobs cost per hour right now, the total for the range, and the average cost of a GPU hour
- cost per day, stacked by provider. Hover a day for the split
- where it went, by provider, function or GPU model, most expensive first. Click a row to see its jobs
- the most expensive calls, with all their attempts added up. Click one to open it

Figures are run time × hourly price. Start-up time, storage and tax are on the provider's bill and not here, and jobs with no known price are counted separately. It's the same data as `ncpt spend`.

### Prices

Pick a GPU model (or CPU only) to compare across every provider set up here. Each model's chip shows its cheapest price per GPU-hour.

- narrow by GPU count, minimum vCPUs and memory
- set how many hours to run, to see the list cost and what it would cost **you** after free credits
- compare by price per hour, per GPU-hour, or your cost
- the chart ranks the offers, cheapest first. Hover a bar for the details
- the table lists every matching offer, with tags for free offers, how many hours a credit covers, offers `free_only` would block, providers outside `auto_providers`, and each offer's longest allowed job
- RunPod and Vast.ai offers also show their cloud (*secure* or *community*) and how much is free right now (*plenty*, *some* or *few free*). Sold-out hardware and community offers you haven't enabled appear with *Include unavailable* checked, with the reason
- providers that aren't set up are listed at the end, because their prices can't be read without credentials

This page asks every ready provider for its offers, not only those in `auto_providers`. That's the same comparison as `ncpt prices`.

### Providers

One card per provider: ready or not (and how to set it up, with the command to copy), capabilities, notes, and offers (the cheapest first; expand to see all).

### Volumes

Writable volumes with their file counts, sizes and last change.

### Settings

Version, default and auto providers, `free_only`, home storage, state directory and config file. Also a **Clean up** button (same as `ncpt cleanup`), the CLI commands for everything on the dashboard, and the effective configuration with credentials masked.

## Refreshing

| What | When |
| --- | --- |
| jobs, overview figures, an open job's output | every 2 to 3 seconds |
| provider offers, prices and credits | every minute, or when you press refresh (or `r`) |

Offers and credits can call provider APIs, so the server asks each provider at most once a minute. A provider that takes more than 45 seconds is reported as not answering, so it can't hold up the page. Polling pauses while the tab is hidden.

## Keyboard

| Key | |
| --- | --- |
| `/` | search jobs |
| `r` | refresh from providers |
| `g` then `o`, `j`, `m`, `p`, `v`, `s` | go to Overview, Jobs, Spend, Prices, Volumes, Settings |
| `Esc` | close the job drawer |

## Links and theme

- `#/jobs/<job id>` opens that job's details. The URL the command prints also accepts `&job=<job id>` or `&page=<page>` after the token.
- The page follows your system's light or dark theme. The moon button switches it.

## Security

The dashboard can cancel jobs, so it's locked to you:

- The server listens on `127.0.0.1` only.
- Every API request must carry a random token. The token is part of the URL the command prints and opens. It sits after `#`, so it never reaches server logs or `Referer` headers.
- Requests whose `Host` header isn't the server itself are refused. This blocks DNS-rebinding attacks, so other web pages open in your browser can't read or cancel your jobs.

Don't pass `--host 0.0.0.0` unless you trust every machine that can reach yours: anyone with the URL can see and cancel your jobs.
