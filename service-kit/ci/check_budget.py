"""Fail the merge check when it, or a step of it, costs more than its limit in check-budget.json.

Owner, 28 December 2026: "guards on the new duration so we fail the merge if they are up".

    python3 check_budget.py whole [KIND] -- COMMAND...
                                                      run the whole merge check, hold everything it
                                                      starts to one ceiling, and save its record
    python3 check_budget.py run STEP -- COMMAND...    run it, then judge its cost
    python3 check_budget.py run STEP --pytest -- pytest ...
                                                      and its number of tests and slowest test
    python3 check_budget.py judge STEP=SECONDS ...    judge costs measured elsewhere; SECONDS@PACE
                                                      when the pace was measured beside them
    python3 check_budget.py note kind=full waited=9   tell the record what kind of run this is and
                                                      how long it stood in line (seconds, added up)
                                                      tests=5, inside a step: how many it ran
    python3 check_budget.py ceiling                   hold what the check cost so far to it, now;
                                                      for a check that writes a receipt of its own,
                                                      right before it does
    python3 check_budget.py pace                      print the machine's pace, for judge
    python3 check_budget.py raised [BASE]             refuse a limit raised beside other changes

The cost is CPU seconds, not the clock: on a busy machine the clock doubles and CPU seconds rise
by about a quarter. A run of only some tests has the same limit as all of them; the slowest single
test has a limit of its own, so one slow new test is red in a short run too. A test is judged by its
CPU seconds or by half of its clock time, whichever is more, so a test that only waits is seen.

A cloud machine can be two to three times slower for a while, and CPU seconds with it. So a fixed
small calculation is timed before, during and after a step, and a slower machine stretches every
limit by as much, at most three times. A step that really grew is as much slower as its limit is
longer, so it stays red. A machine faster than the one the limits come from changes nothing.
Limits that were measured on a fast machine say so with "pace" (0.75: the calculation took three
quarters of the usual time there), or the same work is red on a usual one.

THE CEILING counts every process the check starts, so a step that nobody gave a limit counts too.
It sits below the sum of the limits: steps that were made faster do not make room for new ones.

EMPTY CACHES. The first run on a new machine fills the build caches, and that is work: 80 of 640 CPU
seconds in one website. So a step names its caches, and a run that finds one of them missing is
cold: it is judged by a limit that was measured cold, and its record says so. The limit of a warm
run stays as tight as it was. A step without a cold limit has one limit for both.

THE RECORD (29 December 2026: "nobody can say what a check really cost") is one JSON file per run:
commit, base, kind, machine, seconds waiting and running, and for each step its CPU seconds, clock
seconds, tests and content id. The id is a hash of the step's command and of the files that say
what the step is: those named in the command, and those under "holds". The test files a run chose
are not in it. It also says what else can make a run dear: the processor's model, its pace (below 1
is faster than the machine the limits were set on), and the CPU seconds that other programs used
beside it and that the host gave to other machines. `check_runs.py`, beside this file, sends the
records to the `check-runs` branch in the background and compares them. A check that is stopped
half way leaves no record.

A script wraps itself, once:
    here=$(git rev-parse --show-toplevel)
    [ "${CHECK_RUN_ROOT:-}" = "$here" ] || exec python3 check_budget.py whole full -- bash "$0" "$@"

check-budget.json, at the root of the repository:
    why          why the limits are what they are
    measured     CPU seconds per step when the limit was set
    cpuSeconds   the limit per step; "otherwise" is the limit of a step that is not named
    tests        the most tests a step may run
    slowestTest  the most seconds one test of a step may take
    ceiling      the limit of the whole check per kind of run; "otherwise" is any other kind.
    pace         the pace of the machine the limits were measured on, from their records; 1 if left
                 out. A lower one stretches every limit, so it counts as a raise.
                 "measured" holds it as "whole KIND"
    caches       the files or folders per step that hold its caches, from the root of the repository
    coldSeconds  the limit of such a step when one of them is missing or empty at its start;
                 "measured" holds it as "STEP cold"
    holds        more files that say what a step is, as git path patterns per step
    promises     what a speed change said it would save (check_runs.py)

The home of this file is ZGTR/foundry-service-template, service-kit/ci/check_budget.py.
Other repositories hold a copy.
"""

import contextlib
import ctypes
import hashlib
import json
import os
import platform
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

