import re
import unittest
from datetime import datetime

import helpers
from logsentinel import logscan

WATCHDOG = "[09:26:50] [Server Watchdog/ERROR]: A single server tick took 60.00 seconds (should be max 0.05)"
FORGE_WATCHDOG = (
    "[18Mar2026 17:13:29.130] [Server Watchdog/ERROR] "
    "[net.minecraft.server.dedicated.ServerWatchdog/FATAL]: "
    "A single server tick took 60.00 seconds (should be max 0.05)"
)
IPV4 = re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")


def kind(line: str) -> str | None:
    sig = logscan.classify_line(line)
    return sig.kind if sig else None


class ClassifyLine(unittest.TestCase):
    def test_watchdog(self):
        sig = logscan.classify_line(WATCHDOG, 7)
        self.assertEqual((sig.kind, sig.value, sig.lineno), ("hang_tick", "60.00", 7))
        self.assertEqual(sig.time.strftime("%H:%M:%S"), "09:26:50")
        self.assertIsNone(sig.date)

    def test_forge_line_carries_the_date(self):
        sig = logscan.classify_line(FORGE_WATCHDOG)
        self.assertEqual(sig.kind, "hang_tick")
        self.assertEqual(sig.date.isoformat(), "2026-03-18")

    def test_report_saved_in_all_three_path_forms(self):
        lines = {
            "[09:26:51] [Server Watchdog/ERROR]: This crash report has been saved to: "
            "C:\\AMPDatastore\\Instances\\Apex01\\Minecraft\\crash-reports\\crash-2026-12-15_09.26.51-server.txt":
                "crash-2026-12-15_09.26.51-server.txt",
            "[23:00:26] [Server Watchdog/ERROR]: This crash report has been saved to: "
            "/AMP/Minecraft/crash-reports/crash-2026-01-14_23.00.26-server.txt":
                "crash-2026-01-14_23.00.26-server.txt",
            "[06Jun2026 15:59:41.910] [main/FATAL] [net.minecraftforge.server.loading.ServerModLoader/]: "
            "Crash report saved to .\\crash-reports\\crash-2026-06-06_15.59.41-fml.txt":
                "crash-2026-06-06_15.59.41-fml.txt",
        }
        for line, name in lines.items():
            sig = logscan.classify_line(line)
            self.assertEqual((sig.kind, sig.value), ("report_saved", name))

    def test_other_signals(self):
        self.assertEqual(kind("[22:25:24] [Server thread/WARN]: **** FAILED TO BIND TO PORT!"), "port_bind")
        self.assertEqual(
            kind("[22:25:24] [Server thread/ERROR]: Encountered an unexpected exception"), "unexpected"
        )
        self.assertEqual(
            kind("java.lang.IllegalStateException: Failed to initialize server"), "startup_failed"
        )
        self.assertEqual(
            kind("[21:02:19] [main/ERROR] [net.minecraftforge.fml.loading.ModSorter/LOADING]: "
                 "Missing or unsupported mandatory dependencies:"),
            "modload_failed",
        )
        self.assertEqual(
            kind("[16:20:05] [main/WARN] [net.minecraft.server.Main/]: "
                 "Failed to load datapacks, can't proceed with server load. You can either fix your "
                 "datapacks or reset to vanilla with --safeMode"),
            "startup_failed",
        )
        self.assertEqual(
            kind('[09:27:40] [Server thread/INFO]: Done (1.319s)! For help, type "help"'), "started"
        )
        self.assertEqual(kind("[09:27:40] [Server thread/INFO]: Stopping server"), "stopping")

    def test_chat_cannot_fake_a_signal(self):
        fakes = [
            "[12:00:00] [Server thread/INFO]: <Steve> A single server tick took 60.00 seconds (should be max 0.05)",
            "[12:00:00] [Server thread/INFO]: [Not Secure] <Steve> Considering it to be crashed, server will forcibly shutdown.",
            "[12:00:00] [Server thread/INFO]: <Steve> This crash report has been saved to: C:\\x\\crash-2026-01-01_00.00.00-server.txt",
            "[12:00:00] [Server thread/INFO]: <Steve> java.lang.IllegalStateException: Failed to initialize server",
            '[12:00:00] [Server thread/INFO]: <Steve> Done (1.0s)! For help, type "help"',
            "[12:00:00] [Async Chat Thread - #1/INFO]: <Steve> **** FAILED TO BIND TO PORT!",
            # Right words and level, wrong thread.
            "[12:00:00] [Server thread/ERROR]: A single server tick took 60.00 seconds (should be max 0.05)",
        ]
        for line in fakes:
            self.assertIsNone(logscan.classify_line(line), line)

    def test_report_saved_needs_a_crash_report_file_name(self):
        line = "[12:00:00] [main/ERROR]: This crash report has been saved to: C:\\Windows\\system32\\evil.txt"
        self.assertIsNone(logscan.classify_line(line))

    def test_every_remote_pattern_is_a_line_the_scanner_knows(self):
        samples = "\n".join(
            [
                WATCHDOG,
                "[09:26:50] [Server Watchdog/ERROR]: Considering it to be crashed, server will forcibly shutdown.",
                "[09:26:51] [Server Watchdog/ERROR]: This crash report has been saved to: x\\crash-2026-12-15_09.26.51-server.txt",
                "[15:59:41] [main/FATAL] [x/]: Crash report saved to .\\crash-reports\\crash-2026-06-06_15.59.41-fml.txt",
                "java.lang.IllegalStateException: Failed to initialize server",
                "[15:59:42] [main/ERROR] [net.minecraft.server.Main/FATAL]: Failed to start the minecraft server",
                "[16:20:05] [main/WARN] [x/]: Failed to load datapacks, can't proceed with server load.",
                "[22:25:24] [Server thread/WARN]: **** FAILED TO BIND TO PORT!",
                "[22:25:24] [Server thread/ERROR]: Encountered an unexpected exception",
                "[15:59:40] [main/FATAL] [x/]: Mod Loading has failed",
                "[21:02:19] [main/ERROR] [x/LOADING]: Missing or unsupported mandatory dependencies:",
                "[15:59:40] [main/FATAL] [x/LOADING]: Failed to complete lifecycle event CONSTRUCT, 2 errors found",
                "[23:18:03] [main/FATAL] [x/CORE]: Error during pre-loading phase",
                "[10:00:00] [main/WARN]: You need to agree to the EULA in order to run the server.",
                '[09:27:40] [Server thread/INFO]: Done (1.319s)! For help, type "help"',
                "[09:27:40] [Server thread/INFO]: Stopping server",
            ]
        )
        for pattern in logscan.REMOTE_PATTERNS:
            hits = [l for l in samples.splitlines() if pattern in l]
            self.assertTrue(hits, pattern)
            for line in hits:
                self.assertIsNotNone(logscan.classify_line(line), line)


