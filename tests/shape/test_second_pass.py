"""`verify.sh`'s narrower second pass runs every test the seed profile can change.

The second pass may leave a test out only if that test never asked for the profile. Each case here
is a way to ask that a simple record would miss, and its answer must be "run everything".
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SECOND_PASS = ROOT / "service-kit/ci/second_pass.py"

# The kit's own hooks, without its containers: `real_profile` would start this checkout's.
CONFTEST = """
import pytest
from foundry_testkit import profile_reads
from foundry_testkit.real_profile import pytest_fixture_setup
from foundry_testkit.seeded_case import active_profile

def pytest_configure(config):
    profile_reads.arm()

@pytest.fixture
def each():
    return active_profile()

@pytest.fixture(scope="module")
def shared():
    return active_profile()
"""
PLAIN = "def test_plain():\n    assert True\n"


def _answer(root: Path, record: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SECOND_PASS), str(record)],
        capture_output=True, text=True, timeout=60, cwd=root,
    )  # fmt: skip


def _tree(root: Path, files: dict[str, str]) -> None:
    files = {"tests/conftest.py": CONFTEST, "tests/test_plain.py": PLAIN, **files}
    for name, source in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(source)
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")


def _run(root: Path, *options: str) -> subprocess.CompletedProcess:
    """A first pass over `root` with the record on, then the answer."""
    record = root / "record"
    path = os.pathsep.join([str(ROOT / "service-kit/testing"), str(ROOT / "src")])
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env |= {"PYTHONPATH": path, "FOUNDRY_PROFILE_READS": str(record), "SEED_PROFILE": "fake"}
    first = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider", *options],
        capture_output=True, text=True, timeout=120, cwd=root, env=env,
    )  # fmt: skip
    assert first.returncode == 0, first.stdout + first.stderr
    return _answer(root, record)


@pytest.mark.parametrize("options", [(), ("-n", "2", "--dist", "loadfile")])
def test_only_the_files_that_asked_run_again(tmp_path: Path, options: tuple[str, ...]) -> None:
    _tree(tmp_path, {
        "tests/test_by_fixture.py": "def test_a(each):\n    assert each == 'fake'\n",
        "tests/test_by_call.py": "from foundry_testkit.seeded_case import active_profile\n"
        "def test_b():\n    assert active_profile() == 'fake'\n",
    })  # fmt: skip

    answer = _run(tmp_path, *options)

    assert answer.returncode == 0, answer.stderr
    assert answer.stdout.split() == ["tests/test_by_call.py", "tests/test_by_fixture.py"]


@pytest.mark.parametrize(
    ("name", "source"),
    [
        # Two tests share one read, and only the first one asks.
        ("tests/test_shared.py", "def test_a(shared):\n    pass\ndef test_b(shared):\n    pass\n"),
        # Read at import, so the skip itself depends on the profile.
        (
            "tests/test_import.py",
            "import pytest\nfrom foundry_testkit.seeded_case import active_profile\n"
            "@pytest.mark.skipif(active_profile() == 'real', reason='x')\n"
            "def test_a():\n    pass\n",
        ),
        # No test asked at all: more likely a broken record than a suite without a profile.
        ("tests/test_other.py", PLAIN),
    ],
    ids=["shared-fixture", "import", "nobody"],
)
def test_a_read_one_file_cannot_answer_for_runs_everything(
    tmp_path: Path, name: str, source: str
) -> None:
    _tree(tmp_path, {name: source})

    answer = _run(tmp_path)

    assert answer.returncode == 1 and answer.stdout == "", answer.stdout + answer.stderr


def _recorded(tmp_path: Path, files: dict[str, str], lines: str = "armed\ntests/test_plain.py\n"):
    _tree(tmp_path, files)
    (tmp_path / "record").write_text(lines)
    return _answer(tmp_path, tmp_path / "record")


READS_IT = "import os\nARM = os.environ.get('SEED_PROFILE')\n"


def test_a_test_file_that_names_the_variable_runs_again(tmp_path: Path) -> None:
    answer = _recorded(tmp_path, {
        "tests/test_direct.py": READS_IT,
        "scripts/seed_tool.py": READS_IT,
        "tests/test_runs_tool.py": "TOOL = 'scripts/seed_tool.py'\n",
        "tests/test_prose.py": '"""About SEED_PROFILE."""\n',
    })  # fmt: skip

    assert answer.stdout.split() == [
        "tests/test_direct.py", "tests/test_plain.py", "tests/test_runs_tool.py",
    ], answer.stderr  # fmt: skip


@pytest.mark.parametrize("name", ["tests/support/arm.py", "tests/unit/conftest.py", "src/app/x.py"])
def test_a_shared_module_that_names_the_variable_runs_everything(tmp_path: Path, name: str) -> None:
    answer = _recorded(tmp_path, {name: READS_IT})

    assert answer.returncode == 1 and name in answer.stderr, answer.stdout + answer.stderr


@pytest.mark.parametrize(
    "lines", ["", "tests/test_plain.py\n", "armed\n*\n", "armed\ntests/test_gone.py\n"],
    ids=["empty", "not-armed", "star", "missing-file"],
)  # fmt: skip
def test_a_record_that_cannot_be_trusted_runs_everything(tmp_path: Path, lines: str) -> None:
    assert _recorded(tmp_path, {}, lines).returncode == 1


def test_no_record_runs_everything(tmp_path: Path) -> None:
    _tree(tmp_path, {})
    assert _answer(tmp_path, tmp_path / "absent").returncode == 1


def test_a_run_that_was_not_asked_for_a_record_writes_none(tmp_path: Path) -> None:
    source = "from foundry_testkit.seeded_case import active_profile; print(active_profile())"
    ours = ("FOUNDRY_PROFILE_READS", "SEED_PROFILE")
    env = {k: v for k, v in os.environ.items() if k not in ours}
    asked = subprocess.run(
        [sys.executable, "-c", source],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
        env=env | {"PYTHONPATH": str(ROOT / "service-kit/testing")},
    )  # fmt: skip

    assert asked.stdout.strip() == "fake", asked.stderr
    assert list(tmp_path.iterdir()) == []
