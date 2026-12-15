"""Items of a generator call, sent through the home as they are made. Standard library and fsspec only.

Layout: ``streams/<call_id>/<attempt>/<seq>.pkl`` (seq zero-padded, from 0).
The call's own result is ``{"stream_items": n}`` once the generator is used up.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from neocompute.runtime import serialization

SEQ_WIDTH = 9


def stream_prefix(call_id: str, attempt: int) -> str:
    return f"streams/{call_id}/{attempt}"


def item_name(seq: int) -> str:
    return f"{seq:0{SEQ_WIDTH}d}.pkl"


def publish(gen: Any, ctx: Any) -> dict[str, int]:
    """Run ``gen`` to the end, writing each item as it comes."""
    if ctx is None:
        raise RuntimeError("remote_gen needs a job context (a home to send items through)")
    fs, root = ctx.home()
    base = f"{root.rstrip('/')}/{stream_prefix(ctx.call_id, ctx.attempt)}"
    count = 0
    if inspect.isasyncgen(gen):
        loop = asyncio.new_event_loop()
        try:
            while True:
                try:
                    item = loop.run_until_complete(gen.__anext__())
                except StopAsyncIteration:
                    break
                fs.pipe_file(f"{base}/{item_name(count)}", serialization.dumps(item))
                count += 1
        finally:
            loop.close()
    else:
        for item in gen:
            fs.pipe_file(f"{base}/{item_name(count)}", serialization.dumps(item))
            count += 1
    return {"stream_items": count}
