"""Shared access to the real crash reports and logs used as fixtures."""
from __future__ import annotations

import gzip
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"
REPORTS = FIXTURES / "crash-reports"
LOGS = FIXTURES / "logs"


def report_path(instance: str, name: str) -> Path:
    return REPORTS / instance / name


def report_text(instance: str, name: str) -> str:
    return report_path(instance, name).read_text(encoding="utf-8", errors="replace")


def all_reports() -> list[tuple[str, Path]]:
    """(instance, path) for every real crash report, sorted."""
    return [(p.parent.name, p) for p in sorted(REPORTS.glob("*/crash-*.txt"))]


def log_lines(instance: str, name: str) -> list[str]:
    with gzip.open(LOGS / instance / name, "rt", encoding="utf-8", errors="replace") as fh:
        return fh.read().splitlines()


def all_logs() -> list[tuple[str, Path]]:
    return [(p.parent.name, p) for p in sorted(LOGS.glob("*/*.log.gz"))]


# Reports that the tests name directly.
APEX_HANG = ("Apex01", "crash-2026-12-15_09.26.51-server.txt")
CROSS_VANILLA_START = ("Crossroads01", "crash-2026-03-11_19.46.40-server.txt")
CROSS_PORT_START = ("Crossroads01", "crash-2026-03-11_22.25.25-server.txt")
CROSS_XBACKUP = ("Crossroads01", "crash-2026-02-17_01.02.09-server.txt")
CROSS_DCINTEGRATION = ("Crossroads01", "crash-2026-01-17_23.16.41-server.txt")
CROSS_TICK_CRASH = ("Crossroads01", "crash-2026-06-15_20.16.04-server.txt")
CROSS_AFTERSHOCK = ("Crossroads01", "crash-2026-06-15_20.17.06-server.txt")
BMC_CLASS_MISSING = ("BMC401", "crash-2026-06-06_15.59.41-fml.txt")
BMC_DEPENDENCY = ("BMC401", "crash-2026-06-06_21.02.29-fml.txt")
DROPS_DEPENDENCY = ("Dropsarerandomized01", "crash-2026-08-01_23.18.04-fml.txt")
VAULT_HANG = ("VaultHunters01", "crash-2026-03-18_17.13.59-server.txt")
