"""Parse a Minecraft crash report into structured data.

Code only. Handles vanilla, Fabric and Forge/NeoForge reports (and the old
1.7.10 FML mod table). Only fields that are parsed here are ever used later:
free-text comment lines in a report are never passed on.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

NAME_RE = re.compile(
    r"^crash-(\d{4})-(\d\d)-(\d\d)_(\d\d)\.(\d\d)\.(\d\d)-([A-Za-z]+)\.txt$"
)
SECTION_RE = re.compile(r"^-- (.+?) --\s*$")
FRAME_LINE_RE = re.compile(r"^\s+at\s+(\S.*)$")
LAMBDA_RE = re.compile(r"\$\$Lambda(?:\$\d+)?/0x[0-9a-fA-F]+")
FRAME_RE = re.compile(
    r"^(?:(?P<module>.*)/)?(?P<qual>[^/\s(]+)\((?P<loc>[^)]*)\)"
    r"(?:\s+~?\[(?P<jar>[^\]]*)\])?(?:\s+\{(?P<tags>.*)\})?\s*$"
)
KEY_RE = re.compile(r"^\t([^\t:][^:]{0,80}):\s?(.*)$")
JAVA_CLASS_RE = re.compile(r"^[A-Za-z_][\w.$]*$")
FML17_MOD_RE = re.compile(
    r"^\t([A-Z]+)\t([^\s{]+)\{([^}]*)\} \[(.*?)\] \((.*?)\)\s*$"
)
MIXIN_TAG_RE = re.compile(r"pl:mixin:APP:([^,}]+)")
PLAYER_NAME_RE = re.compile(r"\['([^']{1,40})'/")

# Sections whose short key/value details are worth keeping as facts.
DETAIL_SECTIONS = (
    "Block entity being ticked",
    "Entity being ticked",
    "Block being ticked",
    "Block being updated",
    "Packet being handled",
    "Affected level",
)
# Only these keys are kept from those sections (no positions, no player data).
KEEP_DETAIL_KEYS = (
    "Name",
    "Entity Type",
    "Entity Name",
    "Block",
    "Source block type",
    "Level dimension",
    "Packet type",
    "Packet class",
)


@dataclass
class Frame:
    raw: str
    module: str = ""
    cls: str = ""
    method: str = ""
    location: str = ""
    jar: str = ""
    mixins: list[str] = field(default_factory=list)
    from_mods: list[str] = field(default_factory=list)

    def short(self) -> str:
        simple = self.cls.rsplit(".", 1)[-1] if self.cls else "?"
        return f"{simple}.{self.method}" if self.method else simple


@dataclass
class ModEntry:
    id: str
    name: str = ""
    version: str = ""
    file: str = ""
    depth: int = 0  # 0 = top level, >0 = bundled inside another mod


@dataclass
class ModFailure:
    mod_id: str
    failure: str = ""
    exception: str = ""
    caused_by: str = ""
    mod_file: str = ""
    mod_version: str = ""
    frames: list[Frame] = field(default_factory=list)


@dataclass
class CrashReport:
    name: str = ""
    time: datetime | None = None
    time_text: str = ""
    description: str = ""
    exception: str = ""
    message: str = ""
    frames: list[Frame] = field(default_factory=list)
    caused_by: list[str] = field(default_factory=list)
    thread: str = ""
    suspected_mods: list[str] = field(default_factory=list)
    mod_failures: list[ModFailure] = field(default_factory=list)
    details: dict[str, str] = field(default_factory=dict)
    sections: dict[str, dict[str, str]] = field(default_factory=dict)
    section_names: list[str] = field(default_factory=list)
    mods: list[ModEntry] = field(default_factory=list)
    loader: str = "unknown"
    loader_version: str = ""
    mc_version: str = ""
    java_version: str = ""
    heap_max_mb: int | None = None
    player_count: int | None = None
    player_max: int | None = None
    players: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return classify(self)


def time_from_name(name: str) -> datetime | None:
    m = NAME_RE.match(name or "")
    if not m:
        return None
    y, mo, d, h, mi, sec = (int(x) for x in m.groups()[:6])
    try:
        return datetime(y, mo, d, h, mi, sec)
    except ValueError:
        return None


def parse_frame(text: str) -> Frame:
    raw = text.strip()
    frame = Frame(raw=raw)
    m = FRAME_RE.match(LAMBDA_RE.sub("$$Lambda", raw))
    if not m:
        return frame
    frame.module = (m.group("module") or "").rstrip("/")
    qual = m.group("qual")
    if "." in qual:
        frame.cls, frame.method = qual.rsplit(".", 1)
    else:
        frame.cls = qual
    frame.location = m.group("loc") or ""
    jar = m.group("jar") or ""
    if jar and not jar.startswith("?"):
        frame.jar = re.split(r"%23|!|:", jar, maxsplit=1)[0]
    for tag in MIXIN_TAG_RE.findall(m.group("tags") or ""):
        tag = tag.strip()
        fm = re.search(r" from mod (\S+)$", tag)
        if fm:
            frame.from_mods.append(fm.group(1))
            tag = tag[: fm.start()]
        frame.mixins.append(tag.split(".json", 1)[0])
    return frame


def classify(rep: CrashReport) -> str:
    """hang, mod_loading, startup or crash."""
    desc = rep.description.lower()
    text = f"{rep.exception} {rep.message}".lower()
    if "watching server" in desc or "watchdog" in text:
        return "hang"
    if (
        "mod loading" in desc
        or "mod loading has failed" in text
        or rep.name.endswith("-fml.txt")
        or rep.mod_failures
    ):
        return "mod_loading"
    if (
        "failed to initialize server" in text
        or "failed to start the minecraft server" in text
        or "initializing game" in desc
    ):
        return "startup"
    return "crash"


def _parse_header(lines: list[str], rep: CrashReport) -> int:
    """Fill time/description/exception/frames. Returns index after the header."""
    i_desc = None
    for i, line in enumerate(lines[:120]):
        if line.startswith("Time:") and not rep.time_text:
            rep.time_text = line[5:].strip()
        elif line.startswith("Description:"):
            rep.description = line[12:].strip()
            i_desc = i
            break
    if rep.time is None and rep.time_text:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S %Z"):
            try:
                rep.time = datetime.strptime(rep.time_text[:19], fmt)
                break
            except ValueError:
                pass
    i = (i_desc + 1) if i_desc is not None else 0
    n = len(lines)
    while i < n and not lines[i].strip():
        i += 1
    header: list[str] = []
    while (
        i < n
        and lines[i].strip()
        and not FRAME_LINE_RE.match(lines[i])
        and not lines[i].startswith("A detailed walkthrough")
        and not SECTION_RE.match(lines[i])
        and len(header) < 8
    ):
        header.append(lines[i].strip())
        i += 1
    if header:
        first = header[0]
        head, sep, rest = first.partition(": ")
        if sep and JAVA_CLASS_RE.match(head):
            rep.exception, rep.message = head, rest
        elif JAVA_CLASS_RE.match(first):
            rep.exception = first
        else:
            rep.message = first
        if len(header) > 1:
            rep.message = " | ".join([rep.message] + header[1:]).strip(" |")
    while (
        i < n
        and not lines[i].startswith("A detailed walkthrough")
        and not SECTION_RE.match(lines[i])
    ):
        m = FRAME_LINE_RE.match(lines[i])
        if m:
            rep.frames.append(parse_frame(m.group(1)))
        elif lines[i].startswith("Caused by:"):
            rep.caused_by.append(lines[i][10:].strip())
        i += 1
    return i


def _split_sections(lines: list[str], start: int) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    name = None
    body: list[str] = []
    for line in lines[start:]:
        m = SECTION_RE.match(line)
        if m:
            if name is not None:
                sections.append((name, body))
            name, body = m.group(1).strip(), []
        elif name is not None:
            body.append(line)
    if name is not None:
        sections.append((name, body))
    return sections


def _parse_head(body: list[str], rep: CrashReport) -> None:
    for i, line in enumerate(body):
        if line.startswith("Thread:"):
            rep.thread = line[7:].strip()
        m = re.match(r"^\s*Suspected Mods?:\s*(.*)$", line)
        if not m:
            continue
        value = m.group(1).strip()
        if value and value.upper() not in ("NONE", "UNKNOWN"):
            rep.suspected_mods.extend(_suspect_ids(value))
        else:
            for nxt in body[i + 1 : i + 40]:
                sm = re.match(r"^\t([^\t].*?) \(([^()\s]+)\), Version: (\S+)", nxt)
                if sm:
                    rep.suspected_mods.append(sm.group(2))
                elif not nxt.startswith("\t"):
                    break


def _suspect_ids(value: str) -> list[str]:
    ids = re.findall(r"\(([A-Za-z0-9_.\-]+)\)", value)
    if ids:
        return ids
    return [p.strip() for p in value.split(",") if p.strip()]


def _parse_mod_failure(mod_id: str, body: list[str]) -> ModFailure:
    fail = ModFailure(mod_id=mod_id)
    last_key = ""
    in_trace = False
    for line in body:
        if line.startswith("Stacktrace:"):
            in_trace = True
            continue
        m = KEY_RE.match(line)
        if m and not in_trace:
            key, value = m.group(1).strip(), m.group(2).strip()
            last_key = key
            if key == "Mod File":
                fail.mod_file = value.replace("\\", "/").rsplit("/", 1)[-1]
            elif key == "Failure message":
                fail.failure = value
            elif key == "Mod Version":
                fail.mod_version = value
            elif key == "Exception message":
                if "MISSING EXCEPTION MESSAGE" not in value:
                    fail.exception = value
            elif key.startswith("Caused by") and not fail.caused_by:
                fail.caused_by = value
            continue
        fm = FRAME_LINE_RE.match(line)
        if fm:
            if len(fail.frames) < 12:
                fail.frames.append(parse_frame(fm.group(1)))
        elif line.startswith("\t\t") and last_key == "Failure message" and not in_trace:
            extra = line.strip()
            if extra and len(fail.failure) < 400:
                fail.failure = f"{fail.failure}; {extra}"
    return fail


def _parse_system_details(body: list[str], rep: CrashReport) -> None:
    lists: dict[str, list[str]] = {}
    current = ""
    for line in body:
        fm = FML17_MOD_RE.match(line)
        if fm:
            rep.mods.append(
                ModEntry(id=fm.group(2), version=fm.group(3), name=fm.group(4), file=fm.group(5))
            )
            continue
        if line.startswith("\t\t"):
            if current:
                lists.setdefault(current, []).append(line)
            continue
        m = KEY_RE.match(line)
        if m:
            current = m.group(1).strip()
            rep.details[current] = m.group(2).strip()
    for line in lists.get("Fabric Mods", []):
        m = re.match(r"^\t\t(\t*)([^\s:]+): (.+)$", line)
        if not m:
            continue
        name, _, version = m.group(3).strip().rpartition(" ")
        if not name:
            name, version = version, ""
        rep.mods.append(
            ModEntry(id=m.group(2), name=name, version=version, depth=len(m.group(1)))
        )
    for line in lists.get("Mod List", []):
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 4 and parts[2]:
            rep.mods.append(
                ModEntry(id=parts[2], name=parts[1], version=parts[3], file=parts[0])
            )


def _derive(rep: CrashReport) -> None:
    d = rep.details
    rep.mc_version = d.get("Minecraft Version", "")
    rep.java_version = d.get("Java Version", "").split(",")[0].strip()
    flags = d.get("JVM Flags", "")
    m = re.search(r"-Xmx(\d+)([MmGgKk])", flags)
    if m:
        value, unit = int(m.group(1)), m.group(2).lower()
        rep.heap_max_mb = value * 1024 if unit == "g" else value // 1024 if unit == "k" else value
    else:
        m = re.search(r"up to \d+ bytes \((\d+) MiB\)", d.get("Memory", ""))
        if m:
            rep.heap_max_mb = int(m.group(1))
    pc = d.get("Player Count", "")
    m = re.match(r"(\d+)\s*/\s*(\d+)", pc)
    if m:
        rep.player_count, rep.player_max = int(m.group(1)), int(m.group(2))
        rep.players = PLAYER_NAME_RE.findall(pc)[:40]
    modded = d.get("Is Modded", "").lower()
    keys = {k.lower() for k in d}
    ids = {mod.id.lower(): mod for mod in rep.mods}
    if "quilt mods" in keys or "quilt" in modded:
        rep.loader = "quilt"
    elif "fabric mods" in keys or "'fabric'" in modded:
        rep.loader = "fabric"
        if "fabricloader" in ids:
            rep.loader_version = ids["fabricloader"].version
    elif any(k.startswith("neoforge") for k in keys) or "neoforge" in modded:
        rep.loader = "neoforge"
        rep.loader_version = d.get("NeoForge", "").rsplit(":", 1)[-1]
    elif "neoforge" in ids or "neoforge" in d.get("ModLauncher launch target", "").lower():
        rep.loader = "neoforge"
        rep.loader_version = ids["neoforge"].version if "neoforge" in ids else ""
    elif (
        "forge" in keys
        or "'forge'" in modded
        or "fml" in modded
        or any(k.startswith(("modlauncher", "fml")) for k in keys)
    ):
        rep.loader = "forge"
        rep.loader_version = d.get("Forge", "").rsplit(":", 1)[-1]
        if not rep.loader_version and "forge" in ids:
            rep.loader_version = ids["forge"].version
    elif modded.startswith("probably not") or modded.startswith("unknown"):
        rep.loader = "vanilla"


def parse(text: str, name: str = "") -> CrashReport:
    """Parse the text of one crash report. Never raises on odd input."""
    rep = CrashReport(name=name)
    rep.time = time_from_name(name)
    lines = text.splitlines()
    after_header = _parse_header(lines, rep)
    for sec_name, body in _split_sections(lines, after_header):
        rep.section_names.append(sec_name)
        if sec_name == "Head":
            _parse_head(body, rep)
        elif sec_name.startswith("MOD "):
            rep.mod_failures.append(_parse_mod_failure(sec_name[4:].strip(), body))
        elif sec_name == "System Details":
            _parse_system_details(body, rep)
        elif sec_name in DETAIL_SECTIONS:
            kept: dict[str, str] = {}
            for line in body:
                m = KEY_RE.match(line)
                if m and m.group(1).strip() in KEEP_DETAIL_KEYS:
                    value = m.group(2).strip()
                    if value and len(value) <= 200:
                        kept[m.group(1).strip()] = value
            if kept:
                rep.sections[sec_name] = kept
    _derive(rep)
    return rep


def parse_file(path, name: str | None = None) -> CrashReport:
    from pathlib import Path

    p = Path(path)
    text = p.read_text(encoding="utf-8", errors="replace")
    return parse(text, name or p.name)
