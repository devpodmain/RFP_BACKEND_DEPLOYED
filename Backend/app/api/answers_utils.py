# app/api/answers_utils.py
import asyncio, time
from typing import List, Dict, Any, Callable, Awaitable

# Tweak these defaults or override per-call from your endpoint
SAFE_RPM_DEFAULT = 20          # safe requests per minute (provider-specific)
PARALLELISM_DEFAULT = 3        # concurrent in-flight requests (still globally paced)
POST_BATCH_PAUSE_SEC_DEFAULT = 0.0

class RateLimiter:
    """
    Simple async rate limiter: spaces calls so we never exceed SAFE_RPM.
    """
    def __init__(self, rpm: int):
        self.interval = 60.0 / max(1, rpm)
        self._lock = asyncio.Lock()
        self._next_ok_time = 0.0  # monotonic time

    async def acquire(self):
        async with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next_ok_time - now)
            if wait > 0:
                await asyncio.sleep(wait)
            self._next_ok_time = max(now, self._next_ok_time) + self.interval

async def _answer_one(item: Dict[str, Any],
                      limiter: RateLimiter,
                      llm_fn: Callable[[str], Awaitable[str]]) -> Dict[str, Any]:
    """
    item MUST contain a 'prompt' key.
    Returns original item + {'answer': <text>, 'status': 'ok'|'failed', 'error': str?}.
    """
    await limiter.acquire()
    try:
        ans = await llm_fn(item["prompt"])
        return {**item, "answer": ans, "status": "ok"}
    except Exception as e:
        # We don't retry here — the limiter avoids 429s proactively.
        return {**item, "status": "failed", "error": str(e)}

async def generate_answers_safely(
    items_with_prompt: List[Dict[str, Any]],
    safe_rpm: int = SAFE_RPM_DEFAULT,
    parallelism: int = PARALLELISM_DEFAULT,
    post_batch_pause_sec: float = POST_BATCH_PAUSE_SEC_DEFAULT,
    llm_fn: Callable[[str], Awaitable[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Generic paced runner.
    - items_with_prompt: list of dicts, each must include 'prompt'. Any extra keys are preserved.
    - llm_fn: coroutine that accepts (prompt: str) -> str (LLM answer text)
    """
    if llm_fn is None:
        raise ValueError("llm_fn is required")

    limiter = RateLimiter(safe_rpm)
    results: List[Dict[str, Any]] = []
    q_iter = iter(items_with_prompt)
    in_flight: List[asyncio.Task] = []

    async def push_next():
        try:
            item = next(q_iter)
        except StopIteration:
            return False
        in_flight.append(asyncio.create_task(_answer_one(item, limiter, llm_fn)))
        return True

    # Prime the pipeline
    for _ in range(min(parallelism, len(items_with_prompt))):
        if not await push_next():
            break

    # Drain
    while in_flight:
        done, pending = await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            results.append(t.result())
        in_flight = list(pending)

        # Keep pipeline full
        while len(in_flight) < parallelism:
            pushed = await push_next()
            if not pushed:
                break

        if post_batch_pause_sec > 0:
            await asyncio.sleep(post_batch_pause_sec)

    return results
