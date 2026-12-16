"""Run a task's sandboxed command on a Slurm cluster, for checks too long or too wide for this
machine. Same isolation as the local bubblewrap sandbox: no network, the task's files read-only,
writes only to scratch/. The cluster is reached over SSH (the operator's account); the settings
are in the worker config (`cluster`), never in the repository.

A job runs as an array of `tasks` copies of the command (TASK_ID / TASK_COUNT in the environment)
on a private copy of the workspace on the cluster's shared file system. `submit` copies files/
and scratch/ there and queues the job; `collect` waits a bounded time, then copies scratch/ back
(no symlinks, size-capped) with the logs under scratch/cluster-<job>/.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
import time
from pathlib import Path

from .config import ClusterConfig

# One task of the job: $1 is the job's directory with cmd (NUL-separated argv), files/, scratch/.
JOB_SCRIPT = r"""#!/bin/bash
set -u
R=$1; BW=$2; RO=$3; XPATH=$4; CAP_KB=$5; FSIZE_KB=$6
T=${SLURM_ARRAY_TASK_ID:-0}; N=${SLURM_ARRAY_TASK_COUNT:-1}
mapfile -d '' -t CMD < "$R/cmd"
binds=()
set -f; IFS=:
for p in /usr /bin /lib /lib64 /sbin /etc/alternatives /etc/ld.so.cache $RO; do
  [ -e "$p" ] && binds+=(--ro-bind "$p" "$p")
done
set +f; unset IFS
ulimit -c 0
ulimit -f "$FSIZE_KB"
# bubblewrap 0.4 (EL8) has no --clearenv: it starts with an empty environment instead
env -i "$BW" --unshare-all --die-with-parent --new-session "${binds[@]}" \
  --proc /proc --dev /dev --tmpfs /tmp \
  --ro-bind "$R/files" "$R/files" --bind "$R/scratch" "$R/scratch" --chdir "$R/scratch" \
  --setenv HOME "$R/scratch" --setenv TMPDIR /tmp --setenv PATH "$XPATH" --setenv LANG C.UTF-8 \
  --setenv TASK_ID "$T" --setenv TASK_COUNT "$N" --setenv OMP_NUM_THREADS "${SLURM_CPUS_PER_TASK:-1}" \
  "${CMD[@]}" &
pid=$!
# scratch/ is on the shared file system: stop the run before it fills it
while kill -0 "$pid" 2>/dev/null; do
  sleep 15
  used=$(du -sk "$R/scratch" 2>/dev/null | cut -f1)
  if [ "${used:-0}" -gt "$CAP_KB" ]; then
    echo "[cluster: scratch/ over $CAP_KB KiB, killed]" >&2
    kill -KILL "$pid"
  fi
