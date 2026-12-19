"""Find crash signals in a Minecraft server log and cut out the lines around them.

Code only. A signal is recognised by the structure of the log line (thread,
level, message start), not by the words alone, so a player typing "Failed to
initialize server" in chat is not a signal.
"""
from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from . import sanitize

LINE_RE = re.compile(
    r"^\[(?:(?P<date>\d\d[A-Za-z]{3}\d{4}) )?(?P<time>\d\d:\d\d:\d\d)(?:[.,]\d+)?\] "
    r"\[(?P<thread>[^\]]*)/(?P<level>[A-Z]+)\](?: \[(?P<logger>[^\]]*)\])?: ?(?P<msg>.*)$"
)
EXC_HEADER_RE = re.compile(r"^(?:Caused by: )?[A-Za-z_][\w.$]*(?:Exception|Error|Throwable)\b")
FRAME_RE = re.compile(r"^\s+(?:at |\.\.\. \d+ more)")
FORMAT_CODE_RE = re.compile("\u00a7.")

HANG_TICK_RE = re.compile(r"A single server tick took ([\d.,]+) seconds")
SAVED_RE = re.compile(r"(?:This crash report has been saved to:|Crash report saved to)\s*(.+?)\s*$")
DONE_RE = re.compile(r"^Done \([\d.,]+ ?s\)! For help")
PORT_RE = re.compile(r"Starting Minecraft server on \S*?:(\d{2,5})\b")
BEHIND_RE = re.compile(r"Can't keep up!.*?Running (\d+)ms")

# Literal strings handed to findstr on the laptop. Every one of them is also
# recognised (with structure checks) by classify_line below.
REMOTE_PATTERNS = (
    "single server tick took",
    "Considering it to be crashed",
    "crash report has been saved to",
    "Crash report saved to",
    "Failed to initialize server",
    "Failed to start the minecraft server",
    "can't proceed with server load",
    "FAILED TO BIND TO PORT",
    "Encountered an unexpected exception",
    "Mod Loading has failed",
    "Missing or unsupported mandatory dependencies",
    "Failed to complete lifecycle event",
    "Error during pre-loading phase",
    "agree to the EULA",
    "Done (",
    "Stopping server",
)

