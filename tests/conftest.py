from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures_gen import FixtureBundle, generate_all

ROOT = Path(__file__).resolve().parent.parent


def _engine_source_hashes() -> dict[str, str]:
    engine_dir = ROOT / "hmb_engine"
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(engine_dir.glob("*.py"))
        if path.is_file()
    }


@pytest.fixture(scope="session", autouse=True)
def _engine_sources_unchanged_during_session():
    """Part 3 of Task Q (OD-114): no test, import or tool may modify engine
    sources while the suite runs. Hashes are taken before collection's first
    test runs and compared after the last one."""
    before = _engine_source_hashes()
    yield
    after = _engine_source_hashes()
    changed = sorted(name for name in before if before[name] != after.get(name))
    added = sorted(name for name in after if name not in before)
    removed = sorted(name for name in before if name not in after)
    assert not changed and not added and not removed, (
        f"hmb_engine sources changed during the pytest session: changed={changed} added={added} removed={removed}"
    )


@pytest.fixture(scope="session")
def fixtures(tmp_path_factory: pytest.TempPathFactory) -> FixtureBundle:
    folder = tmp_path_factory.mktemp("synthetic_fixtures")
    return generate_all(folder)



def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "hmb_engine", *args],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
