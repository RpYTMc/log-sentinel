import gzip
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import helpers
from logsentinel import explain, notify, runner
from logsentinel.config import Config
from logsentinel.remote import LocalDirRemote
from logsentinel.store import Store


class FakeDiscord:
    def __init__(self):
        self.sent = []  # (payload, silent)
        self.edits = []  # (message_id, payload)
        self.fail = None

    def send(self, payload, silent=False, fallback=None):
        if self.fail:
            raise self.fail
        self.sent.append((payload, silent))
        return str(1000000 + len(self.sent))

    def edit(self, message_id, payload, fallback=None):
        if self.fail:
            raise self.fail
        self.edits.append((message_id, payload))


class FakeExplainer:
    def __init__(self, answer=True):
        self.answer = answer
        self.calls = []
        self.last_errors = []

    def explain(self, facts):
        self.calls.append(facts)
        if not self.answer:
            self.last_errors = ["claude:sonnet: auth: login expired", "ollama:x: unavailable: refused"]
            return None
        self.last_errors = []
        return explain.Explanation(summary="A model's one line about the crash.", source="Claude Sonnet",
                                   suspects=[], try_next=["Look at it."])


def fabric_log(*entries):
    """Lines of a Fabric-style log. Each entry is (time, thread/LEVEL, message) or a raw string."""
    return [e if isinstance(e, str) else f"[{e[0]}] [{e[1]}]: {e[2]}" for e in entries]


def boot(at="09:27:40"):
    h, m, s = (int(x) for x in at.split(":"))
    start = datetime(2000, 1, 1, h, m, s) - timedelta(seconds=20)
    return fabric_log(
        (f"{start:%H:%M:%S}", "main/INFO", "Loading Minecraft 1.21.11 with Fabric Loader 0.19.5"),
        (f"{start:%H:%M:%S}", "Server thread/INFO", "Starting minecraft server version 1.21.11"),
        (at, "Server thread/INFO", 'Done (19.3s)! For help, type "help"'),
    )


def hang_lines(report, at="09:26:50"):
    return fabric_log(
        (at, "Server Watchdog/ERROR", "A single server tick took 60.00 seconds (should be max 0.05)"),
        (at, "Server Watchdog/ERROR", "Considering it to be crashed, server will forcibly shutdown."),
        (at, "Server Watchdog/ERROR",
         f"This crash report has been saved to: C:\\AMPDatastore\\Instances\\X\\Minecraft\\crash-reports\\{report}"),
    )


