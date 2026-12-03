"""Run with: python examples/hello.py"""

import os

import neocompute as nc

app = nc.App("hello")


@app.function(cpu=1, timeout=60)
def square(x: int) -> int:
    print(f"squaring {x} in pid {os.getpid()}")
    return x * x


if __name__ == "__main__":
    print("remote:", square.remote(4))
    call = square.spawn(5)
    print("spawned", call.job_id, "->", call.get())
    print("map:", square.map(range(8)))
