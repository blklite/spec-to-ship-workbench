"""Shared test helpers: the repo root and a bash finder for the shell tests.

The shell tests need a real bash. The finder is the one of the secret guard
(wb/guard.py): it never uses ``shutil.which("bash")``: on Windows that can find
the WSL launcher stub, which runs a different system. Order: env
``WORKBENCH_BASH``; on Windows, Git for Windows ``bin/bash.exe`` (derived from
``git --exec-path``, then the default install folder); on other systems
``/bin/bash`` or ``/usr/bin/bash``. If none exists, the shell tests skip with a
reason.

Each test runs with CLAUDE_CONFIG_DIR in a temporary folder that holds a fake
.credentials.json, so that no test reads the credentials of the host, and with a disk whose free
inodes and space are fine, and with a doctor that finds no fault (a test marked real_doctor opts out).
The deploy lock of wb/run.py is a file in a temporary folder, never the one of the code root: the test patches
run.deploy_lock_path, and a test-only sitecustomize.py on PYTHONPATH patches it in the child processes too.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest

from wb.guard import find_bash  # noqa: F401 (the shell tests and test_bash_finder use it)

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def bash() -> str:
    path, reason = find_bash()
    if path is None:
        pytest.skip(f"shell test skipped: {reason}")
    return path


@pytest.fixture(scope="session")
def root() -> Path:
    return ROOT


def pytest_configure(config):
    config.addinivalue_line("markers", "real_doctor: the test runs the real doctor.problems (wb/doctor.py)")


@pytest.fixture(autouse=True)
def fine_doctor(request, monkeypatch):
    """wb intake calls doctor.problems: each test sees a host with no doctor FAIL, unless marked real_doctor."""
    if request.node.get_closest_marker("real_doctor") is None:
        from wb import doctor

        monkeypatch.setattr(doctor, "problems", lambda cfg, personas, repo=None, url=None: [])


@pytest.fixture(autouse=True)
def fine_disk(monkeypatch):
    """Each test sees a disk with free inodes and space: the check of wb/scratch.py never reads the host's."""
    from wb import scratch

    monkeypatch.setattr(scratch, "statfs", lambda path: (10 ** 9, 10 ** 9))


# The sitecustomize.py of the child processes of a test: when the child imports wb.run, deploy_lock_path
# becomes the file of TEST_DEPLOY_LOCK. Only this file reads that env: no code of wb reads it. A sitecustomize that
# this one hides on sys.path still runs.
TEST_DEPLOY_LOCK = "WORKBENCH_TEST_DEPLOY_LOCK"
DEPLOY_SITE = f'''import importlib.machinery, importlib.util, os, sys
from pathlib import Path

class _DeployLockPatch:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name != "wb.run" or not os.environ.get({TEST_DEPLOY_LOCK!r}):
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None:
            return spec
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            module.deploy_lock_path = lambda: Path(os.environ[{TEST_DEPLOY_LOCK!r}])

        spec.loader.exec_module = exec_module
        return spec

sys.meta_path.insert(0, _DeployLockPatch)
_here = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.machinery.PathFinder.find_spec(
    "sitecustomize", [p for p in sys.path if os.path.abspath(p or ".") != _here])
if _spec is not None and _spec.loader is not None:
    _spec.loader.exec_module(importlib.util.module_from_spec(_spec))
'''


@pytest.fixture(scope="session")
def deploy_site(tmp_path_factory) -> Path:
    """A folder with the sitecustomize.py of DEPLOY_SITE, for the PYTHONPATH of the child processes."""
    folder = tmp_path_factory.mktemp("deploy-site")
    (folder / "sitecustomize.py").write_text(DEPLOY_SITE, encoding="utf-8")
    return folder


@pytest.fixture(autouse=True)
def no_real_deploy_lock(tmp_path_factory, monkeypatch, deploy_site) -> Path:
    """run.deploy_lock_path: a file in a temporary folder, so a test run during a deploy never meets its lock. The
    child processes of a test get it through the sitecustomize of deploy_site (a child run with -I or -E does not)."""
    from wb import run

    path = tmp_path_factory.mktemp("deploy") / "wb-deploy.flock"
    monkeypatch.setattr(run, "deploy_lock_path", lambda: path)
    monkeypatch.setenv(TEST_DEPLOY_LOCK, str(path))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        [str(deploy_site)] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])))
    return path


@pytest.fixture(autouse=True)
def fake_claude_credentials(tmp_path_factory, monkeypatch) -> Path:
    """CLAUDE_CONFIG_DIR: a temporary folder with a fake .credentials.json; the value is made at run time."""
    folder = tmp_path_factory.mktemp("claude-config")
    token = {"accessToken": "wbtest" + uuid.uuid4().hex, "expiresAt": 1, "scopes": ["user:inference"]}
    (folder / ".credentials.json").write_text(json.dumps({"claudeAiOauth": token}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    return folder


@pytest.fixture(autouse=True)
def no_real_quota_source(monkeypatch) -> None:
    """No test calls a real codex or agy: the 2 sources of wb/usage.py that start a program give no sample.
    The claude source reads only the step streams of the state home of the test."""
    from wb import usage
    monkeypatch.setitem(usage.SOURCES, "codex", lambda cfg, now, probe: [])
    monkeypatch.setitem(usage.SOURCES, "antigravity", lambda cfg, now, probe: [])


def load_denylist() -> list[tuple[str, str]] | None:
    """The (class, word) pairs of the local list named by WORKBENCH_DENYLIST.

    None when the env var is not set. The words are never printed by a test:
    a failure names the class and the file only.
    """
    name = os.environ.get("WORKBENCH_DENYLIST")
    if not name:
        return None
    pairs = []
    for line in Path(name).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        cls, word = line.split(None, 1)  # same rule as the scan: any white space
        pairs.append((cls, word.strip()))
    return pairs


def denylist_hits(text: str, pairs: list[tuple[str, str]]) -> list[str]:
    """The classes of the private words found whole-word, case-insensitive."""
    import re

    hits = []
    for cls, word in pairs:
        if re.search(r"(?<![A-Za-z0-9_])" + re.escape(word) + r"(?![A-Za-z0-9_])", text, re.I):
            hits.append(cls)
    return hits
