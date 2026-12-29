"""One record per merge check, one ceiling for all of it, and a report sorted by what runs held."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

KIT = Path(__file__).parents[2] / "service-kit/ci"
BUDGET = {
    "why": "first limits",
    "measured": {"unit": 1, "whole full": 2},
    "cpuSeconds": {"unit": 60, "otherwise": 60},
    "tests": {"unit": 10},
    "slowestTest": {"unit": 20},
    "ceiling": {"full": 60, "otherwise": 30},
}
BUSY = "import time\nwhile time.process_time() < {}: pass\n"


def git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    command = ["git", *identity, *args]
    return subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True).stdout


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A clone whose origin is a folder, with `develop` holding wide limits and one step."""
    git(tmp_path, "init", "-q", "--bare", "-b", "develop", "origin.git")
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", "origin.git", "clone")
    git(clone, "switch", "-qc", "develop")
    limits(clone, BUDGET)
    (clone / "step.py").write_text(BUSY.format(0.1))
    commit(clone, "first")
    git(clone, "push", "-q", "origin", "develop")
    git(clone, "fetch", "-q")
    return clone


def limits(repo: Path, budget: dict) -> None:
    (repo / "check-budget.json").write_text(json.dumps(budget))


def call(repo: Path, script: str, *args: str, **env: str) -> subprocess.CompletedProcess:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("CHECK_")}
    return subprocess.run(
        [sys.executable, str(KIT / script), *args],
        cwd=repo,
        env={**clean, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )


def whole(repo: Path, script: str, *kind: str) -> subprocess.CompletedProcess:
    """A merge check written in shell; $B is the guard."""
    guard = f"{sys.executable} {KIT / 'check_budget.py'}"
    return call(repo, "check_budget.py", "whole", *kind, "--", "sh", "-ec", script, B=guard)


def sent(repo: Path, count: int) -> list[dict]:
    """The records on origin, once the background has sent `count` of them."""
    for _ in range(200):
        names = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "check-runs", "check-runs/"],
            cwd=repo.parent / "origin.git",
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
        if len(names) >= count:
            break
        time.sleep(0.1)
    assert len(names) == count
    show = [git(repo.parent / "origin.git", "show", f"check-runs:{name}") for name in names]
    return [json.loads(body) for body in show]


STEP = "$B run unit -- python3 step.py"


def test_a_run_leaves_a_record_on_origin(repo: Path) -> None:
    done = whole(repo, f"$B note waited=0.5 kind=full; {STEP}; $B judge late=2; sleep 0.6")
    assert done.returncode == 0, done.stderr
    (record,) = sent(repo, 1)
    assert record["commit"] == record["base"] == git(repo, "rev-parse", "HEAD").strip()
    assert (record["kind"], record["exit"], record["dirty"]) == ("full", 0, False)
    assert record["waited"] == 0.5
    assert 0.1 < record["ran"] < 60
    unit, late = record["steps"]
    assert (unit["step"], unit["exit"], unit["tests"]) == ("unit", 0, None)
    assert 0.1 <= unit["cpu"] <= record["cpu"]
    assert (late["step"], late["cpu"]) == ("late", 2)
    assert record["machine"].endswith("cpu")


def test_the_number_of_tests_and_the_step_around_it_are_recorded(repo: Path) -> None:
    (repo / "test_it.py").write_text("def test_quick():\n    pass\n")
    commit(repo, "a test")
    tests = f"$B run unit --pytest -- {sys.executable} -m pytest -q -p no:cacheprovider test_it.py"
    done = whole(repo, f'$B run outer -- sh -c "{tests}"')
    assert done.returncode == 0, done.stderr
    steps = {step["step"]: step for step in sent(repo, 1)[0]["steps"]}
    assert steps["unit"]["tests"] == 1
    assert steps["unit"]["inside"] == "outer"
    assert "inside" not in steps["outer"]


def test_steps_that_waited_beside_each_other_do_not_add_up(repo: Path) -> None:
    lines = [{"waited": 0.2}]
    lines += [{"step": s, "id": "v", "cpu": 1, "slow": 1, "ran": 1, "waited": 90} for s in "ab"]
    (repo / "said").write_text("".join(json.dumps(line) + "\n" for line in lines))
    commit(repo, "a runner with a line of its own")
    assert whole(repo, 'cat said >> "$CHECK_RUN"; sleep 0.4').returncode == 0
    (record,) = sent(repo, 1)
    assert record["waited"] == 0.2 and 0 < record["ran"] < 60
    assert [step["waited"] for step in record["steps"]] == [90, 90]