class FindstrAndDates(unittest.TestCase):
    def test_parse_findstr(self):
        output = (
            "118:" + WATCHDOG + "\r\n"
            "92:[09:25:50] [Server thread/INFO]: <Steve> Done (talking)\r\n"
            '240:[09:27:40] [Server thread/INFO]: Done (1.319s)! For help, type "help"\r\n'
            "junk line\r\n"
        )
        sigs = logscan.parse_findstr(output)
        self.assertEqual([(s.kind, s.lineno) for s in sigs], [("hang_tick", 118), ("started", 240)])

    def test_time_only_logs_get_dates_worked_backwards(self):
        lines = [
            '[23:50:00] [Server thread/INFO]: Done (1.0s)! For help, type "help"',
            "[23:59:10] [Server Watchdog/ERROR]: A single server tick took 60.00 seconds (should be max 0.05)",
            '[00:03:00] [Server thread/INFO]: Done (1.0s)! For help, type "help"',
        ]
        sigs = logscan.scan(lines)
        logscan.assign_datetimes(sigs, datetime(2026, 12, 16, 0, 4, 0))
        self.assertEqual(
            [s.when for s in sigs],
            [
                datetime(2026, 12, 15, 23, 50, 0),
                datetime(2026, 12, 15, 23, 59, 10),
                datetime(2026, 12, 16, 0, 3, 0),
            ],
        )

    def test_forge_dates_are_taken_from_the_line(self):
        sigs = logscan.scan([FORGE_WATCHDOG])
        logscan.assign_datetimes(sigs, datetime(2026, 12, 18, 12, 0, 0))
        self.assertEqual(sigs[0].when, datetime(2026, 3, 18, 17, 13, 29))


