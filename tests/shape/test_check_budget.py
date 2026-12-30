"""`service-kit/ci/check_budget.py` fails a check that got slower, and says which step grew."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "service-kit/ci/check_budget.py"
spec = importlib.util.spec_from_file_location("check_budget", SCRIPT)
check_budget = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_budget)
WIDE = {
    "why": "first limits",
    "measured": {"unit": 1.0},
    "cpuSeconds": {"unit": 60, "otherwise": 30},
    "tests": {"unit": 10},
    "slowestTest": {"unit": 20},
}
QUICK = "def test_quick():\n    pass\n"
# Four seconds: above three times the limits below, the most a slower machine may stretch them.
SLOW = """
import time

def test_slow():
    end = time.process_time() + 4
    while time.process_time() < end:
        pass
"""


def git(repo: Path, *args: str) -> None:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    subprocess.run(["git", *identity, *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with wide limits on `base`, checked out on a branch of its own."""
    git(tmp_path, "init", "-q", "-b", "base")
    write(tmp_path, WIDE)
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "limits")
    git(tmp_path, "switch", "-qc", "change")
    return tmp_path


def write(repo: Path, budget: dict) -> None:
    (repo / "check-budget.json").write_text(json.dumps(budget))


def call(repo: Path, *args: str) -> subprocess.CompletedProcess:
    command = [sys.executable, str(SCRIPT), *args]
    return subprocess.run(command, cwd=repo, capture_output=True, text=True, timeout=120)


def run_tests(repo: Path, *more: str) -> subprocess.CompletedProcess:
    pytest_command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "--rootdir=.",
        *more,
    ]
    return call(repo, "run", "unit", "--pytest", "--", *pytest_command, "test_it.py")


def test_a_step_inside_its_limit_passes(repo: Path) -> None:
    (repo / "test_it.py").write_text(QUICK)
    done = run_tests(repo)
    assert done.returncode == 0, done.stderr
    assert "1 tests, limit 10" in done.stdout


def test_a_failing_command_keeps_its_own_exit_code(repo: Path) -> None:
    assert call(repo, "run", "unit", "--", "sh", "-c", "exit 7").returncode == 7


def test_a_step_that_grew_is_red_with_its_old_and_new_time(repo: Path) -> None:
    write(repo, {**WIDE, "cpuSeconds": {"unit": 0.5}})
    (repo / "test_it.py").write_text(SLOW)
    done = run_tests(repo)
    assert done.returncode == 1
    assert "unit took" in done.stderr
    assert "the limit is 0.5; it took 1.0 when the limit was set" in done.stderr


@pytest.mark.parametrize("workers", [(), ("-n", "2")])
def test_one_slow_test_is_red_in_a_run_far_below_the_limit(repo: Path, workers: tuple) -> None:
    write(repo, {**WIDE, "slowestTest": {"unit": 1}})
    (repo / "test_it.py").write_text(QUICK + SLOW)
    done = run_tests(repo, *workers)
    assert done.returncode == 1, done.stdout
    assert "test_it.py::test_slow took" in done.stderr
    assert "test_quick took" not in done.stderr


def test_a_test_that_only_waits_is_judged_by_half_its_clock_time(repo: Path) -> None:
    write(repo, {**WIDE, "slowestTest": {"unit": 0.3}})
    (repo / "test_it.py").write_text("import time\n\ndef test_waits():\n    time.sleep(2.4)\n")
    done = run_tests(repo)
    assert done.returncode == 1, done.stdout
    assert "test_it.py::test_waits took 1.2 seconds" in done.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux hands over an orphan's time")
def test_a_program_that_outlives_its_parent_is_counted(repo: Path) -> None:
    write(repo, {**WIDE, "cpuSeconds": {"unit": 0.5}})
    busy = "import time\nwhile time.process_time() < 2: pass"
    (repo / "busy.py").write_text(busy)
    orphan = "(setsid sh -c 'python3 busy.py; touch done' &); until [ -e done ]; do sleep 0.2; done"
    done = call(repo, "run", "unit", "--", "sh", "-c", orphan + "; sleep 1")
    assert "RED: unit took" in done.stderr


