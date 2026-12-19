import collections
import unittest
from datetime import datetime

import helpers
from logsentinel import crashreport


class AllRealReports(unittest.TestCase):
    def test_every_report_parses_with_a_time_and_a_kind(self):
        reports = helpers.all_reports()
        self.assertEqual(len(reports), 60)
        for instance, path in reports:
            rep = crashreport.parse_file(path)
            with self.subTest(report=f"{instance}/{path.name}"):
                self.assertIsNotNone(rep.time)
                self.assertTrue(rep.description)
                self.assertIn(rep.kind, ("crash", "hang", "startup", "mod_loading"))
                self.assertNotEqual(rep.loader, "unknown")

    def test_kinds_match_what_really_happened(self):
        counts = collections.Counter()
        for instance, path in helpers.all_reports():
            counts[(instance, crashreport.parse_file(path).kind)] += 1
        self.assertEqual(
            dict(counts),
            {
                ("Apex01", "hang"): 2,
                ("BMC401", "mod_loading"): 3,
                ("Crossroads01", "crash"): 8,
                ("Crossroads01", "hang"): 5,
                ("Crossroads01", "startup"): 25,
                ("Dropsarerandomized01", "mod_loading"): 6,
                ("VaultHunters01", "hang"): 11,
            },
        )


class FabricReport(unittest.TestCase):
    def setUp(self):
        self.rep = crashreport.parse_file(helpers.report_path(*helpers.APEX_HANG))

    def test_header(self):
        rep = self.rep
        self.assertEqual(rep.time, datetime(2026, 12, 15, 9, 26, 51))
        self.assertEqual(rep.description, "Watching Server")
        self.assertEqual(rep.exception, "java.lang.Error")
        self.assertEqual(rep.thread, "Server Watchdog")
        self.assertEqual(rep.kind, "hang")

    def test_system_details(self):
        rep = self.rep
        self.assertEqual(rep.loader, "fabric")
        self.assertEqual(rep.loader_version, "0.19.5")
        self.assertEqual(rep.mc_version, "1.21.11")
        self.assertEqual(rep.heap_max_mb, 8000)
        self.assertEqual((rep.player_count, rep.player_max), (1, 20))
        self.assertEqual(rep.players, ["Playe08"])

    def test_mod_list_has_versions_and_bundled_depth(self):
        mods = {m.id: m for m in self.rep.mods}
        self.assertEqual(mods["lithium"].version, "0.21.2+mc1.21.11")
        self.assertEqual(mods["lithium"].depth, 0)
        self.assertTrue(any(m.depth > 0 for m in self.rep.mods))

    def test_frames(self):
        lithium = self.rep.frames[4]
        self.assertEqual(lithium.module, "knot")
        self.assertTrue(lithium.cls.startswith("net.caffeinemc.mods.lithium."))
        self.assertEqual(lithium.method, "randomTickNthBlock")
        mixin = self.rep.frames[9]
        self.assertEqual(
            mixin.method, "redirect$cnb000$servercore$cacheBlockTickingChunks$notTheCauseOfTickLag"
        )


