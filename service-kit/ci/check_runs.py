"""Send the records of merge checks to where every session can read them, and compare them.

    python3 check_runs.py send                 send the records of this clone that are not sent yet
    python3 check_runs.py report               each step by the versions the runs held, then every
                                               promise in check-budget.json and what was measured
    python3 check_runs.py report --change X [--step STEP] [--kind KIND] [--of cpu|ran|waited]
                          [--promised 30%]     the runs with a change against those without it;
                                               X is a commit, or a pull request as '#123'

`check_budget.py whole` writes a record and starts `send` in the background. The records are on the
branch `check-runs`, one file each, check-runs/<year-month>/<run>.json. Without a network a record
waits in the clone (<git folder>/check-runs) and goes with the next one.

SORTED BY WHAT A RUN HELD, NEVER BY THE CLOCK. On 29 December 2026 runs split at a time of day
looked 6 per cent cheaper; most runs "before" already held the change, and sorted by version the
drop was 32. So a run is WITH a change when its commit contains it, or when each file the change
touched has the change's content there, as in the change's own pull request. A run whose commit
cannot be found is counted and left out, and so is one with files that were not committed.

Runs are compared only with runs of the same kind, the green ones; a run in which a step found its
caches empty is a kind of its own ("full, cold"). A run that took most tests from memory or chose a
few costs little whatever the change did, so on each side only runs that did nearly as much as the
largest one count (ALIKE; tests, or steps where no tests are known). CPU seconds are divided by how
slow the machine was while the step ran. The middle value of each side is shown, and no verdict is
given on fewer than FEWEST runs a side.

A pull request that makes a check faster says so in check-budget.json, and `report` keeps asking:
    "promises": {"#123": {"step": "whole", "kind": "full", "of": "cpu", "drop": "30%"}}
"drop" can also be seconds. "step" is `whole` when not given, "of" is `cpu`: `ran` is by the clock.

The home of this file is ZGTR/foundry-service-template, service-kit/ci/check_runs.py.
Other repositories hold a copy, beside check_budget.py.
"""

import argparse
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from statistics import median

# Not `receipts`: releases read and write that one, and many runs a day would race with them.
BRANCH = "refs/heads/check-runs"
TIP = "refs/check-runs/tip"
FOLDER = "check-runs"
TRUNK = "refs/remotes/origin/develop"
FEWEST = 3
ALIKE = 0.8
WHO = {
    f"GIT_{role}_{what}": value
    for role in ("AUTHOR", "COMMITTER")
    for what, value in (("NAME", "check-runs"), ("EMAIL", "check-runs@localhost"))
}


class GitFailed(Exception):
    pass


