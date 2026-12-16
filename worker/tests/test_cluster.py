"""The cluster sandbox: its job script parses, and a weekly workspace finds its worker's cluster."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from proofxiv_worker import cluster, config


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_job_script_parses(tmp_path):
    script = tmp_path / "job.sh"
    script.write_text(cluster.JOB_SCRIPT)
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0


def test_workspace_finds_the_preparing_home(tmp_path, monkeypatch):
    monkeypatch.setenv("PROOFXIV_HOME", str(tmp_path / "elsewhere"))
    home = tmp_path / "trusted"
    ws = home / "work" / "weekly" / "run-1" / "task-1"
    ws.mkdir(parents=True)
    assert config.cluster_for(ws) is None
    settings = {"host": "u@login", "root": "/shared/pxv", "partitions": ["a", "b"]}
    (home / "config.json").write_text(json.dumps({"cluster": settings}))
    found = config.cluster_for(ws)
    assert found is not None and found.host == "u@login" and found.partitions == ["a", "b"]
    # an ordinary directory does not pick up a config two levels up
    assert config.cluster_for(home / "work" / "other") is None