done
wait "$pid"; rc=$?
echo "$rc" > "$R/out/$T.rc"
exit "$rc"
"""

STILL_RUNNING = 75  # exit code when the job has not finished yet (EX_TEMPFAIL)
RSYNC = ["rsync", "-rtp", "--no-links", "--chmod=go-rwx"]


class ClusterError(RuntimeError):
    pass


def _remote_dir(cfg: ClusterConfig, ws: Path) -> str:
    return f"{cfg.root}/ws/{ws.name}"


def _ssh(cfg: ClusterConfig, *commands: list[str], stdin: bytes | None = None) -> str:
    script = " && ".join(shlex.join(c) for c in commands)
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", cfg.host, "umask 077 && " + script],
        input=stdin, capture_output=True, timeout=300,
    )
    if proc.returncode != 0:
        raise ClusterError(f"ssh {cfg.host}: {proc.stderr.decode(errors='replace').strip()[-2000:]}")
    return proc.stdout.decode(errors="replace")


def _rsync(cfg: ClusterConfig, *args: str) -> None:
    proc = subprocess.run([*RSYNC, "-e", "ssh -o BatchMode=yes", *args], capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        raise ClusterError(f"rsync: {proc.stderr.strip()[-2000:]}")


def _running(cfg: ClusterConfig, job: str) -> bool:
    return bool(_ssh(cfg, ["squeue", "-h", "-j", job, "-o", "%i"]).strip())


def submit(cfg: ClusterConfig, ws: Path, command: list[str], minutes: float, ram_gb: float, cores: int, tasks: int) -> str:
    if not command:
        raise ClusterError("give the command after --")
    if minutes > cfg.max_minutes or cores > cfg.max_cores or ram_gb > cfg.max_ram_gb or tasks > cfg.max_tasks:
        raise ClusterError(
            f"limits: at most {cfg.max_minutes} minutes, {cfg.max_cores} cores, {cfg.max_ram_gb} GB, {cfg.max_tasks} tasks"
        )
    remote = _remote_dir(cfg, ws)
    _ssh(cfg, ["mkdir", "-p", f"{remote}/files", f"{remote}/scratch"])
    marker = _ssh(cfg, ["bash", "-c", f"cat {shlex.quote(remote + '/job')} 2>/dev/null || true"]).strip()
    if marker and _running(cfg, marker):
        raise ClusterError(f"job {marker} of this workspace is still running; collect it first (--job {marker})")
    _rsync(cfg, "--delete", f"{ws}/files/", f"{cfg.host}:{remote}/files/")
    _rsync(cfg, f"{ws}/scratch/", f"{cfg.host}:{remote}/scratch/")
    argv = b"".join(arg.encode() + b"\0" for arg in command)
    _ssh(cfg, ["rm", "-rf", f"{remote}/out"], ["mkdir", f"{remote}/out"], ["tee", f"{remote}/cmd"], stdin=argv)
    _ssh(cfg, ["tee", f"{remote}/job.sh"], ["chmod", "700", f"{remote}/job.sh"], stdin=JOB_SCRIPT.encode())
    path = ":".join([*cfg.path, "/usr/bin", "/bin"])
    job = _ssh(cfg, [
        "sbatch", "--parsable", "-p", ",".join(cfg.partitions), "-J", f"pxv-{ws.name[:8]}",
        "-t", str(max(1, int(minutes))), "-c", str(cores), f"--mem={max(1, int(ram_gb * 1024))}M",
        f"--array=0-{tasks - 1}%{cfg.max_running}", "-o", f"{remote}/out/%a.out", "-e", f"{remote}/out/%a.err",
        f"{remote}/job.sh", remote, cfg.bwrap, ":".join(cfg.ro_paths), path,
        str(int(cfg.scratch_cap_gb * 1024 * 1024)), str(int(cfg.file_cap_gb * 1024 * 1024)),
    ]).strip().split(";")[0]
    _ssh(cfg, ["tee", f"{remote}/job"], stdin=job.encode())
    return job


def collect(cfg: ClusterConfig, ws: Path, job: str, wait_s: float) -> int:
    """Wait up to wait_s for the job; then copy scratch/ and the logs back. The exit code is the
    largest of the tasks' exit codes, or STILL_RUNNING."""
    if not job.isdigit():
        raise ClusterError("a job id is a number")
    remote = _remote_dir(cfg, ws)
    deadline = time.monotonic() + wait_s
    while _running(cfg, job):
        if time.monotonic() > deadline:
            print(f"[cluster: job {job} is still running; collect it with --job {job}]", file=sys.stderr)
            return STILL_RUNNING
        time.sleep(20)
    if _ssh(cfg, ["bash", "-c", f"cat {shlex.quote(remote + '/job')} 2>/dev/null || true"]).strip() != job:
        raise ClusterError(f"job {job} is not this workspace's pending job (already collected?)")
    used_kb = int(_ssh(cfg, ["du", "-sk", f"{remote}/scratch"]).split()[0])
    logs = ws / "scratch" / f"cluster-{job}"
    logs.mkdir(parents=True, exist_ok=True)
    _rsync(cfg, f"{cfg.host}:{remote}/out/", f"{logs}/")
    if used_kb > cfg.fetch_cap_gb * 1024 * 1024:
        print(f"[cluster: scratch/ is {used_kb // 1024} MiB, over the {cfg.fetch_cap_gb} GB copy limit: not copied back]", file=sys.stderr)
    else:
        _rsync(cfg, f"--max-size={int(cfg.file_cap_gb * 1024)}M", f"{cfg.host}:{remote}/scratch/", f"{ws}/scratch/")
    codes = {}
    for rc in sorted(logs.glob("*.rc")):
        text = rc.read_text().strip()
        codes[rc.stem] = int(text) if text.lstrip("-").isdigit() else 1
    states = _ssh(cfg, ["sacct", "-n", "-X", "-P", "-j", job, "-o", "JobID,State"])
    failed = dict(line.split("|", 1) for line in states.splitlines() if "|" in line and "COMPLETED" not in line)
    tasks = sorted(int(p.stem) for p in logs.glob("*.out") if p.stem.isdigit())
    if len(tasks) == 1:
        for name, stream, keep in ((f"{tasks[0]}.out", sys.stdout, 200_000), (f"{tasks[0]}.err", sys.stderr, 50_000)):
            if (logs / name).exists():
                stream.write((logs / name).read_text(errors="replace")[-keep:])
    else:
        bad = {t: c for t, c in codes.items() if c != 0}
        print(f"[cluster: {len(tasks)} tasks, {len(codes)} finished, nonzero exit: {bad or 'none'}; logs in {logs}]")
    for task, state in failed.items():
        print(f"[cluster: {task} {state}]", file=sys.stderr)
    _ssh(cfg, ["rm", "-f", f"{remote}/job"])
    worst = max(codes.values(), default=1)
    return max(worst, 1) if failed else worst
