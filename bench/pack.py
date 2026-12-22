"""Does `--pack` reach the decisions jgrep makes one record at a time, and what does it save?

    uv run python bench/accuracy.py prepare     # once: the public spam and news texts
    uv run python bench/pack.py                 # live; about fifteen cents and three minutes

Runs the installed `jgrep` uncached on hand-written clear lines, hand-written borderline lines, and samples
of SMS messages and news. `flips` are records
decided differently from the run without --pack. The run without --pack is repeated, because its own answers
near the threshold move a little too: `repeat` is how many decisions that alone changes.
Results land in bench/out/pack.json.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import borderline
import corpus

OUT = Path(__file__).parent / "out"


def sample(name: str, n: int, seed: int) -> list[str]:
    return random.Random(seed).sample((OUT / f"{name}.txt").read_text().splitlines(), n)


def sets(seed: int) -> list[tuple[str, list[str], list[str]]]:
    hard = list(borderline.LINES)
    random.Random(seed).shuffle(hard)  # neighbours in the file are near the same description
    spam, news = sample("spam", 1000, seed), sample("news", 1000, seed)
    return [("clear", [line for line, *_ in corpus.LINES], corpus.DESCRIPTIONS),
             ("borderline", hard, borderline.DESCRIPTIONS),
             ("spam", spam, ["an unsolicited spam, scam or marketing text message"]),
             ("sms plans", spam, ["the writer is making plans to meet someone"]),
             ("sms money", spam, ["mentions money or a price"]),
             ("news", news, ["news about business, markets or the economy"]),
             ("news people", news, ["mainly about one named person"]),
             ("news sports", news, ["news about sports"]),
             ("news bad", news, ["reports bad news"])]


def number(text: str) -> int:
    return int(text.replace(",", ""))


def run(path: str, description: str, *flags: str) -> tuple[set[int], dict]:
    """The line numbers that matched, and what the run took."""
    t0 = time.perf_counter()
    done = subprocess.run(["jgrep", "-n", "--no-cache", "--stats", *flags, description, path],
                          capture_output=True, text=True)
    seconds = time.perf_counter() - t0
    stats = re.search(r"([\d,]+) calls.*?([\d,]+) tokens", done.stderr)
    if done.returncode == 2 or not stats:
        sys.exit(f"jgrep failed: {done.stderr[-400:]}")
    again = re.search(r"([\d,]+) asked again", done.stderr)
    return {int(line.split(":", 1)[0]) for line in done.stdout.splitlines()}, {
        "seconds": round(seconds, 2), "calls": number(stats[1]), "tokens": number(stats[2]),
        "again": number(again[1]) if again else 0}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pack", type=int, nargs="+", default=[16], help="window sizes to try (default 16)")
    ap.add_argument("-p", type=float, default=0.5, help="threshold (default 0.5)")
    ap.add_argument("--seed", type=int, default=8)
    args = ap.parse_args()
    rows = []
    for name, lines, descriptions in sets(args.seed):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8") as f:
            f.write("".join(line + "\n" for line in lines))
            f.flush()
            alone: dict[str, set[int]] = {}  # the first run's matches, which the others are compared with
            configs = {"alone": [], "repeat": [], **{n: ["--pack", str(n)] for n in args.pack}}
            for config, flags in configs.items():
                total = {"seconds": 0.0, "calls": 0, "tokens": 0, "again": 0}
                flips = matched = 0
                for d in descriptions:
                    found, took = run(f.name, d, "-p", str(args.p), *flags)
                    flips += len(found ^ alone.setdefault(d, found))
                    matched += len(found)
                    total = {k: round(total[k] + took[k], 2) for k in total}
                row = {"set": name, "run": config, "p": args.p, "decisions": len(lines) * len(descriptions),
                       "matched": matched, "flips": flips, **total}
                rows.append(row)
                print("  ".join(f"{k} {v}" for k, v in row.items()), flush=True)
    (OUT / "pack.json").write_text(json.dumps(rows, indent=2) + "\n")


if __name__ == "__main__":
    main()
