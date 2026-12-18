"""Invoke async or blocking driver methods without releasing a live device call."""
import asyncio
import inspect


async def invoke(action, *args):
    if inspect.iscoroutinefunction(action):
        return await action(*args)

    # Cancelling to_thread does not stop the vendor call. Hold the caller's
    # permit until the worker returns, even if shutdown cancels us again.
    worker = asyncio.create_task(asyncio.to_thread(action, *args))
    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled() and worker.exception() is None:
            result = worker.result()
            if inspect.iscoroutine(result):
                result.close()
        raise
    return await result if inspect.isawaitable(result) else result