def git(*args, stdin=None, env=None, raw=False):
    done = subprocess.run(
        ["git", *args],
        capture_output=True,
        input=stdin.encode() if stdin is not None else None,
        env={**os.environ, **(env or {})},  # noqa: TID251 - git needs its environment
        check=False,
        timeout=120,
    )
    if done.returncode:
        raise GitFailed(f"git {args[0]}: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout if raw else done.stdout.decode().strip()


def outbox():
    return (Path.cwd() / git("rev-parse", "--git-common-dir")).resolve() / FOLDER


def fetch(*refspecs):
    # No FETCH_HEAD, no other ref and no clean-up: a merge may be under way in this clone.
    quiet = ("-c", "gc.auto=0", "-c", "maintenance.auto=false")
    only = ("-q", "--no-tags", "--no-write-fetch-head", "--refmap=")
    git(*quiet, "fetch", *only, "origin", *refspecs)


def fetch_tip():
    """The commit the branch is at, or None when there is no such branch yet."""
    if not git("ls-remote", "origin", BRANCH):
        return None
    fetch(f"+{BRANCH}:{TIP}")
    return git("rev-parse", TIP)


def send(tries=6):
    if "origin" not in git("remote").split():
        return 0
    files = sorted(outbox().glob("*.json"))
    if not files:
        return 0
    entries = []
    for file in files:
        blob = git("hash-object", "-w", str(file))
        month = f"{file.name[:4]}-{file.name[4:6]}"
        entries.append(f"100644 {blob}\t{FOLDER}/{month}/{file.name}")
    for left in reversed(range(tries)):
        try:
            tip = fetch_tip()
            with tempfile.TemporaryDirectory() as folder:
                env = {**WHO, "GIT_INDEX_FILE": str(Path(folder) / "index")}
                git("read-tree", tip or "--empty", env=env)
                git("update-index", "--index-info", stdin="\n".join(entries) + "\n", env=env)
                tree = git("write-tree", env=env)
            parent = ("-p", tip) if tip else ()
            subject = f"{len(files)} check run(s) [skip ci]"
            commit = git("commit-tree", tree, *parent, "-m", subject, env=WHO)
            # No force: when another writer was first this is refused, and goes on top of theirs.
            git("push", "-q", "--no-verify", "origin", f"{commit}:{BRANCH}")
            break
        except GitFailed as error:
            print(error, file=sys.stderr)
            if not left:
                return 1
    for file in files:
        file.unlink(missing_ok=True)
    print(f"sent {len(files)}")
    return 0


def records():
    """Every record that was sent, and those of this clone that were not."""
    found = {}
    if fetch_tip() and git("ls-tree", TIP, FOLDER):
        archive = tarfile.open(fileobj=io.BytesIO(git("archive", TIP, FOLDER, raw=True)))
        for member in archive:
            if member.isfile():
                read_into(found, archive.extractfile(member).read())
    for file in outbox().glob("*.json"):
        read_into(found, file.read_bytes())
    return list(found.values())


def read_into(found, body):
    try:
        record = json.loads(body)
        if record["version"] == 1:
            if any(step.get("cold") for step in record["steps"]):
                record["kind"] += ", cold"
            found[record["run"]] = record
    except (ValueError, KeyError, TypeError):
        print("a record that cannot be read was left out", file=sys.stderr)


def has(commit):
    try:
        git("cat-file", "-e", f"{commit}^{{commit}}")
        return True
    except GitFailed:
        return False


def find_change(name):
    """The commit of `name`: a commit, or the one that landed pull request '#123' on develop."""
    if not name.startswith("#"):
        return git("rev-parse", "--verify", f"{name}^{{commit}}")
    number = name[1:]
    for line in git("log", "--first-parent", "--format=%H %s", TRUNK).splitlines():
        commit, _, subject = line.partition(" ")
        if subject.endswith(f"(#{number})") or subject.startswith(f"Merge pull request #{number} "):
            return commit
    return None


def contents(commit, files):
    return git("ls-tree", "-r", commit, "--", *files)


def contains(commit, change):
    try:
        git("merge-base", "--is-ancestor", change, commit)
        return True
    except GitFailed:
        return False


def held(runs, change):
    """run id -> True, False, or None when the run's commit cannot be found and its base is old."""
    files = git("diff", "--name-only", "--no-renames", f"{change}^1", change).splitlines()
    wanted, answers = contents(change, files), {}
    for commit, base in {run["commit"]: run.get("base") for run in runs}.items():
        if not has(commit):
            try:
                fetch(commit)
            except GitFailed:  # amended since; what it was built on can still say that it held it
                answers[commit] = True if base and has(base) and contains(base, change) else None
                continue
        answers[commit] = contains(commit, change) or contents(commit, files) == wanted
    return {run["run"]: answers[run["commit"]] for run in runs}


def pace_of(run, part):
    """How slow the machine was. `slow` never says less than 1; `pace`, in newer records, does."""
    if part.get("pace"):
        return part["pace"]
    slow = part.get("slow") or 1
    return min(run.get("pace") or 1, 1) if slow == 1 else slow


def cost(run, step, of):
    """What `step` of this run cost, or None when the run did not hold it."""
    parts = [run] if step == "whole" else [s for s in run["steps"] if s["step"] == step]
    values = [
        part[of] / pace_of(run, part) if of == "cpu" else part[of]
        for part in parts
        if part.get(of) is not None
    ]
    return sum(values) if values else None


def size(run, step):
    """How much this run did: its tests, or its steps when it does not know its tests."""
    parts = [s for s in run["steps"] if step in ("whole", s["step"])]
    return sum(s.get("tests") or 0 for s in parts if not s.get("inside")) or len(parts)


def large(side):
    """The costs of the runs that did nearly as much as the largest one, and what that one did."""
    most = max((size for size, _ in side), default=0)
    return [cost for size, cost in side if size >= most * ALIKE], most


def drop_of(text, before):
    """A promise as a share: '30%', or seconds out of `before`."""
    text = str(text)
    return float(text[:-1]) / 100 if text.endswith("%") else float(text) / before


def table(rows):
    widths = [max(len(str(row[i])) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        cells = [str(cell).ljust(width) for cell, width in zip(row, widths)]  # noqa: B905
        print("  " + "  ".join(cells).rstrip())


def compare(runs, name, step, kind, of, promised):
    """One line per kind of run: the middle cost without and with the change, and a verdict."""
    change = find_change(name)
    if change is None:
        return [[name, step, kind or "", "", "", promised or "", "", "not merged yet"]]
    sides = held(runs, change)
    rows = []
    for each in [kind] if kind else sorted({run["kind"] for run in runs}):
        without, with_it, unknown = [], [], 0
        for run in runs:
            value = cost(run, step, of) if run["kind"] == each else None
            if value is None:
                continue
            side = sides[run["run"]]
            unknown += side is None
            if side is not None:
                (with_it if side else without).append((size(run, step), value))
        if not (without or with_it or kind):
            continue
        found = len(without) + len(with_it)
        (without, one), (with_it, other) = large(without), large(with_it)
        small = found - len(without) - len(with_it)
        old, new = (f"{median(v):.0f} ({len(v)})" if v else "- (0)" for v in (without, with_it))
        measured, verdict = "", "no verdict, too few runs"
        if without and with_it and median(without) > 0:
            share = 1 - median(with_it) / median(without)
            measured = f"{share:.0%}"
            if min(one, other) < max(one, other) * ALIKE:
                verdict = f"no verdict, the largest runs did {one} and {other} tests or steps"
            elif min(len(without), len(with_it)) >= FEWEST:
                verdict = "measured"
                if promised:
                    goal = drop_of(promised, median(without))
                    verdict = "kept" if share >= goal else "less than promised"
                    if share < goal / 2:
                        verdict = "MISSED: under half of the promise"
        if small:
            verdict += f"; {small} smaller run(s) left out"
        if unknown:
            verdict += f"; {unknown} run(s) whose commit is gone"
        rows.append([name, step, each, old, new, promised or "", measured, verdict])
    return rows


def versions(runs, last=3):
    """Per step its newest versions, in the order develop held them."""
    order = {c: n for n, c in enumerate(git("rev-list", "--reverse", TRUNK).splitlines())}
    seen = {}
    for run in runs:
        for part in run["steps"]:
            seen.setdefault((part["step"], part.get("id") or "-"), []).append((run, part))
    rows, steps = [["step", "version", "runs", "CPU s", "clock s", "tests", "since"]], {}
    for (step, version), found in seen.items():
        first = min((run.get("base") or "" for run, _ in found), key=lambda c: order.get(c, -1))
        steps.setdefault(step, []).append((order.get(first, -1), version, first, found))
    for step in sorted(steps):
        for _, version, first, found in sorted(steps[step], key=lambda v: v[0])[-last:]:
            most = max(part.get("tests") or 0 for _, part in found)
            found = [(r, p) for r, p in found if (p.get("tests") or 0) >= most * ALIKE]
            row = [step, version, len(found)]
            cpu = [p["cpu"] / pace_of(r, p) for r, p in found if p.get("cpu") is not None]
            row.append(f"{median(cpu):.1f}" if cpu else "-")
            for what in ("ran", "tests"):
                values = [p[what] for _, p in found if p.get(what) is not None]
                row.append(f"{median(values):.0f}" if values else "-")
            rows.append([*row, first[:10]])
    return rows


def report(args):
    if git("rev-parse", "--is-shallow-repository") == "true":
        print("the history of this clone is cut; run: git fetch --unshallow", file=sys.stderr)
        return 2
    fetch(f"+refs/heads/develop:{TRUNK}")
    every = records()
    runs = [r for r in every if r["exit"] == 0 and not r["dirty"]]
    red, dirty = sum(r["exit"] != 0 for r in every), sum(r["dirty"] for r in every)
    print(f"{len(every)} recorded runs, {len(runs)} compared; {red} red, {dirty} not committed")
    head = [["change", "step", "kind", "without (runs)", "with (runs)", "promised", "measured", ""]]
    if args.change:
        table(head + compare(runs, args.change, args.step, args.kind, args.of, args.promised))
        return 0
    if not runs:
        return 0
    print("\nTHE WHOLE CHECK, middle values of all runs")
    rows = [["kind", "machine", "runs", "CPU s", "running s", "waiting s"]]
    for kind, machine in sorted({(r["kind"], r["machine"]) for r in runs}):
        group = [r for r in runs if (r["kind"], r["machine"]) == (kind, machine)]
        values = [median(cost(r, "whole", of) for r in group) for of in ("cpu", "ran", "waited")]
        rows.append([kind, machine, len(group), *(f"{value:.0f}" for value in values)])
    table(rows)
    print("\nSTEPS BY VERSION, the newest last")
    table(versions(runs))
    top = Path(git("rev-parse", "--show-toplevel"))
    budget = json.loads((top / "check-budget.json").read_text())
    if budget.get("promises"):
        print("\nPROMISED AND MEASURED")
        for name, says in budget["promises"].items():
            step, of = says.get("step", "whole"), says.get("of", "cpu")
            head += compare(runs, name, step, says.get("kind"), of, says["drop"])
        table(head)
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("send")
    asked = commands.add_parser("report")
    asked.add_argument("--change")
    asked.add_argument("--step", default="whole")
    asked.add_argument("--kind")
    asked.add_argument("--of", choices=("cpu", "ran", "waited"), default="cpu")
    asked.add_argument("--promised")
    args = parser.parse_args(argv)
    try:
        return send() if args.command == "send" else report(args)
    except (GitFailed, subprocess.TimeoutExpired) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