@pytest.mark.skipif(sys.platform != "linux", reason="read from /proc")
def test_work_of_other_programs_is_told_and_not_counted(repo: Path) -> None:
    other = subprocess.Popen([sys.executable, "-c", BUSY.format(30)])
    try:
        done = whole(repo, "sleep 1.5")
    finally:
        other.kill()
        other.wait(timeout=10)
    (record,) = sent(repo, 1)
    assert done.returncode == 0 and "other programs, or its own containers, used" in done.stdout
    assert record["beside"] > 0.5 > record["cpu"]
    assert record["stolen"] >= 0 and record["pace"] > 0


def test_a_red_check_keeps_its_exit_code_and_its_record(repo: Path) -> None:
    assert whole(repo, f"{STEP}; exit 7").returncode == 7
    assert sent(repo, 1)[0]["exit"] == 7


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_a_request_to_stop_reaches_the_check(repo: Path, number: int) -> None:
    script = "trap 'touch stopped; exit 9' TERM INT; touch started; sleep 60 & wait"
    guard = [sys.executable, str(KIT / "check_budget.py")]
    check = subprocess.Popen([*guard, "whole", "--", "bash", "-c", script], cwd=repo)
    for _ in range(100):
        if (repo / "started").exists():
            break
        time.sleep(0.1)
    check.send_signal(number)
    assert check.wait(timeout=30) == 9
    assert (repo / "stopped").exists()


def test_a_step_nobody_declared_breaks_the_ceiling(repo: Path) -> None:
    limits(repo, {**BUDGET, "ceiling": {"full": 0.05}})
    (repo / "more.py").write_text(BUSY.format(0.3))  # above three times the ceiling
    done = whole(repo, f"{STEP}; $B run more -- python3 more.py", "full")
    assert done.returncode == 1
    assert "the whole check (full) took" in done.stderr
    assert "the ceiling is 0.05; it took 2 when the ceiling was set" in done.stderr
    assert "perhaps new: more" in done.stderr
    assert sent(repo, 1)[0]["exit"] == 1
    assert whole(repo, "python3 more.py", "full").returncode == 1, "not even a step"


def test_what_a_command_says_about_itself_goes_with_its_step(repo: Path) -> None:
    (repo / "says.sh").write_text("sleep 0.4; $B note tests=4 waited=0.3; $B note tests=3")
    commit(repo, "a runner that waits")
    assert whole(repo, "$B run unit -- sh says.sh").returncode == 0
    (record,) = sent(repo, 1)
    (unit,) = record["steps"]
    assert (unit["tests"], unit["waited"], record["waited"]) == (7, 0.3, 0.3)
    assert record["ran"] >= unit["ran"] >= 0.1


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_a_check_can_ask_before_it_writes_its_own_receipt(repo: Path) -> None:
    limits(repo, {**BUDGET, "ceiling": {"full": 0.05, "wide": 60}})
    (repo / "more.py").write_text(BUSY.format(0.3))  # above three times the ceiling
    script = "python3 more.py; $B ceiling && touch receipt"
    assert whole(repo, script, "wide").returncode == 0
    assert (repo / "receipt").exists()
    (repo / "receipt").unlink()
    done = whole(repo, script, "full")
    assert done.returncode == 1 and "the ceiling is 0.05" in done.stderr
    assert not (repo / "receipt").exists()
    kept = whole(repo, "python3 more.py & sleep 0.1; wait; $B ceiling || exit 5", "full")
    assert kept.returncode == 5, "one verdict, not two"


def test_a_kind_without_a_ceiling_is_red(repo: Path) -> None:
    limits(repo, {**BUDGET, "ceiling": {"full": 60}})
    assert "no ceiling for a run of kind small" in whole(repo, STEP, "small").stderr


