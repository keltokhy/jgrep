"""The live line: on a terminal only, counting records whether or not they are packed."""

import io

import httpx
import pytest

from jevkit_runtime import progress as runtime_progress
from jgrep.cli import line_total, main, parser
from test_cli import Fake, env, write  # noqa: F401 - env is an autouse fixture


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(runtime_progress, "DELAY", 0.0)
    monkeypatch.setattr(runtime_progress, "TICK", 0.005)


def slow_run(argv, err):
    out = io.StringIO()
    code = main(argv, transport=httpx.MockTransport(Fake(jitter=0.05)), out=out, err=err)
    return code, out.getvalue()


def test_the_line_counts_records_and_leaves_the_output_alone(tmp_path, quick):
    path = write(tmp_path, "a.txt", "".join(f"{i} alpha\n" for i in range(40)))
    err = Terminal()
    code, out = slow_run(["alpha", path, "-j", "4"], err)
    assert code == 0 and out.splitlines() == [f"{i} alpha" for i in range(40)]
    assert "/40 records (" in err.getvalue()
    assert "40 records, 40 matched" in err.getvalue().split("\r")[-1]  # the line is gone; the summary stays


@pytest.mark.parametrize("flags,err", [([], io.StringIO), (["--no-stats"], Terminal)])
def test_no_line_off_a_terminal_or_without_stats(tmp_path, quick, flags, err):
    err = err()
    slow_run(["alpha", write(tmp_path, "a.txt", "alpha\nbeta\n"), *flags], err)
    assert err.getvalue() == ""


def test_the_total_is_known_only_when_every_line_will_be_read(tmp_path):
    a, b = write(tmp_path, "a.txt", "one\n\ntwo"), write(tmp_path, "b.txt", "three\n")
    (tmp_path / "c.png").write_bytes(b"\x89PNG\r\n\x1a\n\n\n")
    total = lambda files, *flags: line_total(files, parser().parse_args(["x", *flags]))
    assert total([a, b]) == total([a, b], "--pack", "8") == 4
    assert total([a, str(tmp_path / "c.png")]) == 4
    for flags in (["-q"], ["-l"], ["-m", "3"], ["--para"], ["--csv", "--field", "x"]):
        assert total([a], *flags) is None
    assert total(["-"]) is None and total([str(tmp_path / "missing")]) is None
