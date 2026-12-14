"""Running commands on a machine over the system's ``ssh``: used by the ssh and thunder providers."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from neocompute.errors import ConfigError

_PASSWORD_VAR = "NEOCOMPUTE_SSH_ASKPASS_VALUE"


@dataclass(frozen=True)
class SshTarget:
    host: str
    user: str | None = None
    port: int | None = None
    password: str | None = None
    key_file: str | None = None

    @classmethod
    def parse(cls, values: dict[str, str]) -> SshTarget:
        host, user, port = values["host"].strip(), values.get("user"), values.get("port")
        if "@" in host:
            given, _, host = host.rpartition("@")
            user = user or given
        if host.count(":") == 1:  # host:port (not an IPv6 address)
            host, _, given_port = host.partition(":")
            port = port or given_port
        try:
            port_number = int(port) if port else None
        except ValueError:
            raise ConfigError(f"SSH port must be a number, not {port!r}") from None
        return cls(host, user or None, port_number, values.get("password"), values.get("key_file"))

    @property
    def label(self) -> str:
        return f"{self.user + '@' if self.user else ''}{self.host}{f':{self.port}' if self.port else ''}"


class SshRunner(Protocol):
    def __call__(self, command: str, input: bytes | None = None, timeout: float = 60) -> tuple[int, bytes, str]:
        """Run ``command`` on the machine; returns exit code, stdout and stderr (255: ssh itself failed)."""
        ...


def _control_dir() -> Path | None:
    """A short directory for connection sockets (socket paths are limited to about 100 bytes)."""
    if os.name == "nt":
        return None
    base = Path("/tmp") if Path("/tmp").is_dir() else Path(os.environ.get("TMPDIR", "/tmp"))
    path = base / f"ncpt-ssh-{os.getuid()}"
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError:
        return None
    return path


def make_ssh_runner(
    target: SshTarget,
    askpass: Path,
    ssh_binary: str = "ssh",
    ssh_options: tuple[str, ...] = (),
    multiplex: bool = True,
) -> SshRunner:
    argv = [ssh_binary, "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=30"]
    env = dict(os.environ)
    if target.password:
        _write_askpass(askpass)
        argv += ["-o", "NumberOfPasswordPrompts=1"]
        env.update(SSH_ASKPASS=str(askpass), SSH_ASKPASS_REQUIRE="force", DISPLAY=env.get("DISPLAY", ":0"))
        env[_PASSWORD_VAR] = target.password
    else:
        argv += ["-o", "BatchMode=yes"]  # never stop to ask for anything
    control = _control_dir() if multiplex else None
    if control is not None:
        argv += ["-o", "ControlMaster=auto", "-o", f"ControlPath={control}/%C", "-o", "ControlPersist=120"]
    if target.key_file:
        argv += ["-i", str(Path(target.key_file).expanduser()), "-o", "IdentitiesOnly=yes"]
    if target.port:
        argv += ["-p", str(target.port)]
    if target.user:
        argv += ["-l", target.user]
    for option in ssh_options:
        argv += ["-o", option]
    argv += ["--", target.host]

    def run(command: str, input: bytes | None = None, timeout: float = 60) -> tuple[int, bytes, str]:
        try:
            proc = subprocess.run(
                [*argv, command],
                input=input if input is not None else b"",
                capture_output=True,
                timeout=timeout,
                env=env,
                **({"start_new_session": True} if os.name != "nt" else {}),  # no terminal: askpass is used
            )
        except subprocess.TimeoutExpired:
            return 255, b"", "ssh timed out"
        except OSError as exc:
            return 255, b"", f"could not run ssh: {exc}"
        return proc.returncode, proc.stdout, proc.stderr.decode(errors="replace")

    return run


def _write_askpass(path: Path) -> None:
    """A script that prints the password from the environment; it holds no secret itself."""
    script = f'#!/bin/sh\nprintf \'%s\\n\' "${_PASSWORD_VAR}"\n'
    if path.exists() and path.read_text(encoding="utf-8") == script:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script, encoding="utf-8")
    os.chmod(path, 0o700)
