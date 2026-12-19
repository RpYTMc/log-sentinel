import collections
import json
import unittest

import helpers
from logsentinel import crashreport, facts, logscan


def build(which, log=None, display=""):
    instance, name = which
    ctx = None
    if log:
        ctx = logscan.find_context(helpers.log_lines(instance, log), name, log)
    return facts.build_from_text(helpers.report_text(instance, name), name, ctx, instance, display)


class Hang(unittest.TestCase):
    def setUp(self):
        self.f = build(helpers.APEX_HANG, "2026-12-15-1.log.gz", "Oakvale 4")

    def test_basics(self):
        f = self.f
        self.assertEqual((f.kind, f.time, f.report), ("hang", "2026-12-15T09:26:51", helpers.APEX_HANG[1]))
        self.assertEqual(f.title, "Oakvale 4 (Apex01)")
        self.assertEqual((f.loader, f.mc_version, f.heap_max_mb), ("fabric", "1.21.11", 8000))
        self.assertEqual((f.player_count, f.players), (1, ["Playe08"]))
        self.assertEqual(f.log["freeze_time"], "09:25:50")

    def test_mods_on_the_stack(self):
        got = [(s["id"], s["evidence"]) for s in self.f.stack_mods]
        self.assertEqual(
            got, [("lithium", "code on the stack"), ("servercore", "mixin code on the stack")]
        )
        self.assertEqual(self.f.stack_mods[0]["version"], "0.21.2+mc1.21.11")
        self.assertIn("[servercore mixin]", self.f.stack_mods[1]["where"])

    def test_platform_and_bundled_mods_are_not_counted(self):
        self.assertEqual(self.f.mod_count, 40)
        for platform in ("minecraft", "java", "fabricloader", "fabric-api"):
            self.assertNotIn(platform, self.f.mod_ids)

    def test_summary_and_speech(self):
        self.assertEqual(
            facts.plain_summary(self.f),
            "The server froze: one tick took 60 s and the watchdog shut it down. "
            "The server thread was inside lithium and servercore code.",
        )
        self.assertEqual(
            facts.speech(self.f, recovered=True),
            "Oakvale 4 froze and was shut down by the watchdog at 9:26. "
            "The server thread was inside lithium and servercore code. It restarted by itself.",
        )
        self.assertTrue(facts.speech(self.f, recovered=False).endswith("It has not come back up."))
        self.assertIn("Model line.", facts.speech(self.f, summary="Model line"))

    def test_known_mod(self):
        self.assertEqual(self.f.known_mod("Lithium"), "lithium")
        self.assertEqual(self.f.known_mod("server-core"), "servercore")
        self.assertEqual(self.f.known_mod("not-a-mod"), "")
        self.assertEqual(self.f.known_mod(""), "")

    def test_round_trip_through_json(self):
        data = json.loads(json.dumps(self.f.to_dict()))
        again = facts.Facts.from_dict(data)
        self.assertEqual(again.to_dict(), self.f.to_dict())
        self.assertEqual(again.when, self.f.when)


class Crashes(unittest.TestCase):
    def test_mod_code_at_the_top_of_the_stack(self):
        f = build(helpers.CROSS_XBACKUP)
        self.assertEqual(f.kind, "crash")
        self.assertEqual((f.stack_mods[0]["id"], f.stack_mods[0]["frame"]), ("x-backup", 0))
        self.assertTrue(facts.plain_summary(f).endswith("(in x-backup code)."))
        self.assertLess(len(facts.plain_summary(f)), 260)

    def test_mixin_handler_names_the_mod(self):
        f = build(helpers.CROSS_DCINTEGRATION)
        top = f.stack_mods[0]
        self.assertEqual((top["id"], top["evidence"]), ("dcintegration-fabric", "mixin code on the stack"))
        self.assertEqual(f.top_frames[0], "class_3244.[dcintegration-fabric mixin] onDisconnect")

    def test_weak_evidence_is_kept_apart(self):
        f = build(helpers.VAULT_HANG)
        self.assertEqual(f.stack_mods, [])
        self.assertIn("the_vault", f.mixin_touch)

    def test_ticking_details(self):
        f = build(helpers.CROSS_TICK_CRASH)
        self.assertEqual(f.ticking, {"Affected level: Level dimension": "minecraft:overworld"})


class Startup(unittest.TestCase):
    def test_port_in_use(self):
        f = build(helpers.CROSS_PORT_START, "2026-03-11-1.log.gz")
        self.assertEqual(f.kind, "startup")
        self.assertEqual(facts.plain_summary(f), "The server failed to start: port 25580 is already in use.")
        self.assertEqual(
            facts.speech(f), "Crossroads01 failed to start at 22:25. Reason: port 25580 is already in use."
        )

    def test_vanilla_jar_is_noted(self):
        f = build(helpers.CROSS_VANILLA_START)
        self.assertEqual(f.loader, "vanilla")
        self.assertTrue(any("vanilla server jar" in n for n in f.notes))


