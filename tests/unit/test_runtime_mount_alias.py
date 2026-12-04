import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from test_ai_workflow import REPO_ROOT, _snapshot_tree


pytestmark = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="requires a qualified lock backend")


@pytest.fixture
def installed(tmp_path):
    root = tmp_path / "Project"
    shutil.copytree(REPO_ROOT / ".aiwf/bin", root / ".aiwf/bin", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(REPO_ROOT / ".aiwf/config.yaml", root / ".aiwf/config.yaml")
    shutil.copy2(REPO_ROOT / "aiwf", root / "aiwf")
    return root


def invoke(source, bound, *args):
    response = subprocess.run([str(source / "aiwf"), "--repo-root", str(bound), *args], cwd=bound,
                              env={**os.environ, "AIWF_PYTHON": sys.executable},
                              capture_output=True, text=True, timeout=20)
    return response.returncode, json.loads(response.stdout)


@pytest.mark.parametrize("spelling", ["symlink", "case"])
def test_two_spellings_of_an_installed_root(installed, spelling):
    alias = installed.with_name("project" if spelling == "case" else "linked")
    if spelling == "symlink":
        alias.symlink_to(installed, target_is_directory=True)
    elif not alias.exists():
        pytest.skip("case-insensitive filesystem required")
    assert alias.samefile(installed)
    tasks = []
    for i, (source, bound) in enumerate(((installed, alias), (alias, installed))):
        rc, context = invoke(source, bound, "query", "context", "--full-workflow")
        assert rc == 0 and context["result"]["mutation_root_writable"]
        rc, receipt = invoke(source, bound, "mutate", "new-task", f"alias_{i}")
        assert rc == 0 and receipt["mutation_state"] == "applied"
        assert not Path(receipt["target"]).is_absolute()
        tasks.append(Path(receipt["target"]).name[:3])
    assert tasks == ["001", "002"]


def test_identical_runtime_copy_in_foreign_root_is_rejected(installed, tmp_path):
    foreign = tmp_path / "other"
    shutil.copytree(installed, foreign)
    before = _snapshot_tree(installed)
    rc, reply = invoke(foreign, installed, "query", "context")
    assert rc == 2 and reply["error"]["code"] == "AIWF-QUERY-001"
    rc, receipt = invoke(foreign, installed, "mutate", "new-task", "foreign_owner")
    assert rc == 2 and receipt["mutation_state"] == "not_applied"
    assert receipt["diagnostics"][0]["code"] == "AIWF-MUTATION-ERROR"
    assert _snapshot_tree(installed) == before