NAME = "check-budget.json"
LIMITS = ("cpuSeconds", "tests", "slowestTest", "ceiling", "coldSeconds")
ENV = os.environ  # noqa: TID251 - a command line tool, and the environment of what it runs
OUT = "CHECK_BUDGET_OUT"
# Set by `whole` for everything it starts: the file its steps add to, the checkout it runs in (a
# test that runs a check in another repository must not add to it), and the step they are inside.
RUN, RUN_ROOT, INSIDE = "CHECK_RUN", "CHECK_RUN_ROOT", "CHECK_RUN_INSIDE"
RUN_PID = "CHECK_RUN_PID"  # the process of `whole`
SUBREAPER = 36  # prctl(2), Linux only
# Seconds of the calculation on the machine whose runs set the limits, 28 December 2026.
PACE = 0.056
MOST_STRETCH = 3


def limit_of(budget, step):
    limits = budget.get("cpuSeconds", {})
    return limits.get(step, limits.get("otherwise"))


def is_cold(budget, step):
    """Whether this step has a cold limit and starts without one of its caches."""
    if step not in budget.get("coldSeconds", {}):
        return False
    paths = [top() / name for name in budget.get("caches", {}).get(step, [])]
    return any(not p.exists() or (p.is_dir() and not any(p.iterdir())) for p in paths)


def pace():
    """The seconds a fixed calculation takes now: the best of three, so one hiccup is not it."""
    best = float("inf")
    for _ in range(3):
        start, total = time.thread_time(), 0
        for number in range(1_000_000):
            total += number * number % 7
        best = min(best, time.thread_time() - start)
    return best


def stretch_of(pace, limits=1):
    """How much longer a limit is at this pace, when it was measured at the pace `limits`."""
    return min(max(pace / limits, 1), MOST_STRETCH)


def pace_of_limits(budget):
    return budget.get("pace", 1)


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

    def raw(self):
        """Three quarters of the samples were at least this fast; of two samples, the slower."""
        return sorted(self.seen)[len(self.seen) * 3 // 4] / PACE

    def step(self, limits=1):
        return stretch_of(self.raw(), limits)

    def one_test(self, limits=1):
        """A single test can fall in the slowest moment."""
        return stretch_of(max(self.seen) / PACE, limits)


def machine_busy():
    """CPU seconds the whole machine has worked, and those its host gave to others; Linux only."""
    try:
        times = [int(n) / os.sysconf("SC_CLK_TCK") for n in _first("/proc/stat", "cpu ").split()]
        return sum(times[:3]) + sum(times[5:7]), times[7]
    except (OSError, StopIteration, IndexError):
        return None


def _first(file, start):
    with open(file) as lines:
        return next(line for line in lines if line.startswith(start))[len(start) :].strip()


def model():
    try:
        return _first("/proc/cpuinfo", "model name").lstrip("\t :")
    except (OSError, StopIteration):
        return None


def over(budget, step, seconds, tests=None, slowest=None, stretch=1, stretch_test=1, cold=False):
    """Every reason why this step breaks its budget. A missing limit or a missing time is one."""
    out = []
    limit = budget["coldSeconds"][step] if cold else limit_of(budget, step)
    if limit is None:
        out.append(f"{step} has no limit in {NAME}")
    elif seconds is None:
        out.append(f"{step} has no time")
    elif seconds > limit * stretch:
        was = budget.get("measured", {}).get(f"{step} cold" if cold else step)
        then = f"; it took {was} when the limit was set" if was is not None else ""
        if stretch > 1:
            then += f" (stretched to {limit * stretch:.1f}, this machine is slower)"
        kind = " with empty caches" if cold else ""
        out.append(f"{step} took {seconds:.1f} CPU seconds{kind}, the limit is {limit}{then}")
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


def over_ceiling(budget, kind, seconds, steps, stretch=1):
    """Why the whole check breaks its ceiling, with the steps that are new since it was set."""
    limits, measured = budget.get("ceiling", {}), budget.get("measured", {})
    limit = limits.get(kind, limits.get("otherwise"))
    if limit is None:
        return [f"the whole check has no ceiling for a run of kind {kind} in {NAME}"]
    # What a step may cost more because its caches were empty, the whole check may cost more.
    cold = {s["step"] for s in steps if s.get("cold")}
    limit += sum(max(budget["coldSeconds"][s] - (limit_of(budget, s) or 0), 0) for s in cold)
    if seconds <= limit * stretch:
        return []
    out = f"the whole check ({kind}) took {seconds:.1f} CPU seconds, the ceiling is {limit}"
    if f"whole {kind}" in measured:
        out += f"; it took {measured[f'whole {kind}']} when the ceiling was set"
    if stretch > 1:
        out += f" (stretched to {limit * stretch:.1f}, this machine is slower)"
    named = [s for s in sorted(steps, key=lambda s: -(s["cpu"] or 0)) if s["cpu"] is not None]
    if named:
        largest = ", ".join(f"{s['step']} {s['cpu']:.0f}" for s in named[:5])
        out += f". Its largest steps: {largest}"
    known = {n for k, v in measured.items() for n in (v if isinstance(v, dict) else [k])}
    new = sorted({s["step"] for s in steps} - known)
    if new:
        out += f". Without a measured time, so perhaps new: {', '.join(new[:8])}"
    return [out]


def bad_raise(was, now, files):
    """Why the limits `now` may not replace `was`: a higher one comes alone, with a new reason."""
    if was is None:
        return None
    higher = []
    if pace_of_limits(now) < pace_of_limits(was):
        higher.append(f"pace {pace_of_limits(was)} -> {pace_of_limits(now)}")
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


def git(*args, stdin=None):
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False, input=stdin)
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