FATAL_KINDS = frozenset(
    {"hang_tick", "hang_crashed", "startup_failed", "unexpected", "modload_failed", "port_bind"}
)
# After a crash report line these belong to the same crash, not to a new one.
ABSORBED_AFTER_REPORT = frozenset({"startup_failed", "unexpected", "modload_failed"})
MONTHS = {m: i + 1 for i, m in enumerate(
    "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}


@dataclass
class Signal:
    kind: str
    lineno: int = 0
    text: str = ""
    time: time | None = None
    date: date | None = None
    value: str = ""
    when: datetime | None = None  # filled by assign_datetimes

    @property
    def key(self) -> str:
        return f"{self.kind}|{sanitize.strip_ansi(self.text)[:200]}"


def _parse_date(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return date(int(text[5:9]), MONTHS[text[2:5].title()], int(text[0:2]))
    except (KeyError, ValueError):
        return None


def _parse_time(text: str) -> time | None:
    try:
        h, m, s = (int(x) for x in text.split(":"))
        return time(h, m, s)
    except ValueError:
        return None


def report_basename(value: str) -> str:
    name = value.strip().strip('"').replace("\\", "/").rsplit("/", 1)[-1]
    return name if re.match(r"^crash-[A-Za-z0-9_.\-]+\.txt$", name) else ""


def classify_line(raw: str, lineno: int = 0) -> Signal | None:
    """Return the signal a log line carries, or None."""
    raw = raw.rstrip("\r\n")
    m = LINE_RE.match(raw)
    if not m:
        if re.match(r"^[A-Za-z_][\w.$]*(?:Exception|Error): Failed to initialize server\s*$", raw):
            return Signal("startup_failed", lineno, raw, value="Failed to initialize server")
        return None
    thread, level, msg = m.group("thread"), m.group("level"), m.group("msg")
    sig = Signal("", lineno, raw, _parse_time(m.group("time")), _parse_date(m.group("date")))
    severe = level in ("ERROR", "FATAL", "WARN")
    if severe:
        hm = HANG_TICK_RE.search(msg)
        if hm and "Watchdog" in thread:
            sig.kind, sig.value = "hang_tick", hm.group(1).replace(",", ".")
        elif msg.startswith("Considering it to be crashed") and "Watchdog" in thread:
            sig.kind = "hang_crashed"
        elif (saved := SAVED_RE.match(msg)) and level != "WARN":
            name = report_basename(saved.group(1))
            if name:
                sig.kind, sig.value = "report_saved", name
        elif msg.startswith("**** FAILED TO BIND TO PORT"):
            sig.kind = "port_bind"
        elif msg.startswith("Failed to start the minecraft server"):
            sig.kind, sig.value = "startup_failed", "Failed to start the minecraft server"
        elif msg.startswith("Failed to load datapacks, can't proceed with server load"):
            sig.kind, sig.value = "startup_failed", "datapacks failed to load"
        elif msg.startswith("Encountered an unexpected exception"):
            sig.kind = "unexpected"
        elif (
            msg.startswith("Missing or unsupported mandatory dependencies")
            or msg.startswith("Error during pre-loading phase")
            or msg.startswith("Failed to complete lifecycle event")
            or msg.startswith("Mod Loading has failed")
        ):
            sig.kind = "modload_failed"
    if not sig.kind and thread == "main" and "You need to agree to the EULA" in msg:
        sig.kind, sig.value = "startup_failed", "EULA not accepted"
    if not sig.kind and level == "INFO" and thread == "Server thread":
        if DONE_RE.match(msg):
            sig.kind = "started"
        elif msg == "Stopping server":
            sig.kind = "stopping"
    return sig if sig.kind else None


def scan(lines) -> list[Signal]:
    """All signals in a log, in order. Line numbers start at 1."""
    out: list[Signal] = []
    for i, raw in enumerate(lines, 1):
        if len(raw) > 2000:
            raw = raw[:2000]
        sig = classify_line(raw, i)
        if sig:
            out.append(sig)
    return out


def parse_findstr(output: str) -> list[Signal]:
    """Signals from 'findstr /n' output lines ('123:text')."""
    out: list[Signal] = []
    for line in output.splitlines():
        m = re.match(r"^(\d+):(.*)$", line)
        if not m:
            continue
        sig = classify_line(m.group(2), int(m.group(1)))
        if sig:
            out.append(sig)
    return out


def assign_datetimes(signals: list[Signal], ref: datetime) -> None:
    """Give every signal a full date and time.

    Forge logs carry the date. Vanilla and Fabric logs only carry the time, so
    dates are worked out backwards from ``ref`` (the time the log was read).
    """
    current = ref
    for sig in reversed(signals):
        if sig.time is None:
            sig.when = None
            continue
        if sig.date is not None:
            sig.when = datetime.combine(sig.date, sig.time)
        else:
            candidate = datetime.combine(current.date(), sig.time)
            if candidate > current + timedelta(minutes=5):
                candidate -= timedelta(days=1)
            sig.when = candidate
        current = sig.when


@dataclass
class Episode:
    """One crash as it appears in a log: the lines before it and its own lines."""

    start_lineno: int = 0
    before: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)
    report_name: str = ""
    lines_after: int = 0  # ordinary server-thread lines seen after the last signal
    started_after: bool = False

    @property
    def linked(self) -> bool:
        return bool(self.report_name)

    @property
    def survived(self) -> bool:
        """The server kept running normally afterwards, so this was not fatal."""
        return self.started_after or self.lines_after > 100

    def first(self, *kinds: str) -> Signal | None:
        for sig in self.signals:
            if sig.kind in kinds:
                return sig
        return None

    @property
    def kind(self) -> str:
        if self.first("hang_tick", "hang_crashed"):
            return "hang"
        if self.first("modload_failed"):
            return "mod_loading"
        if self.first("startup_failed", "port_bind"):
            return "startup"
        return "crash"


def _keep_untimed(raw: str, state: dict) -> bool:
    """Which lines without a timestamp are kept in an excerpt.

    An exception header, the two frames under it and up to three message
    lines that continue it. Thread dumps and long traces are dropped.
    """
    if EXC_HEADER_RE.match(raw):
        state["frames_left"] = 2
        state["cont_left"] = 3
        return True
    if FRAME_RE.match(raw):
        state["cont_left"] = 0
        if state.get("frames_left", 0) > 0:
            state["frames_left"] -= 1
            return True
        return False
    stripped = raw.strip()
    if not stripped:
        return False
    if raw.startswith("\tMod ID:"):
        return True
    if state.get("cont_left", 0) > 0 and len(stripped) <= 300:
        state["cont_left"] -= 1
        return True
    return False


def _seconds(sig_time: time | None) -> int | None:
    if sig_time is None:
        return None
    return sig_time.hour * 3600 + sig_time.minute * 60 + sig_time.second


def episodes(lines, before: int = 25, max_lines: int = 40, tail_seconds: int = 90) -> list[Episode]:
    """Walk a log once and return the crashes found in it (newest last).

    Works on a line iterator, so a log with a 200,000-line thread dump in it
    costs almost no memory. Lines logged more than ``tail_seconds`` after the
    last signal of a crash are not part of it (a process can stay alive for
    hours after it failed to start).
    """
    recent: deque[str] = deque(maxlen=before)
    recent_state: dict = {}
    state: dict = {}
    result: list[Episode] = []
    open_ep: Episode | None = None
    last_closed: Episode | None = None
    lines_since_report = 0
    tail_open = True  # still collecting lines for open_ep
    attach = False  # the last timed line was kept, so its trace may follow
    last_sig_secs: int | None = None
    for lineno, raw in enumerate(lines, 1):
        raw = raw.rstrip("\r\n")
        if len(raw) > 2000:
            raw = raw[:2000]
        sig = classify_line(raw, lineno)
        match = LINE_RE.match(raw) if sig is None else None
        timed = bool(match) if sig is None else sig.time is not None
        if last_closed is not None:
            lines_since_report += 1 if timed else 0
        if sig and sig.kind == "started":
            # The server came up after the signal, so the signal was not fatal.
            if open_ep is not None:
                open_ep.started_after = True
                result.append(open_ep)
                open_ep = None
            last_closed = None
        elif sig and sig.kind == "report_saved":
            if open_ep is None:
                open_ep = Episode(start_lineno=lineno, before=list(recent))
            open_ep.signals.append(sig)
            open_ep.lines.append(raw)
            open_ep.report_name = sig.value
            result.append(open_ep)
            last_closed, open_ep = open_ep, None
            lines_since_report = 0
            state = {}
        elif sig and sig.kind in FATAL_KINDS:
            absorbed = (
                open_ep is None
                and last_closed is not None
                and sig.kind in ABSORBED_AFTER_REPORT
                and lines_since_report <= 60
            )
            if absorbed and last_closed is not None:
                last_closed.signals.append(sig)
                if len(last_closed.lines) < max_lines:
                    last_closed.lines.append(raw)
            else:
                if open_ep is None:
                    open_ep = Episode(start_lineno=lineno, before=list(recent))
                    state = {}
                open_ep.signals.append(sig)
                if len(open_ep.lines) < max_lines:
                    open_ep.lines.append(raw)
                open_ep.lines_after = 0
                tail_open, attach = True, True
                last_sig_secs = _seconds(sig.time) if sig.time else last_sig_secs
        elif open_ep is not None:
            if match:
                secs = _seconds(_parse_time(match.group("time")))
                if (
                    secs is not None
                    and last_sig_secs is not None
                    and (secs - last_sig_secs) % 86400 > tail_seconds
                ):
                    tail_open = False
                # Past the first lines, a thread dump or normal activity follows.
                attach = tail_open and len(open_ep.lines) < 12
                if attach:
                    open_ep.lines.append(raw)
                if match.group("thread") == "Server thread" and match.group("level") == "INFO":
                    open_ep.lines_after += 1
            elif (
                tail_open
                and attach
                and len(open_ep.lines) < max_lines
                and _keep_untimed(raw, state)
            ):
                open_ep.lines.append(raw)
        elif last_closed is not None and lines_since_report <= 60 and not timed:
            if len(last_closed.lines) < max_lines and _keep_untimed(raw, state):
                last_closed.lines.append(raw)
        if open_ep is None and (timed or _keep_untimed(raw, recent_state)):
            recent.append(raw)
        if len(result) > 40:
            del result[:-40]
    if open_ep is not None:
        result.append(open_ep)
    return result


@dataclass
class LogContext:
    source: str = ""
    kind: str = ""
    lines: list[str] = field(default_factory=list)  # cleaned, oldest first
    crash_lines: list[str] = field(default_factory=list)  # cleaned
    anchor_time: str = ""
    tick_seconds: float | None = None
    freeze_time: str = ""
    port_in_use: int | None = None
    behind_ms: int | None = None
    reason: str = ""
    linked: bool = False
    ai_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: dict | None) -> "LogContext | None":
        if not data:
            return None
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def _clean(raw: str) -> str:
    return sanitize.clean_line(FORMAT_CODE_RE.sub("", raw))


def context_from_episode(ep: Episode, source: str = "") -> LogContext:
    ctx = LogContext(source=source, kind=ep.kind, linked=ep.linked)
    ctx.ai_notes = sanitize.find_ai_directed(ep.before + ep.lines)
    ctx.lines = [_clean(l) for l in ep.before]
    ctx.crash_lines = [_clean(l) for l in ep.lines]
    first = ep.signals[0] if ep.signals else None
    if first and first.time:
        ctx.anchor_time = first.time.strftime("%H:%M:%S")
    tick = ep.first("hang_tick")
    if tick:
        try:
            ctx.tick_seconds = float(tick.value)
        except ValueError:
            ctx.tick_seconds = None
        if tick.time and ctx.tick_seconds:
            base = datetime.combine(date(2000, 1, 2), tick.time)
            ctx.freeze_time = (base - timedelta(seconds=ctx.tick_seconds)).strftime("%H:%M:%S")
    behind = [int(m.group(1)) for l in ep.before for m in [BEHIND_RE.search(l)] if m]
    if behind:
        ctx.behind_ms = max(behind)
    if ep.first("port_bind"):
        for l in reversed(ep.before + ep.lines):
            pm = PORT_RE.search(l)
            if pm:
                ctx.port_in_use = int(pm.group(1))
                break
        ctx.reason = (
            f"port {ctx.port_in_use} is already in use" if ctx.port_in_use else "the port is already in use"
        )
    elif ep.kind in ("startup", "mod_loading"):
        named = next((s.value for s in ep.signals if s.kind == "startup_failed" and s.value), "")
        detail = ""
        for raw in ep.lines:
            if raw.startswith("\tMod ID:"):
                detail = _clean(raw.strip())
                break
        if not detail:
            for i, raw in enumerate(ep.lines):
                if EXC_HEADER_RE.match(raw) and "Failed to initialize server" not in raw:
                    detail = _clean(raw.split(": ", 1)[-1] if ": " in raw else raw)
                    if detail.endswith("["):
                        # "Loading errors encountered: [" is followed by the errors.
                        more = [
                            _clean(l.strip()).rstrip(",")
                            for l in ep.lines[i + 1 : i + 5]
                            if l.strip() not in ("]", "") and not FRAME_RE.match(l)
                            and not LINE_RE.match(l)
                        ]
                        detail = "; ".join(more) or detail
                    break
        if named in ("Failed to initialize server", "Failed to start the minecraft server"):
            named = ""
        ctx.reason = ": ".join(p for p in (named, detail[:200]) if p)
    return ctx


def find_context(lines, report_name: str = "", source: str = "") -> LogContext | None:
    """Context for one crash report, or for the last crash with no report."""
    eps = episodes(lines)
    if report_name:
        for ep in reversed(eps):
            if ep.report_name == report_name:
                return context_from_episode(ep, source)
        return None
    for ep in reversed(eps):
        if not ep.linked and not ep.survived:
            return context_from_episode(ep, source)
    return None


def unlinked_episodes(lines) -> list[Episode]:
    """Crashes in a log that wrote no crash report and that the server did not survive."""
    return [ep for ep in episodes(lines) if not ep.linked and not ep.survived]
