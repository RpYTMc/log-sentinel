import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from logsentinel import config
from logsentinel.store import Budget, Store, StoreCounter

NOW = datetime(2026, 12, 15, 9, 20, 0)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.db"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())

    def reopen(self):
        self.store.close()
        self.store = Store(self.path)

    def test_everything_survives_a_restart(self):
        self.store.set("last_check", "x")
        self.store.save_instance("Apex01", NOW, ("2026-12-15", 2), 1234)
        self.store.add_report("Apex01", "crash-2026-12-15_09.26.51-server.txt", NOW, "baseline")
        incident = self.store.create_incident(
            instance="Apex01", kind="hang", signature="hang", first_time="2026-12-15T09:26:51",
            last_time="2026-12-15T09:26:51", count=1, state="new", status="checking",
            created_at="2026-12-15T09:27:05", facts={"instance": "Apex01"}, reports=["a"], late=False,
        )
        self.reopen()
        self.assertEqual(self.store.get("last_check"), "x")
        row = self.store.instance("Apex01")
        self.assertEqual((row["gz_date"], row["gz_number"], row["latest_size"]), ("2026-12-15", 2, 1234))
        self.assertEqual(self.store.known_reports("Apex01"), {"crash-2026-12-15_09.26.51-server.txt"})
        self.assertEqual((self.store.report_count(), self.store.report_count("Other")), (1, 0))
        inc = self.store.incident(incident)
        self.assertEqual((inc["kind"], inc["facts"], inc["reports"], inc["late"], inc["message_id"], inc["dirty"]),
                         ("hang", {"instance": "Apex01"}, ["a"], False, "", 0))

    def test_incident_updates_keep_other_fields(self):
        incident = self.store.create_incident(
            instance="Apex01", kind="hang", signature="hang", first_time="2026-12-15T09:26:51",
            last_time="2026-12-15T09:26:51", count=1, state="new", status="checking",
            created_at="2026-12-15T09:27:05", facts={"a": 1}, reports=["a"],
        )
        self.store.update_incident(incident, count=2, reports=["a", "b"], state="sent", message_id="77")
        inc = self.store.incident(incident)
        self.assertEqual((inc["count"], inc["reports"], inc["state"], inc["message_id"], inc["facts"]),
                         (2, ["a", "b"], "sent", "77", {"a": 1}))
        self.assertEqual([i["id"] for i in self.store.open_incidents()], [incident])
        self.store.update_incident(incident, state="done")
        self.assertEqual(self.store.open_incidents(), [])
        self.assertEqual(len(self.store.incidents_since("Apex01", datetime(2026, 12, 15, 9, 0))), 1)
        self.assertEqual(self.store.incidents_since("Apex01", datetime(2026, 12, 15, 10, 0)), [])
        with self.assertRaises(KeyError):
            self.store.update_incident(999, count=1)

    def test_a_report_is_recorded_once(self):
        self.store.add_report("Apex01", "r.txt", NOW, "baseline")
        self.store.add_report("Apex01", "r.txt", NOW, "incident", 4)
        self.assertEqual(self.store.report_count("Apex01"), 1)

    def test_signals_remember_when_they_were_first_seen(self):
        first = self.store.signal_first_seen("Apex01", "k1", NOW)
        again = self.store.signal_first_seen("Apex01", "k1", NOW + timedelta(minutes=5))
        self.assertEqual((first, again), (NOW, NOW))
        self.assertFalse(self.store.signal_handled("Apex01", "k1"))
        self.store.mark_signal_handled("Apex01", "k1", NOW)
        self.store.mark_signal_handled("Apex01", "k2", NOW)
        self.assertTrue(self.store.signal_handled("Apex01", "k1"))
        self.assertTrue(self.store.signal_handled("Apex01", "k2"))
        self.assertFalse(self.store.signal_handled("BMC401", "k1"))
        self.store.forget_old_signals(NOW + timedelta(days=2))
        self.assertTrue(self.store.signal_handled("Apex01", "k1"))
        self.store.forget_old_signals(NOW + timedelta(days=4))
        self.assertFalse(self.store.signal_handled("Apex01", "k1"))

    def test_daily_counter(self):
        counter = StoreCounter(self.store)
        self.assertEqual(counter.get("claude:2026-12-15"), 0)
        counter.add("claude:2026-12-15")
        counter.add("claude:2026-12-15")
        self.reopen()
        self.assertEqual(StoreCounter(self.store).get("claude:2026-12-15"), 2)


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "state.db")
        self.addCleanup(lambda: self.store.close())
        self.now = [datetime(2026, 12, 18, 17, 0)]

    def budget(self, limit=1.0):
        return Budget(self.store, limit, clock=lambda: self.now[0])

    def test_spend_adds_up_and_stops_at_the_limit(self):
        budget = self.budget(0.10)
        self.assertEqual((budget.spent(), budget.calls(), budget.exhausted()), (0.0, 0, False))
        budget.add(0.04)
        budget.add(0.04)
        self.assertAlmostEqual(budget.spent(), 0.08)
        self.assertFalse(budget.exhausted())
        budget.add(0.04)
        self.assertEqual(budget.calls(), 3)
        self.assertTrue(budget.exhausted())
        self.assertTrue(Budget(self.store, 0.10, clock=lambda: self.now[0]).exhausted())  # kept on disk

    def test_a_new_month_starts_at_zero(self):
        budget = self.budget(0.10)
        budget.add(0.50)
        self.assertTrue(budget.exhausted())
        self.now[0] = datetime(2027, 1, 1, 0, 5)
        self.assertEqual((budget.spent(), budget.calls(), budget.exhausted()), (0.0, 0, False))

    def test_no_limit_and_bad_values(self):
        budget = self.budget(0)
        budget.add(999)
        self.assertFalse(budget.exhausted())
        budget.add(-5)
        self.assertAlmostEqual(budget.spent(), 999)
        self.store.set("api_usd:2026-12", "nonsense")
        self.assertEqual(budget.spent(), 0.0)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def write(self, text):
        (self.home / "config.toml").write_text(text, encoding="utf-8")

    def test_no_file_means_the_defaults(self):
        cfg = config.load(self.home)
        self.assertEqual((cfg.host, cfg.interval_seconds, cfg.quiet_hours, cfg.order),
                         ("amp-laptop", 60, ["23:00", "07:00"], ["api", "claude", "ollama"]))
        self.assertEqual(cfg.state_path, self.home / "state.db")
        self.assertEqual(cfg.display("Apex01"), "Apex01")

    def test_values_from_the_file(self):
        self.write('[watch]\nquiet_hours = ["22:00", "08:00"]\ninterval_seconds = 120\n\n'
                   '[explain]\norder = ["ollama"]\n\n[names]\nApex01 = "Oakvale 4"\n\n'
                   '[hook]\non_incident = ["python", "C:\\\\x\\\\speak.py"]\n')
        cfg = config.load(self.home)
        self.assertEqual((cfg.quiet_hours, cfg.interval_seconds, cfg.order), (["22:00", "08:00"], 120, ["ollama"]))
        self.assertEqual(cfg.display("Apex01"), "Oakvale 4")
        self.assertEqual(cfg.on_incident, ["python", "C:\\x\\speak.py"])
        self.assertTrue(cfg.in_quiet_hours(datetime(2026, 1, 1, 22, 30)))

    def test_wrong_types_are_refused_with_the_key_named(self):
        for text, key in (('[watch]\ninterval_seconds = "60"\n', "interval_seconds"),
                          ("[watch]\nquiet_hours = [23, 7]\n", "quiet_hours"),
                          ("[watch]\ninterval_seconds = 5\n", "interval_seconds"),
                          ('[hook]\non_incident = "speak.exe"\n', "on_incident")):
            self.write(text)
            with self.assertRaises(ValueError) as caught:
                config.load(self.home)
            self.assertIn(key, str(caught.exception))

    def test_webhook_is_kept_in_its_own_file_outside_the_repo(self):
        url = "https://discord.com/api/webhooks/123456789012345678/" + "a" * 68
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(config.WEBHOOK_ENV, None)
            self.assertEqual(config.load_webhook(self.home), "")
            path = config.save_webhook(self.home, url + "\n")
            self.assertEqual(path, self.home / "webhook.env")
            self.assertEqual(config.load_webhook(self.home), url)
            os.environ[config.WEBHOOK_ENV] = "https://discord.com/api/webhooks/1/from-env"
            self.assertEqual(config.load_webhook(self.home), "https://discord.com/api/webhooks/1/from-env")
        repo = Path(__file__).resolve().parent.parent
        self.assertNotIn(repo, [config.home(), *config.home().parents])

    def test_the_example_file_lists_every_setting_with_its_default(self):
        import shutil
        repo = Path(__file__).resolve().parent.parent
        shutil.copyfile(repo / "config.example.toml", self.home / "config.toml")
        loaded, defaults = config.load(self.home), config.Config(home=self.home)
        text = (repo / "config.example.toml").read_text(encoding="utf-8")
        for keys in config.SECTIONS.values():
            for key in keys:
                self.assertEqual(getattr(loaded, key), getattr(defaults, key), key)
                self.assertRegex(text, rf"(?m)^{key} = ", key)
        self.assertEqual(loaded.display("Apex01"), "Oakvale 4")
        self.assertNotIn("discord.com/api/webhooks", text)

    def test_api_settings(self):
        cfg = config.load(self.home)
        self.assertEqual((cfg.api_model, cfg.api_effort, cfg.api_monthly_limit_usd, cfg.api_python),
                         ("claude-sonnet-5-5", "medium", 25.0, ""))
        self.write('[explain]\norder = ["claude"]\napi_monthly_limit_usd = 5\napi_model = "claude-opus-5-5"\n')
        cfg = config.load(self.home)
        self.assertEqual((cfg.order, cfg.api_monthly_limit_usd, cfg.api_model), (["claude"], 5.0, "claude-opus-5-5"))
        self.assertIsInstance(cfg.api_monthly_limit_usd, float)
        self.write('[explain]\napi_monthly_limit_usd = "a lot"\n')
        with self.assertRaises(ValueError):
            config.load(self.home)

    def test_quiet_hours_that_cannot_be_read_mean_no_quiet_hours(self):
        cfg = config.Config(home=self.home)
        cfg.quiet_hours = ["late", "early"]
        self.assertFalse(cfg.in_quiet_hours(datetime(2026, 1, 1, 3, 0)))


if __name__ == "__main__":
    unittest.main()
