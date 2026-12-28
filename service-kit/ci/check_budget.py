"""Fail the merge check when a step costs more than its limit in check-budget.json.

Owner, 28 December 2026: "guards on the new duration so we fail the merge if they are up".

    python3 check_budget.py run STEP -- COMMAND...    run it, then judge its cost
    python3 check_budget.py run STEP --pytest -- pytest ...
                                                      and its number of tests and slowest test
    python3 check_budget.py judge STEP=SECONDS ...    judge costs measured elsewhere; SECONDS@PACE
                                                      when the pace was measured beside them
    python3 check_budget.py pace                      print the machine's pace, for judge
    python3 check_budget.py raised [BASE]             refuse a limit raised beside other changes

The cost is CPU seconds, not the clock: on a busy machine the clock doubles and CPU seconds rise
by about a quarter. A run of only some tests has the same limit as all of them; the slowest single
test has a limit of its own, so one slow new test is red in a short run too. A test is judged by its
CPU seconds or by half of its clock time, whichever is more, so a test that only waits is seen.

A cloud machine can be two to three times slower for a while, and CPU seconds with it. So a fixed
small calculation is timed before, during and after a step, and a slower machine stretches every
limit by as much, at most three times. A step that really grew is as much slower as its limit is
longer, so it stays red. A faster machine changes nothing.

check-budget.json, at the root of the repository:
    why          why the limits are what they are
    measured     CPU seconds per step when the limit was set
    cpuSeconds   the limit per step; "otherwise" is the limit of a step that is not named
    tests        the most tests a step may run
    slowestTest  the most seconds one test of a step may take

The home of this file is ZGTR/foundry-service-template, service-kit/ci/check_budget.py.
Other repositories hold a copy.
"""

import ctypes
import json
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

NAME = "check-budget.json"
LIMITS = ("cpuSeconds", "tests", "slowestTest")
OUT = "CHECK_BUDGET_OUT"
SUBREAPER = 36  # prctl(2), Linux only
PACE = (
    0.056  # seconds of the calculation on the machine whose runs set the limits, 28 December 2026
)
MOST_STRETCH = 3


def limit_of(budget, step):
    limits = budget.get("cpuSeconds", {})
    return limits.get(step, limits.get("otherwise"))


def pace():
    """The seconds a fixed calculation takes now: the best of three, so one hiccup is not it."""
    best = float("inf")
    for _ in range(3):
        start, total = time.thread_time(), 0
        for number in range(1_000_000):
            total += number * number % 7
        best = min(best, time.thread_time() - start)
    return best


def stretch_of(seconds):
    return min(max(seconds / PACE, 1), MOST_STRETCH)


