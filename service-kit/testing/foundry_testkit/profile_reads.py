"""Which test files asked for the seed profile: the record `verify.sh` narrows its second pass by.

`verify.sh` runs the suite under `SEED_PROFILE=fake` and again under `real`. A test that never
asks for the profile does the same work both times. With `VERIFY_SECOND_PASS=readers` the first
pass names a record file in `FOUNDRY_PROFILE_READS`, `active_profile()` calls `note()`, and
`ci/second_pass.py` turns the record into the files the second pass must run.

THE RECORD SAYS `*` WHEN ONE FILE CANNOT ANSWER, which makes the second pass run everything:
a read while no test is running (at import, at collection), and a read while a fixture wider than
one test is being set up, because every later test that shares the fixture depends on it too and
none of them asks again. `ARMED` is written by the plugin that sees those fixtures. A record
without it comes from a run that could not have noticed one, so it is not believed.
"""

from __future__ import annotations

import os

RECORD_ENV = "FOUNDRY_PROFILE_READS"
ARMED = "armed"
EVERYTHING = "*"

_wide_fixtures: list[str] = []


def _write(line: str) -> None:
    record = os.environ.get(RECORD_ENV)
    if record:
        # One short append per line, so parallel test workers can share the file.
        with open(record, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def arm() -> None:
    _write(ARMED)


def enter_fixture(scope: str) -> None:
    _wide_fixtures.append(scope)


def leave_fixture() -> None:
    _wide_fixtures.pop()


def note() -> None:
    """Record the running test's file as one that reads the profile."""
    test = os.environ.get("PYTEST_CURRENT_TEST", "")
    wide = any(scope != "function" for scope in _wide_fixtures)
    _write(test.split("::", 1)[0] if "::" in test and not wide else EVERYTHING)
