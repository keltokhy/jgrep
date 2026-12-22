"""Offline cost preview: the runtime's plan for each record, read from the cache without changing it."""

from __future__ import annotations

import json
import math
import sqlite3

from jevkit_runtime import AnswerStore, Budget, Client, Settings, estimate_tokens, request_body, resolve

from .cli import asked_for
from .core import PROVIDERS
from .diff_context import describe, summary, tally
from .pack import ASKED_AGAIN, packed_question


def preview_client(args) -> Client:
    """The client a run would use, without needing its key, over a read-only cache: a preview costs nothing."""
    settings = Settings.from_env()
    backend = resolve(PROVIDERS, args.api, model=args.model, require_key=False, settings=settings)
    store = None if args.no_cache else AnswerStore(settings=settings, read_only=True)
    return Client(backend, store=store)


def estimate(stream, args, questions, make_state, function_questions, budget: Budget, descriptions=()):
    client = preview_client(args)
    backend = client.backend
    seen = sqlite3.connect("")  # keys already counted, on a temporary disk database: bounded Python memory
    seen.execute("CREATE TABLE seen (key TEXT PRIMARY KEY) WITHOUT ROWID")
    result = {"schema_version": 1, "operation": "estimate", "api": backend.name, "model": backend.model,
              "records": 0, "blank_records": 0, "cached_records": 0, "duplicate_records": 0,
              "estimated_calls": 0, "call_upper_bound": 0, "estimated_input_tokens": 0,
              "input_bytes_plus_overhead": 0, "truncated_records": 0, "errors": [],
              "price_per_million_input_tokens_usd": backend.price_per_mtok,
              "notes": ["No API calls. Reads input to EOF; do not use with an endless stream.",
                        "Estimates assume successful calls and cache reuse; retries and concurrent misses can cost more.",
                        "Token estimate: UTF-8 request bytes / 4 plus 270 per request, plus each image's estimated tokens. Byte estimate adds 1024 overhead.",
                        "Both use the configured input-token list price, not a provider quote or billing cap.",
                        "Scans all records regardless of -p, -q, -l, -m or the dollar budget."]}
    contexts: dict = {}
    packed = {f"d{i}": packed_question(d) for i, d in enumerate(descriptions)}
    window: list = []  # the texts of a --pack window being filled

    def add(calls: float, body: dict) -> None:
        result["estimated_calls"] += calls
        result["estimated_input_tokens"] += calls * estimate_tokens(body)
        result["input_bytes_plus_overhead"] += calls * (len(json.dumps(body, ensure_ascii=False).encode()) + 1024)

    def close_window() -> None:
        """Count a window as a run would ask it: whole, plus the share expected to be asked again alone."""
        texts, window[:] = dict(enumerate(window)), []
        alone = [client.plan(text, questions) for text in texts.values()]
        if all(plan.complete for plan in alone):
            result["cached_records"] += len(alone)
            return
        result["call_upper_bound"] += sum(not plan.complete for plan in alone)
        if len(texts) < 2:
            add(1, alone[0].request)
            return
        plan = client.plan_packed({str(i): text for i, text in texts.items()}, packed, max_items=args.pack)
        result["call_upper_bound"] += len(plan.calls)
        if not plan.calls:  # judged before, and what was in doubt then is in the cache too
            result["cached_records"] += len(texts)
            return
        for call in plan.calls:
            add(1, call.plan.request)
        for single in alone:
            if not single.complete:
                add(ASKED_AGAIN, single.request)

    try:
        for rec in stream:
            if isinstance(rec, str):
                result["errors"].append(rec)
                continue
            result["records"] += 1
            tally(contexts, rec)
            if not rec.text.strip():
                result["blank_records"] += 1
                continue
            if not (args.chunks or args.diff or args.functions) and any(
                    len(t) > args.max_chars for t in (rec.text, *rec.before, *rec.after)):
                result["truncated_records"] += 1
            if args.pack and not rec.image:
                window.append(make_state(rec, args))
                if len(window) == args.pack:
                    close_window()
                continue
            # The enclosing function, or the picture, is part of the request, so it is part of the price.
            asked = asked_for(rec, questions, function_questions)
            plan = client.plan(make_state(rec, args), asked)
            if plan.complete:
                result["cached_records"] += 1
                continue
            result["call_upper_bound"] += 1
            # Without the cache a repeated record is asked again; with it, once.
            fresh = {qid: q for qid, q in plan.misses.items()
                     if seen.execute("INSERT OR IGNORE INTO seen VALUES (?)", (plan.keys[qid],)).rowcount
                     or args.no_cache}
            if not fresh:
                result["duplicate_records"] += 1
                continue
            result["estimated_calls"] += 1
            body = request_body(backend.model, plan.state, fresh)
            result["estimated_input_tokens"] += estimate_tokens(body)
            result["input_bytes_plus_overhead"] += len(json.dumps(body, ensure_ascii=False).encode()) + 1024
        if window:
            close_window()
        if args.pack:
            for name in ("estimated_calls", "estimated_input_tokens", "input_bytes_plus_overhead"):
                result[name] = math.ceil(result[name] - 1e-6)
            result["notes"].append(f"--pack: assumes {ASKED_AGAIN:.0%} of records are asked again alone; "
                                   "the true share depends on how many are near the threshold.")
        if args.function_context:
            result["function_context"] = summary(contexts)
            result["notes"].append(f"The estimate includes {describe(contexts, always=True)}.")
        result["estimated_cost_usd"] = result["estimated_input_tokens"] * backend.price_per_mtok / 1e6
        result["byte_estimate_cost_usd"] = result["input_bytes_plus_overhead"] * backend.price_per_mtok / 1e6
        limit = None if math.isinf(budget.limit) else budget.limit
        result["budget_usd"] = limit
        result["estimate_exceeds_budget"] = limit is not None and result["estimated_cost_usd"] > limit
        return result
    finally:
        seen.close()
        if client.store is not None:
            client.store.close()
