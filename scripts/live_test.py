#!/usr/bin/env python
"""Run the live provider tests against real accounts, one provider at a time, on request.

    python scripts/live_test.py                    # show which providers have credentials; runs nothing
    python scripts/live_test.py modal kaggle       # live-test these, if they have credentials
    python scripts/live_test.py all                # live-test every provider that has credentials
    python scripts/live_test.py thunder --paid     # also allow paid offers (asks first; spends money)
    python scripts/live_test.py all --dashboard    # record jobs in your real state and watch them in the dashboard
    python scripts/live_test.py modal -- -k round_trip   # anything after -- goes to pytest
    python scripts/live_test.py all --raw          # plain pytest output instead of the report

Credentials come from ``.env`` at the repository root (see ``.env.example``),
from your shell, and from each provider's own login files. A provider is run
only if its credentials are found; otherwise it is reported and skipped.
Without ``--paid``, ``free_only`` stays on, so a provider with no free room is
skipped rather than billed.

Providers run one after another. Each test's result is printed as it ends,
then a summary per provider; pytest's full output goes to ``.live-test.log``.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAID_ONLY = {"huggingface", "thunder", "gcp", "colab"}  # no free tier without extra options
LOG = ROOT / ".live-test.log"

# What each live test checks, in plain words (tests/integration/test_live.py).
TESTS = {
    "test_gpu_round_trip": "GPU: runs on the cheapest GPU and sees it",
    "test_round_trip": "CPU: runs a function, result comes back",
    "test_contract": "contract: result, logs, errors, home volume + checkpoint, cancel",
    "test_application_error": "CPU: an exception comes back as itself",
    "test_volume_and_checkpoint": "writable volume and checkpoint",
    "test_source_volume": "source volume built, then reused",
}
_LINE = re.compile(r"::(\w+)\[([^\]]+)\] (PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)")
_MARK = {"passed": "✓", "failed": "✗", "error": "✗", "skipped": "–"}


def load_env(path: Path) -> list[str]:
    """Set ``KEY=VALUE`` lines from ``path`` that the shell has not set already. Empty values are ignored."""
    loaded = []
    if not path.exists():
        return loaded
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if value and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def provider_options() -> dict:
    path = os.environ.get("NEOCOMPUTE_INTEGRATION_CONFIG")
    if not path:
        return {}
    resolved = Path(path).expanduser()
    if not resolved.is_absolute():
        resolved = ROOT / resolved
    os.environ["NEOCOMPUTE_INTEGRATION_CONFIG"] = str(resolved)  # the tests read it as given
    return tomllib.loads(resolved.read_text(encoding="utf-8")).get("providers", {})


def check(name: str) -> tuple[bool, str]:
    """Whether ``name`` can run here, and where its credentials are or why it cannot."""
    from neocompute.credentials import logged_in
    from neocompute.providers import provider_availability

    reason = provider_availability(name)
    if reason:
        return False, reason
    if name == "colab" and os.environ.get("NEOCOMPUTE_COLAB_SIGNED_IN") != "1":
        return False, "Colab sign-in not confirmed (run `colab usage`, then set NEOCOMPUTE_COLAB_SIGNED_IN=1)"
    detail = logged_in(name) or "found"
    if name == "modal" and not os.environ.get("MODAL_TOKEN_ID"):
        detail += f" (profile {os.environ.get('MODAL_PROFILE') or 'active one'})"
    return True, detail


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("providers", nargs="*", help="provider names, or 'all'; none: only show status")
    parser.add_argument("--paid", action="store_true", help="turn free_only off: paid offers may be used and billed")
    parser.add_argument("--yes", action="store_true", help="do not ask before a --paid run")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument(
        "--dashboard",
        action="store_true",
        help="record jobs in your real state dir, keep them, and serve the dashboard (with .env credentials) until Ctrl-C",
    )
    parser.add_argument("--port", type=int, default=8765, help="dashboard port")
    parser.add_argument("--raw", action="store_true", help="show pytest's own output instead of the report")
    argv = sys.argv[1:]
    extra: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1 :]
    args = parser.parse_args(argv)

    loaded = load_env(args.env_file)
    sys.path.insert(0, str(ROOT))
    import neocompute as nc
    from neocompute.config import get_config, reset_config

    real_env = dict(os.environ)  # for the dashboard: your own config file, plus .env
    real_state_dir = get_config().state_dir
    reset_config()
    # Check availability the way the tests see it: not the user's own config file.
    os.environ["NEOCOMPUTE_CONFIG"] = str(Path(tempfile.gettempdir()) / "neocompute-live-no-config.toml")
    from neocompute.providers import available_providers

    options = provider_options()
    nc.configure(providers=options)

    known = available_providers()
    if args.providers == ["all"]:
        wanted = known
    else:
        unknown = [p for p in args.providers if p not in known]
        if unknown:
            parser.error(f"unknown provider(s): {', '.join(unknown)}; expected: all, {', '.join(known)}")
        wanted = args.providers

    print(f"env file: {args.env_file if args.env_file.exists() else f'{args.env_file} (not found)'}"
          f"{f' ({len(loaded)} values)' if loaded else ''}")
    print(f"storage:  {os.environ.get('NEOCOMPUTE_INTEGRATION_STORAGE') or '(none: every provider but local skips)'}")
    status = {name: check(name) for name in known}
    for name in known:
        ok, detail = status[name]
        tag = "ready  " if ok else "skip   "
        paid = "  [paid]" if name in PAID_ONLY else ""
        print(f"  {tag} {name:<12} {detail}{paid}")

    if not wanted:
        print("\nNothing run. Name providers (or 'all') to live-test them.")
        return 0

    run = [p for p in wanted if status[p][0]]
    for p in wanted:
        if not status[p][0]:
            print(f"skipping {p}: {status[p][1]}")
    if not run:
        print("No requested provider has credentials; nothing run.")
        return 0

    if args.paid and not args.yes:
        answer = input(f"--paid may bill real money on: {', '.join(run)}. Continue? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 1
    elif not args.paid and any(p in PAID_ONLY for p in run):
        print("note: free_only is on, so paid-only providers skip unless their options give free credit (use --paid to allow billing)")

    env = dict(os.environ, NEOCOMPUTE_INTEGRATION="1", NEOCOMPUTE_INTEGRATION_PROVIDERS=",".join(run))
    env.pop("NEOCOMPUTE_CONFIG")  # the test suite sets its own
    if args.paid:
        env["NEOCOMPUTE_INTEGRATION_PAID"] = "1"
    dashboard = None
    if args.dashboard:
        env["NEOCOMPUTE_INTEGRATION_STATE_DIR"] = str(real_state_dir)
        env["NEOCOMPUTE_INTEGRATION_KEEP"] = "1"
        dashboard = start_dashboard(real_env, args.port)
        print(f"jobs are recorded in {real_state_dir} and kept (remove them later with `ncpt cleanup`)")
    print(f"\nLive-testing {len(run)} provider(s): {', '.join(run)}. Each one runs:")
    for description in TESTS.values():
        print(f"  · {description}")
    print("Remote providers take minutes each (queueing, installing packages).")
    print(f"Full pytest output: {LOG.relative_to(ROOT)}", flush=True)
    try:
        code = run_pytest(run, env, extra) if not args.raw else subprocess.call(
            [sys.executable, "-m", "pytest", str(ROOT / "tests" / "integration"), "-v", "-rs", *extra], cwd=ROOT, env=env
        )
        if dashboard is not None and dashboard.poll() is None:
            print("\nTests done. The dashboard is still running; press Ctrl-C to stop it.", flush=True)
            dashboard.wait()
    except KeyboardInterrupt:
        code = 130
    finally:
        if dashboard is not None and dashboard.poll() is None:
            dashboard.terminate()
            dashboard.wait()
    return code


def run_pytest(providers: list[str], env: dict[str, str], extra: list[str]) -> int:
    """Run the live tests one provider at a time, printing a line per test and a summary."""
    LOG.write_text("", encoding="utf-8")
    results: dict[str, list[dict[str, str | float]]] = {}
    failed = False
    with tempfile.TemporaryDirectory() as tmp:
        for i, name in enumerate(providers, 1):
            print(f"\n[{i}/{len(providers)}] {name}", flush=True)
            report = Path(tmp) / f"{name}.xml"
            cmd = [
                sys.executable, "-m", "pytest", str(ROOT / "tests" / "integration"), "-v", "-rs",
                f"--junitxml={report}", "-o", "junit_logging=all", "-p", "no:cacheprovider", *extra,
            ]  # fmt: skip
            started = time.monotonic()
            with open(LOG, "a", encoding="utf-8") as log:
                log.write(f"\n===== {name} =====\n")
                proc = subprocess.Popen(
                    cmd, cwd=ROOT, env=dict(env, NEOCOMPUTE_INTEGRATION_PROVIDERS=name),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                )  # fmt: skip
                assert proc.stdout is not None
                for line in proc.stdout:
                    log.write(line)
                    match = _LINE.search(line)
                    if match:
                        test, outcome = match.group(1), match.group(3).lower()
                        print(f"  {_MARK.get(outcome, '?')} {TESTS.get(test, test)}: {outcome}", flush=True)
                proc.wait()
            results[name] = _read_report(report)
            failed |= proc.returncode not in (0, 5)  # 5: no tests collected
            if not results[name] and proc.returncode not in (0, 5):
                results[name] = [{"test": "pytest", "outcome": "error", "time": 0.0,
                                  "detail": f"pytest exited with {proc.returncode}; see {LOG.name}"}]  # fmt: skip
            print(f"  ({_duration(time.monotonic() - started)})", flush=True)
    _print_summary(results)
    return 1 if failed else 0


def _read_report(path: Path) -> list[dict[str, str | float]]:
    if not path.exists():
        return []
    rows: list[dict[str, str | float]] = []
    for case in ET.parse(path).getroot().iter("testcase"):
        test = case.get("name", "").split("[")[0]
        row: dict[str, str | float] = {"test": test, "outcome": "passed", "time": float(case.get("time") or 0), "detail": ""}
        for tag in ("failure", "error", "skipped"):
            node = case.find(tag)
            if node is not None:
                row["outcome"] = "failed" if tag == "failure" else tag
                row["detail"] = _short(node.get("message") or node.text or "")
                break
        out = "".join((n.text or "") for n in case.iter("system-out"))
        gpu = re.search(r"cheapest GPU on [^:]+: (.+)", out)
        if gpu and row["outcome"] != "skipped":
            row["detail"] = (str(row["detail"]) + " · " if row["detail"] else "") + "on " + gpu.group(1).strip()
        rows.append(row)
    return rows


def _short(message: str) -> str:
    """The first meaningful line or two of a skip or failure message."""
    message = re.sub(r"^Skipped: ", "", message.strip())
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    text = lines[0] if lines else ""
    if text.endswith(":") and len(lines) > 1:  # "has no free offer now:" -> say why
        text += " " + lines[1]
    return text if len(text) <= 160 else text[:157] + "..."


def _duration(seconds: float) -> str:
    return f"{seconds:.0f}s" if seconds < 90 else f"{seconds // 60:.0f}m {seconds % 60:02.0f}s"


def _print_summary(results: dict[str, list[dict[str, str | float]]]) -> None:
    print("\n" + "=" * 72 + "\nSummary\n" + "=" * 72)
    totals = {"passed": 0, "failed": 0, "skipped": 0, "error": 0}
    order = list(TESTS)
    for name, rows in results.items():
        counts = {k: sum(r["outcome"] == k for r in rows) for k in totals}
        for k, v in counts.items():
            totals[k] += v
        head = ", ".join(f"{v} {k}" for k, v in counts.items() if v) or "no tests ran"
        print(f"\n{name}: {head}")
        previous = None
        for row in sorted(rows, key=lambda r: order.index(r["test"]) if r["test"] in order else len(order)):
            label = TESTS.get(str(row["test"]), str(row["test"]))
            when = _duration(float(row["time"])) if row["outcome"] != "skipped" else ""
            detail = "  (same reason)" if row["detail"] and row["detail"] == previous else f"  {row['detail']}" if row["detail"] else ""
            previous = row["detail"]
            print(f"  {_MARK.get(str(row['outcome']), '?')} {label:<44} {when:>7}{detail}")
    print("\n" + ", ".join(f"{v} {k}" for k, v in totals.items() if v) + f". Full output: {LOG.relative_to(ROOT)}")
    if totals["skipped"]:
        print("Skipped tests are not failures: the provider had no credentials, free room, GPU or storage for them.")


def start_dashboard(env: dict[str, str], port: int) -> subprocess.Popen | None:
    """``ncpt dashboard`` in the background, with the .env credentials so every provider's quotas show."""
    proc = subprocess.Popen([sys.executable, "-m", "neocompute", "dashboard", "--port", str(port)], cwd=ROOT, env=env)
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        return proc  # still serving
    print(f"dashboard did not start (port {port} in use? try --port 0); tests run anyway")
    return None


if __name__ == "__main__":
    sys.exit(main())