def test_a_ceiling_is_raised_alone(repo: Path) -> None:
    git(repo, "switch", "-qc", "change")
    limits(repo, {**BUDGET, "why": "more", "ceiling": {"full": 70, "otherwise": 30}})
    assert call(repo, "check_budget.py", "raised").returncode == 0
    (repo / "step.py").write_text("")
    assert "ceiling.full 60 -> 70" in call(repo, "check_budget.py", "raised").stderr


def test_the_id_follows_the_step_and_not_the_change(repo: Path) -> None:
    def id_now() -> str:
        before = len(names)
        assert whole(repo, STEP).returncode == 0
        new = next(r for r in sent(repo, before + 1) if r["run"] not in names)
        names.add(new["run"])
        return new["steps"][0]["id"]

    names: set[str] = set()
    limits(repo, {**BUDGET, "holds": {"unit": ["conf/**"]}})
    first = id_now()
    (repo / "product.py").write_text("x = 1\n")
    assert id_now() == first
    (repo / "conf").mkdir()
    (repo / "conf/a.ini").write_text("x")
    second = id_now()
    assert second != first
    (repo / "step.py").write_text(BUSY.format(0.05))
    assert id_now() not in (first, second)


def test_a_check_in_another_repository_adds_nothing(repo: Path, tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "other")
    limits(tmp_path / "other", BUDGET)
    assert whole(repo, f"cd {tmp_path / 'other'}; $B judge unit=1").returncode == 0
    assert sent(repo, 1)[0]["steps"] == []


def test_records_wait_for_the_network_and_go_with_the_next(repo: Path) -> None:
    origin = repo.parent / "origin.git"
    origin.rename(repo.parent / "away.git")
    assert whole(repo, STEP).returncode == 0
    waiting = repo / ".git/check-runs"
    assert call(repo, "check_runs.py", "send").returncode == 1
    assert len(list(waiting.glob("*.json"))) == 1
    (repo.parent / "away.git").rename(origin)
    assert "1 earlier not sent yet" in whole(repo, STEP).stdout
    assert len(sent(repo, 2)) == 2


def test_release_receipts_are_not_touched_and_no_record_is_lost(repo: Path) -> None:
    origin = repo.parent / "origin.git"
    git(repo, "push", "-q", "origin", "develop:receipts")
    before = git(origin, "rev-parse", "receipts")
    assert whole(repo, STEP).returncode == 0
    sent(repo, 1)
    assert whole(repo, STEP).returncode == 0
    sent(repo, 2)
    assert git(origin, "rev-parse", "receipts") == before


COLD = {**BUDGET, "caches": {"unit": ["cache"]}, "ceiling": {"otherwise": 60}}


@pytest.mark.parametrize(("warm", "cold", "word"), [(0.01, 60, "warm"), (60, 0.01, "cold")])
def test_a_slow_step_is_red_with_a_cache_and_without_one(
    repo: Path, warm: float, cold: float, word: str
) -> None:
    limits(repo, {**COLD, "cpuSeconds": {"unit": warm}, "coldSeconds": {"unit": cold}})
    empty = whole(repo, STEP)
    (repo / "cache").mkdir()
    assert whole(repo, STEP).returncode == empty.returncode, "an empty folder is no cache"
    (repo / "cache/a").write_text("x")
    filled = whole(repo, STEP)
    red, green = (filled, empty) if word == "warm" else (empty, filled)
    assert (red.returncode, green.returncode) == (1, 0), red.stderr + green.stderr
    assert ("with empty caches" in red.stderr) == (word == "cold")
    colds = [r["steps"][0].get("cold", False) for r in sent(repo, 3)]
    assert sorted(colds) == [False, True, True]


def test_the_ceiling_makes_room_for_empty_caches_only_when_they_are_empty(repo: Path) -> None:
    tight = {**COLD, "ceiling": {"otherwise": 0.001}, "coldSeconds": {"unit": 120}}
    limits(repo, tight)
    assert whole(repo, STEP).returncode == 0
    (repo / "cache").write_text("x")
    assert "the ceiling is 0.001" in whole(repo, STEP).stderr


