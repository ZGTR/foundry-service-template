"""The test files `verify.sh`'s second pass must run, from the record of its first.

    python service-kit/ci/second_pass.py <record>

Exit 0 prints the files, one per line. Exit 1 prints nothing and says on stderr why the second
pass must run the whole suite; any doubt is that answer. The record is written by
`testing/foundry_testkit/profile_reads.py`, whose header says what it can and cannot see.

What a record cannot see is code that reads the variable itself instead of calling
`active_profile()`. So every Python or shell file that NAMES the variable is found here: a test
file is added to the answer, a script adds the test files that name the script, and anything else
under `tests/` or `src/` (a conftest, a support module) is a doubt.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

VARIABLE = "SEED_PROFILE"
ARMED = "armed"
EVERYTHING = "*"


class Everything(Exception):
    """The whole suite must run; the message says why."""


def recorded(record: Path) -> set[str]:
    text = record.read_text(encoding="utf-8") if record.is_file() else ""
    lines = set(text.splitlines())
    if ARMED not in lines:
        raise Everything("the first pass kept no record (is foundry_testkit.real_profile loaded?)")
    if EVERYTHING in lines:
        raise Everything("the profile was read outside a test, or by a fixture tests share")
    files = lines - {ARMED}
    if not files:
        raise Everything("no test read the profile")
    return files


def names_the_variable(path: Path) -> bool:
    source = path.read_text(encoding="utf-8")
    if VARIABLE not in source:
        return False
    if path.suffix != ".py":
        code = [line for line in source.splitlines() if not line.lstrip().startswith("#")]
        return VARIABLE in "\n".join(code)
    # A string that IS the variable or sets it, so a docstring or a message about it does not count.
    return any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and (node.value == VARIABLE or node.value.startswith(f"{VARIABLE}="))
        for node in ast.walk(ast.parse(source))
    )


def _sources(root: Path, folder: str) -> list[Path]:
    return [p for p in sorted((root / folder).rglob("*")) if p.suffix in (".py", ".sh")]


def _is_test_file(path: Path) -> bool:
    return path.name.startswith("test_") and path.suffix == ".py"


def readers(root: Path, record: Path) -> list[str]:
    files = recorded(record)
    tests = _sources(root, "tests")
    for path in [*tests, *_sources(root, "src")]:
        if names_the_variable(path):
            relative = path.relative_to(root).as_posix()
            if not (_is_test_file(path) and relative.startswith("tests/")):
                raise Everything(f"{relative} names {VARIABLE} itself")
            files.add(relative)
    for script in filter(names_the_variable, _sources(root, "scripts")):
        files |= {
            p.relative_to(root).as_posix()
            for p in tests
            if _is_test_file(p) and script.stem in p.read_text(encoding="utf-8")
        }
    for name in files:
        if not (name.startswith("tests/") and (root / name).is_file()):
            raise Everything(f"the record names {name}, which is not a test file here")
    return sorted(files)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: second_pass.py <record>", file=sys.stderr)
        return 2
    try:
        files = readers(Path.cwd(), Path(argv[0]))
    except (Everything, OSError, SyntaxError, UnicodeDecodeError) as exc:
        print(f"second pass runs every test: {exc}", file=sys.stderr)
        return 1
    print("\n".join(files))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