def content_id(budget, step, command=(), pytest=False):
    """Two runs of a step have the same id when they ran the same version of it."""
    root, words, files = top().resolve(), [], []
    for word in command:
        path = Path(word)
        if len(word) < 200 and path.exists():
            if pytest and (path.is_dir() or path.suffix == ".py"):
                continue  # the tests a run chose
            if path.is_file() and path.resolve().is_relative_to(root):
                files.append(str(path.resolve().relative_to(root)))
            word = path.name
        elif pytest and "::" in word:
            continue
        # A folder outside the repository differs from machine to machine.
        word = re.sub(r"(?<![\w.])/(?:[^\s/'\"]+/)+", "", word)
        words.append(re.sub(r"^python[\d.]*$", "python", word))
    patterns = [*files, *budget.get("holds", {}).get(step, [])]
    blobs = ""
    if patterns:
        here = ("-C", str(root))
        listed = git(*here, "ls-files", "-co", "--exclude-standard", "--", *patterns) or ""
        there = [f for f in sorted(set(listed.splitlines())) if (root / f).is_file()]
        hashed = git(*here, "hash-object", "--stdin-paths", stdin="\n".join(there))
        blobs = "\n".join(there) + (hashed or "")
    return hashlib.sha256(json.dumps([words, blobs]).encode()).hexdigest()[:12]


def note(**line):
    """Add a line to the record of the run this is part of, if it is part of one."""
    if in_a_run():
        with open(ENV[RUN], "a") as file:
            file.write(json.dumps(line) + "\n")


def in_a_run():
    return bool(ENV.get(RUN)) and ENV.get(RUN_ROOT) == str(top())


def so_far(root):
    """CPU seconds of process `root`'s children and of all they started, while they still run."""
    table = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            text = stat.read_text()
        except OSError:
            continue  # it ended
        fields = text[text.rindex(")") + 2 :].split()
        own, waited_for = (sum(map(int, fields[at : at + 2])) for at in (11, 13))
        table[int(stat.parent.name)] = (int(fields[1]), own, waited_for)
    total, mine, grew = table[root][2], {root}, True
    while grew:
        more = {pid for pid, (parent, *_) in table.items() if parent in mine} - mine
        total += sum(table[pid][1] + table[pid][2] for pid in more)
        mine |= more
        grew = bool(more)
    return total / os.sysconf("SC_CLK_TCK")