class RealLogs(unittest.TestCase):
    def context(self, instance, log, report=""):
        return logscan.find_context(helpers.log_lines(instance, log), report, log)

    def test_hang_is_linked_to_its_report_with_the_freeze_time(self):
        ctx = self.context("Apex01", "2026-12-15-1.log.gz", helpers.APEX_HANG[1])
        self.assertEqual((ctx.kind, ctx.linked), ("hang", True))
        self.assertEqual(ctx.tick_seconds, 60.0)
        self.assertEqual(ctx.freeze_time, "09:25:50")
        self.assertEqual(ctx.anchor_time, "09:26:50")
        self.assertEqual(len(ctx.crash_lines), 3)
        # The player who logged in as it froze is in the lines before, without the address.
        joined = "\n".join(ctx.lines)
        self.assertIn("Playe08", joined)
        self.assertIn("[/ip]", joined)

    def test_report_named_with_a_container_path(self):
        ctx = self.context("Crossroads01", "2026-01-14-5.log.gz", "crash-2026-01-14_23.00.26-server.txt")
        self.assertEqual((ctx.kind, ctx.freeze_time), ("hang", "22:59:25"))

    def test_port_already_in_use(self):
        ctx = self.context("Crossroads01", "2026-03-11-1.log.gz", helpers.CROSS_PORT_START[1])
        self.assertEqual(ctx.kind, "startup")
        self.assertEqual(ctx.port_in_use, 25580)
        self.assertEqual(ctx.reason, "port 25580 is already in use")

    def test_crash_and_the_watchdog_report_after_it_are_two_linked_episodes(self):
        eps = logscan.episodes(helpers.log_lines("Crossroads01", "2026-06-15-1.log.gz"))
        self.assertEqual(
            [(e.kind, e.report_name) for e in eps],
            [("crash", helpers.CROSS_TICK_CRASH[1]), ("hang", helpers.CROSS_AFTERSHOCK[1])],
        )

    def test_missing_dependency_reason(self):
        ctx = self.context("BMC401", "2026-06-06-4.log.gz", helpers.BMC_DEPENDENCY[1])
        self.assertEqual(ctx.kind, "mod_loading")
        self.assertIn("Mod ID: 'create', Requested by: 'interiors'", ctx.reason)

    def test_loading_errors_reason_names_the_mods(self):
        ctx = self.context("BMC401", "2026-06-06-9.log.gz", helpers.BMC_CLASS_MISSING[1])
        self.assertEqual(ctx.kind, "mod_loading")
        self.assertIn("design_decor", ctx.reason)
        self.assertNotIn("encountered: [", ctx.reason)

    def test_forge_lines_after_the_report_do_not_make_a_second_crash(self):
        # "Failed to start the minecraft server" is logged after the report line.
        for instance, log in (("BMC401", "2026-06-06-9.log.gz"), ("Dropsarerandomized01", "2026-08-01-11.log.gz")):
            eps = logscan.episodes(helpers.log_lines(instance, log))
            self.assertEqual(len(eps), 1)
            self.assertTrue(eps[0].linked)
            self.assertEqual(logscan.unlinked_episodes(helpers.log_lines(instance, log)), [])

    def test_failure_with_no_crash_report(self):
        lines = helpers.log_lines("BMC401", "2026-06-06-5.trimmed.log.gz")
        eps = logscan.unlinked_episodes(lines)
        self.assertEqual(len(eps), 1)
        ctx = logscan.find_context(lines)
        self.assertEqual((ctx.kind, ctx.linked), ("startup", False))
        self.assertTrue(ctx.reason.startswith("datapacks failed to load"))
        self.assertIn("galosphere:silver_ingot", ctx.reason)

    def test_thread_dump_is_not_kept(self):
        lines = helpers.log_lines("VaultHunters01", "2026-03-18-9.trimmed.log.gz")
        self.assertGreater(len(lines), 500)
        ctx = logscan.find_context(lines, helpers.VAULT_HANG[1])
        self.assertEqual((ctx.kind, ctx.freeze_time, ctx.behind_ms), ("hang", "17:12:29", 2605))
        self.assertLessEqual(len(ctx.crash_lines), 40)
        self.assertLessEqual(len(ctx.lines), 25)

    def test_clean_restart_logs_have_no_crash(self):
        for instance, log in (
            ("Apex01", "2026-12-15-2.log.gz"),
            ("Apex01", "2026-11-02-2.log.gz"),
            ("Crossroads01", "2026-06-15-2.log.gz"),
            ("BMC401", "2026-06-06-7.log.gz"),
        ):
            self.assertEqual(logscan.episodes(helpers.log_lines(instance, log)), [], log)

    def test_restart_logs_show_the_server_came_up(self):
        sigs = logscan.scan(helpers.log_lines("Apex01", "2026-12-15-2.log.gz"))
        self.assertEqual([s.kind for s in sigs], ["started"])

    def test_no_address_survives_in_any_excerpt(self):
        for instance, path in helpers.all_logs():
            for ep in logscan.episodes(helpers.log_lines(instance, path.name)):
                ctx = logscan.context_from_episode(ep, path.name)
                for line in ctx.lines + ctx.crash_lines:
                    self.assertIsNone(IPV4.search(line), f"{path.name}: {line}")
                    self.assertLessEqual(len(line), 300)


