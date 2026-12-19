"""Build the Discord message for one incident and send it through a webhook.

The webhook address is a secret. It is never logged, printed or put into an
error message, and only real Discord webhook addresses are accepted.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from . import facts as facts_mod
from . import sanitize
from .explain import Explanation
from .facts import Facts

WEBHOOK_RE = re.compile(
    r"^https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/(?:v\d{1,2}/)?webhooks/"
    r"\d{5,25}/[A-Za-z0-9_\-]{20,200}$"
)
SILENT_FLAG = 4096  # Discord: SUPPRESS_NOTIFICATIONS
USER_AGENT = "LogSentinel/1.0 (private crash watcher)"
RED, ORANGE, GREY = 0xE74C3C, 0xF39C12, 0x95A5A6
FIELD_LIMIT = 1024
EMBED_LIMIT = 5800  # Discord allows 6000 characters per message


def valid_webhook(url) -> bool:
    return isinstance(url, str) and bool(WEBHOOK_RE.match(url.strip()))


class DiscordError(Exception):
    """Sending failed. ``status`` is the HTTP status, or 0 for a network problem."""

    def __init__(self, status: int, detail: str = ""):
        super().__init__(f"Discord answered {status}: {detail}" if status else f"network: {detail}")
        self.status = status
        self.detail = detail

    @property
    def permanent(self) -> bool:
        """The webhook itself is wrong or deleted: retrying will not help."""
        return self.status in (401, 403, 404)


@dataclass
class View:
    """Everything the message shows about one incident."""

    facts: Facts
    explanation: Explanation | None = None
    count: int = 1
    first_time: str = ""  # HH:MM:SS of the first and the last crash of a loop
    last_time: str = ""
    status: str = "checking"  # checking, recovered, down or unknown
    recovered_at: str = ""
    down_minutes: int = 0
    late: bool = False
    explain_errors: list[str] = field(default_factory=list)


def _hm(text: str) -> str:
    return text[:5] if re.match(r"^\d\d:\d\d", text or "") else text


def status_line(view: View) -> str:
    if view.status == "recovered":
        at = f" at {_hm(view.recovered_at)}" if view.recovered_at else ""
        return f"Back up{at} (it restarted by itself)."
    if view.status == "down":
        mins = f" {view.down_minutes} min after the crash" if view.down_minutes else ""
        return f"NOT back up{mins}. It needs a look."
    if view.status == "checking":
        return "Checking whether it restarts by itself…"
    return "Could not tell whether it is back up."


def headline(view: View) -> str:
    """The one line that shows in the phone notification."""
    f = view.facts
    when = f.when
    at = f" at {when:%H:%M}" if when else ""
    text = f"**{sanitize.md(f.display or f.instance, 60)}** {facts_mod.KIND_VERBS.get(f.kind, 'crashed')}{at}"
    if view.count > 1:
        text += f", {view.count} times so far"
    if view.status == "recovered":
        text += f". Back up{' at ' + _hm(view.recovered_at) if view.recovered_at else ''}."
    elif view.status == "down":
        text += ". NOT back up."
    else:
        text += "."
    if view.late:
        text += " (found late)"
    return text


def _suspects_text(exp: Explanation) -> str:
    lines = []
    for i, s in enumerate(exp.suspects, 1):
        why = f": {sanitize.md(s.get('why', ''), 220)}" if s.get("why") else ""
        lines.append(
            f"{i}. **{sanitize.md(s.get('name', ''), 60)}** ({s.get('kind', 'other')}, "
            f"{s.get('confidence', 'low')} confidence){why}"
        )
    return "\n".join(lines)


def _facts_text(f: Facts) -> str:
    log = f.log or {}
    lines: list[str] = []
    show_error = f.kind in ("crash", "startup") or (f.kind == "mod_loading" and not f.failed_mods)
    if show_error and (f.exception or f.message):
        error = f.exception.rsplit(".", 1)[-1] if f.exception else "Error"
        detail = f": {sanitize.md(f.message, 140)}" if f.message else ""
        lines.append(f"Error: {sanitize.code(error, 80)}{detail}")
    for cause in f.caused_by[:1]:
        lines.append(f"Caused by: {sanitize.md(cause, 160)}")
    for fm in f.failed_mods[:4]:
        version = f" {fm['version']}" if fm.get("version") else ""
        if fm.get("needs"):
            what = f"needs {fm['needs']}"
        elif fm.get("missing_class"):
            owner = f" from {fm['missing_class_from']}" if fm.get("missing_class_from") else ""
            what = f"cannot find class {fm['missing_class'].rsplit('.', 1)[-1]}{owner}"
        else:
            what = fm.get("failure") or fm.get("exception") or "failed to load"
        lines.append(f"Failed mod: **{sanitize.md(fm['id'] + version, 80)}**, {sanitize.md(what, 160)}")
    if f.stack_mods:
        parts = []
        for s in f.stack_mods[:4]:
            kind = "mixin" if "mixin" in s["evidence"] else "own code"
            parts.append(f"{sanitize.md(s['id'], 50)} {sanitize.md(s['version'], 30)} ({kind}, frame {s['frame']})")
        lines.append("On the stack: " + ", ".join(parts))
    elif f.mixin_touch:
        lines.append(
            "No mod code on the stack. Mods that patch those classes: "
            + sanitize.md(", ".join(f.mixin_touch[:8]), 300)
        )
    if f.loader_suspects:
        lines.append("Named by the loader: " + sanitize.md(", ".join(f.loader_suspects[:6]), 200))
    if log.get("freeze_time"):
        lines.append(f"Froze at {log['freeze_time']} (one tick took {log.get('tick_seconds') or 60:g} s)")
    if log.get("reason") and f.kind in ("startup", "mod_loading") and not f.failed_mods:
        lines.append("Reason in the log: " + sanitize.md(log["reason"], 220))
    for key, value in list(f.ticking.items())[:3]:
        lines.append(f"{sanitize.md(key, 60)}: {sanitize.md(value, 100)}")
    setup = [f"{f.loader} {f.loader_version}".strip()]
    if f.mc_version:
        setup.append(f"MC {f.mc_version}")
    if f.java_version:
        setup.append(f"Java {f.java_version}")
    if f.heap_max_mb:
        setup.append(f"heap {f.heap_max_mb} MB")
    if f.mod_count:
        setup.append(f"{f.mod_count} mods")
    lines.append(sanitize.md(" · ".join(p for p in setup if p and p != "unknown"), 200))
    if f.player_count is not None:
        names = f" ({sanitize.md(', '.join(f.players[:8]), 160)})" if f.players else ""
        lines.append(f"Players online: {f.player_count}{names}")
    for note in f.notes[:3]:
        lines.append("Note: " + sanitize.md(note, 200))
    if f.report:
        lines.append(f"Report: {sanitize.code(f.report, 80)}")
    return "\n".join(f"• {line}" for line in lines if line)


def _log_block(f: Facts, limit: int = 1000) -> str:
    log = f.log or {}
    crash = list(log.get("crash_lines") or [])[:8]
    before = list(log.get("lines") or [])[-5:]
    lines = [line[:200] for line in before + crash]
    return sanitize.code_block(lines, limit) if lines else ""


def _footer(view: View) -> str:
    exp = view.explanation
    if exp and exp.source.lower().startswith("claude"):
        text = f"Explained by {exp.source}. Facts and log lines come straight from the files."
    elif exp:
        text = (
            f"Explained by {exp.source} because Claude was not available: "
            "treat it as a rough guess and check it against the facts."
        )
    else:
        text = "No explanation: no model was available. These are the facts from the files."
    return sanitize.plain(text, 400)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_payload(view: View) -> dict:
    """The webhook message for an incident: a headline and one embed."""
    f = view.facts
    exp = view.explanation
    summary = sanitize.md(exp.summary, 300) if exp else sanitize.md(facts_mod.plain_summary(f), 400)
    status = [status_line(view)]
    if view.count > 1:
        span = (
            f" between {view.first_time} and {view.last_time}"
            if view.first_time and view.last_time and view.first_time != view.last_time
            else ""
        )
        status.append(f"Same crash {view.count} times{span}.")
    if view.late:
        status.append("Found late: the watcher was not running or could not reach the laptop at the time.")
    fields: list[dict] = [{"name": "Status", "value": "\n".join(status)}]
    if exp and exp.suspects:
        fields.append({"name": "Suspects, most likely first", "value": _suspects_text(exp)})
    if exp and exp.try_next:
        fields.append({"name": "Worth trying", "value": "\n".join(f"• {sanitize.md(s, 180)}" for s in exp.try_next)})
    fields.append({"name": "Facts", "value": _facts_text(f)})
    if f.ai_notes:
        fields.append(
            {
                "name": "Warning",
                "value": "The files contain text written to AI tools, for example "
                f"{sanitize.code(f.ai_notes[0], 90)}. It was kept away from the model and not followed.",
            }
        )
    block = _log_block(f)
    if block:
        fields.append({"name": "Log", "value": block})
    for item in fields:
        item["value"] = _cut(item["value"], FIELD_LIMIT) or "-"
    embed = {
        "title": _cut(f"{sanitize.md(f.title, 120)}: {facts_mod.KIND_LABELS.get(f.kind, f.kind)}", 250),
        "description": _cut(summary, 1000),
        "color": ORANGE if view.status == "recovered" else RED,
        "fields": fields,
        "footer": {"text": _footer(view)},
    }
    when = f.when
    if when:
        try:
            embed["timestamp"] = when.astimezone().isoformat()
        except (OverflowError, OSError, ValueError):
            pass

    def size() -> int:
        return (
            len(embed["title"]) + len(embed["description"]) + len(embed["footer"]["text"])
            + sum(len(x["name"]) + len(x["value"]) for x in embed["fields"])
        )

    # Too long: drop the log first, then shorten the longest field.
    if size() > EMBED_LIMIT:
        embed["fields"] = [x for x in embed["fields"] if x["name"] != "Log"]
    while size() > EMBED_LIMIT:
        longest = max(embed["fields"], key=lambda x: len(x["value"]))
        longest["value"] = _cut(longest["value"], max(100, len(longest["value"]) - 300))
    return {
        "username": "Log Sentinel",
        "content": _cut(headline(view), 400),
        "embeds": [embed],
        "allowed_mentions": {"parse": []},
    }


def plain_payload(view: View) -> dict:
    """The same incident as text only, for when Discord refuses the embed."""
    f = view.facts
    summary = view.explanation.summary if view.explanation else facts_mod.plain_summary(f)
    text = f"{headline(view)}\n{sanitize.md(summary, 400)}\n{status_line(view)}"
    if f.report:
        text += f"\nReport: {sanitize.code(f.report, 80)}"
    return {"username": "Log Sentinel", "content": _cut(text, 1900), "allowed_mentions": {"parse": []}}


def notice_payload(text: str) -> dict:
    """A short message that is not about one crash (watcher status, test message)."""
    return {
        "username": "Log Sentinel",
        "content": _cut(sanitize.plain(text, 1900), 1900),
        "allowed_mentions": {"parse": []},
    }


class Discord:
    """One Discord webhook: send a message, or edit one that was sent before."""

    def __init__(self, url: str, opener=urllib.request.urlopen, timeout: int = 15, sleep=time.sleep):
        url = (url or "").strip()
        if not valid_webhook(url):
            raise ValueError("not a Discord webhook address")
        self._url = url
        self._open = opener
        self._timeout = timeout
        self._sleep = sleep

    def __repr__(self) -> str:  # never show the address
        return "Discord(webhook)"

    def _scrub(self, text: str) -> str:
        return sanitize.plain(str(text).replace(self._url, "[webhook]"), 200)

    def _request(self, method: str, url: str, payload: dict) -> dict:
        data = json.dumps(payload).encode("utf-8")
        for attempt in (1, 2):
            req = urllib.request.Request(
                url, data=data, method=method,
                headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
            )
            try:
                with self._open(req, timeout=self._timeout) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                    try:
                        answer = json.loads(body) if body.strip() else {}
                    except ValueError:
                        answer = {}
                    return answer if isinstance(answer, dict) else {}
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                if exc.code == 429 and attempt == 1:
                    wait = 2.0
                    try:
                        wait = float(json.loads(body).get("retry_after", 2.0))
                    except (ValueError, AttributeError, TypeError):
                        pass
                    self._sleep(min(max(wait, 0.5), 10.0))
                    continue
                raise DiscordError(exc.code, self._scrub(body)) from None
            except (urllib.error.URLError, OSError) as exc:
                raise DiscordError(0, self._scrub(getattr(exc, "reason", exc))) from None
        raise DiscordError(429, "rate limited")

    def send(self, payload: dict, silent: bool = False, fallback: dict | None = None) -> str:
        """Send a message and return its id. ``fallback`` is tried if Discord refuses the first."""
        payload = dict(payload)
        if silent:
            payload["flags"] = SILENT_FLAG
        try:
            answer = self._request("POST", self._url + "?wait=true", payload)
        except DiscordError as exc:
            if exc.status == 400 and fallback is not None:
                return self.send(fallback, silent=silent)
            raise
        return str(answer.get("id") or "")

    def edit(self, message_id: str, payload: dict, fallback: dict | None = None) -> None:
        if not re.match(r"^\d{5,25}$", message_id or ""):
            raise ValueError("not a Discord message id")
        payload = {k: v for k, v in payload.items() if k != "username"}
        try:
            self._request("PATCH", f"{self._url}/messages/{message_id}", payload)
        except DiscordError as exc:
            if exc.status == 400 and fallback is not None:
                self.edit(message_id, fallback)
                return
            raise