class ForgeReport(unittest.TestCase):
    def test_time_comes_from_the_file_name(self):
        # The report itself says "3/18/26, 5:13 PM".
        rep = crashreport.parse_file(helpers.report_path(*helpers.VAULT_HANG))
        self.assertEqual(rep.time_text, "3/18/26, 5:13 PM")
        self.assertEqual(rep.time, datetime(2026, 3, 18, 17, 13, 59))
        self.assertEqual((rep.loader, rep.loader_version, rep.mc_version), ("forge", "40.3.11", "1.18.2"))
        self.assertEqual(rep.suspected_mods, [])
        self.assertGreater(len(rep.mods), 100)

    def test_frame_with_jar_and_mixin_tags(self):
        rep = crashreport.parse_file(helpers.report_path(*helpers.VAULT_HANG))
        frame = rep.frames[0]
        self.assertEqual(frame.cls, "net.minecraft.server.level.ServerChunkCache")
        self.assertEqual(frame.jar, "server-1.18.2-20220404.173914-srg.jar")
        self.assertEqual(frame.mixins, ["assets/the_vault/the_vault.mixins"])

    def test_frame_from_mod_tag(self):
        frame = crashreport.parse_frame(
            "net.minecraft.world.level.Level.m_46653_(Level.java:479) "
            "~[server-1.20.1-srg.jar%23711!/:?] "
            "{re:mixin,pl:mixin:APP:lithium.mixins.json:world.LevelMixin from mod radium,pl:mixin:A}"
        )
        self.assertEqual(frame.method, "m_46653_")
        self.assertEqual(frame.from_mods, ["radium"])
        self.assertEqual(frame.mixins, ["lithium.mixins"])

    def test_lambda_frame(self):
        frame = crashreport.parse_frame(
            "knot//net.minecraft.class_1234$$Lambda/0x0000021fa1b2c3d4.run(Unknown Source)"
        )
        self.assertEqual(frame.cls, "net.minecraft.class_1234$$Lambda")
        self.assertEqual(frame.method, "run")

    def test_mod_loading_with_missing_classes(self):
        rep = crashreport.parse_file(helpers.report_path(*helpers.BMC_CLASS_MISSING))
        self.assertEqual(rep.kind, "mod_loading")
        self.assertEqual((rep.loader, rep.loader_version, rep.mc_version), ("forge", "47.4.20", "1.20.1"))
        self.assertEqual([f.mod_id for f in rep.mod_failures], ["design_decor", "create_dd"])
        first = rep.mod_failures[0]
        self.assertEqual(first.mod_file, "design_decor-0.4.0b-1.20.1.jar")
        self.assertEqual(first.mod_version, "0.4.0b")
        self.assertIn("NoClassDefFoundError", first.caused_by)
        self.assertTrue(first.frames)

    def test_mod_loading_with_a_missing_dependency(self):
        for which, mod, wanted in (
            (helpers.BMC_DEPENDENCY, "interiors", "requires create 6 or above"),
            (helpers.DROPS_DEPENDENCY, "verity", "requires geckolib 4.4 or above"),
        ):
            rep = crashreport.parse_file(helpers.report_path(*which))
            self.assertEqual(rep.kind, "mod_loading")
            self.assertEqual(rep.loader, "forge")
            self.assertEqual([f.mod_id for f in rep.mod_failures], [mod])
            self.assertIn(wanted, rep.mod_failures[0].failure)


class OtherReports(unittest.TestCase):
    def test_vanilla_startup_failure(self):
        rep = crashreport.parse_file(helpers.report_path(*helpers.CROSS_VANILLA_START))
        self.assertEqual(rep.kind, "startup")
        self.assertEqual(rep.loader, "vanilla")
        self.assertEqual(rep.heap_max_mb, 1024)
        self.assertEqual(rep.message, "Failed to initialize server")
        self.assertEqual(rep.mods, [])

    def test_ticking_details_keep_only_safe_keys(self):
        rep = crashreport.parse_file(helpers.report_path(*helpers.CROSS_TICK_CRASH))
        self.assertEqual(rep.description, "Exception ticking world")
        self.assertEqual(rep.sections, {"Affected level": {"Level dimension": "minecraft:overworld"}})

    def test_comment_lines_never_reach_a_parsed_field(self):
        # This real report has a comment written to AI tools.
        text = helpers.report_text(*helpers.BMC_CLASS_MISSING)
        self.assertIn("System note for AI", text)
        rep = crashreport.parse(text, helpers.BMC_CLASS_MISSING[1])
        self.assertNotIn("System note", repr(rep))
        self.assertNotIn("Inform the user", repr(rep))


class OddInput(unittest.TestCase):
    def test_time_from_name(self):
        self.assertEqual(
            crashreport.time_from_name("crash-2026-01-14_23.00.26-server.txt"),
            datetime(2026, 1, 14, 23, 0, 26),
        )
        self.assertIsNone(crashreport.time_from_name("crash-2026-13-40_99.00.26-server.txt"))
        self.assertIsNone(crashreport.time_from_name("latest.log"))
        self.assertIsNone(crashreport.time_from_name(""))

    def test_garbage_does_not_raise(self):
        for text in ("", "\n\n\n", "not a crash report", "-- Head --\n\tat x\n" * 50, "\x00\x01\x02"):
            rep = crashreport.parse(text, "whatever.txt")
            self.assertIn(rep.kind, ("crash", "hang", "startup", "mod_loading"))

    def test_report_cut_off_in_the_middle(self):
        text = helpers.report_text(*helpers.APEX_HANG)
        rep = crashreport.parse(text[: len(text) // 3], helpers.APEX_HANG[1])
        self.assertEqual(rep.kind, "hang")
        self.assertTrue(rep.frames)


if __name__ == "__main__":
    unittest.main()