def ceiling():
    """Judge the whole check before its end. `whole` then takes this answer for its own."""
    if not in_a_run() or sys.platform != "linux":
        return 0  # `whole` judges at the end
    lines = [json.loads(line) for line in Path(ENV[RUN]).read_text().splitlines()]
    steps = [line for line in lines if "step" in line]
    budget = read_budget()
    paces = sorted([pace() / PACE, *(s.get("pace", s["slow"]) for s in steps)])
    stretch = stretch_of(paces[len(paces) * 3 // 4], pace_of_limits(budget))
    seconds = so_far(int(ENV[RUN_PID]))
    kind = kind_of(lines, ENV.get("CHECK_RUN_KIND"))
    wrong = over_ceiling(budget, kind, seconds, steps, stretch)
    print(f"[budget] so far {seconds:.1f} CPU seconds ({kind})", flush=True)
    note(judged=bool(wrong))
    return fail(wrong) if wrong else 0


def kind_of(lines, given):
    return next((line["kind"] for line in reversed(lines) if "kind" in line), given)


def told(steps, lines):
    """Put what a command said about itself with the step it ran in."""
    for line in lines:
        step = next((s for s in reversed(steps) if s["step"] == line.get("of")), None)
        if step and "tests" in line:
            step["tests"] = (step.get("tests") or 0) + line["tests"]
        if step and "waited" in line:
            step["waited"] = round(step.get("waited", 0) + line["waited"], 1)
            step["ran"] = round(step["ran"] - line["waited"], 1)


def whole(kind, command):
    """Run the whole check: its record is saved whatever comes out, its ceiling holds if green."""
    budget, root = read_budget(), top()
    now = datetime.now(timezone.utc)  # noqa: UP017 - a Mac has an older Python
    head = (git("rev-parse", "HEAD") or "").strip()
    record = {
        "version": 1,
        "run": f"{now:%Y%m%dT%H%M%SZ}-{os.urandom(3).hex()}",
        "at": f"{now:%Y-%m-%dT%H:%M:%SZ}",
        "commit": head,
        "base": (git("merge-base", "origin/develop", "HEAD") or "").strip() or None,
        "dirty": bool(git("status", "--porcelain")),
        "machine": f"{sys.platform}-{platform.machine()}-{os.cpu_count()}cpu",
        "model": model(),
    }
    with tempfile.TemporaryDirectory(prefix="check-run-") as folder:
        file = Path(folder) / "lines"
        file.touch()
        env = {**ENV, RUN: str(file), RUN_ROOT: str(root), RUN_PID: str(os.getpid())}
        env |= {"CHECK_RUN_KIND": kind}
        env.pop(INSIDE, None)
        before, clock = resource.getrusage(resource.RUSAGE_CHILDREN), time.monotonic()
        busy = machine_busy()
        with Paces() as paces:
            status = call(command, env)
        clock, seconds = time.monotonic() - clock, spent(before)
        worked, stolen = (b - a for a, b in zip(busy, machine_busy())) if busy else (None, None)  # noqa: B905
        lines = [json.loads(line) for line in file.read_text().splitlines()]
    steps = [line for line in lines if "step" in line]
    # Steps may wait beside each other, so only what was said of the whole run counts here.
    waited = sum(line.get("waited", 0) for line in lines if "step" not in line)
    told(steps, lines)
    kind = kind_of(lines, kind)
    judged = status or any("judged" in line for line in lines)
    stretch = paces.step(pace_of_limits(budget))
    wrong = [] if judged else over_ceiling(budget, kind, seconds, steps, stretch)
    code = status if status >= 0 else 128 - status
    record |= {
        "kind": kind,
        "exit": code or int(bool(wrong)),
        "slow": round(paces.step(), 2),
        "pace": round(paces.raw(), 2),
        "cpu": round(seconds, 1),
        "beside": round(max(worked - seconds, 0), 1) if busy else None,
        "stolen": round(stolen, 1) if busy else None,
        "ran": round(clock - waited, 1),
        "waited": round(waited, 1),
        "steps": steps,
    }
    ceiling = budget.get("ceiling", {})
    beside = ""
    if (record["beside"] or 0) > seconds / 10:
        beside = f"other programs, or its own containers, used {record['beside']:.0f} beside it; "
    print(
        f"[budget] whole check ({kind}): {seconds:.1f} CPU seconds, ceiling "
        f"{ceiling.get(kind, ceiling.get('otherwise'))}; {record['ran']:.0f} seconds running, "
        f"{waited:.0f} waiting in line; {len(steps)} steps; {beside}{save(record)}",
        flush=True,
    )
    return fail(wrong) if wrong else code


def save(record):
    """Keep the record in the clone and send it in the background. Never a reason to be red."""
    try:
        common = Path.cwd() / (git("rev-parse", "--git-common-dir") or "").strip()
        folder = common.resolve() / "check-runs"
        folder.mkdir(exist_ok=True)
        waiting = len(list(folder.glob("*.json")))
        part = folder / f"{record['run']}.part"
        part.write_text(json.dumps(record) + "\n")
        part.rename(part.with_suffix(".json"))
        sender = Path(__file__).with_name("check_runs.py")
        if sender.exists():
            with open(folder / "send.log", "w") as log:
                subprocess.Popen(
                    [sys.executable, "-B", str(sender), "send"],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
    except OSError as error:
        return f"its record was NOT saved: {error}"
    late = f" ({waiting} earlier not sent yet, see {folder}/send.log)" if waiting else ""
    return f"record {record['run']}{late}"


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
    A request to stop goes to the command, which knows what it has to stop.
    """
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(SUBREAPER, 1, 0, 0, 0)
    child = subprocess.Popen(command, env=env)

    def pass_on(number, _):
        with contextlib.suppress(ProcessLookupError):
            os.kill(child.pid, number)

    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, pass_on)
    if sys.platform != "linux":
        return child.wait()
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


def spent(before):
    """CPU seconds of the finished children since `before`."""
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    return after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime


def run(step, command, pytest):
    budget = read_budget()
    env, out = dict(ENV), None
    env[INSIDE] = step
    cold = is_cold(budget, step)
    line = {"step": step, "id": content_id(budget, step, command, pytest)}
    if cold:
        line["cold"] = True
    if ENV.get(INSIDE):
        line["inside"] = ENV[INSIDE]
    if pytest:
        for name in (RUN, RUN_ROOT, INSIDE, RUN_PID):  # a test may run a check of its own
            env.pop(name, None)
        out = Path(tempfile.mkdtemp(prefix="check-budget-"))
        plugin = out / "plugin"
        plugin.mkdir()
        shutil.copy(__file__, plugin / "check_budget.py")
        env[OUT] = str(out)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(plugin), env.get("PYTHONPATH")]))
        command = [*command, "-p", "check_budget"]
    try:
        before, clock = resource.getrusage(resource.RUSAGE_CHILDREN), time.monotonic()
        with Paces() as paces:
            status = call(command, env)
        clock, seconds = time.monotonic() - clock, spent(before)
        status = status if status >= 0 else 128 - status
        parts = [json.loads(p.read_text()) for p in out.glob("*.json")] if pytest else []
        tests = sum(p["tests"] for p in parts) if parts else None
        line |= {"cpu": round(seconds, 1), "ran": round(clock, 1), "tests": tests}
        note(**line, slow=round(paces.step(), 2), pace=round(paces.raw(), 2), exit=status)
        if status:
            return status
        slowest = None
        if pytest:
            if not parts:
                return fail([f"{step}: pytest did not report its tests"])
            slowest = sorted((tuple(s) for p in parts for s in p["slowest"]), key=lambda s: -s[1])[
                :5
            ]
    finally:
        if out:
            shutil.rmtree(out, ignore_errors=True)
    limit = f"{budget['coldSeconds'][step]}, empty caches" if cold else limit_of(budget, step)
    text = f"[budget] {step}: {seconds:.1f} CPU seconds, limit {limit}"
    if pytest:
        text += f"; {tests} tests, limit {budget.get('tests', {}).get(step)}"
        if slowest:
            text += (
                f"; slowest {slowest[0][1]:.1f}, limit {budget.get('slowestTest', {}).get(step)}"
                f" ({slowest[0][0]})"
            )
    limits = pace_of_limits(budget)
    stretch = paces.step(limits)
    if stretch > 1.05:
        text += f"; limits stretched {stretch:.2f} times, this machine is slower"
    print(text, flush=True)
    wrong = over(budget, step, seconds, tests, slowest, stretch, paces.one_test(limits), cold)
    return fail(wrong) if wrong else 0


def judge(pairs):
    budget, wrong = read_budget(), []
    for pair in pairs:
        step, _, text = pair.rpartition("=")
        text, _, beside = text.partition("@")
        try:
            seconds, now = float(text), float(beside) / PACE if beside else None
        except ValueError:
            seconds, now = None, None
        # Without a pace of its own a time counts as one from the machine of the limits.
        stretch = stretch_of(now, pace_of_limits(budget)) if now else 1
        limit = limit_of(budget, step)
        print(f"[budget] {step}: {text or 'no time'} CPU seconds, limit {limit}", flush=True)
        note(
            step=step, id=content_id(budget, step), cpu=seconds, slow=round(stretch_of(now or 1), 2)
        )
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

if _pytest and ENV.get(OUT):  # set by run()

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
        out = Path(ENV[OUT])
        if out.is_dir():
            (out / f"{os.getpid()}.json").write_text(json.dumps(_seen))


def main(argv):
    if argv[:1] == ["raised"] and len(argv) < 3:
        return raised(argv[1] if len(argv) == 2 else "origin/develop")
    if argv == ["ceiling"]:
        return ceiling()
    if argv == ["pace"]:
        print(f"{pace():.4f}")
        return 0
    if argv[:1] == ["whole"] and "--" in argv[1:3] and argv[-1] != "--":
        cut = argv.index("--")
        return whole("".join(argv[1:cut]) or "otherwise", argv[cut + 1 :])
    if argv[:1] == ["note"] and len(argv) > 1 and all("=" in word for word in argv[1:]):
        words = dict(word.split("=", 1) for word in argv[1:])
        words |= {key: float(words[key]) for key in ("waited",) if key in words}
        words |= {key: int(words[key]) for key in ("tests",) if key in words}
        if ENV.get(INSIDE):
            words["of"] = ENV[INSIDE]
        note(**words)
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