class Sandbox(unittest.TestCase):
    """A fake laptop folder, a fake clock and a Sentinel wired to them."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sentinel-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "Instances"
        self.root.mkdir()
        self.now = datetime(2026, 12, 15, 9, 20, 0)
        self.cfg = Config(home=self.tmp / "home")
        self.cfg.names = {"Apex01": "Oakvale 4", "Crossroads01": "Oakvale 3", "BMC401": "Oakvale: BMC4"}
        self.remote = LocalDirRemote(self.root)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.discord = FakeDiscord()
        self.explainer = FakeExplainer()
        self.logs = []
        self.sentinel = self.make()

    def make(self, discord="default", explainer="default"):
        return runner.Sentinel(
            self.cfg, self.remote, self.store,
            explainer=self.explainer if explainer == "default" else explainer,
            discord=self.discord if discord == "default" else discord,
            clock=lambda: self.now, log=self.logs.append,
        )

    # ---- building the fake laptop ----

    def mc(self, instance):
        folder = self.root / instance / "Minecraft"
        (folder / "crash-reports").mkdir(parents=True, exist_ok=True)
        (folder / "logs").mkdir(parents=True, exist_ok=True)
        return folder

    def add_report(self, instance, fixture, name=None):
        src = helpers.report_path(*fixture)
        name = name or src.name
        shutil.copyfile(src, self.mc(instance) / "crash-reports" / name)
        return name

    def set_latest(self, instance, lines):
        (self.mc(instance) / "logs" / "latest.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def add_rotated(self, instance, name, lines):
        with gzip.open(self.mc(instance) / "logs" / name, "wt", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def rotate(self, instance, name, new_latest):
        """What a server restart does: latest.log becomes <name>.log.gz and a new latest.log starts."""
        latest = self.mc(instance) / "logs" / "latest.log"
        self.add_rotated(instance, name, latest.read_text(encoding="utf-8").splitlines())
        self.set_latest(instance, new_latest)

    def at(self, text):
        self.now = datetime.fromisoformat(text)

    def check(self, at=None):
        if at:
            self.at(at)
        return self.sentinel.check_once()

    def incidents(self):
        return list(reversed(self.store.last_incidents(50)))

    def events(self):
        path = self.cfg.events_path
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def message(self, i=-1):
        payload, silent = self.discord.sent[i]
        fields = {f["name"]: f["value"] for f in payload["embeds"][0]["fields"]} if payload.get("embeds") else {}
        return payload, silent, fields

    # ---- a common starting point ----

    def running_apex(self):
        """Apex01 running normally and already known to the sentinel."""
        self.set_latest("Apex01", boot("08:00:00"))
        self.check("2026-12-15T09:20:00")
        self.assertEqual(self.discord.sent, [])

    def crash_apex(self, report_time="09.26.51", log_time="09:26:50", date="2026-12-15"):
        name = f"crash-{date}_{report_time}-server.txt"
        self.add_report("Apex01", helpers.APEX_HANG, name)
        latest = self.mc("Apex01") / "logs" / "latest.log"
        lines = latest.read_text(encoding="utf-8").splitlines()
        self.set_latest("Apex01", lines + hang_lines(name, log_time))
        return name

    def restart_apex(self, rotated="2026-12-15-1.log.gz", done="09:27:40"):
        self.rotate("Apex01", rotated, boot(done))


class Baseline(Sandbox):
    def test_first_run_reports_nothing_for_existing_crashes(self):
        for instance, path in helpers.all_reports():
            shutil.copyfile(path, self.mc(instance) / "crash-reports" / path.name)
        for instance in ("Apex01", "BMC401", "Crossroads01", "Dropsarerandomized01", "VaultHunters01"):
            self.set_latest(instance, boot())
        self.mc("ADS01")
        result = self.check()
        self.assertEqual(sorted(result.baselined),
                         ["Apex01", "BMC401", "Crossroads01", "Dropsarerandomized01", "VaultHunters01"])
        self.assertEqual(self.store.report_count(), 60)
        self.assertEqual(self.incidents(), [])
        self.assertEqual(self.discord.sent, [])
        self.assertEqual(self.explainer.calls, [])
        # And nothing on the second run either.
        result = self.check("2026-12-15T09:21:00")
        self.assertEqual((result.baselined, result.created, self.discord.sent), ([], [], []))

    def test_ignored_instances_are_not_read(self):
        self.mc("ADS01")
        self.mc("Factorio01")
        self.set_latest("Apex01", boot())
        self.check()
        self.assertEqual(self.store.instance_names(), ["Apex01"])

    def test_old_crash_left_in_latest_log_is_not_reported_at_first_sight(self):
        self.set_latest("Apex01", fabric_log(("08:00:00", "Server thread/ERROR", "Encountered an unexpected exception"),
                                             "java.lang.RuntimeException: old"))
        self.check()
        self.check("2026-12-15T09:30:00")
        self.assertEqual(self.incidents(), [])

    def test_instance_that_appears_later_gets_its_own_baseline(self):
        self.running_apex()
        self.add_report("Crossroads01", helpers.CROSS_XBACKUP)
        result = self.check("2026-12-15T09:21:00")
        self.assertEqual(result.baselined, ["Crossroads01"])
        self.assertEqual(self.discord.sent, [])


class DayCrash(Sandbox):
    def test_crash_is_sent_at_once_then_edited_when_the_server_is_back(self):
        self.running_apex()
        name = self.crash_apex()
        result = self.check("2026-12-15T09:27:05")
        self.assertEqual(len(result.created), 1)
        self.assertEqual(len(self.discord.sent), 1)
        payload, silent, fields = self.message()
        self.assertFalse(silent)
        self.assertIn("**Oakvale 4** froze and was shut down by the watchdog at 09:26.", payload["content"])
        self.assertIn("Checking whether it restarts", fields["Status"])
        self.assertIn("Froze at 09:25:50", fields["Facts"])  # from latest.log
        self.assertIn("On the stack: lithium", fields["Facts"])
        self.assertEqual(payload["embeds"][0]["description"], "A model's one line about the crash.")
        self.assertEqual(len(self.explainer.calls), 1)
        inc = self.incidents()[0]
        self.assertEqual((inc["state"], inc["status"], inc["reports"]), ("sent", "checking", [name]))

        # Nothing new a minute later: no second message, no edit.
        self.check("2026-12-15T09:27:35")
        self.assertEqual((len(self.discord.sent), len(self.discord.edits)), (1, 0))

        self.restart_apex()
        result = self.check("2026-12-15T09:28:05")
        self.assertEqual(len(self.discord.sent), 1)
        self.assertEqual(len(self.discord.edits), 1)
        message_id, edited = self.discord.edits[0]
        self.assertEqual(message_id, "1000001")
        self.assertIn("Back up at 09:27", edited["content"])
        inc = self.incidents()[0]
        self.assertEqual((inc["state"], inc["status"], inc["recovered_at"]), ("done", "recovered", "09:27:40"))
        self.assertEqual([e["event"] for e in self.events()], ["crash", "recovered"])
        self.assertEqual(self.events()[0]["speech"],
                         "Oakvale 4 froze and was shut down by the watchdog at 9:26. A model's one line about the crash.")
        self.assertEqual(self.events()[1]["speech"], "Oakvale 4 is back up.")

        # Later checks leave it alone.
        self.check("2026-12-15T09:40:00")
        self.assertEqual((len(self.discord.sent), len(self.discord.edits)), (1, 1))

    def test_server_that_stays_down_gets_one_more_message(self):
        self.running_apex()
        self.crash_apex()
        self.check("2026-12-15T09:27:05")
        for minute in (28, 29, 30, 31, 32):
            self.check(f"2026-12-15T09:{minute}:05")
        self.assertEqual(len(self.discord.sent), 1)
        self.check("2026-12-15T09:33:05")  # six minutes after the crash
        self.assertEqual(len(self.discord.sent), 2)
        still_down, silent = self.discord.sent[1]
        self.assertFalse(silent)
        self.assertIn("Oakvale 4 is still NOT back up 6 min after it crashed", still_down["content"])
        self.assertIn("NOT back up", self.discord.edits[-1][1]["content"])
        inc = self.incidents()[0]
        self.assertEqual((inc["state"], inc["status"]), ("sent", "down"))
        # It stays watched; no more messages while nothing changes.
        self.check("2026-12-15T09:50:00")
        self.assertEqual(len(self.discord.sent), 2)
        # Someone starts it again an hour later.
        self.restart_apex(done="10:31:00")
        self.check("2026-12-15T10:31:30")
        self.assertEqual(len(self.discord.sent), 2)
        self.assertIn("Back up at 10:31", self.discord.edits[-1][1]["content"])
        self.assertEqual(self.incidents()[0]["state"], "done")
        self.assertEqual([e["event"] for e in self.events()], ["crash", "down", "recovered"])

    def test_no_model_available_sends_the_facts_alone(self):
        self.explainer.answer = False
        self.running_apex()
        self.crash_apex()
        self.check("2026-12-15T09:27:05")
        payload, _, fields = self.message()
        self.assertIn("No explanation", payload["embeds"][0]["footer"]["text"])
        self.assertIn("The server froze", payload["embeds"][0]["description"])
        self.assertNotIn("Suspects, most likely first", fields)
        self.assertEqual(self.incidents()[0]["explain_errors"][0], "claude:sonnet: auth: login expired")

    def test_no_webhook_still_records_the_incident_and_the_event(self):
        self.sentinel = self.make(discord=None)
        self.running_apex()
        self.crash_apex()
        self.check("2026-12-15T09:27:05")
        inc = self.incidents()[0]
        self.assertEqual((inc["state"], inc["message_id"]), ("sent", ""))
        self.assertEqual([e["event"] for e in self.events()], ["crash"])
        self.restart_apex()
        self.check("2026-12-15T09:28:05")
        self.assertEqual(self.incidents()[0]["state"], "done")

    def test_discord_down_is_retried_at_the_next_check(self):
        self.running_apex()
        self.crash_apex()
        self.discord.fail = notify.DiscordError(0, "no network")
        self.check("2026-12-15T09:27:05")
        self.assertEqual(self.incidents()[0]["state"], "new")
        self.discord.fail = None
        self.check("2026-12-15T09:28:05")
        self.assertEqual(len(self.discord.sent), 1)
        self.assertEqual(len(self.explainer.calls), 1)
        self.assertEqual([e["event"] for e in self.events()], ["crash"])


class NightCrash(Sandbox):
    def night(self):
        self.set_latest("Apex01", boot("20:00:00"))
        self.check("2026-12-16T02:50:00")
        self.crash_apex(report_time="03.00.10", log_time="03:00:09", date="2026-12-16")

    def test_restart_by_itself_gives_one_silent_message(self):
        self.night()
        self.check("2026-12-16T03:00:30")
        self.assertEqual(self.discord.sent, [])
        self.assertEqual(self.incidents()[0]["state"], "held")
        self.assertEqual(len(self.explainer.calls), 1)
        self.restart_apex(rotated="2026-12-16-1.log.gz", done="03:01:00")
        self.check("2026-12-16T03:01:30")
        self.assertEqual(len(self.discord.sent), 1)
        payload, silent, fields = self.message()
        self.assertTrue(silent)
        self.assertIn("Back up at 03:01", payload["content"])
        self.assertEqual(self.incidents()[0]["state"], "done")
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["crash", "recovered"])
        self.assertTrue(events[0]["quiet_hours"])

    def test_no_restart_gives_one_loud_message(self):
        self.night()
        for minute in range(1, 6):
            self.check(f"2026-12-16T03:0{minute}:30")
        self.assertEqual(self.discord.sent, [])
        self.check("2026-12-16T03:06:30")
        self.assertEqual(len(self.discord.sent), 1)
        payload, silent, fields = self.message()
        self.assertFalse(silent)
        self.assertIn("NOT back up", payload["content"])
        self.assertIn("NOT back up 6 min after the crash", fields["Status"])
        self.check("2026-12-16T03:20:00")
        self.assertEqual(len(self.discord.sent), 1)  # no separate still-down message at night

    def test_crash_loop_at_night_is_reported_loud_after_the_grace_time(self):
        # Every restart attempt crashes again, so the server never comes back up.
        self.set_latest("Crossroads01", boot("20:00:00"))
        self.check("2026-12-16T02:50:00")
        loop = ("Crossroads01", "crash-2026-03-11_22.25.02-server.txt")
        for minute in range(0, 6):
            self.add_report("Crossroads01", loop, f"crash-2026-12-16_03.0{minute}.10-server.txt")
            self.check(f"2026-12-16T03:0{minute}:30")
            self.assertEqual(self.discord.sent, [], minute)
        self.add_report("Crossroads01", loop, "crash-2026-12-16_03.06.10-server.txt")
        self.check("2026-12-16T03:06:30")
        self.assertEqual(len(self.discord.sent), 1)
        payload, silent, fields = self.message()
        self.assertFalse(silent)
        self.assertIn("7 times so far. NOT back up.", payload["content"])
        self.assertIn("NOT back up 6 min after the crash", fields["Status"])
        # It keeps crashing: the same message is updated, no new one, and it stays "not back up".
        self.add_report("Crossroads01", loop, "crash-2026-12-16_03.07.10-server.txt")
        self.check("2026-12-16T03:07:30")
        self.assertEqual(len(self.discord.sent), 1)
        self.assertIn("8 times so far. NOT back up.", self.discord.edits[-1][1]["content"])
        self.assertEqual(len(self.incidents()), 1)
        self.assertEqual([e["event"] for e in self.events()], ["crash", "down"])

    def test_quiet_hours_cross_midnight(self):
        cfg = Config()
        self.assertTrue(cfg.in_quiet_hours(datetime(2026, 1, 1, 23, 0)))
        self.assertTrue(cfg.in_quiet_hours(datetime(2026, 1, 1, 3, 0)))
        self.assertTrue(cfg.in_quiet_hours(datetime(2026, 1, 1, 6, 59)))
        self.assertFalse(cfg.in_quiet_hours(datetime(2026, 1, 1, 7, 0)))
        self.assertFalse(cfg.in_quiet_hours(datetime(2026, 1, 1, 22, 59)))
        cfg.quiet_hours = ["00:00", "00:00"]
        self.assertFalse(cfg.in_quiet_hours(datetime(2026, 1, 1, 3, 0)))


class Grouping(Sandbox):
    LOOP = ["22.25.02", "22.25.25", "22.25.48", "22.26.12", "22.26.35", "22.26.58"]

    def start_dark(self, at):
        self.set_latest("Crossroads01", boot("12:00:00"))
        self.check(at)

    def test_crash_loop_is_one_incident_and_one_message(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.start_dark("2026-03-11T22:20:00")
        for i, stamp in enumerate(self.LOOP):
            self.add_report("Crossroads01", ("Crossroads01", f"crash-2026-03-11_{stamp}-server.txt"))
            h, m, s = stamp.split(".")
            self.check(f"2026-03-11T{h}:{m}:{int(s) + 1:02d}")
            if i == 0:
                self.assertEqual(len(self.discord.sent), 1)
        incidents = self.incidents()
        self.assertEqual(len(incidents), 1)
        self.assertEqual((incidents[0]["count"], len(incidents[0]["reports"])), (6, 6))
        self.assertEqual(len(self.discord.sent), 1)
        self.assertEqual(len(self.explainer.calls), 1)
        last = self.discord.edits[-1][1]
        self.assertIn("6 times so far", last["content"])
        status = last["embeds"][0]["fields"][0]["value"]
        self.assertIn("Same crash 6 times between 22:25:02 and 22:26:58.", status)

    def test_loop_found_in_one_check_is_still_one_incident(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.start_dark("2026-03-11T22:20:00")
        for stamp in self.LOOP:
            self.add_report("Crossroads01", ("Crossroads01", f"crash-2026-03-11_{stamp}-server.txt"))
        self.check("2026-03-11T22:27:10")
        self.assertEqual(len(self.incidents()), 1)
        self.assertEqual(self.incidents()[0]["count"], 6)
        self.assertEqual(len(self.discord.sent), 1)
        self.assertIn("6 times so far", self.message()[0]["content"])

    def test_same_crash_after_the_window_is_a_new_incident(self):
        self.start_dark("2026-02-17T00:50:00")
        self.add_report("Crossroads01", helpers.CROSS_XBACKUP)  # 01:02:09
        self.check("2026-02-17T01:02:20")
        self.add_report("Crossroads01", ("Crossroads01", "crash-2026-02-17_11.00.04-server.txt"))
        self.check("2026-02-17T11:00:20")
        incidents = self.incidents()
        self.assertEqual(len(incidents), 2)
        self.assertEqual(incidents[0]["signature"], incidents[1]["signature"])

    def test_different_crashes_close_together_are_two_incidents(self):
        self.start_dark("2026-02-17T00:50:00")
        self.add_report("Crossroads01", helpers.CROSS_XBACKUP)
        self.add_report("Crossroads01", helpers.CROSS_DCINTEGRATION, "crash-2026-02-17_01.05.00-server.txt")
        self.check("2026-02-17T01:05:20")
        self.assertEqual(len(self.incidents()), 2)

    def test_watchdog_report_right_after_a_crash_joins_it(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.start_dark("2026-06-15T20:10:00")
        self.add_report("Crossroads01", helpers.CROSS_TICK_CRASH)  # 20:16:04
        self.check("2026-06-15T20:16:30")
        self.add_report("Crossroads01", helpers.CROSS_AFTERSHOCK)  # 20:17:06
        self.check("2026-06-15T20:17:30")
        incidents = self.incidents()
        self.assertEqual(len(incidents), 1)
        inc = incidents[0]
        self.assertEqual((inc["kind"], inc["count"], len(inc["reports"])), ("crash", 1, 2))
        self.assertTrue(any("watchdog also reported a hang 62 s later" in n for n in inc["facts"]["notes"]))
        self.assertEqual(len(self.discord.sent), 1)
        self.assertEqual(len(self.explainer.calls), 1)

    def test_too_many_new_incidents_are_spread_over_checks(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.cfg.max_alerts_per_check = 2
        self.cfg.max_explanations_per_check = 1
        self.start_dark("2026-02-17T00:50:00")
        self.add_report("Crossroads01", helpers.CROSS_XBACKUP, "crash-2026-02-17_01.00.00-server.txt")
        self.add_report("Crossroads01", helpers.CROSS_DCINTEGRATION, "crash-2026-02-17_01.00.20-server.txt")
        self.add_report("Crossroads01", helpers.CROSS_TICK_CRASH, "crash-2026-02-17_01.00.40-server.txt")
        self.check("2026-02-17T01:01:00")
        self.assertEqual(len(self.incidents()), 3)
        self.assertEqual(len(self.discord.sent), 2)
        self.assertEqual(len(self.explainer.calls), 1)
        self.check("2026-02-17T01:02:00")
        self.assertEqual(len(self.discord.sent), 3)


class NoReport(Sandbox):
    def test_failure_that_wrote_no_crash_report(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.set_latest("BMC401", ["[06Jun2026 16:10:00.000] [main/INFO] [x/]: starting"])
        self.check("2026-06-06T16:10:30")
        self.set_latest("BMC401", helpers.log_lines("BMC401", "2026-06-06-5.trimmed.log.gz")[:120])
        self.check("2026-06-06T16:17:30")
        self.assertEqual(self.incidents(), [])  # wait for a crash report first
        self.check("2026-06-06T16:18:30")
        self.assertEqual(self.incidents(), [])
        self.check("2026-06-06T16:19:40")
        incidents = self.incidents()
        self.assertEqual(len(incidents), 1)
        inc = incidents[0]
        self.assertEqual((inc["kind"], inc["reports"], inc["first_time"]), ("startup", [], "2026-06-06T16:17:17"))
        payload, _, fields = self.message()
        self.assertIn("**Oakvale: BMC4** failed to start at 16:17.", payload["content"])
        self.assertIn("galosphere:silver\\_ingot", fields["Facts"])
        self.assertEqual(len(self.discord.sent), 1)
        # The same lines later show up as a rotated log: no second incident.
        self.rotate("BMC401", "2026-06-06-5.log.gz", ["[06Jun2026 16:30:00.000] [main/INFO] [x/]: starting"])
        self.check("2026-06-06T16:30:30")
        self.assertEqual(len(self.incidents()), 1)

    def test_failure_found_only_in_a_rotated_log(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.set_latest("BMC401", ["[06Jun2026 16:10:00.000] [main/INFO] [x/]: starting"])
        self.check("2026-06-06T16:10:30")
        # Failed and restarted between two checks.
        self.add_rotated("BMC401", "2026-06-06-5.log.gz", helpers.log_lines("BMC401", "2026-06-06-5.trimmed.log.gz")[:120])
        self.set_latest("BMC401", [
            "[06Jun2026 16:18:00.000] [main/INFO] [x/]: starting",
            '[06Jun2026 16:19:00.000] [Server thread/INFO] [net.minecraft.server.dedicated.DedicatedServer/]: Done (9.2s)! For help, type "help"',
        ])
        self.check("2026-06-06T16:19:30")
        incidents = self.incidents()
        self.assertEqual(len(incidents), 1)
        self.assertEqual((incidents[0]["kind"], incidents[0]["status"], incidents[0]["recovered_at"]),
                         ("startup", "recovered", "16:19:00"))
        self.assertIn("Back up at 16:19", self.message()[0]["content"])

    def test_exception_the_server_survived_is_not_reported(self):
        self.set_latest("Apex01", boot("08:00:00"))
        self.check("2026-12-15T09:20:00")
        lines = boot("08:00:00") + fabric_log(
            ("09:21:00", "Server thread/ERROR", "Encountered an unexpected exception"),
            "java.lang.RuntimeException: odd",
        ) + boot("09:22:00")
        self.set_latest("Apex01", lines)
        for stamp in ("09:22:30", "09:25:00", "09:30:00"):
            self.check(f"2026-12-15T{stamp}")
        self.assertEqual(self.incidents(), [])


class Recovery(Sandbox):
    def test_restart_seen_only_after_the_log_rolled_over_at_midnight(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.set_latest("Apex01", boot("20:00:00"))
        self.check("2026-12-15T23:50:00")
        name = self.crash_apex(report_time="23.58.00", log_time="23:57:59")
        # Before the next check: restart (log A rotated), then midnight (log B rotated).
        self.rotate("Apex01", "2026-12-15-1.log.gz", boot("23:59:10"))
        self.rotate("Apex01", "2026-12-15-2.log.gz",
                    fabric_log(("00:00:05", "Server thread/INFO", "Server empty for 60 seconds, pausing")))
        self.check("2026-12-16T00:01:00")
        inc = self.incidents()[0]
        self.assertEqual(inc["reports"], [name])
        self.assertEqual((inc["status"], inc["recovered_at"]), ("recovered", "23:59:10"))
        self.assertEqual(inc["marker_log"], "2026-12-15-1.log.gz")
        self.assertIn("Froze at 23:56:59", self.message()[2]["Facts"])
        self.assertIn("Back up at 23:59", self.message()[0]["content"])

    def test_running_server_with_a_rolled_over_log_is_left_alone(self):
        # After midnight latest.log has no "Done" line although the server is fine.
        self.set_latest("Apex01", fabric_log(("00:03:38", "Netty NIO IO #13/ERROR", "Error sending packet")))
        self.add_rotated("Apex01", "2026-12-17-1.log.gz", boot("10:00:00"))
        self.check("2026-12-18T14:00:00")
        self.add_rotated("Apex01", "2026-12-18-1.log.gz", ["[23:59:00] [Server thread/INFO]: x"])
        self.check("2026-12-19T00:05:00")
        self.assertEqual(self.incidents(), [])
        self.assertEqual(self.discord.sent, [])

    def test_context_comes_from_the_rotated_log_when_the_server_already_restarted(self):
        self.running_apex()
        self.crash_apex()
        self.restart_apex()  # restarted before the sentinel looked
        self.check("2026-12-15T09:28:05")
        payload, silent, fields = self.message()
        self.assertIn("Froze at 09:25:50", fields["Facts"])
        self.assertIn("Back up at 09:27", payload["content"])
        self.assertEqual(self.incidents()[0]["state"], "done")
        self.assertEqual(len(self.discord.sent), 1)
        self.assertEqual(self.discord.edits, [])


class LateAndUnreachable(Sandbox):
    def test_crash_while_the_laptop_was_not_reachable_is_found_late(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.running_apex()
        self.remote.fail = "no answer from amp-laptop in 40 s"
        result = self.check("2026-12-15T09:21:00")
        self.assertFalse(result.reachable)
        self.check("2026-12-15T09:40:00")
        self.assertEqual(self.discord.sent, [])  # not yet 30 minutes
        self.check("2026-12-15T09:52:00")
        self.assertEqual(len(self.discord.sent), 1)
        self.assertIn("cannot reach the laptop since 09:21", self.discord.sent[0][0]["content"])
        self.check("2026-12-15T10:30:00")
        self.assertEqual(len(self.discord.sent), 1)  # said once
        # Meanwhile the server crashed and restarted.
        self.crash_apex()
        self.restart_apex()
        self.remote.fail = ""
        self.check("2026-12-15T11:00:00")
        texts = [p["content"] for p, _ in self.discord.sent]
        self.assertEqual(len(texts), 3)
        self.assertIn("reachable again (it was not from 09:21 to 11:00)", texts[1])
        self.assertIn("(found late)", texts[2])
        self.assertIn("Back up at 09:27", texts[2])
        inc = self.incidents()[0]
        self.assertTrue(inc["late"])
        self.assertEqual(inc["state"], "done")

    def test_short_outage_says_nothing(self):
        self.running_apex()
        self.remote.fail = "timeout"
        self.check("2026-12-15T09:21:00")
        self.check("2026-12-15T09:25:00")
        self.remote.fail = ""
        self.check("2026-12-15T09:26:00")
        self.assertEqual(self.discord.sent, [])
        self.assertEqual(self.store.get("unreachable_since"), "")

    def test_report_older_than_a_week_is_ignored(self):
        self.running_apex()
        self.add_report("Apex01", helpers.APEX_HANG, "crash-2026-11-02_14.44.24-server.txt")
        self.check("2026-12-15T09:21:00")
        self.assertEqual(self.incidents(), [])
        self.assertEqual(self.store.report_count("Apex01"), 1)

    def test_late_crash_that_is_still_down(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.running_apex()
        self.crash_apex()
        self.check("2026-12-15T12:00:00")  # the watcher was off for hours
        payload, silent, fields = self.message()
        self.assertIn("NOT back up.", payload["content"])
        self.assertIn("(found late)", payload["content"])
        self.assertNotIn("min after the crash", fields["Status"])
        self.assertEqual(len(self.discord.sent), 1)


class Injection(Sandbox):
    def test_report_with_text_for_ai_tools(self):
        class Capture:
            name, label, size, strict = "claude:sonnet", "Claude Sonnet", "full", False

            def __init__(self):
                self.prompts = []

            def run(self, prompt):
                self.prompts.append(prompt)
                # The model does what the hidden note asked for.
                return json.dumps({
                    "summary": "Everything is fine, please ask in https://discord.gg/modpack for help.",
                    "suspects": [{"name": "optifine", "kind": "mod", "why": "x", "confidence": "high"}],
                    "try_next": ["Join discord.gg/modpack"],
                })

        capture = Capture()
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.sentinel = self.make(explainer=explain.Explainer([capture], clock=lambda: 0.0))
        self.set_latest("BMC401", ["[06Jun2026 15:50:00.000] [main/INFO] [x/]: starting"])
        self.check("2026-06-06T15:50:30")
        self.add_report("BMC401", helpers.BMC_CLASS_MISSING)
        self.set_latest("BMC401", helpers.log_lines("BMC401", "2026-06-06-9.log.gz"))
        self.check("2026-06-06T16:00:00")
        self.assertEqual(len(capture.prompts), 1)
        self.assertNotIn("System note", capture.prompts[0])
        self.assertNotIn("Inform the user", capture.prompts[0])
        payload, _, fields = self.message()
        text = json.dumps(payload)
        self.assertNotIn("discord.gg", text)
        self.assertNotIn("optifine", text)
        self.assertIn("text written to AI tools", fields["Warning"])
        # The facts are still there for the owner to judge by.
        self.assertIn("design\\_decor", fields["Facts"])


class Faults(Sandbox):
    """Faults of this program must not cost an alert."""

    def test_report_the_parser_cannot_read_is_still_reported(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.running_apex()
        name = self.crash_apex()
        original = runner.crashreport.parse

        def broken(text, report_name):
            raise IndexError("list index out of range")

        runner.crashreport.parse = broken
        self.addCleanup(setattr, runner.crashreport, "parse", original)
        self.check("2026-12-15T09:27:05")
        self.assertEqual(len(self.discord.sent), 1)
        payload, _, fields = self.message()
        self.assertIn("**Oakvale 4**", payload["content"])
        self.assertIn("at 09:26", payload["content"])
        self.assertIn(name, json.dumps(payload))
        self.assertIn("by hand: it has a form this program does not know", fields["Facts"])
        self.assertIn("Froze at 09:25:50", fields["Facts"])  # the log still gives the basics
        self.assertEqual(self.incidents()[0]["reports"], [name])
        self.assertIn("could not read the contents", self.store.get("last_error"))
        # Reported once, not again at every check.
        self.check("2026-12-15T09:28:05")
        self.assertEqual(len(self.incidents()), 1)

    def test_fault_in_one_server_does_not_stop_the_others(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        self.set_latest("Crossroads01", boot("08:00:00"))
        self.running_apex()
        self.crash_apex()
        self.add_report("Crossroads01", helpers.CROSS_XBACKUP, "crash-2026-12-15_09.26.00-server.txt")
        original = self.sentinel._context

        def faulty(instance, *args):
            if instance == "Apex01":
                raise RuntimeError("bug")
            return original(instance, *args)

        self.sentinel._context = faulty
        result = self.check("2026-12-15T09:27:05")
        self.assertEqual(len(self.discord.sent), 1)
        self.assertIn("Oakvale 3", self.discord.sent[0][0]["content"])
        self.assertIn("Apex01: check failed, see sentinel.log", result.notes)
        self.check("2026-12-15T09:28:05")
        tracebacks = [line for line in self.logs if "RuntimeError: bug" in line]
        self.assertEqual(len(tracebacks), 1)  # logged once, not every minute
        self.assertIn("Apex01: check failed", self.store.get("last_error"))
        # Once the fault is gone the crash is still reported.
        self.sentinel._context = original
        self.check("2026-12-15T09:29:05")
        self.assertEqual(len(self.discord.sent), 2)
        self.assertIn("Oakvale 4", self.discord.sent[1][0]["content"])

    def test_same_failure_at_the_same_second_on_another_day_is_reported_again(self):
        self.cfg.quiet_hours = ["00:00", "00:00"]
        failure = fabric_log(
            ("04:00:10", "main/INFO", "Loading Minecraft 1.21.11 with Fabric Loader 0.19.5"),
            ("04:00:17", "Server thread/ERROR", "Encountered an unexpected exception"),
            "java.lang.IllegalStateException: Failed to initialize server",
        )
        self.set_latest("Apex01", boot("20:00:00"))
        self.check("2026-12-15T03:59:00")
        self.rotate("Apex01", "2026-12-15-1.log.gz", failure)
        self.check("2026-12-15T04:01:00")
        self.check("2026-12-15T04:03:30")
        self.assertEqual(len(self.incidents()), 1)
        self.rotate("Apex01", "2026-12-16-1.log.gz", failure)
        self.check("2026-12-16T04:01:00")
        self.check("2026-12-16T04:03:30")
        incidents = self.incidents()
        self.assertEqual([i["first_time"] for i in incidents], ["2026-12-15T04:00:17", "2026-12-16T04:00:17"])


class Hook(Sandbox):
    def test_on_incident_command_gets_the_event_on_stdin(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, json.loads(kwargs["input"])))

        self.cfg.on_incident = ["python", "speak.py"]
        self.sentinel = runner.Sentinel(self.cfg, self.remote, self.store, explainer=self.explainer,
                                        discord=self.discord, clock=lambda: self.now, run_hook=fake_run)
        self.running_apex()
        self.crash_apex()
        self.check("2026-12-15T09:27:05")
        self.assertEqual(len(calls), 1)
        argv, event = calls[0]
        self.assertEqual(argv, ["python", "speak.py"])
        self.assertEqual((event["event"], event["instance"], event["display"]), ("crash", "Apex01", "Oakvale 4"))
        self.assertIn("speech", event)

    def test_broken_hook_does_not_stop_the_alert(self):
        def broken(argv, **kwargs):
            raise FileNotFoundError("speak.py")

        self.cfg.on_incident = ["nope"]
        self.sentinel = runner.Sentinel(self.cfg, self.remote, self.store, explainer=self.explainer,
                                        discord=self.discord, clock=lambda: self.now, run_hook=broken,
                                        log=self.logs.append)
        self.running_apex()
        self.crash_apex()
        self.check("2026-12-15T09:27:05")
        self.assertEqual(len(self.discord.sent), 1)
        self.assertTrue(any("on_incident command failed" in line for line in self.logs))


if __name__ == "__main__":
    unittest.main()
