"""Read the crash reports and logs, either from the laptop over SSH or from a local folder.

Read-only by construction: the SSH side only ever runs ``for``/``echo`` and
``findstr`` (cmd built-ins that list and search) and copies files *from* the
laptop with scp. Paths come from ``paths.py``. Nothing is written, moved,
started or stopped on the laptop.
"""
from __future__ import annotations

import gzip
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import logscan, paths

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SSH_OPTIONS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=8",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=2",
]
MAX_REPORT_BYTES = 8 * 1024 * 1024


class RemoteError(Exception):
    """The laptop could not be read (off, asleep, network, or a file is gone)."""


@dataclass
class InstanceSnap:
    """What one instance has right now: names and sizes only."""

    reports: dict[str, int] = field(default_factory=dict)
    latest_size: int | None = None
    rotated: dict[str, int] = field(default_factory=dict)

    def rotated_sorted(self) -> list[str]:
        return sorted(self.rotated, key=paths.rotated_key)


def _read_lines(path: Path):
    """Lines of a plain or gzip log, one at a time."""
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            yield line.rstrip("\r\n")


def find_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    fallback = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / f"{name}.exe"
    return str(fallback) if fallback.is_file() else name


class SshRemote:
    def __init__(self, host: str, root: str, tmp: str | Path, run=subprocess.run,
                 timeout: int = 40, max_log_mb: int = 64):
        self.host = paths.check_host(host)
        self.root = paths.check_root(root)
        self.tmp = Path(tmp)
        self._run = run
        self.timeout = timeout
        self.max_log_bytes = max_log_mb * 1024 * 1024
        self._ssh = find_tool("ssh")
        self._scp = find_tool("scp")

    # ---- the only remote commands -------------------------------------

    def snapshot_command(self) -> str:
        r = self.root
        return (
            f'for /d %I in ("{r}\\*") do @(echo #I %~nxI'
            f' & (for %F in ("%I\\Minecraft\\crash-reports\\crash-*.txt") do @echo R %~zF %~nxF)'
            f' & (for %F in ("%I\\Minecraft\\logs\\latest.lo?") do @echo L %~zF %~nxF)'
            f' & (for %F in ("%I\\Minecraft\\logs\\*.log.gz") do @echo G %~zF %~nxF))'
        )

    def grep_command(self, instance: str) -> str:
        patterns = " ".join(f'/c:"{p}"' for p in logscan.REMOTE_PATTERNS)
        return f'findstr /n /l {patterns} "{paths.latest_path(self.root, instance)}"'

    def scp_command(self, sources: list[str], dest_dir: Path) -> list[str]:
        return [self._scp, "-q", *SSH_OPTIONS, *[paths.scp_source(self.host, s) for s in sources],
                str(dest_dir)]

    # ---- running them --------------------------------------------------

    def _exec(self, argv: list[str], ok_codes=(0,)) -> bytes:
        try:
            proc = self._run(argv, capture_output=True, timeout=self.timeout, stdin=subprocess.DEVNULL,
                             creationflags=CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise RemoteError(f"no answer from {self.host} in {self.timeout} s") from None
        except OSError as exc:
            raise RemoteError(f"cannot run {Path(argv[0]).name}: {exc}") from None
        if proc.returncode not in ok_codes:
            err = (proc.stderr or b"").decode("utf-8", errors="replace").strip().splitlines()
            raise RemoteError(f"{Path(argv[0]).name} failed ({proc.returncode}): {' '.join(err)[:200]}")
        return proc.stdout or b""

    def _ssh_run(self, command: str, ok_codes=(0,)) -> str:
        out = self._exec([self._ssh, *SSH_OPTIONS, self.host, command], ok_codes)
        return out.decode("utf-8", errors="replace")

    def snapshot(self) -> dict[str, InstanceSnap]:
        return parse_snapshot(self._ssh_run(self.snapshot_command()))

    def grep_latest(self, instance: str) -> str:
        # findstr exits 1 when nothing matches: that is an answer, not an error.
        return self._ssh_run(self.grep_command(instance), ok_codes=(0, 1))

    @contextmanager
    def _fetched(self, source: str):
        self.tmp.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="fetch-", dir=self.tmp))
        try:
            self._exec(self.scp_command([source], folder))
            target = folder / source.rsplit("\\", 1)[-1]
            if not target.is_file():
                raise RemoteError("the file was not copied")
            yield target
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def read_report(self, instance: str, name: str) -> str:
        with self._fetched(paths.report_path(self.root, instance, name)) as target:
            if target.stat().st_size > MAX_REPORT_BYTES:
                raise RemoteError("crash report is too large")
            return target.read_text(encoding="utf-8", errors="replace")

    @contextmanager
    def open_latest(self, instance: str):
        with self._fetched(paths.latest_path(self.root, instance)) as target:
            yield _read_lines(target)

    @contextmanager
    def open_rotated(self, instance: str, name: str):
        with self._fetched(paths.rotated_path(self.root, instance, name)) as target:
            yield _read_lines(target)