def test_a_slower_machine_stretches_a_limit_at_most_three_times(repo: Path) -> None:
    normal = check_budget.PACE
    write(repo, {"why": "x", "cpuSeconds": {"unit": 10}})
    assert call(repo, "judge", f"unit=15@{normal}").returncode == 1
    assert call(repo, "judge", f"unit=15@{normal * 2}").returncode == 0
    assert call(repo, "judge", f"unit=21@{normal * 2}").returncode == 1, "a step that doubled"
    assert call(repo, "judge", f"unit=31@{normal * 50}").returncode == 1
    assert call(repo, "judge", f"unit=9.9@{normal / 5}").returncode == 0, "a faster machine"
    assert "unit has no time" in call(repo, "judge", "unit=5@x").stderr


def test_limits_from_a_fast_machine_stretch_on_a_usual_one_and_not_on_their_own(repo: Path) -> None:
    normal = check_budget.PACE
    fast = {"why": "x", "cpuSeconds": {"unit": 10}, "ceiling": {"full": 10}, "pace": 0.75}
    write(repo, fast)
    assert call(repo, "judge", f"unit=13@{normal}").returncode == 0, "the same work, usual machine"
    assert call(repo, "judge", f"unit=14@{normal}").returncode == 1, "it grew"
    assert call(repo, "judge", f"unit=11@{normal * 0.75}").returncode == 1, "its own machine"
    assert call(repo, "judge", f"unit=11@{normal * 0.5}").returncode == 1, "a faster one still"
    paces = check_budget.Paces()
    paces.seen = [normal * 0.75] * 4
    assert (paces.step(0.75), paces.one_test(0.75)) == (1, 1)
    paces.seen = [normal] * 4
    assert paces.step(0.75) == pytest.approx(4 / 3)


def test_a_short_spell_counts_for_one_test_and_a_long_one_for_the_step() -> None:
    paces = check_budget.Paces()
    paces.seen = [check_budget.PACE] * 9 + [check_budget.PACE * 2]
    assert (paces.step(), paces.one_test()) == (1, 2)
    paces.seen = [check_budget.PACE, check_budget.PACE * 2]
    assert paces.step() == 2


def test_more_tests_than_the_limit_is_red(repo: Path) -> None:
    write(repo, {**WIDE, "tests": {"unit": 1}})
    (repo / "test_it.py").write_text(QUICK + QUICK.replace("quick", "other"))
    assert "unit ran 2 tests, the limit is 1" in run_tests(repo).stderr


def test_a_step_without_a_limit_or_a_time_is_red(repo: Path) -> None:
    write(repo, {"why": "x", "cpuSeconds": {"unit": 5}})
    assert "new has no limit" in call(repo, "judge", "new=1").stderr
    assert "unit has no time" in call(repo, "judge", "unit=").stderr
    assert call(repo, "judge", "unit=4.9").returncode == 0


HIGHER = {**WIDE, "cpuSeconds": {"unit": 70, "otherwise": 30}}


@pytest.mark.parametrize(
    ("budget", "other_file", "words"),
    [
        (WIDE, True, None),
        ({**WIDE, "cpuSeconds": {"unit": 50, "otherwise": 30}}, True, None),
        (HIGHER, False, '"why" does not say why'),
        ({**HIGHER, "why": "a browser joined"}, True, "beside other changes (code.py)"),
        ({**HIGHER, "why": "a browser joined"}, False, None),
        ({**WIDE, "why": "new", "slowestTest": {"unit": 21}}, True, "slowestTest.unit 20 -> 21"),
        ({**WIDE, "why": "new", "tests": {"unit": 11}}, True, "tests.unit 10 -> 11"),
        (
            {**WIDE, "why": "new", "cpuSeconds": {**WIDE["cpuSeconds"], "own": 31}},
            True,
            "own 30 -> 31",
        ),
        ({**WIDE, "why": "new", "cpuSeconds": {**WIDE["cpuSeconds"], "own": 29}}, True, None),
        ({**WIDE, "why": "new", "cpuSeconds": {"otherwise": 90}}, True, "unit 60 -> 90"),
        ({**WIDE, "why": "new", "pace": 0.75}, True, "pace 1 -> 0.75"),
        ({**WIDE, "why": "new", "pace": 0.75}, False, None),
    ],
)
def test_a_higher_limit_comes_alone_and_says_why(
    repo: Path, budget: dict, other_file: bool, words: str | None
) -> None:
    write(repo, budget)
    if other_file:
        (repo / "code.py").write_text("x = 1\n")
    done = call(repo, "raised", "base")
    assert (done.returncode, words or "") == (1 if words else 0, words or ""), done.stderr
    assert (words or "") in done.stderr


def test_raised_needs_the_base(repo: Path) -> None:
    assert "no nowhere to compare" in call(repo, "raised", "nowhere").stderr
