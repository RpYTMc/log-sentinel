"""One check of the servers and everything that follows from it.

A check lists the crash reports and log sizes of every instance (one cheap
remote call), turns anything new into an incident, groups a crash loop into
one incident, works out whether the server came back up, and sends or edits
one Discord message per incident. It only ever reads from the laptop.
"""
from __future__ import annotations

import json
import subprocess
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import crashreport, explain, facts as facts_mod, logscan, notify, paths
from .config import Config
from .remote import InstanceSnap, RemoteError
from .store import Store, iso

MAX_ROTATED_MB = 20
MAX_NEW_ROTATED_PER_CHECK = 4


@dataclass
class CheckResult:
    """What one check did, for the log and the command line."""

    reachable: bool = True
    error: str = ""
    instances: int = 0
    baselined: list[str] = field(default_factory=list)
    created: list[int] = field(default_factory=list)
    joined: list[int] = field(default_factory=list)
    sent: list[int] = field(default_factory=list)
    edited: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if not self.reachable:
            return f"laptop not reachable: {self.error}"
        parts = [f"{self.instances} instances"]
        if self.baselined:
            parts.append(f"first sight of {', '.join(self.baselined)}")
        for label, items in (("new", self.created), ("repeat of", self.joined),
                             ("sent", self.sent), ("updated", self.edited)):
            if items:
                parts.append(f"{label} {', '.join(f'incident {i}' for i in dict.fromkeys(items))}")
        return "; ".join(parts + self.notes)


def _sig_id(sig, day=None) -> str:
    """What a signal line is remembered by: its text plus the day it was logged.

    Vanilla and Fabric log lines carry only the time, so without the day the
    same failure at the same second on another day would look already handled.
    """
    if sig.when is not None:
        day = sig.when.date()
    elif sig.date is not None:
        day = sig.date
    return f"{day.isoformat() if day else ''}|{sig.key}"


def _hms(sig) -> str:
    return sig.time.strftime("%H:%M:%S") if sig is not None and sig.time else ""