class ModLoading(unittest.TestCase):
    def test_missing_class_points_at_the_other_mod(self):
        f = build(helpers.BMC_CLASS_MISSING, "2026-06-06-9.log.gz")
        self.assertEqual([m["id"] for m in f.failed_mods], ["design_decor", "create_dd"])
        first = f.failed_mods[0]
        self.assertEqual(first["missing_class"], "com.simibubi.create.content.kinetics.BlockStressDefaults")
        self.assertEqual(first["missing_class_from"], "create 6.0.8")
        self.assertIn("design_decor cannot find class", facts.plain_summary(f))
        self.assertIn("design_decor does not fit create 6.0.8", facts.speech(f))

    def test_missing_dependency(self):
        f = build(helpers.BMC_DEPENDENCY, "2026-06-06-4.log.gz")
        self.assertEqual(f.failed_mods[0]["needs"], "create 6 or above (not installed)")
        self.assertEqual(
            facts.plain_summary(f), "Mod loading failed: interiors needs create 6 or above (not installed)."
        )
        g = build(helpers.DROPS_DEPENDENCY, "2026-08-01-11.log.gz")
        self.assertEqual(g.failed_mods[0]["needs"], "geckolib 4.4 or above (not installed)")

    def test_note_written_to_ai_tools_is_flagged_and_not_copied(self):
        f = build(helpers.BMC_CLASS_MISSING, "2026-06-06-9.log.gz")
        self.assertEqual(len(f.ai_notes), 1)
        data = f.to_dict()
        data.pop("ai_notes")
        self.assertNotIn("System note", json.dumps(data))
        self.assertNotIn("Inform the user", json.dumps(data))
        self.assertEqual(build(helpers.BMC_DEPENDENCY).ai_notes, [])


class Signatures(unittest.TestCase):
    def test_crash_loops_share_one_signature(self):
        groups = collections.Counter()
        for instance, path in helpers.all_reports():
            text = path.read_text(encoding="utf-8", errors="replace")
            f = facts.build_from_text(text, path.name, None, instance)
            groups[(instance, f.kind, f.signature)] += 1
        self.assertEqual(
            sorted(groups.values()), [1, 1, 2, 2, 2, 5, 5, 6, 11, 25],
        )
        startup = [n for (_, kind, _sig), n in groups.items() if kind == "startup"]
        self.assertEqual(startup, [25])

    def test_signature_does_not_depend_on_the_log_being_found(self):
        for which, log in (
            (helpers.CROSS_PORT_START, "2026-03-11-1.log.gz"),
            (helpers.BMC_DEPENDENCY, "2026-06-06-4.log.gz"),
            (helpers.BMC_CLASS_MISSING, "2026-06-06-9.log.gz"),
            (helpers.APEX_HANG, "2026-12-15-1.log.gz"),
        ):
            self.assertEqual(build(which, log).signature, build(which).signature)

    def test_different_crashes_differ(self):
        sigs = {build(w).signature for w in (
            helpers.CROSS_XBACKUP, helpers.CROSS_DCINTEGRATION, helpers.CROSS_TICK_CRASH,
            helpers.CROSS_PORT_START, helpers.APEX_HANG, helpers.BMC_CLASS_MISSING, helpers.BMC_DEPENDENCY,
        )}
        self.assertEqual(len(sigs), 7)

    def test_numbers_in_the_message_do_not_split_a_loop(self):
        text = helpers.report_text(*helpers.CROSS_TICK_CRASH)
        a = facts.build_from_text(text, helpers.CROSS_TICK_CRASH[1], None, "Crossroads01")
        b = facts.build_from_text(
            text.replace("Index 48 out of bounds for length 48", "Index 51 out of bounds for length 51"),
            helpers.CROSS_TICK_CRASH[1], None, "Crossroads01",
        )
        self.assertNotEqual(a.message, b.message)
        self.assertEqual(a.signature, b.signature)


class LogOnly(unittest.TestCase):
    def test_failure_with_no_report(self):
        lines = helpers.log_lines("BMC401", "2026-06-06-5.trimmed.log.gz")
        ctx = logscan.find_context(lines, source="2026-06-06-5.log.gz")
        f = facts.build(None, ctx, "BMC401", "Oakvale: BMC4")
        self.assertEqual((f.kind, f.report), ("startup", ""))
        self.assertIn("no crash report", f.description)
        self.assertEqual(f.exception, "java.lang.IllegalStateException")
        summary = facts.plain_summary(f)
        self.assertTrue(summary.startswith("The server failed to start: datapacks failed to load"))
        self.assertIn("galosphere:silver_ingot", summary)
        self.assertTrue(f.signature)
        # The process stayed alive for hours; its later unrelated errors are not part of this.
        self.assertFalse(any("16:48" in line for line in ctx.crash_lines))
        self.assertLessEqual(len(ctx.crash_lines), 12)

    def test_nothing_at_all_still_builds(self):
        f = facts.build(None, None, "Apex01")
        self.assertEqual(f.kind, "crash")
        self.assertTrue(facts.plain_summary(f))
        self.assertTrue(facts.speech(f))


class EveryReport(unittest.TestCase):
    def test_all_real_reports_build_and_serialise(self):
        for instance, path in helpers.all_reports():
            text = path.read_text(encoding="utf-8", errors="replace")
            with self.subTest(report=f"{instance}/{path.name}"):
                f = facts.build_from_text(text, path.name, None, instance)
                json.dumps(f.to_dict())
                self.assertTrue(f.signature)
                self.assertTrue(facts.plain_summary(f))
                self.assertLess(len(facts.speech(f, recovered=True)), 400)
                for item in f.stack_mods:
                    self.assertFalse(facts.is_platform(item["id"]))

    def test_message_text_has_no_address(self):
        report = crashreport.parse("", "crash-2026-01-01_00.00.00-server.txt")
        report.exception = "java.io.IOException"
        report.message = "Connection reset by /203.0.113.11:60143 at (10.5, 64.0, -3.5)"
        f = facts.build(report, None, "Apex01")
        self.assertNotIn("82.77", f.message)
        self.assertNotIn("64.0", f.message)


if __name__ == "__main__":
    unittest.main()
