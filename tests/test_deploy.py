"""Deploying apps, schedules, and the new command line: run file.py::fn, entrypoints, deploy, secrets."""

import textwrap
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

import neocompute as nc
from neocompute.admin import schedules
from neocompute.api.deploy import list_deployments, stop_app
from neocompute.cli import app as cli
from neocompute.errors import ConfigError, JobNotFoundError

runner = CliRunner()

app = nc.App("deployed")


@app.function()
def triple(x):
    return 3 * x


@app.function(schedule=nc.Period(minutes=5))
def nightly():
    return "ran"


@app.cls()
class Greeter:
    greeting: str = nc.parameter(default="hi")

    @nc.method()
    def greet(self, name):
        return f"{self.greeting} {name}"


def test_deploy_and_call_by_name():
    assert app.deploy() == ["Greeter", "nightly", "triple"]
    f = nc.Function.from_name("deployed", "triple")
    assert f.remote(5) == 15
    assert nc.Cls.from_name("deployed", "Greeter")(greeting="yo").greet.remote("you") == "yo you"
    assert [d["app"] for d in list_deployments()] == ["deployed"]
    with pytest.raises(JobNotFoundError, match="has no function 'nope'"):
        nc.Function.from_name("deployed", "nope")
    with pytest.raises(JobNotFoundError, match="No app"):
        nc.Function.from_name("missing", "x")
    stop_app("deployed")
    assert list_deployments() == []


def test_deploy_takes_only_named_secrets():
    other = nc.App("secretive")
    other.function(secrets=[nc.Secret.from_dict(K="v")])(lambda: 1)
    with pytest.raises(ConfigError, match="Secret.from_name"):
        other.deploy()


def test_schedules_run_when_due():
    app.deploy()
    deployed_at = datetime.fromisoformat(list_deployments()[0]["deployed_at"])
    (due,) = schedules.schedules()
    assert (due.app, due.function) == ("deployed", "nightly")
    assert due.next == deployed_at + timedelta(minutes=5)
    assert schedules.tick(deployed_at + timedelta(minutes=1)) == []
    later = deployed_at + timedelta(minutes=6)
    ((name, call_id),) = schedules.tick(later)
    assert name == "deployed.nightly"
    assert nc.FunctionCall.from_id(call_id).get() == "ran"
    assert schedules.tick(later + timedelta(seconds=30)) == []  # not twice
    assert schedules.schedules()[0].next == later + timedelta(minutes=5)


def test_cron_expressions():
    utc = timezone.utc
    start = datetime(2026, 12, 14, 10, 7, tzinfo=utc)  # a Monday
    assert nc.Cron("*/15 * * * *").next_after(start) == datetime(2026, 12, 14, 10, 15, tzinfo=utc)
    assert nc.Cron("0 6 * * *").next_after(start) == datetime(2026, 12, 15, 6, 0, tzinfo=utc)
    assert nc.Cron("30 9 * * sat").next_after(start) == datetime(2026, 12, 19, 9, 30, tzinfo=utc)
    assert nc.Cron("0 0 1 jan *").next_after(start) == datetime(2027, 1, 1, tzinfo=utc)
    assert nc.Cron("@hourly").next_after(start) == datetime(2026, 12, 14, 11, 0, tzinfo=utc)
    assert nc.Cron("0 9 * * *", timezone="America/New_York").next_after(start) == datetime(2026, 12, 14, 14, 0, tzinfo=utc)
    assert nc.Cron("0 0 13 * fri").next_after(start).day == 18  # day of month OR day of week, as cron
    for bad in ("* * *", "61 * * * *", "* * * * 9"):
        with pytest.raises(ValueError):
            nc.Cron(bad)
    with pytest.raises(ValueError):
        nc.Period(seconds=5)


def test_schedule_install_edits_the_crontab(monkeypatch):
    calls = []

    class Done:
        def __init__(self, stdout="", returncode=0):
            self.stdout, self.returncode = stdout, returncode

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("input")))
        return Done("0 * * * * other job\n") if cmd == ["crontab", "-l"] else Done()

    monkeypatch.setattr(schedules.subprocess, "run", fake_run)
    line = schedules.install_cron()
    written = calls[-1][1]
    assert "other job" in written and line in written and "schedule tick" in line


# The command line


def _write(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(textwrap.dedent(body))
    return path


def test_ncpt_run_calls_one_function_with_typed_options(tmp_path):
    path = _write(tmp_path, "cli_target.py", """
        import neocompute as nc
        app = nc.App("cli")

        @app.function()
        def scale(x: int, factor: float = 2.0, loud: bool = False):
            value = x * factor
            return f"{value}!" if loud else value

        if __name__ == "__main__":
            raise SystemExit("the main block must not run")
    """)
    result = runner.invoke(cli, ["run", f"{path}::scale", "--x", "4", "--loud"])
    assert result.exit_code == 0, result.output
    assert "'8.0!'" in result.output
    result = runner.invoke(cli, ["run", f"{path}::scale"])
    assert result.exit_code != 0


def test_ncpt_run_calls_an_unused_local_entrypoint(tmp_path):
    out = tmp_path / "out.txt"
    path = _write(tmp_path, "cli_entry.py", f"""
        import neocompute as nc
        app = nc.App("entry")

        @app.function()
        def double(x):
            return 2 * x

        @app.local_entrypoint()
        def main(n: int = 3):
            open({str(out)!r}, "w").write(str(double.remote(n)))
    """)
    result = runner.invoke(cli, ["run", str(path), "--n", "21"])
    assert result.exit_code == 0, result.output
    assert out.read_text() == "42"


def test_ncpt_deploy_and_secrets(tmp_path):
    path = _write(tmp_path, "cli_deploy.py", """
        import os
        import neocompute as nc
        app = nc.App("from-cli")

        @app.function(secrets=[nc.Secret.from_name("cli-secret")])
        def token():
            return os.environ["TOKEN"]
    """)
    assert runner.invoke(cli, ["secret", "create", "cli-secret", "TOKEN=abc"]).exit_code == 0
    listed = runner.invoke(cli, ["secret", "list"])
    assert "cli-secret" in listed.output and "abc" not in listed.output
    result = runner.invoke(cli, ["deploy", str(path)])
    assert result.exit_code == 0, result.output
    assert nc.Function.from_name("from-cli", "token").remote() == "abc"
    assert "from-cli" in runner.invoke(cli, ["apps"]).output
    assert runner.invoke(cli, ["apps", "stop", "from-cli"]).exit_code == 0
    assert runner.invoke(cli, ["secret", "delete", "cli-secret"]).exit_code == 0