class Sentinel:
    def __init__(self, cfg: Config, remote, store: Store, explainer=None, discord=None,
                 clock=datetime.now, log=None, run_hook=subprocess.run):
        self.cfg = cfg
        self.remote = remote
        self.store = store
        self.explainer = explainer
        self.discord = discord
        self.clock = clock
        self.log = log or (lambda message: None)
        self._run_hook = run_hook
        self._signals: dict[str, tuple[tuple, list]] = {}
        self._explained = 0
        self._sent = 0
        self.result = CheckResult()

    # ------------------------------------------------------------ one check

    def check_once(self) -> CheckResult:
        now = self.clock()
        self.result = CheckResult()
        self._explained = 0
        self._sent = 0
        try:
            snapshot = self.remote.snapshot()
        except RemoteError as exc:
            self.result.reachable = False
            self.result.error = str(exc)
            self._unreachable(now, str(exc))
            self._advance(now, None)
            return self.result
        self._reachable_again(now)
        self.store.forget_old_signals(now)
        for instance in sorted(snapshot):
            if instance in self.cfg.ignore:
                continue
            self.result.instances += 1
            try:
                self._check_instance(instance, snapshot[instance], now)
            except RemoteError as exc:
                self.log(f"{instance}: could not be read this time: {exc}")
                self.result.notes.append(f"{instance}: read failed")
            except Exception:
                # A fault while handling one server must not stop the others.
                self._problem(f"{instance}: check failed\n{traceback.format_exc()}")
                self.result.notes.append(f"{instance}: check failed, see sentinel.log")
        self._advance(now, snapshot)
        self.store.set("last_check", iso(now))
        return self.result

    def _problem(self, text: str) -> None:
        """Log a fault of this program once (not every minute) and keep it for `status`."""
        first_line = text.splitlines()[0] if text else ""
        if self.store.get("last_error_line") != first_line:
            self.log(text)
        self.store.set("last_error_line", first_line)
        self.store.set("last_error", f"{iso(self.clock())} {first_line}")

    # --------------------------------------------------- laptop not reachable

    def _unreachable(self, now: datetime, error: str) -> None:
        since_text = self.store.get("unreachable_since")
        if not since_text:
            self.store.set("unreachable_since", iso(now))
            self.log(f"laptop not reachable: {error}")
            return
        minutes = self.cfg.unreachable_notice_minutes
        since = datetime.fromisoformat(since_text)
        if not minutes or self.store.get("unreachable_notified") or now - since < timedelta(minutes=minutes):
            return
        text = (
            f"Log Sentinel cannot reach the laptop since {since:%H:%M}. "
            "Crashes are not being watched until it is back."
        )
        if self._notice(text, now):
            self.store.set("unreachable_notified", "1")

    def _reachable_again(self, now: datetime) -> None:
        since_text = self.store.get("unreachable_since")
        if not since_text:
            return
        if self.store.get("unreachable_notified"):
            since = datetime.fromisoformat(since_text)
            self._notice(
                f"The laptop is reachable again (it was not from {since:%H:%M} to {now:%H:%M}). "
                "Checking what happened meanwhile.",
                now,
            )
        self.log("laptop reachable again")
        self.store.delete("unreachable_since")
        self.store.delete("unreachable_notified")

    def _notice(self, text: str, now: datetime) -> bool:
        if self.discord is None:
            self.log(f"notice (no webhook set): {text}")
            return True
        try:
            self.discord.send(notify.notice_payload(text), silent=self.cfg.in_quiet_hours(now))
            return True
        except notify.DiscordError as exc:
            self.log(f"could not send a notice: {exc}")
            return False

    # ------------------------------------------------------------ one instance

    def _latest_signals(self, instance: str, snap: InstanceSnap, now: datetime) -> list:
        """Signal lines of latest.log, asked from the laptop only when the log changed.

        "Changed" means another size or another set of rotated logs: a restart
        can leave a new latest.log with exactly the size of the old one.
        """
        if snap.latest_size is None:
            return []
        stamp = (snap.latest_size, len(snap.rotated), self._newest_key(snap))
        cached = self._signals.get(instance)
        if cached and cached[0] == stamp:
            return cached[1]
        sigs = logscan.parse_findstr(self.remote.grep_latest(instance))
        logscan.assign_datetimes(sigs, now)
        self._signals[instance] = (stamp, sigs)
        return sigs

    def _newest_key(self, snap: InstanceSnap) -> tuple[str, int]:
        names = snap.rotated_sorted()
        return paths.rotated_key(names[-1]) if names else ("", 0)

    def _check_instance(self, instance: str, snap: InstanceSnap, now: datetime) -> None:
        row = self.store.instance(instance)
        if row is None:
            self._baseline(instance, snap, now)
            return
        seen_key = (row["gz_date"], row["gz_number"])
        new_rotated = [n for n in snap.rotated_sorted() if paths.rotated_key(n) > seen_key]
        new_reports = sorted(set(snap.reports) - self.store.known_reports(instance))
        contexts: dict[str, tuple] = {}
        log_only: list[tuple] = []

        # 1. Logs that were rotated since the last check.
        for name in new_rotated[-MAX_NEW_ROTATED_PER_CHECK:]:
            if snap.rotated[name] > MAX_ROTATED_MB * 1024 * 1024:
                self.log(f"{instance}: {name} is too large to scan, skipped")
                continue
            for ep in self._rotated_episodes(instance, name):
                if ep.linked:
                    contexts[ep.report_name] = (logscan.context_from_episode(ep, name), name)
                elif not ep.survived:
                    log_only.append((ep, name))

        # 2. New crash reports, oldest first.
        max_age = timedelta(days=self.cfg.max_report_age_days)
        for name in new_reports:
            when = crashreport.time_from_name(name)
            if when is None or now - when > max_age:
                self.store.add_report(instance, name, now, "old")
                continue
            try:
                text = self.remote.read_report(instance, name)
            except RemoteError as exc:
                if now - when > timedelta(minutes=30):
                    # Listed but not readable for half an hour: stop trying.
                    self.store.add_report(instance, name, now, "unreadable")
                    self.log(f"{instance}: gave up reading {name}: {exc}")
                    continue
                raise
            ctx, marker_log = self._context(instance, name, when, snap, contexts, now)
            try:
                report = crashreport.parse(text, name)
                facts = facts_mod.build(report, ctx, instance, self.cfg.display(instance),
                                        report_lines=text.splitlines())
            except Exception as exc:
                # A crash report this program cannot read is still a crash: report it bare.
                self._problem(f"{instance}: could not read the contents of {name}: {exc!r}")
                facts = facts_mod.build(None, ctx, instance, self.cfg.display(instance), when=when)
                facts.report = name
                facts.description = "a crash report was written, but Log Sentinel could not read its contents"
                facts.notes.append(f"open {name} by hand: it has a form this program does not know")
            incident_id = self._incident(instance, facts, when, "report", name, marker_log, snap, now)
            self.store.add_report(instance, name, now, "incident", incident_id)

        # 3. Crashes in rotated logs that wrote no crash report.
        for ep, name in log_only:
            self._log_only(instance, ep, name, snap, now)

        # 4. Crashes in latest.log that wrote no crash report.
        self._pending_latest(instance, snap, now)

        self.store.save_instance(instance, now, self._newest_key(snap), snap.latest_size)

    def _baseline(self, instance: str, snap: InstanceSnap, now: datetime) -> None:
        """First sight of an instance: remember what is there, report nothing."""
        for name in snap.reports:
            self.store.add_report(instance, name, now, "baseline")
        for sig in self._latest_signals(instance, snap, now):
            if sig.kind in logscan.FATAL_KINDS:
                self.store.mark_signal_handled(instance, _sig_id(sig), now)
        self.store.save_instance(instance, now, self._newest_key(snap), snap.latest_size)
        self.result.baselined.append(instance)
        self.log(f"{instance}: first sight, {len(snap.reports)} existing crash reports marked as seen")

    def _rotated_episodes(self, instance: str, name: str) -> list:
        try:
            with self.remote.open_rotated(instance, name) as lines:
                return logscan.episodes(lines)
        except RemoteError as exc:
            self.log(f"{instance}: could not read {name}: {exc}")
            return []

    def _context(self, instance: str, report: str, when: datetime, snap: InstanceSnap,
                 contexts: dict, now: datetime) -> tuple:
        """The log lines around a crash report: (context, which log) or (None, '')."""
        if report in contexts:
            return contexts[report]
        try:
            sigs = self._latest_signals(instance, snap, now)
            in_latest = any(s.kind == "report_saved" and s.value == report for s in sigs)
            if in_latest and (snap.latest_size or 0) <= self.cfg.max_log_mb * 1024 * 1024:
                with self.remote.open_latest(instance) as lines:
                    ctx = logscan.find_context(lines, report, paths.LATEST)
                if ctx:
                    return ctx, "latest"
            same_day = [n for n in snap.rotated_sorted() if paths.rotated_date(n) == when.date()]
            for name in reversed(same_day[-3:]):
                if snap.rotated[name] > MAX_ROTATED_MB * 1024 * 1024:
                    continue
                for ep in self._rotated_episodes(instance, name):
                    if ep.linked:
                        contexts.setdefault(ep.report_name, (logscan.context_from_episode(ep, name), name))
                if report in contexts:
                    return contexts[report]
        except RemoteError as exc:
            self.log(f"{instance}: no log lines for {report}: {exc}")
        return None, ""

    def _log_only(self, instance: str, ep, source: str, snap: InstanceSnap, now: datetime) -> None:
        first = ep.signals[0]
        when = first.when
        if when is None and first.time is not None:
            day = first.date or paths.rotated_date(source) or now.date()
            when = datetime.combine(day, first.time)
        signal_id = _sig_id(first, when.date() if when else paths.rotated_date(source))
        if self.store.signal_handled(instance, signal_id):
            return
        self.store.mark_signal_handled(instance, signal_id, now)
        when = when or now
        if now - when > timedelta(days=self.cfg.max_report_age_days):
            return
        ctx = logscan.context_from_episode(ep, source)
        facts = facts_mod.build(None, ctx, instance, self.cfg.display(instance), when=when)
        marker_log = "latest" if source == paths.LATEST else source
        self._incident(instance, facts, when, "signal", first.key, marker_log, snap, now)

    def _pending_latest(self, instance: str, snap: InstanceSnap, now: datetime) -> None:
        sigs = self._latest_signals(instance, snap, now)
        fatal = [s for s in sigs if s.kind in logscan.FATAL_KINDS
                 and not self.store.signal_handled(instance, _sig_id(s))]
        if not fatal:
            return
        saved = [s.lineno for s in sigs if s.kind == "report_saved"]
        started = [s.lineno for s in sigs if s.kind == "started"]
        waiting = []
        for sig in fatal:
            has_report = any(line > sig.lineno or 0 <= sig.lineno - line <= 100 for line in saved)
            survived = any(line > sig.lineno for line in started)
            if has_report or survived:
                self.store.mark_signal_handled(instance, _sig_id(sig), now)
            else:
                waiting.append(sig)
        if not waiting:
            return
        # Give the server time to write its crash report before calling it "no report".
        first_seen = min(self.store.signal_first_seen(instance, _sig_id(s), now) for s in waiting)
        if (now - first_seen).total_seconds() < self.cfg.settle_seconds:
            return
        if (snap.latest_size or 0) <= self.cfg.max_log_mb * 1024 * 1024:
            with self.remote.open_latest(instance) as lines:
                episodes = logscan.unlinked_episodes(lines)
            for ep in episodes:
                logscan.assign_datetimes(ep.signals, now)
                self._log_only(instance, ep, paths.LATEST, snap, now)
        for sig in waiting:
            self.store.mark_signal_handled(instance, _sig_id(sig), now)

    # ------------------------------------------------------------- incidents

    def _join(self, instance: str, facts, when: datetime) -> tuple:
        window = timedelta(minutes=self.cfg.loop_window_minutes)
        recent = self.store.incidents_since(instance, when - window)
        for inc in recent:
            gap = (when - datetime.fromisoformat(inc["last_time"])).total_seconds()
            if inc["signature"] == facts.signature and -60 <= gap <= window.total_seconds():
                return inc, "repeat"
        for inc in recent:
            gap = (when - datetime.fromisoformat(inc["last_time"])).total_seconds()
            if facts.kind == "hang" and inc["kind"] != "hang" and 0 <= gap <= self.cfg.aftershock_seconds:
                return inc, "aftershock"
        return None, ""

    def _incident(self, instance: str, facts, when: datetime, marker_kind: str, marker_value: str,
                  marker_log: str, snap: InstanceSnap, now: datetime) -> int:
        """Add a crash to the incident it belongs to, or start a new incident."""
        marker = {
            "marker_kind": marker_kind,
            "marker_value": marker_value,
            "marker_log": marker_log,
            "gz_base": list(self._newest_key(snap)),
            "scanned_gz": [],
            "marker_passed": False,
        }
        inc, how = self._join(instance, facts, when)
        if inc is not None:
            reports = list(inc.get("reports") or [])
            if facts.report:
                reports.append(facts.report)
            stored = dict(inc.get("facts") or {})
            if how == "aftershock":
                gap = int((when - datetime.fromisoformat(inc["last_time"])).total_seconds())
                notes = list(stored.get("notes") or [])
                notes.append(f"the watchdog also reported a hang {gap} s later, while the server was shutting down")
                stored["notes"] = notes
            state = inc["state"]
            if state == "done":
                state = "sent" if inc["message_id"] else "new"
            # A server already called "not back up" stays so while it keeps crashing.
            still_down = inc["status"] == "down"
            self.store.update_incident(
                inc["id"], last_time=iso(max(when, datetime.fromisoformat(inc["last_time"]))),
                count=inc["count"] + (0 if how == "aftershock" else 1), reports=reports, facts=stored,
                status="down" if still_down else "checking", recovered_at="",
                down_minutes=inc.get("down_minutes") or 0 if still_down else 0, dirty=1, state=state, **marker,
            )
            self.result.joined.append(inc["id"])
            self.log(f"{instance}: {how} of incident {inc['id']} ({facts.report or 'from the log'})")
            return inc["id"]
        late = now - when > timedelta(minutes=self.cfg.restart_grace_minutes + 2)
        exp, errors = None, []
        if self.explainer is not None:
            if self._explained < self.cfg.max_explanations_per_check:
                self._explained += 1
                exp = self.explainer.explain(facts)
                errors = list(self.explainer.last_errors)
            else:
                errors = ["skipped: too many crashes in one check"]
        incident_id = self.store.create_incident(
            instance=instance, kind=facts.kind, signature=facts.signature, first_time=iso(when),
            last_time=iso(when), count=1, state="new", status="checking", created_at=iso(now),
            facts=facts.to_dict(), explanation=exp.to_dict() if exp else None, explain_errors=errors,
            reports=[facts.report] if facts.report else [], late=late, recovered_at="",
            down_minutes=0, silent=False, announced=False, **marker,
        )
        self.result.created.append(incident_id)
        source = exp.source if exp else "facts only"
        self.log(f"{instance}: incident {incident_id}: {facts.kind} at {when:%Y-%m-%d %H:%M:%S} "
                 f"({facts.report or 'from the log'}; {source})")
        return incident_id

    # ------------------------------------------------- did it come back up?

    def _recovery(self, inc: dict, snap: InstanceSnap, now: datetime) -> tuple[bool, str]:
        instance = inc["instance"]
        kind, value = inc.get("marker_kind"), inc.get("marker_value")

        def is_marker(sig) -> bool:
            if kind == "report":
                return sig.kind == "report_saved" and sig.value == value
            return sig.key == value

        sigs = self._latest_signals(instance, snap, now)
        marker_line = next((s.lineno for s in sigs if is_marker(s)), None)
        if marker_line is not None:
            later = [s for s in sigs if s.kind == "started" and s.lineno > marker_line]
            return (True, _hms(later[0])) if later else (False, "")
        # The crash is no longer in latest.log, so latest.log began after it.
        last = datetime.fromisoformat(inc["last_time"])
        for sig in sigs:
            if sig.kind != "started":
                continue
            if inc.get("marker_log") or sig.when is None or sig.when >= last - timedelta(seconds=60):
                return True, _hms(sig)
        # No "Done" in latest.log: the log may have rolled over at midnight after
        # the restart. Look in the logs that were rotated after the crash.
        marker_log = inc.get("marker_log") or ""
        base = paths.rotated_key(marker_log) if paths.is_rotated(marker_log) else tuple(inc.get("gz_base") or ("", 0))
        passed = bool(inc.get("marker_passed")) or paths.is_rotated(marker_log)
        scanned = list(inc.get("scanned_gz") or [])
        todo = [n for n in snap.rotated_sorted() if paths.rotated_key(n) > base and n not in scanned]
        found = ""
        for name in todo[:3]:
            if snap.rotated[name] > MAX_ROTATED_MB * 1024 * 1024:
                scanned.append(name)
                continue
            try:
                with self.remote.open_rotated(instance, name) as lines:
                    rotated = logscan.scan(lines)
            except RemoteError as exc:
                self.log(f"{instance}: could not read {name}: {exc}")
                break
            scanned.append(name)
            day = paths.rotated_date(name)
            for sig in rotated:
                if is_marker(sig):
                    passed = True
                elif sig.kind == "started" and not found:
                    after_crash = passed or (
                        not marker_log and day is not None and sig.time is not None
                        and datetime.combine(sig.date or day, sig.time) >= last
                    )
                    if after_crash:
                        found = _hms(sig) or "?"
            if found:
                break
        self.store.update_incident(inc["id"], scanned_gz=scanned, marker_passed=passed)
        return (True, found) if found else (False, "")

    # ------------------------------------------------- status and messages

    def _advance(self, now: datetime, snapshot: dict | None) -> None:
        grace = timedelta(minutes=self.cfg.restart_grace_minutes)
        for inc in self.store.open_incidents():
            try:
                self._advance_one(inc, now, snapshot, grace)
            except Exception:
                self._problem(f"incident {inc['id']}: update failed\n{traceback.format_exc()}")

    def _advance_one(self, inc: dict, now: datetime, snapshot: dict | None, grace: timedelta) -> None:
        inc_id = inc["id"]
        snap = snapshot.get(inc["instance"]) if snapshot else None
        last = datetime.fromisoformat(inc["last_time"])
        first = datetime.fromisoformat(inc["first_time"])
        if inc["status"] in ("checking", "down") and snap is not None:
            try:
                recovered, at = self._recovery(inc, snap, now)
            except RemoteError as exc:
                self.log(f"{inc['instance']}: could not check the restart: {exc}")
                recovered, at = False, ""
            if recovered:
                self.store.update_incident(inc_id, status="recovered", recovered_at=at, dirty=1)
                self._emit(self.store.incident(inc_id), "recovered", now)
            elif inc["status"] == "checking" and (now >= last + grace or (inc["count"] > 1 and now >= first + grace)):
                # No restart in time, or a crash loop that has gone on that long:
                # every restart attempt crashed again, so it is not back up.
                since = first if inc["count"] > 1 else last
                minutes = 0 if inc.get("late") else max(1, round((now - since).total_seconds() / 60))
                self.store.update_incident(inc_id, status="down", down_minutes=minutes, dirty=1)
                self._emit(self.store.incident(inc_id), "down", now)
                if inc["state"] == "sent" and not inc.get("still_down_sent"):
                    self.store.update_incident(inc_id, still_down_sent=True)
                    self._still_down(self.store.incident(inc_id), now)
        current = self.store.incident(inc_id)
        if current is None:
            return
        self._notify(current, now)
        current = self.store.incident(inc_id) or current
        if current["state"] == "sent" and not current["dirty"]:
            expired = now - last > timedelta(hours=self.cfg.watch_down_hours)
            if current["status"] == "recovered" or (current["status"] == "down" and expired):
                self.store.update_incident(inc_id, state="done")

    def view(self, inc: dict) -> notify.View:
        first = datetime.fromisoformat(inc["first_time"])
        last = datetime.fromisoformat(inc["last_time"])
        return notify.View(
            facts=facts_mod.Facts.from_dict(inc.get("facts") or {}),
            explanation=explain.Explanation.from_dict(inc.get("explanation")),
            count=inc["count"],
            first_time=f"{first:%H:%M:%S}",
            last_time=f"{last:%H:%M:%S}",
            status=inc["status"],
            recovered_at=inc.get("recovered_at") or "",
            down_minutes=inc.get("down_minutes") or 0,
            late=bool(inc.get("late")),
            explain_errors=list(inc.get("explain_errors") or []),
        )

    def _still_down(self, inc: dict | None, now: datetime) -> None:
        """A second, short message when a server that was already reported stays down.

        Sent at most once per incident. At night it is as loud as by day: a
        server that did not restart is the case that needs a person.
        """
        if self.discord is None or inc is None:
            return
        view = self.view(inc)
        minutes = f" {view.down_minutes} min after it crashed" if view.down_minutes else ""
        name = view.facts.display or view.facts.instance
        try:
            self.discord.send(notify.notice_payload(f"{name} is still NOT back up{minutes}. It needs a look."))
        except notify.DiscordError as exc:
            self.log(f"could not send the still-down message: {exc}")

    def _notify(self, inc: dict, now: datetime) -> None:
        inc_id = inc["id"]
        state = inc["state"]
        quiet = self.cfg.in_quiet_hours(now)
        if state in ("new", "held") and not inc.get("announced"):
            self.store.update_incident(inc_id, announced=True)
            self._emit(inc, "crash", now)
        if self.discord is None:
            if state in ("new", "held"):
                self.store.update_incident(inc_id, state="sent", dirty=0, note="not sent: no webhook is set")
                self.log(f"incident {inc_id}: not sent, no webhook is set")
            elif inc["dirty"]:
                self.store.update_incident(inc_id, dirty=0)
            return
        view = self.view(inc)
        if state in ("new", "held"):
            if quiet and inc["status"] == "checking":
                # At night, wait to see whether it restarts by itself.
                if state == "new":
                    self.store.update_incident(inc_id, state="held")
                return
            if self._sent >= self.cfg.max_alerts_per_check:
                return
            silent = quiet and inc["status"] == "recovered"
            try:
                message_id = self.discord.send(notify.build_payload(view), silent=silent,
                                               fallback=notify.plain_payload(view))
            except notify.DiscordError as exc:
                self.log(f"incident {inc_id}: could not send: {exc}")
                return
            self._sent += 1
            self.store.update_incident(inc_id, state="sent", message_id=message_id, dirty=0, silent=silent)
            self.result.sent.append(inc_id)
            self.log(f"incident {inc_id}: sent{' (silent)' if silent else ''}")
        elif state == "sent" and inc["dirty"]:
            if not inc["message_id"]:
                self.store.update_incident(inc_id, dirty=0)
                return
            try:
                self.discord.edit(inc["message_id"], notify.build_payload(view),
                                  fallback=notify.plain_payload(view))
            except notify.DiscordError as exc:
                self.log(f"incident {inc_id}: could not update the message: {exc}")
                if not exc.permanent:
                    return  # try again at the next check
            self.store.update_incident(inc_id, dirty=0)
            self.result.edited.append(inc_id)

    # ------------------------------------------------------ hook for other programs

    def _emit(self, inc: dict | None, event: str, now: datetime) -> None:
        """Append the event to events.jsonl and run the optional on_incident command."""
        if inc is None:
            return
        facts = facts_mod.Facts.from_dict(inc.get("facts") or {})
        exp = explain.Explanation.from_dict(inc.get("explanation"))
        name = facts.display or facts.instance
        if event == "recovered":
            speech = f"{name} is back up."
        elif event == "down":
            speech = f"{name} has not come back up."
        else:
            speech = facts_mod.speech(facts, exp.summary if exp else "")
        record = {
            "event": event,
            "time": iso(now),
            "incident": inc["id"],
            "instance": inc["instance"],
            "display": name,
            "kind": inc["kind"],
            "crash_time": inc["last_time"],
            "count": inc["count"],
            "status": inc["status"],
            "summary": exp.summary if exp else facts_mod.plain_summary(facts),
            "speech": speech,
            "quiet_hours": self.cfg.in_quiet_hours(now),
            "report": facts.report,
        }
        line = json.dumps(record, ensure_ascii=False)
        try:
            self.cfg.home.mkdir(parents=True, exist_ok=True)
            with self.cfg.events_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            self.log(f"could not write events.jsonl: {exc}")
        if self.cfg.on_incident:
            try:
                self._run_hook(self.cfg.on_incident, input=line, text=True, encoding="utf-8",
                               timeout=20, capture_output=True, creationflags=explain.CREATE_NO_WINDOW)
            except (OSError, subprocess.SubprocessError) as exc:
                self.log(f"on_incident command failed: {exc}")