class Paces:
    """The pace before, during (every ten seconds) and after a step."""

    def __enter__(self):
        self.seen, self.done = [pace()], threading.Event()
        self.thread = threading.Thread(target=self.watch, daemon=True)
        self.thread.start()
        return self

    def watch(self):
        while not self.done.wait(10):
            self.seen.append(pace())

    def __exit__(self, *_):
        self.done.set()
        self.thread.join()
        self.seen.append(pace())

    def step(self):
        """Three quarters of the samples were at least this fast; of two samples, the slower."""
        return stretch_of(sorted(self.seen)[len(self.seen) * 3 // 4])

    def one_test(self):
        """A single test can fall in the slowest moment."""
        return stretch_of(max(self.seen))


def over(budget, step, seconds, tests=None, slowest=None, stretch=1, stretch_test=1):
    """Every reason why this step breaks its budget. A missing limit or a missing time is one."""
    out = []
    limit = limit_of(budget, step)
    if limit is None:
        out.append(f"{step} has no limit in {NAME}")
    elif seconds is None:
        out.append(f"{step} has no time")
    elif seconds > limit * stretch:
        was = budget.get("measured", {}).get(step)
        then = f"; it took {was} when the limit was set" if was is not None else ""
        if stretch > 1:
            then += f" (stretched to {limit * stretch:.1f}, this machine is slower)"
        out.append(f"{step} took {seconds:.1f} CPU seconds, the limit is {limit}{then}")
    if tests is not None:
        most = budget.get("tests", {}).get(step)
        if most is None:
            out.append(f"{step} has no limit for its number of tests in {NAME}")
        elif tests > most:
            out.append(f"{step} ran {tests} tests, the limit is {most}")
    if slowest is not None:
        most = budget.get("slowestTest", {}).get(step)
        if most is None:
            out.append(f"{step} has no limit for its slowest test in {NAME}")
        else:
            out += [
                f"{name} took {cost:.1f} seconds, the limit for one test of {step} is {most}"
                for name, cost in slowest
                if cost > most * stretch_test
            ]
    return out


def bad_raise(was, now, files):
    """Why the limits `now` may not replace `was`: a higher one comes alone, with a new reason."""
    if was is None:
        return None
    higher = []
    for kind in LIMITS:
        before, after = was.get(kind, {}), now.get(kind, {})
        for step, limit in after.items():
            old = before.get(step, before.get("otherwise"))
            if old is not None and limit > old:
                higher.append(f"{kind}.{step} {old} -> {limit}")
        # A step that loses its own limit falls back to "otherwise", which may be higher.
        for step in before.keys() - after.keys():
            if after.get("otherwise", 0) > before[step]:
                higher.append(f"{kind}.{step} {before[step]} -> {after['otherwise']}")
    if not higher:
        return None
    if now.get("why") == was.get("why"):
        return f'{", ".join(higher)}: a limit went up and "why" does not say why'
    others = [f for f in files if f != NAME]
    if others:
        return (
            f"{', '.join(higher)}: a limit went up beside other changes ({', '.join(others[:3])}). "
            "Raise it in a pull request of its own"
        )
    return None


def git(*args):
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else None


def top():
    return Path((git("rev-parse", "--show-toplevel") or ".").strip())


def read_budget():
    return json.loads((top() / NAME).read_text())


def fail(lines):
    for line in lines:
        print(f"[budget] RED: {line}", file=sys.stderr)
    advice = f"Make it faster, or raise the limit in {NAME}, in a pull request that says why."
    print(f"[budget] {advice}", file=sys.stderr, flush=True)
    return 1


def raised(base):
    fork = git("merge-base", base, "HEAD")
    if fork is None:
        return fail([f"no {base} to compare the limits with; fetch it first"])
    fork = fork.strip()
    before = git("show", f"{fork}:{NAME}")
    changed = git("diff", "--name-only", fork) or ""
    changed += git("ls-files", "--others", "--exclude-standard") or ""
    files = sorted(set(changed.split("\n")) - {""})
    reason = bad_raise(json.loads(before) if before else None, read_budget(), files)
    return fail([reason]) if reason else 0


def call(command, env):
    """Run the command and count everything it started, a browser that outlives its parent too.

    Linux hands such an orphan to process 1 and its CPU seconds are lost, so there this program
    asks to be given them. A Mac has no such request, and a limit measured on Linux still holds.
    """
    if sys.platform != "linux":
        return subprocess.run(command, env=env, check=False).returncode
    ctypes.CDLL(None).prctl(SUBREAPER, 1, 0, 0, 0)
    child = subprocess.Popen(command, env=env)
    while child.returncode is None:
        pid, status = os.waitpid(-1, 0)
        if pid == child.pid:
            child.returncode = os.waitstatus_to_exitcode(status)
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass
    return child.returncode


def run(step, command, pytest):
    budget = read_budget()
    env, out = dict(os.environ), None  # noqa: TID251 - the environment of the command it runs
    if pytest:
        out = Path(tempfile.mkdtemp(prefix="check-budget-"))
        plugin = out / "plugin"
        plugin.mkdir()
        shutil.copy(__file__, plugin / "check_budget.py")
        env[OUT] = str(out)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(plugin), env.get("PYTHONPATH")]))
        command = [*command, "-p", "check_budget"]
    try:
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        with Paces() as paces:
            status = call(command, env)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        if status:
            return status if status > 0 else 128 - status
        seconds = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
        tests = slowest = None
        if pytest:
            parts = [json.loads(p.read_text()) for p in out.glob("*.json")]
            if not parts:
                return fail([f"{step}: pytest did not report its tests"])
            tests = sum(p["tests"] for p in parts)
            slowest = sorted((tuple(s) for p in parts for s in p["slowest"]), key=lambda s: -s[1])[
                :5
            ]
    finally:
        if out:
            shutil.rmtree(out, ignore_errors=True)
    line = f"[budget] {step}: {seconds:.1f} CPU seconds, limit {limit_of(budget, step)}"
    if pytest:
        line += f"; {tests} tests, limit {budget.get('tests', {}).get(step)}"
        if slowest:
            line += (
                f"; slowest {slowest[0][1]:.1f}, limit {budget.get('slowestTest', {}).get(step)}"
                f" ({slowest[0][0]})"
            )
    if paces.step() > 1.05:
        line += f"; limits stretched {paces.step():.2f} times, this machine is slower"
    print(line, flush=True)
    wrong = over(budget, step, seconds, tests, slowest, paces.step(), paces.one_test())
    return fail(wrong) if wrong else 0


def judge(pairs):
    budget, wrong = read_budget(), []
    for pair in pairs:
        step, _, text = pair.rpartition("=")
        text, _, beside = text.partition("@")
        try:
            seconds, stretch = float(text), stretch_of(float(beside or PACE))
        except ValueError:
            seconds, stretch = None, 1
        limit = limit_of(budget, step)
        print(f"[budget] {step}: {text or 'no time'} CPU seconds, limit {limit}", flush=True)
        wrong += over(budget, step, seconds, stretch=stretch)
    return fail(wrong) if wrong else 0


# --- the pytest half: loaded as a plugin by `run --pytest`, once per worker ---

_seen = {"tests": 0, "slowest": []}


def _cpu():
    return sum(os.times()[:4])


try:
    import pytest as _pytest
except ImportError:  # the command line needs no pytest
    _pytest = None

if _pytest and os.environ.get(OUT):  # noqa: TID251 - set by run()

    @_pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(item):
        cpu, clock = _cpu(), time.monotonic()
        try:
            return (yield)
        finally:
            cost = max(_cpu() - cpu, (time.monotonic() - clock) / 2)
            _seen["tests"] += 1
            _seen["slowest"] = sorted(
                [*_seen["slowest"], (item.nodeid, cost)], key=lambda s: -s[1]
            )[:5]

    def pytest_sessionfinish(session):
        out = Path(os.environ[OUT])  # noqa: TID251 - set by run()
        if out.is_dir():
            (out / f"{os.getpid()}.json").write_text(json.dumps(_seen))


def main(argv):
    if argv[:1] == ["raised"] and len(argv) < 3:
        return raised(argv[1] if len(argv) == 2 else "origin/develop")
    if argv == ["pace"]:
        print(f"{pace():.4f}")
        return 0
    if argv[:1] == ["judge"] and len(argv) > 1:
        return judge(argv[1:])
    if argv[:1] == ["run"] and "--" in argv:
        cut = argv.index("--")
        options, command = argv[1:cut], argv[cut + 1 :]
        pytest = "--pytest" in options
        steps = [o for o in options if o != "--pytest"]
        if len(steps) == 1 and command:
            return run(steps[0], command, pytest)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
