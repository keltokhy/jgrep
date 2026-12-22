"""--pack: many records per call, with those near the threshold asked again alone. No network, no key."""

import io
import json
import threading
import time

import httpx
import pytest

from jgrep.cli import main
from jgrep.pack import in_doubt, windows
from test_cli import env, jgrep, write  # noqa: F401 - env is an autouse fixture


class Packed:
    """Answers from a table of text -> (packed p, p when asked alone); anything else is a sure no."""

    def __init__(self, table=None, status=None):
        self.table, self.status, self.bodies = table or {}, status, []

    @property
    def packs(self):
        return [b for b in self.bodies if isinstance(b["state"], dict)]

    @property
    def alone(self):
        return [b["state"] for b in self.bodies if isinstance(b["state"], str)]

    def __call__(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        state = body["state"]
        if self.status and (status := self.status(state)) != 200:
            return httpx.Response(status, json={"error": {"message": f"scripted {status}"}})
        answers = {}
        for qid in body["questions"]:
            text = state if isinstance(state, str) else state.get(qid.split(".")[0])
            answers[qid] = {"type": "noul", "noul": self.table.get(text, (0.02, 0.02))[isinstance(state, str)]}
        return httpx.Response(200, json={"model": "typesafe/jev-1.13", "answers": answers,
                                         "usage": {"input_tokens": 100, "cost": 0.001}})


def run(argv, fake):
    out, err = io.StringIO(), io.StringIO()
    code = main(argv, transport=httpx.MockTransport(fake), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_packs_records_and_asks_again_only_about_the_doubtful(tmp_path):
    lines = [f"line {i}" for i in range(40)]
    fake = Packed({"line 3": (0.99, 0.5), "line 7": (0.3, 0.8), "line 20": (0.7, 0.1), "line 39": (0.97, 0.5)})
    path = write(tmp_path, "a.txt", "\n".join(lines) + "\n")
    code, out, err = run(["fits", path, "--pack", "16", "-o", "--stats"], fake)
    assert code == 0
    assert [len(b["state"]) for b in sorted(fake.packs, key=lambda b: -len(b["state"]))] == [16, 16, 8]
    assert sorted(fake.alone) == ["line 20", "line 7"]
    # A sure packed answer is printed as it was given; a doubtful one gives way to the answer alone.
    assert out.splitlines() == ["0.990\tline 3", "0.800\tline 7", "0.970\tline 39"]
    assert "2 asked again alone; 5 calls" in err


def test_the_question_names_the_slot_and_the_one_asked_alone_is_line_modes(tmp_path):
    path = write(tmp_path, "a.txt", "one\ntwo\n")
    fake = Packed({"two": (0.5, 0.9)})
    run(["fits", path, "--pack", "2"], fake)
    assert fake.packs[0]["state"] == {"p0": "one", "p1": "two"}
    assert fake.packs[0]["questions"]["p1.d0"]["instructions"] == 'The text in `p1` fits this description: "fits"'
    plain = Packed({"two": (0.5, 0.9)})
    run(["fits", path, "--no-cache"], plain)
    assert fake.bodies[1] in plain.bodies


def test_a_rerun_is_free_and_line_mode_shares_the_answers_given_alone(tmp_path):
    path = write(tmp_path, "a.txt", "".join(f"line {i}\n" for i in range(20)))
    table = {"line 4": (0.5, 0.9), "line 11": (0.4, 0.1)}
    first, again, plain = Packed(table), Packed(table), Packed(table)
    expected = run(["fits", path, "--pack", "8"], first)[1]
    assert run(["fits", path, "--pack", "8"], again)[1] == expected and not again.bodies
    run(["fits", path], plain)
    assert len(plain.bodies) == 18
    # And records judged without --pack are not paid for again with it, whatever the window.
    after = Packed(table)
    assert run(["fits", path, "--pack", "5"], after)[1] == expected and not after.bodies


def test_blank_lines_and_pictures_are_not_packed(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    Image.new("RGB", (300, 300)).save(tmp_path / "p.png")
    text = write(tmp_path, "a.txt", "one\n\n   \ntwo\n")
    fake = Packed()
    code, _, err = run(["fits", text, str(tmp_path / "p.png"), "--pack", "8", "--stats"], fake)
    assert code == 1 and "5 records" in err
    assert fake.packs[0]["state"] == {"p0": "one", "p1": "two"} and len(fake.bodies) == 2


def test_several_descriptions_are_decided_together(tmp_path):
    path = write(tmp_path, "a.txt", "sure\nunsure\n")
    fake = Packed({"sure": (0.99, 0.0), "unsure": (0.6, 0.7)})
    _, out, _ = run(["-e", "x", "-e", "y", path, "--pack", "4", "--json"], fake)
    assert fake.alone == ["unsure"]
    assert [json.loads(line)["ps"] for line in out.splitlines()] == [[0.99, 0.99], [0.7, 0.7]]


def test_a_record_the_server_rejects_does_not_take_its_window_with_it(tmp_path):
    path = write(tmp_path, "a.txt", "good\nPOISON\nplain\n")
    fake = Packed({"good": (0.99, 0.99)}, status=lambda state: 400 if "POISON" in str(state) else 200)
    code, out, err = run(["fits", path, "--pack", "8"], fake)
    assert code == 2 and out == "good\n"
    assert err.count("HTTP 400") == 1 and f"{path}:2:" in err


def test_an_outage_is_reported_without_asking_each_record_again(tmp_path):
    path = write(tmp_path, "a.txt", "one\ntwo\nthree\n")
    fake = Packed(status=lambda state: 500)
    code, _, err = run(["fits", path, "--pack", "8", "--timeout", "0.3"], fake)
    assert code == 2 and not fake.alone and err.count("gave up after") == 3


def test_a_bad_key_stops_the_run(tmp_path):
    path = write(tmp_path, "a.txt", "".join(f"line {i}\n" for i in range(50)))
    code, _, err = run(["fits", path, "--pack", "8", "--budget", "none"], Packed(status=lambda state: 401))
    assert code == 2 and err.count("said 401") == 1


def test_a_spent_budget_stops_the_run_after_printing_what_it_paid_for(tmp_path):
    path = write(tmp_path, "a.txt", "".join(f"line {i}\n" for i in range(64)))
    fake = Packed({"line 1": (0.99, 0.99)})
    code, out, err = run(["fits", path, "--pack", "8", "-j", "1", "--budget", "0.0025"], fake)
    assert code == 2 and out == "line 1\n" and "stopped at the $0.00 budget" in err
    assert len(fake.bodies) < 8


def test_first_match_stops_early(tmp_path):
    path = write(tmp_path, "a.txt", "".join(f"line {i}\n" for i in range(400)))
    fake = Packed({"line 2": (0.99, 0.99), "line 3": (0.99, 0.99)})
    code, out, _ = run(["fits", path, "--pack", "10", "-j", "2", "-m", "1"], fake)
    assert code == 0 and out == "line 2\n" and len(fake.bodies) < 10


def test_unreadable_files_are_reported_and_the_rest_judged(tmp_path):
    path = write(tmp_path, "a.txt", "one\ntwo\n")
    code, out, err = run(["fits", str(tmp_path / "missing"), path, "--pack", "8", "-H"],
                         Packed({"two": (0.99, 0.99)}))
    assert code == 2 and out == f"{path}:two\n" and "missing" in err


def test_structured_records_come_back_whole(tmp_path):
    path = write(tmp_path, "a.csv", "id,text\n1,one\n2,two\n")
    _, out, _ = run(["fits", path, "--csv", "--field", "text", "--pack", "8"], Packed({"two": (0.99, 0.99)}))
    assert out == "id,text\n2,two\n"


@pytest.mark.parametrize("flags", [["--pack", "1"], ["--pack", "8", "-C", "1"], ["--pack", "8", "--whole"],
                                   ["--pack", "8", "--diff"], ["--pack", "8", "--functions"],
                                   ["--pack", "8", "--chunks", "100"], ["--pack", "8", "-e", "a {slot}"]])
def test_rejected_combinations(tmp_path, flags):
    code, _, err, fake = jgrep(["alpha", write(tmp_path, "a.txt", "alpha\n"), *flags])
    assert code == 2 and "--pack" in err and not fake.bodies


@pytest.mark.parametrize("p,threshold,doubt", [
    (0.05, 0.5, True), (0.04, 0.5, False), (0.95, 0.5, True), (0.96, 0.5, False),
    (0.4, 0.9, True), (0.3, 0.9, False), (0.999, 0.9, False), (0.0, 0.0, False), (0.02, 0.0, False)])
def test_doubt_is_measured_in_log_odds(p, threshold, doubt):
    assert in_doubt(p, threshold) is doubt


def test_a_quiet_pipe_does_not_hold_a_window_open():
    more = threading.Event()

    def tail():
        yield "a"
        yield "b"
        more.wait(10)
        yield "c"

    grouped = windows(tail(), 16, linger=0.05)
    t0 = time.monotonic()
    assert next(grouped) == ["a", "b"] and time.monotonic() - t0 < 5
    more.set()
    assert list(grouped) == [["c"]]


def test_windows_pass_on_a_reader_failure_and_close_the_reader():
    closed = threading.Event()

    def broken():
        try:
            yield 1
            raise OSError("gone")
        finally:
            closed.set()

    grouped = windows(broken(), 4)
    assert next(grouped) == [1]
    with pytest.raises(OSError, match="gone"):
        next(grouped)
    assert closed.wait(5)


def test_estimate_counts_packed_calls_and_expected_repeats(tmp_path):
    path = write(tmp_path, "a.txt", "".join(f"line {i}\n" for i in range(100)))
    fake = Packed()
    alone = json.loads(run(["fits", path, "--estimate", "--json"], fake)[1])
    packed = json.loads(run(["fits", path, "--estimate", "--json", "--pack", "20"], fake)[1])
    assert not fake.bodies
    assert alone["estimated_calls"] == 100 and packed["estimated_calls"] == 5 + 35
    assert packed["call_upper_bound"] == 105 and packed["records"] == 100
    assert packed["estimated_cost_usd"] < alone["estimated_cost_usd"] / 2
    run(["fits", path, "--pack", "20"], fake)
    after = json.loads(run(["fits", path, "--estimate", "--json", "--pack", "20"], fake)[1])
    assert after["estimated_calls"] == 0 and after["cached_records"] == 100