def record(repo: Path, at: str, cpu: float, number: int, **more: object) -> None:
    """A record as `whole` writes it, waiting in the clone."""
    folder = repo / ".git/check-runs"
    folder.mkdir(exist_ok=True)
    run = f"20261229T0000{number:02}Z-aaaaaa"
    body = {"version": 1, "run": run, "commit": at, "base": at, "dirty": False, "machine": "m"}
    body |= {"kind": "full", "exit": 0, "slow": 1, "cpu": cpu, "ran": cpu, "waited": 0}
    body["steps"] = [{"step": "unit", "id": "i", "cpu": cpu, "ran": cpu, "tests": 1, "slow": 1}]
    (folder / f"{run}.json").write_text(json.dumps({**body, **more}))


def test_runs_are_sorted_by_the_version_they_held(repo: Path) -> None:
    old = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "switch", "-qc", "faster")
    (repo / "step.py").write_text("")
    branch = commit(repo, "my work")
    git(repo, "switch", "-q", "develop")
    git(repo, "merge", "-q", "--squash", "faster")
    commit(repo, "Faster step (#7)")
    (repo / "other.py").write_text("")
    later = commit(repo, "later")
    git(repo, "push", "-q", "origin", "develop")
    # By the clock the slow runs come last: branches that do not have the change yet.
    record(repo, later, 60, 1)
    record(repo, later, 62, 2)
    record(repo, branch, 61, 3)  # the change's own pull request, before it was merged
    for number, cpu in enumerate((100, 90, 104), start=4):
        record(repo, old, cpu, number)
    record(repo, old, 400, 7, slow=4)
    record(repo, later, 46.5, 13, pace=0.75)  # a faster machine: 62 on the usual one
    record(repo, old, 9, 8, exit=1)
    record(repo, old, 9, 9, dirty=True)
    record(repo, old, 9, 10, kind="small")
    record(repo, "1" * 40, 9, 11)
    record(repo, "2" * 40, 63, 12, base=later)  # amended after its run, but built on the change

    def line(*args: str) -> str:
        done = call(repo, "check_runs.py", "report", *args)
        assert done.returncode == 0, done.stderr
        return next(ln for ln in done.stdout.splitlines() if "#7" in ln and " full " in ln)

    asked = line("--change", "#7", "--promised", "35%")
    assert "100 (4)" in asked and "62 (5)" in asked and "38%" in asked and "kept" in asked
    assert "1 run(s) whose commit is gone" in asked
    assert "less than promised" in line("--change", "#7", "--promised", "50%", "--step", "unit")
    assert "MISSED" in line("--change", "#7", "--promised", "90")
    limits(repo, {**BUDGET, "promises": {"#7": {"drop": "35%", "kind": "full"}}})
    assert "kept" in line()


def test_no_verdict_on_a_few_runs(repo: Path) -> None:
    record(repo, git(repo, "rev-parse", "HEAD").strip(), 5, 1)
    (repo / "step.py").write_text("")
    commit(repo, "Faster (#8)")
    git(repo, "push", "-q", "origin", "develop")
    record(repo, git(repo, "rev-parse", "HEAD").strip(), 3, 2)
    done = call(repo, "check_runs.py", "report", "--change", "#8", "--promised", "10%")
    assert "40%" in done.stdout and "no verdict, too few runs" in done.stdout
    assert "not merged yet" in call(repo, "check_runs.py", "report", "--change", "#9").stdout


def test_a_run_of_a_few_tests_is_not_compared_with_a_run_of_all(repo: Path) -> None:
    def ran(at: str, cpu: float, number: int, tests: int) -> None:
        step = {"step": "unit", "id": "i", "cpu": cpu, "ran": cpu, "tests": tests, "slow": 1}
        record(repo, at, cpu, number, steps=[step])

    old = git(repo, "rev-parse", "HEAD").strip()
    (repo / "step.py").write_text("")
    new = commit(repo, "Faster (#8)")
    git(repo, "push", "-q", "origin", "develop")
    for number in range(1, 4):
        ran(old, 100, number, 200)
        ran(old, 9, number + 10, 20)
        ran(new, 9, number + 20, 20)
    few = call(repo, "check_runs.py", "report", "--change", "#8", "--promised", "30%").stdout
    assert "no verdict, the largest runs did 200 and 20 tests or steps" in few
    for number in range(4, 7):
        ran(new, 70, number, 190)
    both = call(repo, "check_runs.py", "report", "--change", "#8", "--promised", "30%").stdout
    assert "100 (3)" in both and "70 (3)" in both and "kept; 6 smaller" in both
