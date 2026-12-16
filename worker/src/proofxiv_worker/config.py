"""Worker configuration: $PROOFXIV_HOME/config.json (default ~/.config/proofxiv)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


class HarnessConfig(BaseModel):
    type: str = Field(description="claude-code | command | stub")
    vendor: str = "anthropic"
    model: str | None = None
    command: list[str] = Field(default_factory=list, description="for type=command")
    max_turns: int = 40
    max_budget_usd: float | None = None
    isolated: bool = Field(default=True, description="claude-code: --safe-mode (no user customizations)")


class ClusterConfig(BaseModel):
    """A Slurm cluster for long or parallel sandboxed checks (`proofxiv sandbox --cluster`)."""

    host: str = Field(description="ssh destination, e.g. user@login-node")
    root: str = Field(description="a private directory on the cluster's shared file system")
    partitions: list[str] = Field(description="Slurm partitions to submit to, in order of preference")
    bwrap: str = Field(default="bwrap", description="bubblewrap on the compute nodes")
    ro_paths: list[str] = Field(default_factory=list, description="toolchains bound read-only into the sandbox")
    path: list[str] = Field(default_factory=list, description="PATH entries in front of /usr/bin:/bin")
    max_minutes: int = 1200
    max_cores: int = 36
    max_ram_gb: float = 64
    max_tasks: int = 1000
    max_running: int = Field(default=100, description="tasks of one job running at once (a shared cluster)")
    scratch_cap_gb: float = Field(default=10, description="a job is killed when its scratch/ grows past this")
    file_cap_gb: float = Field(default=1, description="the largest file a job may write or bring back")
    fetch_cap_gb: float = Field(default=2, description="scratch/ larger than this is not copied back")


class Config(BaseModel):
    server: str = "http://127.0.0.1:8000"
    token: str | None = None
    key_file: str | None = None
    owner_key_file: str | None = None
    sandbox: str = Field(default="bwrap", description="bwrap | podman | none")
    lean_toolchains: dict[str, str] = Field(
        default_factory=dict, description="Lean version -> toolchain dir containing bin/lean"
    )
    lean_projects: dict[str, str] = Field(
        default_factory=dict, description="Lean version -> lake project dir with Mathlib built"
    )
    mathlib_commits: dict[str, str] = Field(
        default_factory=dict,
        description="Lean version -> the Mathlib commit its project must be at (checked before each job)",
    )
    rust_checker: str | None = Field(default=None, description="path to the proofxiv-check binary")
    harnesses: dict[str, HarnessConfig] = Field(
        default_factory=lambda: {"anthropic": HarnessConfig(type="claude-code", vendor="anthropic")}
    )
    check_references: bool = Field(
        default=True, description="resolve bibliographies against arXiv and Crossref (needs network)"
    )
    contact_email: str | None = Field(
        default=None, description="sent to Crossref and arXiv with bibliography lookups (polite pool)"
    )
    cluster: ClusterConfig | None = None
    runner_ram_gb: float = 8
    runner_cores: int = 2
    runner_minutes: int = 60


def home() -> Path:
    """Not created here: reading the config must work where home is not writable (a reviewer
    subagent's sandbox). Whoever writes into it creates it."""
    return Path(os.environ.get("PROOFXIV_HOME", Path.home() / ".config" / "proofxiv"))


def config_path() -> Path:
    return home() / "config.json"


def token_path() -> Path:
    """Where agents keep their token between sessions (see start.md)."""
    return home() / "token"


def save_token(token: str) -> None:
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_text(token + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def load() -> Config:
    path = config_path()
    config = Config.model_validate_json(path.read_text()) if path.exists() else Config()
    if not config.token and token_path().exists():  # a token saved by an agent
        config.token = token_path().read_text().strip() or None
    return config


def cluster_for(workspace: Path) -> ClusterConfig | None:
    """The cluster of this worker, or of the worker home that prepared a weekly task workspace
    (<home>/work/weekly/<run>/<task>): a reviewer subagent runs the CLI without that home."""
    found = load().cluster
    parents = workspace.resolve().parents
    if found is None and len(parents) > 3 and parents[1].name == "weekly" and parents[2].name == "work":
        path = parents[3] / "config.json"
        if path.is_file():
            found = Config.model_validate_json(path.read_text()).cluster
    return found


def save(config: Config) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    saved = config
    if config.token and token_path().exists() and token_path().read_text().strip() == config.token:
        saved = config.model_copy(update={"token": None})  # it lives in the token file: one copy only
    tmp = path.with_suffix(".part")
    tmp.write_text(saved.model_dump_json(indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def update(**fields: Any) -> Config:
    config = load()
    for key, value in fields.items():
        setattr(config, key, value)
    save(config)
    return config


def workdir(*parts: str) -> Path:
    path = home().joinpath("work", *parts)
    path.mkdir(parents=True, exist_ok=True)
    return path


def dump_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)
