"""The only files on the laptop that Log Sentinel may read.

Every remote path is built here from names that passed a strict pattern, so
nothing outside these three kinds of file can be asked for:

    <root>\\<instance>\\Minecraft\\crash-reports\\crash-<date>_<time>-<kind>.txt
    <root>\\<instance>\\Minecraft\\logs\\latest.log
    <root>\\<instance>\\Minecraft\\logs\\<date>-<n>.log.gz

server.properties, ops, whitelist and AMP's own files are never touched.
"""
from __future__ import annotations

import re
from datetime import date

HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,62}$")
ROOT_RE = re.compile(r"^[A-Za-z]:(?:\\[A-Za-z0-9_\-.]+)+$")
INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$")
REPORT_RE = re.compile(r"^crash-\d{4}-\d\d-\d\d_\d\d\.\d\d\.\d\d-[A-Za-z]{1,16}\.txt$")
ROTATED_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)-(\d{1,4})\.log\.gz$")
LATEST = "latest.log"


def check_host(host: str) -> str:
    if not isinstance(host, str) or not HOST_RE.match(host):
        raise ValueError("bad ssh host name")
    return host


def check_root(root: str) -> str:
    root = (root or "").rstrip("\\")
    if not ROOT_RE.match(root) or ".." in root:
        raise ValueError("bad instances folder")
    return root


def is_instance(name: str) -> bool:
    return isinstance(name, str) and bool(INSTANCE_RE.match(name))


def is_report(name: str) -> bool:
    return isinstance(name, str) and bool(REPORT_RE.match(name))


def is_rotated(name: str) -> bool:
    return isinstance(name, str) and bool(ROTATED_RE.match(name))


def rotated_key(name: str) -> tuple[str, int]:
    """Sort key of a rotated log: (date, number). ('', 0) if the name is not one."""
    m = ROTATED_RE.match(name or "")
    if not m:
        return ("", 0)
    return (f"{m.group(1)}-{m.group(2)}-{m.group(3)}", int(m.group(4)))


def rotated_date(name: str) -> date | None:
    key = rotated_key(name)[0]
    try:
        return date.fromisoformat(key) if key else None
    except ValueError:
        return None


def _instance(root: str, instance: str) -> str:
    if not is_instance(instance):
        raise ValueError("bad instance name")
    return f"{check_root(root)}\\{instance}\\Minecraft"


def report_path(root: str, instance: str, name: str) -> str:
    if not is_report(name):
        raise ValueError("not a crash report name")
    return f"{_instance(root, instance)}\\crash-reports\\{name}"


def latest_path(root: str, instance: str) -> str:
    return f"{_instance(root, instance)}\\logs\\{LATEST}"


def rotated_path(root: str, instance: str, name: str) -> str:
    if not is_rotated(name):
        raise ValueError("not a rotated log name")
    return f"{_instance(root, instance)}\\logs\\{name}"


def scp_source(host: str, windows_path: str) -> str:
    """'host:/C:/dir/file' for a path built by the functions above."""
    if not re.match(r"^[A-Za-z]:\\[A-Za-z0-9_\-.\\]+$", windows_path) or ".." in windows_path:
        raise ValueError("bad path")
    return f"{check_host(host)}:/" + windows_path.replace("\\", "/")
