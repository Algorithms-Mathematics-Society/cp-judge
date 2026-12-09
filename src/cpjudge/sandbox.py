"""Running untrusted programs under isolate.

Everything that is not ours runs here: contestant code, its compiler, and the
setter's checker, interactor, validator and generators. A Polygon package is
code written by a person, and treating it as trusted would hand anybody who
can upload a problem a shell on the judge.

On a judge host (cgroup v2) isolate enforces memory with a cgroup and counts
every thread. Without cgroups (local development) memory is an address-space
rlimit, which is close enough to catch MLE but is not what production does;
``Sandbox.cgroups`` says which one is in force.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

ISOLATE = os.environ.get("CPJUDGE_ISOLATE", "isolate")
SYSTEM_DIRS = [d for d in ("/etc/alternatives",) if Path(d).is_dir()]


class SandboxError(RuntimeError):
    """The sandbox itself failed. Never the submission's fault."""


@dataclass
class Limits:
    time_ms: int
    wall_ms: int
    memory_mb: int
    processes: int = 1
    output_mb: int = 64
    address_space_limit: bool = True


@dataclass
class RunResult:
    status: str
    """``OK``, ``RE`` (non-zero exit), ``SG`` (signal), ``TO`` (time), ``XX``
    (internal), plus ``ML`` derived here from the memory reading."""
    time_ms: int
    wall_ms: int
    memory_kb: int
    exit_code: int
    signal: int
    message: str

    @property
    def ok(self) -> bool:
        return self.status == "OK"


def cgroups_available() -> bool:
    forced = os.environ.get("CPJUDGE_CGROUPS")
    if forced is not None:
        return forced == "1"
    return Path("/sys/fs/cgroup/cgroup.controllers").exists()


def _parse_meta(text: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip()
    return meta


class Sandbox:
    """One isolate box. Not thread-safe; give each worker slot its own ids."""

    def __init__(self, box_id: int, *, cgroups: bool | None = None) -> None:
        self.box_id = box_id
        self.cgroups = cgroups_available() if cgroups is None else cgroups
        self.path: Path | None = None

    def _base(self) -> list[str]:
        argv = [ISOLATE, f"--box-id={self.box_id}"]
        if self.cgroups:
            argv.append("--cg")
        return argv

    def __enter__(self) -> Sandbox:
        self.init()
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()

    def init(self) -> Path:
        # A box left over from a crashed job would make --init fail.
        subprocess.run([*self._base(), "--cleanup"], capture_output=True, check=False)
        proc = subprocess.run([*self._base(), "--init"], capture_output=True, text=True)
        if proc.returncode != 0:
            raise SandboxError(f"isolate --init failed: {proc.stderr.strip()}")
        self.path = Path(proc.stdout.strip()) / "box"
        return self.path

    def cleanup(self) -> None:
        subprocess.run([*self._base(), "--cleanup"], capture_output=True, check=False)
        self.path = None

    @property
    def box(self) -> Path:
        if self.path is None:
            raise SandboxError("sandbox used before init")
        return self.path

    def put(self, name: str, data: bytes | str | Path, *, executable: bool = False) -> Path:
        target = self.box / name
        if isinstance(data, Path):
            shutil.copyfile(data, target)
        elif isinstance(data, str):
            target.write_text(data)
        else:
            target.write_bytes(data)
        os.chmod(target, 0o755 if executable else 0o644)
        return target

    def read(self, name: str, limit: int | None = None) -> bytes:
        path = self.box / name
        if not path.exists():
            return b""
        with path.open("rb") as handle:
            return handle.read(limit) if limit is not None else handle.read()

    def command(
        self,
        argv: list[str],
        limits: Limits,
        *,
        meta: Path,
        stdin: str | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
        env: dict[str, str] | None = None,
        dirs: list[str] | None = None,
    ) -> list[str]:
        """The isolate argv for one run. Separate so interactive runs can
        start two of these with pipes between them."""
        cmd = [
            *self._base(),
            "--run",
            f"--meta={meta}",
            f"--time={limits.time_ms / 1000:.3f}",
            f"--wall-time={limits.wall_ms / 1000:.3f}",
            "--extra-time=0.2",
            f"--fsize={limits.output_mb * 1024}",
            f"--processes={limits.processes}",
            "--stack=0",
            "--env=PATH=/usr/local/bin:/usr/bin:/bin",
            "--env=HOME=/box",
            "--env=LANG=C.UTF-8",
        ]
        if self.cgroups:
            cmd.append(f"--cg-mem={limits.memory_mb * 1024}")
        elif limits.address_space_limit:
            cmd.append(f"--mem={limits.memory_mb * 1024}")
        for key, value in (env or {}).items():
            cmd.append(f"--env={key}={value}")
        # Toolchain paths are symlinks through /etc/alternatives on Debian
        # and Ubuntu. Only symlinks live there, so exposing it costs nothing.
        for directory in [*SYSTEM_DIRS, *(dirs or [])]:
            cmd.append(f"--dir={directory}")
        if stdin is not None:
            cmd.append(f"--stdin={stdin}")
        if stdout is not None:
            cmd.append(f"--stdout={stdout}")
        if stderr is not None:
            cmd.append(f"--stderr={stderr}")
        cmd.append("--")
        cmd.extend(argv)
        return cmd

    def run(
        self,
        argv: list[str],
        limits: Limits,
        *,
        stdin: str | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
        env: dict[str, str] | None = None,
        dirs: list[str] | None = None,
    ) -> RunResult:
        meta = self.box.parent / "meta.txt"
        cmd = self.command(
            argv, limits, meta=meta, stdin=stdin, stdout=stdout, stderr=stderr, env=env, dirs=dirs
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return self.result(meta, limits, proc.returncode, proc.stderr)

    def result(self, meta_path: Path, limits: Limits, returncode: int, log: str) -> RunResult:
        if returncode not in (0, 1):
            raise SandboxError(f"isolate failed ({returncode}): {log.strip()[:500]}")
        meta = _parse_meta(meta_path.read_text() if meta_path.exists() else "")
        status = meta.get("status", "OK")
        if status == "XX":
            raise SandboxError(f"isolate internal error: {meta.get('message', log)[:500]}")
        time_ms = int(float(meta.get("time", "0")) * 1000)
        wall_ms = int(float(meta.get("time-wall", "0")) * 1000)
        memory_kb = int(meta.get("cg-mem") or meta.get("max-rss") or 0)
        exit_code = int(meta.get("exitcode", "0"))
        sig = int(meta.get("exitsig", "0"))
        oom = meta.get("cg-oom-killed") == "1"
        if status != "TO" and (oom or memory_kb > limits.memory_mb * 1024):
            status = "ML"
        elif status in ("RE", "SG") and not self.cgroups and limits.address_space_limit:
            # Under an address-space rlimit an allocation failure surfaces as
            # bad_alloc / SIGABRT / SIGSEGV rather than an OOM kill; the peak
            # RSS gets close to the cap first.
            if memory_kb >= limits.memory_mb * 1024 * 0.9:
                status = "ML"
        return RunResult(
            status=status,
            time_ms=time_ms,
            wall_ms=wall_ms,
            memory_kb=memory_kb,
            exit_code=exit_code,
            signal=sig,
            message=meta.get("message", ""),
        )
