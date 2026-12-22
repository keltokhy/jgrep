"""`--pack N`: judge N records per call, then ask again, alone, about any the call left in doubt.

Records packed into one call are read in each other's company, which moves an answer the model was unsure
of and leaves a sure one where it was (bench/pack.py measures both). So a packed probability decides only
when it is clearly on one side of the threshold. The others are asked again exactly as jgrep asks without
--pack, through the same cache, and that answer decides.
"""

from __future__ import annotations

import asyncio
import math
import queue
import threading
import time

from jevkit_runtime import JevBudgetExceeded, JevError, Noul, RequestExhausted

DOUBT = 3.0    # log-odds either side of the threshold; at -p 0.5, packed answers from 0.05 to 0.95
LINGER = 0.2   # seconds a window waits for more records, so that `tail -f` is not held back
ASKED_AGAIN = 0.35  # the share of records --estimate expects to be asked again; bench/pack.py measures it
_END = object()


def packed_question(description: str) -> Noul:
    return Noul(f'The text in `{{slot}}` fits this description: "{description}"')


def _log_odds(p: float) -> float:
    p = min(max(p, 0.001), 0.999)
    return math.log(p / (1 - p))


def in_doubt(p: float, threshold: float) -> bool:
    """Whether a packed answer is too near the threshold to decide. Every answer passes a threshold of 0."""
    return threshold > 0 and abs(_log_odds(p) - _log_odds(threshold)) <= DOUBT + 1e-9


def windows(stream, n: int, linger: float = LINGER):
    """Group a stream into lists of up to `n`, giving up on filling one `linger` seconds after its first
    item. The stream is read on a thread of its own, so that a quiet pipe cannot hold a window open."""
    inbox: queue.Queue = queue.Queue(maxsize=2 * n)
    closed = threading.Event()

    def put(item) -> bool:
        while not closed.is_set():
            try:
                inbox.put(item, timeout=0.1)
                return True
            except queue.Full:
                pass
        return False

    def pump() -> None:
        last = (_END, None)
        try:
            for item in stream:
                if not put((None, item)):
                    break
        except Exception as error:  # raised again in the caller's thread, after what was read before it
            last = (_END, error)
        finally:
            if close := getattr(stream, "close", None):
                close()
            put(last)

    threading.Thread(target=pump, daemon=True).start()
    try:
        while True:
            window, deadline = [], None
            mark, item = None, None
            while len(window) < n:
                try:
                    wait = None if deadline is None else max(0.0, deadline - time.monotonic())
                    mark, item = inbox.get(timeout=wait)
                except queue.Empty:
                    break
                if mark is _END:
                    break
                window.append(item)
                deadline = deadline or time.monotonic() + linger
            if window:
                yield window
            if mark is _END:
                if item is not None:
                    raise item
                return
    finally:
        closed.set()


async def judge_window(jev, items: dict, plain: dict, packed: dict, args) -> tuple[dict, int]:
    """Each item's probabilities, or the error that stands in for them, and how many were asked again alone.

    `items` are the texts by id. A window that was judged without --pack before is served from those
    answers. Otherwise it is always packed whole: leaving out the records already known would change the
    company the rest are read in, and so miss their cached answers on every rerun.
    """
    async def alone(item):
        try:
            answers = await jev.ask(items[item], plain)
            return [q.value(answers[qid]) for qid, q in plain.items()]
        except (JevError, JevBudgetExceeded) as error:
            return error

    async def again(some):
        return dict(zip(some, await asyncio.gather(*map(alone, some)), strict=True))

    if len(items) < 2 or all(jev.plan(state, plain).complete for state in items.values()):
        return await again(list(items)), 0
    answers = await jev.ask_packed(items, packed, max_items=args.pack)
    decided, doubtful = {}, []
    for item in items:
        if (error := answers.errors.get(item)) is not None:
            # One bad record fails the call it shares, so each is tried alone. An outage or a spent budget
            # would only fail again.
            if isinstance(error, (RequestExhausted, JevBudgetExceeded)):
                decided[item] = error
            else:
                doubtful.append(item)
            continue
        ps = [q.value(answers[item][qid]) for qid, q in packed.items()]
        if in_doubt(min(ps) if args.all else max(ps), args.threshold):
            doubtful.append(item)
        else:
            decided[item] = ps
    return decided | await again(doubtful), len(doubtful)