class Survival(unittest.TestCase):
    def test_exception_the_server_survived_is_not_a_crash(self):
        lines = [
            "[10:00:00] [Server thread/INFO]: Starting minecraft server version 1.21.11",
            "[10:00:01] [Server thread/ERROR]: Encountered an unexpected exception",
            "java.lang.RuntimeException: something odd",
            "\tat knot//net.minecraft.class_1.method_2(class_1.java:3)",
            '[10:00:09] [Server thread/INFO]: Done (8.0s)! For help, type "help"',
        ]
        eps = logscan.episodes(lines)
        self.assertEqual(len(eps), 1)
        self.assertTrue(eps[0].survived)
        self.assertEqual(logscan.unlinked_episodes(lines), [])
        self.assertIsNone(logscan.find_context(lines))

    def test_exception_at_the_end_of_a_log_is_an_open_crash(self):
        lines = [
            "[10:00:00] [Server thread/INFO]: Starting minecraft server version 1.21.11",
            "[10:00:01] [Server thread/ERROR]: Encountered an unexpected exception",
            "java.lang.RuntimeException: something odd",
            "\tat knot//net.minecraft.class_1.method_2(class_1.java:3)",
        ]
        eps = logscan.unlinked_episodes(lines)
        self.assertEqual(len(eps), 1)
        ctx = logscan.find_context(lines)
        self.assertEqual(ctx.kind, "crash")
        self.assertIn("java.lang.RuntimeException: something odd", ctx.crash_lines)

    def test_formatting_codes_and_terminal_codes_are_stripped(self):
        lines = [
            "[10:00:00] [Server thread/INFO]: \u00a7aGreen \x1b[31mred\x1b[0m text",
            "[10:00:01] [Server thread/ERROR]: Encountered an unexpected exception",
        ]
        ctx = logscan.find_context(lines)
        self.assertEqual(ctx.lines, ["[10:00:00] [Server thread/INFO]: Green red text"])

    def test_context_round_trip(self):
        ctx = logscan.find_context(helpers.log_lines("Apex01", "2026-12-15-1.log.gz"), helpers.APEX_HANG[1])
        again = logscan.LogContext.from_dict(ctx.to_dict())
        self.assertEqual(again, ctx)
        self.assertIsNone(logscan.LogContext.from_dict(None))


if __name__ == "__main__":
    unittest.main()
