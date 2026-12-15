"""Reading a generator call's items as the job writes them (see ``neocompute.runtime.stream``)."""

from __future__ import annotations

import asyncio
import queue
import threading
from collections.abc import AsyncIterator, Iterator
from typing import Any

from neocompute._sync import _background_loop
from neocompute.config import get_config
from neocompute.engine.call import FunctionCall
from neocompute.engine.jobcontext import home_storage
from neocompute.runtime import serialization
from neocompute.runtime.stream import item_name, stream_prefix


async def stream_call(call: FunctionCall[Any]) -> AsyncIterator[Any]:
    """Yield the items of ``call`` in order, while it runs; raise its error if it fails."""
    config = get_config()
    home = home_storage(config)
    prefix = stream_prefix(call.call_id, call.attempt)
    seq = 0
    total: int | None = None
    done = asyncio.ensure_future(call.get_async())
    try:
        while True:
            try:
                data = await home.get(f"{prefix}/{item_name(seq)}")
            except FileNotFoundError:
                data = None
            if data is not None:
                yield serialization.loads(data)
                seq += 1
                continue
            if total is not None and seq >= total:
                break
            if done.done():
                result = done.result()  # raises the call's error
                total = int(result.get("stream_items", 0)) if isinstance(result, dict) else 0
                if seq >= total:
                    break
                continue
            await asyncio.wait({done}, timeout=min(config.poll_interval, 0.5))
    except BaseException:
        if not done.done():
            done.cancel()
            await call.cancel_async()
        raise
    finally:
        try:
            await home.delete_prefix(f"streams/{call.call_id}")
        except Exception:
            pass


_DONE = object()


def iterate_sync(agen: AsyncIterator[Any]) -> Iterator[Any]:
    """Iterate an async generator from blocking code, through the background loop."""
    items: queue.Queue[tuple[Any, Any]] = queue.Queue(maxsize=64)
    stop = threading.Event()

    async def pump() -> None:
        try:
            async for item in agen:
                while not stop.is_set():
                    try:
                        items.put_nowait((item, None))
                        break
                    except queue.Full:
                        await asyncio.sleep(0.05)
                if stop.is_set():
                    break
            items.put((_DONE, None))
        except BaseException as exc:
            items.put((_DONE, exc))
        finally:
            aclose = getattr(agen, "aclose", None)
            if aclose is not None:
                await aclose()

    future = asyncio.run_coroutine_threadsafe(pump(), _background_loop())
    try:
        while True:
            item, error = items.get()
            if item is _DONE:
                if error is not None:
                    raise error
                return
            yield item
    finally:
        stop.set()
        if not future.done():
            future.cancel()
