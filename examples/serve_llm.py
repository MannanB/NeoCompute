"""Serve an LLM behind an OpenAI-compatible URL for as long as you need it.

    python examples/serve_llm.py                                  # Qwen2.5-7B-Instruct on an L4, for up to an hour
    python examples/serve_llm.py --model Qwen/Qwen2.5-1.5B-Instruct --gpu T4
    python examples/serve_llm.py --provider runpod --hours 4

The job runs vLLM, opens a Cloudflare quick tunnel (a random https://….trycloudflare.com
address, no account needed), and puts the address in a volume. This script waits for it,
prints how to call the server, and lets you chat. Press Ctrl-C and the server is cancelled.
Every request needs the API key printed here, which is made fresh each run.

neocompute runs jobs, not endpoints: this is a job that serves until it's cancelled or its
timeout ends. There's no scaling to zero and nothing restarts it, so stop it when you're done
(``ncpt cancel <call id>``). For a server that's always up, use a provider's own endpoints.

Shows:

* picking the provider for one function (``provider=``), instead of whatever is cheapest:
  free-tier notebooks (Kaggle, Colab) aren't meant to host public servers;
* a writable volume as a way for a running job to hand something back (``commit()``)
  while this machine reads it (``Volume.ls``, ``Volume.download``);
* ``max_attempts=1``: no failover, because a restarted server would have a new address;
* following a running job's output with ``logs()``, and ``cancel()``.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import neocompute as nc

TUNNEL_PATTERN = r"https://[a-z0-9-]+\.trycloudflare\.com"
"""What cloudflared prints once the tunnel is up."""

app = nc.App("serve")
endpoints = nc.Volume("endpoints")


def make_server(gpu: str, hours: float, provider: str | None) -> nc.Function:
    image = nc.Image.python().pip_install("vllm>=0.8")

    @app.function(image=image, gpu=gpu, timeout=int(hours * 3600), provider=provider, max_attempts=1, volumes={"/endpoints": endpoints})
    def serve(model: str, api_key: str, max_len: int) -> None:
        import os
        import platform
        import re
        import shutil
        import subprocess
        import sys
        import threading
        import urllib.request

        call = nc.checkpoint.call_id()
        port = 8000
        # The key goes in the environment, not on the command line, where `ps` would show it.
        env = dict(os.environ, VLLM_API_KEY=api_key)
        server = subprocess.Popen(
            [sys.executable, "-m", "vllm.entrypoints.openai.api_server", "--model", model, "--served-model-name", "llm",
             "--host", "127.0.0.1", "--port", str(port), "--max-model-len", str(max_len)],
            env=env,
        )  # fmt: skip
        tunnel = None
        try:
            while True:  # vLLM downloads the weights and warms up first
                if server.poll() is not None:
                    raise RuntimeError(f"vLLM exited with code {server.returncode}; its output is above")
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5)
                    break
                except OSError:
                    time.sleep(5)

            binary = shutil.which("cloudflared")
            if binary is None:
                arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
                binary = "/tmp/cloudflared"
                urllib.request.urlretrieve(f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}", binary)
                os.chmod(binary, 0o755)
            tunnel = subprocess.Popen(
                [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )  # fmt: skip
            assert tunnel.stdout is not None
            for line in tunnel.stdout:
                found = re.search(TUNNEL_PATTERN, line)
                if found:
                    break
            else:
                raise RuntimeError("cloudflared stopped before it gave an address")
            stream = tunnel.stdout  # keep reading, or cloudflared blocks once the pipe is full
            threading.Thread(target=lambda: [print(line, end="") for line in stream], daemon=True).start()
            out = nc.resolve_path(f"/endpoints/{call}.json")
            out.write_text(json.dumps({"url": found.group(0), "model": model}))
            endpoints.commit()  # now the client can see it
            print(f"serving {model} at {found.group(0)}", flush=True)
            server.wait()  # until cancelled or timed out
            raise RuntimeError(f"vLLM exited with code {server.returncode}")
        finally:
            for process in (tunnel, server):
                if process is not None and process.poll() is None:
                    process.terminate()

    return serve


def ask(url: str, key: str, messages: list[dict], timeout: float = 120) -> str:
    request = urllib.request.Request(
        f"{url}/v1/chat/completions",
        data=json.dumps({"model": "llm", "messages": messages, "max_tokens": 512}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())["choices"][0]["message"]["content"]


def wait_for_address(call: nc.FunctionCall) -> dict:
    """Show the job's output until it has put its address in the volume."""
    shown = 0
    while True:
        status = call.status()
        if status.state.is_terminal:
            print(call.logs()[shown:])
            call.get()  # raises what went wrong
        if f"{call.call_id}.json" in endpoints.ls():
            with tempfile.TemporaryDirectory() as tmp:
                endpoints.download(tmp, path=f"{call.call_id}.json")
                return json.loads(Path(tmp, f"{call.call_id}.json").read_text())
        logs = call.logs()
        print(logs[shown:], end="", flush=True)
        shown = len(logs)
        time.sleep(5)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="Qwen/Qwen2.5-7B-Instruct")
    parser.add_argument("--gpu", default="L4", help="T4 works for models up to about 3B")
    parser.add_argument("--hours", type=float, default=1.0, help="the server stops after this long, whatever happens")
    parser.add_argument("--max-len", type=int, default=8192, help="longest prompt plus answer, in tokens")
    parser.add_argument("--provider", default="modal", help="where to run it; 'auto' lets neocompute pick")
    args = parser.parse_args()

    key = "sk-" + secrets.token_urlsafe(24)
    serve = make_server(args.gpu, args.hours, None if args.provider == "auto" else args.provider)
    call = serve.spawn(args.model, key, args.max_len)
    print(f"Starting {args.model} on {call.handle.provider} as {call.call_id} (Ctrl-C stops it)...")
    try:
        found = wait_for_address(call)
        url = found["url"]
        while True:  # a new tunnel's DNS name can take a few seconds to appear
            try:
                ask(url, key, [{"role": "user", "content": "Say hi."}], timeout=30)
                break
            except (urllib.error.URLError, TimeoutError):
                time.sleep(3)
        print(f"\nReady: {url}/v1   key: {key}   model: llm\n")
        print(f'curl {url}/v1/chat/completions -H "Authorization: Bearer {key}" -H "Content-Type: application/json" \\')
        print('  -d \'{"model": "llm", "messages": [{"role": "user", "content": "Hello"}]}\'')
        print(f'\nfrom openai import OpenAI; client = OpenAI(base_url="{url}/v1", api_key="{key}")\n')
        print("Chat below; Ctrl-D or Ctrl-C to stop the server.")
        messages: list[dict] = []
        while True:
            try:
                prompt = input("> ")
            except EOFError:
                break
            messages.append({"role": "user", "content": prompt})
            messages.append({"role": "assistant", "content": ask(url, key, messages)})
            print(messages[-1]["content"])
    except KeyboardInterrupt:
        pass
    finally:
        print("\nStopping the server...", file=sys.stderr)
        call.cancel()


if __name__ == "__main__":
    main()
