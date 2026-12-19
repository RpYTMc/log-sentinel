"""Turn a parsed crash report and its log excerpt into the facts of one incident.

Code only: nothing here guesses. Every field is copied or derived from the
report and the log, so the facts can be shown next to a model's explanation
and used to check it.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime

from . import crashreport, sanitize
from .crashreport import CrashReport, Frame, ModEntry
from .logscan import LogContext

KIND_LABELS = {
    "crash": "crash",
    "hang": "hang (watchdog)",
    "startup": "failed to start",
    "mod_loading": "mod loading failed",
}
KIND_VERBS = {
    "crash": "crashed",
    "hang": "froze and was shut down by the watchdog",
    "startup": "failed to start",
    "mod_loading": "failed to load its mods",
}

PLATFORM_IDS = frozenset(
    "minecraft java forge neoforge fml mcp fabricloader fabric-loader quilt_loader "
    "quilt_base fabric-api fabric fabric_api mixinextras mixin".split()
)
LIB_PREFIXES = (
    "java.", "javax.", "jdk.", "sun.", "com.sun.", "net.minecraft.", "com.mojang.",
    "com.google.", "it.unimi.", "io.netty.", "org.spongepowered.", "cpw.mods.",
    "net.minecraftforge.", "net.neoforged.", "net.fabricmc.", "org.apache.",
    "org.slf4j.", "kotlin.", "kotlinx.", "scala.", "org.objectweb.", "org.lwjgl.",
    "oshi.", "com.llamalad7.mixinextras.",
)
GENERIC_TOKENS = frozenset(
    "fabric forge neoforge quilt common core api lib libs library mod mods minecraft "
    "server client world util utils base main mixin mixins impl internal event events "
    "config data network registry block item entity compat integration java kotlin "
    "shadow shaded github com org net de io me dev xyz content foundation init".split()
)
MIXIN_HANDLER_RE = re.compile(r"^[A-Za-z]+\$[a-z]{3}\d{3}\$([A-Za-z0-9_\-]+)\$(.*)$")
MISSING_CLASS_RE = re.compile(
    r"(?:ClassNotFoundException|NoClassDefFoundError):\s*([A-Za-z_][\w./$]+)"
)
REQUIRES_RE = re.compile(r"requires (\S+) (.+?)(?:;\s*(.*))?$")


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def is_platform(mod_id: str) -> bool:
    low = mod_id.lower()
    return low in PLATFORM_IDS or bool(re.match(r"^fabric-.+-v\d+$", low))


class ModIndex:
    """Look up a mod from a mod id, a package word or a jar file name."""

    def __init__(self, mods: list[ModEntry]):
        self.by_id: dict[str, ModEntry] = {}
        self.by_norm: dict[str, ModEntry] = {}
        self.by_file: dict[str, ModEntry] = {}
        for mod in sorted(mods, key=lambda m: m.depth):
            if mod.file:
                self.by_file.setdefault(mod.file.lower(), mod)
            if is_platform(mod.id):
                continue
            self.by_id.setdefault(mod.id.lower(), mod)
            for key in self._keys(mod):
                self.by_norm.setdefault(key, mod)

    @staticmethod
    def _keys(mod: ModEntry) -> list[str]:
        keys = [_norm(mod.id)]
        parts = [p for p in re.split(r"[-_.]", mod.id.lower()) if p]
        if len(parts) > 1 and len(parts[0]) >= 4 and parts[0] not in GENERIC_TOKENS:
            keys.append(parts[0])
        name = _norm(mod.name)
        if len(name) >= 5 and name not in GENERIC_TOKENS:
            keys.append(name)
        return [k for k in keys if len(k) >= 3 and k not in GENERIC_TOKENS]

    def lookup(self, token: str) -> ModEntry | None:
        key = _norm(token)
        if len(key) < 3 or key in GENERIC_TOKENS:
            return None
        return self.by_norm.get(key)

    def lookup_loose(self, name: str) -> ModEntry | None:
        """For mixin config names such as 'rottencreatures-common.mixins'."""
        base = name.replace("\\", "/").rsplit("/", 1)[-1]
        base = re.sub(r"\.?mixins?$|^mixins?\.", "", base, flags=re.IGNORECASE)
        hit = self.lookup(base)
        if hit:
            return hit
        parts = [p for p in re.split(r"[-_.]", base) if p]
        for k in range(len(parts) - 1, 0, -1):
            hit = self.lookup("".join(parts[:k]))
            if hit:
                return hit
        return None

    def from_class(self, cls: str) -> ModEntry | None:
        tokens = cls.replace("/", ".").split(".")[:-1]
        for token in tokens:
            hit = self.lookup(token.split("$", 1)[0])
            if hit:
                return hit
        return None


def _mod_dict(mod: ModEntry, evidence: str, frame: int, where: str) -> dict:
    return {
        "id": mod.id,
        "name": mod.name,
        "version": mod.version,
        "evidence": evidence,
        "frame": frame,
        "where": where,
    }


def frame_label(frame: Frame) -> str:
    """Short readable form of one stack frame."""
    m = MIXIN_HANDLER_RE.match(frame.method or "")
    simple = frame.cls.rsplit(".", 1)[-1] if frame.cls else "?"
    if m:
        tail = m.group(2).rsplit("$", 1)[-1] or m.group(2)
        return f"{simple}.[{m.group(1)} mixin] {tail}"
    return frame.short()


def stack_mods(frames: list[Frame], index: ModIndex, limit: int = 60) -> list[dict]:
    """Mods whose own code, or whose injected mixin code, is on the stack."""
    seen: dict[str, dict] = {}
    for i, fr in enumerate(frames[:limit]):
        hits: list[tuple[ModEntry, str]] = []
        m = MIXIN_HANDLER_RE.match(fr.method or "")
        if m:
            mod = index.by_id.get(m.group(1).lower()) or index.lookup(m.group(1))
            hits.append((mod or ModEntry(id=m.group(1)), "mixin code on the stack"))
        tm = re.match(r"^TRANSFORMER/([^@/]+)@", fr.module or "")
        if tm:
            mod = index.by_id.get(tm.group(1).lower())
            if mod:
                hits.append((mod, "code on the stack"))
        if fr.jar:
            mod = index.by_file.get(fr.jar.lower())
            if mod:
                hits.append((mod, "code on the stack"))
        if fr.cls and not fr.cls.startswith(LIB_PREFIXES):
            mod = index.from_class(fr.cls)
            if mod:
                hits.append((mod, "code on the stack"))
        for mod, evidence in hits:
            if is_platform(mod.id) or mod.id in seen:
                continue
            seen[mod.id] = _mod_dict(mod, evidence, i, frame_label(fr))
    return sorted(seen.values(), key=lambda d: d["frame"])


def mixin_touch(frames: list[Frame], index: ModIndex, skip: set[str]) -> list[str]:
    """Mods that only patch classes on the stack. Weak evidence."""
    out: list[str] = []
    for fr in frames[:12]:
        names = list(fr.from_mods) + list(fr.mixins)
        for name in names:
            mod = index.by_id.get(name.lower()) or index.lookup_loose(name)
            if mod and not is_platform(mod.id) and mod.id not in skip and mod.id not in out:
                out.append(mod.id)
    return out[:12]


def _failure_dict(fail, index: ModIndex) -> dict:
    mod = index.by_id.get(fail.mod_id.lower())
    text = " ".join([fail.failure, fail.exception, fail.caused_by])
    needs = ""
    rm = REQUIRES_RE.search(fail.failure)
    if rm:
        state = "not installed" if "not installed" in (rm.group(3) or "") else (rm.group(3) or "")
        needs = f"{rm.group(1)} {rm.group(2)}".strip()
        if state:
            needs += f" ({sanitize.plain(state, 60)})"
    cm = MISSING_CLASS_RE.search(text)
    missing_class = cm.group(1).replace("/", ".") if cm else ""
    missing_mod = ""
    if missing_class:
        owner = index.from_class(missing_class)
        if owner and owner.id.lower() != fail.mod_id.lower():
            missing_mod = f"{owner.id} {owner.version}".strip()
    return {
        "id": fail.mod_id,
        "name": mod.name if mod else "",
        "version": fail.mod_version or (mod.version if mod else ""),
        "file": fail.mod_file,
        "failure": sanitize.plain(fail.failure, 300),
        "exception": sanitize.plain(fail.exception or fail.caused_by, 220),
        "needs": needs,
        "missing_class": missing_class,
        "missing_class_from": missing_mod,
    }


def _signature(kind: str, exception: str, message: str, frames: list[str], failed: list[dict],
               reason: str = "") -> tuple[str, str]:
    """A stable name for "the same crash again", used to group a crash loop.

    Built from the crash report alone when there is one, so two reports of one
    loop match whether or not their log lines were found. ``reason`` is only
    passed for an incident that has no report.
    """
    def norm(text: str) -> str:
        text = re.sub(r"0x[0-9a-fA-F]+", "#", text)
        return re.sub(r"\d+", "#", text)[:120]

    if kind == "hang":
        text = "hang"
    elif kind == "mod_loading":
        ids = ",".join(sorted(f["id"] for f in failed))
        text = f"mod_loading|{ids or norm(reason or message)}"
    elif kind == "startup":
        text = f"startup|{exception}|{norm(reason or message)}"
    else:
        text = f"crash|{exception}|{norm(message)}|" + ">".join(frames[:3])
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12], text


@dataclass
class Facts:
    instance: str = ""
    display: str = ""
    kind: str = "crash"
    time: str = ""  # ISO, the laptop's local time
    report: str = ""
    description: str = ""
    exception: str = ""
    message: str = ""
    caused_by: list[str] = field(default_factory=list)
    loader: str = "unknown"
    loader_version: str = ""
    mc_version: str = ""
    java_version: str = ""
    heap_max_mb: int | None = None
    player_count: int | None = None
    players: list[str] = field(default_factory=list)
    mod_count: int = 0
    mod_ids: list[str] = field(default_factory=list)
    failed_mods: list[dict] = field(default_factory=list)
    loader_suspects: list[str] = field(default_factory=list)
    stack_mods: list[dict] = field(default_factory=list)
    mixin_touch: list[str] = field(default_factory=list)
    top_frames: list[str] = field(default_factory=list)
    ticking: dict = field(default_factory=dict)
    log: dict | None = None
    signature: str = ""
    signature_text: str = ""
    ai_notes: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Facts":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    @property
    def when(self) -> datetime | None:
        try:
            return datetime.fromisoformat(self.time) if self.time else None
        except ValueError:
            return None

    @property
    def title(self) -> str:
        if self.display and self.display != self.instance:
            return f"{self.display} ({self.instance})"
        return self.instance

    def known_mod(self, mod_id: str) -> str:
        """The mod id as listed in the report, or '' if the report has no such mod."""
        wanted = _norm(mod_id)
        if not wanted:
            return ""
        for known in self.mod_ids:
            if _norm(known) == wanted:
                return known
        for group in (self.failed_mods, self.stack_mods):
            for item in group:
                if _norm(item.get("id", "")) == wanted:
                    return item["id"]
        return ""


LOG_EXC_RE = re.compile(r"^(Caused by: )?([A-Za-z_][\w.$]*(?:Exception|Error)): (.*)$")


def _log_exception(crash_lines: list[str]) -> tuple[str, str]:
    """The exception logged with a crash: the first trace, and its root cause if shown."""
    found: tuple[str, str] | None = None
    for line in crash_lines:
        m = LOG_EXC_RE.match(line)
        if m and (found is None or m.group(1)):
            found = (m.group(2), sanitize.plain(m.group(3), 300))
        elif found is not None and line.startswith("["):
            break  # the next timestamped line ends the trace
    return found or ("", "")


def _log_notes(ctx: LogContext | None) -> list[str]:
    notes: list[str] = []
    if ctx and ctx.behind_ms and ctx.behind_ms >= 30_000:
        notes.append(
            f"just before, the server reported running {ctx.behind_ms // 1000} s behind "
            "(fits the laptop having slept or stalled)"
        )
    return notes


def build(
    report: CrashReport | None,
    ctx: LogContext | None,
    instance: str,
    display: str = "",
    report_lines=None,
    when: datetime | None = None,
) -> Facts:
    """Facts for one incident. ``report`` may be None for a log-only incident."""
    facts = Facts(instance=instance, display=display or instance)
    facts.log = ctx.to_dict() if ctx else None
    reason = ctx.reason if ctx else ""
    if ctx:
        facts.ai_notes.extend(ctx.ai_notes)
    if report is None:
        facts.kind = ctx.kind if ctx else "crash"
        facts.time = when.isoformat(timespec="seconds") if when else ""
        facts.description = "found in the server log (no crash report was written)"
        if ctx:
            facts.exception, facts.message = _log_exception(ctx.crash_lines)
        facts.notes = _log_notes(ctx)
        facts.signature, facts.signature_text = _signature(
            facts.kind, facts.exception, facts.message, [], [], reason
        )
        return facts

    index = ModIndex(report.mods)
    facts.kind = report.kind
    moment = report.time or when
    facts.time = moment.isoformat(timespec="seconds") if moment else ""
    facts.report = report.name
    facts.description = sanitize.plain(report.description, 120)
    facts.exception = report.exception
    facts.message = sanitize.plain(sanitize.redact(report.message), 400)
    facts.caused_by = [sanitize.plain(sanitize.redact(c), 240) for c in report.caused_by[:4]]
    facts.loader = report.loader
    facts.loader_version = report.loader_version
    facts.mc_version = report.mc_version
    facts.java_version = report.java_version
    facts.heap_max_mb = report.heap_max_mb
    facts.player_count = report.player_count
    facts.players = list(report.players)
    top_level = [m for m in report.mods if m.depth == 0 and not is_platform(m.id)]
    facts.mod_count = len(top_level)
    facts.mod_ids = [m.id for m in top_level]
    facts.failed_mods = [_failure_dict(f, index) for f in report.mod_failures[:8]]
    facts.loader_suspects = [s for s in report.suspected_mods if not is_platform(s)][:8]
    frames = list(report.frames)
    if not frames:
        for fail in report.mod_failures:
            frames.extend(fail.frames)
    facts.stack_mods = stack_mods(frames, index)
    for fail in report.mod_failures:
        for item in stack_mods(fail.frames, index):
            if item["id"] not in {s["id"] for s in facts.stack_mods} and item["id"] != fail.mod_id:
                facts.stack_mods.append(item)
    facts.mixin_touch = mixin_touch(frames, index, {s["id"] for s in facts.stack_mods})
    facts.top_frames = [frame_label(f) for f in report.frames[:8]]
    for name, kv in report.sections.items():
        for key, value in kv.items():
            facts.ticking[f"{name}: {key}"] = sanitize.plain(sanitize.redact(value), 160)
    if report_lines is not None:
        for note in sanitize.find_ai_directed(report_lines):
            if note not in facts.ai_notes:
                facts.ai_notes.append(note)
    facts.notes = _log_notes(ctx)
    if facts.kind == "startup" and facts.loader == "vanilla":
        facts.notes.append("the report comes from the plain vanilla server jar (no mod loader)")
    facts.signature, facts.signature_text = _signature(
        facts.kind, facts.exception, facts.message,
        [f"{f.cls}.{f.method}" for f in report.frames[:3]], facts.failed_mods,
    )
    return facts


def build_from_text(text: str, name: str, ctx: LogContext | None, instance: str,
                    display: str = "") -> Facts:
    report = crashreport.parse(text, name)
    return build(report, ctx, instance, display, report_lines=text.splitlines())


def _simple(exception: str) -> str:
    return exception.rsplit(".", 1)[-1] if exception else "an error"


def _names(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _mod_loading_detail(facts: Facts) -> str:
    parts = []
    for fm in facts.failed_mods[:3]:
        if fm["needs"]:
            parts.append(f"{fm['id']} needs {fm['needs']}")
        elif fm["missing_class"]:
            owner = f" from {fm['missing_class_from']}" if fm["missing_class_from"] else ""
            parts.append(f"{fm['id']} cannot find class {fm['missing_class']}{owner}")
        else:
            parts.append(f"{fm['id']}: {fm['failure'] or fm['exception']}")
    reason = (facts.log or {}).get("reason") or ""
    return "; ".join(parts) or reason or facts.message or "no mod named"


def plain_summary(facts: Facts) -> str:
    """One sentence on what happened, from the facts alone."""
    log = facts.log or {}
    reason = log.get("reason") or ""
    if facts.kind == "hang":
        secs = log.get("tick_seconds")
        if not secs:
            m = re.search(r"took ([\d.]+) seconds", facts.message)
            secs = float(m.group(1)) if m else None
        text = (
            f"The server froze: one tick took {secs:g} s and the watchdog shut it down."
            if secs
            else "The server froze and the watchdog shut it down."
        )
        if facts.stack_mods:
            names = _names([s["id"] for s in facts.stack_mods[:2]])
            text += f" The server thread was inside {names} code."
        return text
    if facts.kind == "startup":
        why = reason or sanitize.plain(facts.message, 160) or "no reason in the log"
        return f"The server failed to start: {why.rstrip('.')}."
    if facts.kind == "mod_loading":
        return f"Mod loading failed: {_mod_loading_detail(facts).rstrip('.')}."
    text = f"Crashed with {_simple(facts.exception)}"
    if facts.message:
        text += f": {sanitize.plain(facts.message, 160).rstrip('.')}"
    if facts.stack_mods:
        text += f" (in {facts.stack_mods[0]['id']} code)"
    return text + "."


def _spoken_detail(facts: Facts) -> str:
    """The short reason, worded for the ear: no class paths, no long messages."""
    reason = (facts.log or {}).get("reason") or ""
    if facts.kind == "hang":
        if facts.stack_mods:
            names = _names([s["id"] for s in facts.stack_mods[:2]])
            return f"The server thread was inside {names} code"
        return ""
    if facts.kind == "startup":
        return f"Reason: {reason}" if reason else ""
    if facts.kind == "mod_loading":
        first = facts.failed_mods[0] if facts.failed_mods else None
        if first and first["needs"]:
            return f"{first['id']} needs {first['needs']}"
        if first and first["missing_class_from"]:
            return f"{first['id']} does not fit {first['missing_class_from']}"
        if first:
            return f"The mod {first['id']} failed"
        return ""
    text = f"It was {_simple(facts.exception)}" if facts.exception else ""
    if facts.stack_mods:
        text = (text + " in " if text else "The crash was in ") + f"{facts.stack_mods[0]['id']} code"
    return text


def speech(facts: Facts, summary: str = "", recovered: bool | None = None) -> str:
    """One to three short sentences ready to be spoken (for the hook).

    ``summary`` is the model's one-line explanation when there is one.
    """
    when = facts.when
    at = f" at {when.hour}:{when.minute:02d}" if when else ""
    text = f"{facts.display or facts.instance} {KIND_VERBS.get(facts.kind, 'crashed')}{at}."
    detail = sanitize.plain(summary, 220) if summary else _spoken_detail(facts)
    if detail:
        text += " " + detail.rstrip(".") + "."
    if recovered is True:
        text += " It restarted by itself."
    elif recovered is False:
        text += " It has not come back up."
    return text