def parse_snapshot(output: str) -> dict[str, InstanceSnap]:
    """The listing printed by ``snapshot_command``. Unknown lines and odd names are ignored."""
    result: dict[str, InstanceSnap] = {}
    current: InstanceSnap | None = None
    seen_header = False
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith("#I "):
            seen_header = True
            name = line[3:].strip()
            current = result.setdefault(name, InstanceSnap()) if paths.is_instance(name) else None
            continue
        parts = line.split(" ", 2)
        if current is None or len(parts) != 3 or not parts[1].isdigit():
            continue
        tag, size, name = parts[0], int(parts[1]), parts[2].strip()
        if tag == "R" and paths.is_report(name):
            current.reports[name] = size
        elif tag == "L" and name == paths.LATEST:
            current.latest_size = size
        elif tag == "G" and paths.is_rotated(name):
            current.rotated[name] = size
    if not seen_header:
        raise RemoteError("the laptop answered, but not with an instance listing")
    return result


class LocalDirRemote:
    """The same interface over a local folder shaped like the laptop's instances folder.

    Used by the tests, and handy for trying things out on copied files.
    """

    def __init__(self, root: str | Path):
        self.rootdir = Path(root)
        self.fail: str = ""  # set to a message to act as if the laptop is unreachable
        self.calls: list[str] = []

    def _mc(self, instance: str) -> Path:
        if not paths.is_instance(instance):
            raise ValueError("bad instance name")
        return self.rootdir / instance / "Minecraft"

    def _check(self, what: str) -> None:
        self.calls.append(what)
        if self.fail:
            raise RemoteError(self.fail)

    def snapshot(self) -> dict[str, InstanceSnap]:
        self._check("snapshot")
        result: dict[str, InstanceSnap] = {}
        if not self.rootdir.is_dir():
            raise RemoteError("instances folder not found")
        for folder in sorted(self.rootdir.iterdir()):
            if not folder.is_dir() or not paths.is_instance(folder.name):
                continue
            snap = result.setdefault(folder.name, InstanceSnap())
            mc = folder / "Minecraft"
            for p in sorted((mc / "crash-reports").glob("crash-*.txt")):
                if paths.is_report(p.name):
                    snap.reports[p.name] = p.stat().st_size
            latest = mc / "logs" / paths.LATEST
            if latest.is_file():
                snap.latest_size = latest.stat().st_size
            for p in (mc / "logs").glob("*.log.gz"):
                if paths.is_rotated(p.name):
                    snap.rotated[p.name] = p.stat().st_size
        return result

    def grep_latest(self, instance: str) -> str:
        self._check(f"grep {instance}")
        latest = self._mc(instance) / "logs" / paths.LATEST
        if not latest.is_file():
            return ""
        out = []
        for i, line in enumerate(_read_lines(latest), 1):
            if any(p in line for p in logscan.REMOTE_PATTERNS):
                out.append(f"{i}:{line}")
        return "\n".join(out)

    def read_report(self, instance: str, name: str) -> str:
        self._check(f"report {instance}/{name}")
        if not paths.is_report(name):
            raise ValueError("not a crash report name")
        try:
            return (self._mc(instance) / "crash-reports" / name).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise RemoteError(str(exc)) from None

    @contextmanager
    def open_latest(self, instance: str):
        self._check(f"latest {instance}")
        path = self._mc(instance) / "logs" / paths.LATEST
        if not path.is_file():
            raise RemoteError("latest.log not found")
        yield _read_lines(path)

    @contextmanager
    def open_rotated(self, instance: str, name: str):
        self._check(f"rotated {instance}/{name}")
        if not paths.is_rotated(name):
            raise ValueError("not a rotated log name")
        path = self._mc(instance) / "logs" / name
        if not path.is_file():
            raise RemoteError(f"{name} not found")
        yield _read_lines(path)
