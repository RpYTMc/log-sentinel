import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers
from logsentinel import __main__ as cli
from logsentinel import config, explain, notify, secretstore
from logsentinel.store import Budget, Store

URL = "https://discord.com/api/webhooks/123456789012345678/" + "s3cretTOKEN" * 6
KEY = "sk-ant-api03-" + "TESTONLYnotAkey" * 5


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(config.WEBHOOK_ENV, None)
        # The tests never touch the real Credential Manager: a dict stands in for it.
        self.vault = {}
        for name, fake in (("read", lambda target=secretstore.API_KEY_TARGET: self.vault.get(target, "")),
                           ("write", lambda secret, target=secretstore.API_KEY_TARGET, comment="":
                               self.vault.__setitem__(target, secret)),
                           ("delete", lambda target=secretstore.API_KEY_TARGET:
                               self.vault.pop(target, None) is not None),
                           ("supported", lambda: True)):
            patcher = mock.patch.object(secretstore, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def use_this_python_as_the_api_helper(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.toml").write_text(f"[explain]\napi_python = '{sys.executable}'\n", encoding="utf-8")

    def set_api_key(self, typed, outcome=None, cost=0.0):
        """Run set-api-key with ``typed`` at the hidden prompt; the check call ends in ``outcome``."""
        checks = []

        def fake_run(runner, prompt):
            checks.append((runner.model, runner.request(prompt)))
            runner.last_cost = cost
            if outcome is not None:
                raise outcome
            return "OK"

        with mock.patch("getpass.getpass", return_value=typed), mock.patch.object(explain.ApiRunner, "run", fake_run):
            code, out = self.run_cli("set-api-key")
        return code, out, checks

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--home", str(self.home), *args])
        return code, out.getvalue()

    def test_status_before_anything_is_set_up(self):
        code, out = self.run_cli("status", "--quick")
        self.assertEqual(code, 0)
        self.assertIn("Webhook:      NOT set", out)
        self.assertIn("No check has run yet.", out)

    def test_set_webhook_checks_tests_and_saves_without_showing_it(self):
        sent = []

        class FakeDiscord:
            def __init__(self, url):
                self.url = url

            def send(self, payload, **kwargs):
                sent.append((self.url, payload))

        with mock.patch("getpass.getpass", return_value=f"  {URL}\n"), mock.patch.object(notify, "Discord", FakeDiscord):
            code, out = self.run_cli("set-webhook")
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(config.load_webhook(self.home), URL)
        self.assertNotIn("s3cretTOKEN", out)
        code, out = self.run_cli("status", "--quick")
        self.assertIn("Webhook:      set", out)
        self.assertNotIn("s3cretTOKEN", out)
        self.assertNotIn("123456789012345678", out)

    def test_set_webhook_refuses_other_addresses(self):
        for bad in ("https://example.com/api/webhooks/1/abc", "http://discord.com/api/webhooks/1/abc", "hello", ""):
            with mock.patch("getpass.getpass", return_value=bad):
                code, out = self.run_cli("set-webhook")
            self.assertEqual(code, 1, bad)
            self.assertIn("Nothing saved", out)
        self.assertFalse((self.home / "webhook.env").exists())

    def test_set_webhook_does_not_save_an_address_discord_rejects(self):
        class Rejecting:
            def __init__(self, url):
                pass

            def send(self, payload, **kwargs):
                raise notify.DiscordError(404, "Unknown Webhook")

        with mock.patch("getpass.getpass", return_value=URL), mock.patch.object(notify, "Discord", Rejecting):
            code, out = self.run_cli("set-webhook")
        self.assertEqual(code, 1)
        self.assertFalse((self.home / "webhook.env").exists())
        self.assertNotIn("s3cretTOKEN", out)

    def test_status_shows_the_order_and_the_missing_key(self):
        code, out = self.run_cli("status", "--quick")
        self.assertIn("Explains:     api > claude > ollama > facts alone", out)
        self.assertIn("API key:      NOT set (run: python -m logsentinel set-api-key)", out)

    def test_set_api_key_needs_the_helper_first(self):
        code, out, checks = self.set_api_key(KEY)
        self.assertEqual((code, checks, self.vault), (1, [], {}))
        self.assertIn("python -m logsentinel setup-api", out)

    def test_set_api_key_checks_the_key_and_stores_it_without_showing_it(self):
        self.use_this_python_as_the_api_helper()
        code, out, checks = self.set_api_key(f"  {KEY}\n", cost=0.0004)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.vault, {secretstore.API_KEY_TARGET: KEY})
        self.assertNotIn("TESTONLY", out)
        (model, request), = checks
        self.assertEqual(model, "claude-haiku-5-5")  # the check is the cheapest request there is
        self.assertEqual((request["system"], request["schema"], request["fallbacks"]), ("", None, False))
        for name in os.listdir(self.home):  # the key is in no file of the data folder
            path = self.home / name
            if path.is_file():
                self.assertNotIn(b"TESTONLY", path.read_bytes(), name)
        code, out = self.run_cli("status", "--quick")
        self.assertIn("API key:      set", out)
        self.assertIn("API spend:    about 0.00 USD of the 25 USD monthly limit this month, 1 calls", out)
        self.assertNotIn("TESTONLY", out)

    def test_set_api_key_refuses_what_is_not_a_usable_key(self):
        self.use_this_python_as_the_api_helper()
        for typed, words in (("hello", "does not look like"), ("", "does not look like"),
                             ("sk-ant-admin01-" + "x" * 60, "Admin key"), (KEY[:20], "does not look like"),
                             (KEY + " " + KEY, "does not look like")):
            code, out, checks = self.set_api_key(typed)
            self.assertEqual((code, checks), (1, []), typed[:12])
            self.assertIn(words, out)
            self.assertIn("Nothing saved", out)
        code, out, checks = self.set_api_key(KEY, explain.ExplainError("auth", "401: invalid x-api-key"))
        self.assertEqual((code, len(checks)), (1, 1))
        self.assertIn("refused the key. Nothing saved", out)
        code, out, checks = self.set_api_key(KEY, explain.ExplainError("unavailable", "no route"))
        self.assertEqual(code, 1)
        self.assertIn("could not be checked", out)
        self.assertEqual(self.vault, {})

    def test_a_good_key_without_credit_is_stored_with_a_warning(self):
        self.use_this_python_as_the_api_helper()
        code, out, checks = self.set_api_key(KEY, explain.ExplainError("credit", "400: Your credit balance is too low"))
        self.assertEqual(code, 0)
        self.assertEqual(self.vault, {secretstore.API_KEY_TARGET: KEY})
        self.assertIn("no credit right now", out)
        self.assertIn("API credits", out)

    def test_remove_api_key(self):
        self.vault[secretstore.API_KEY_TARGET] = KEY
        code, out = self.run_cli("remove-api-key")
        self.assertEqual((code, self.vault), (0, {}))
        self.assertIn("removed", out)
        code, out = self.run_cli("remove-api-key")
        self.assertIn("No API key was stored", out)

    def test_the_watcher_gets_the_api_runner_first_and_reads_the_key_at_each_call(self):
        self.use_this_python_as_the_api_helper()
        cfg = config.load(self.home)
        store = Store(cfg.state_path)
        self.addCleanup(store.close)
        explainer = cli.make_explainer(cfg, store)
        self.assertEqual([r.name for r in explainer.runners],
                         ["api:claude-sonnet-5-5", "claude:sonnet", "ollama:qwen3:4b-instruct"])
        api = explainer.runners[0]
        self.assertIsInstance(explainer.budget, Budget)
        self.assertEqual(explainer.budget.limit, 25.0)
        self.assertFalse(api.available())
        self.vault[secretstore.API_KEY_TARGET] = KEY  # stored while the watcher runs: no restart needed
        self.assertTrue(api.available())
        self.assertEqual(api.python(), sys.executable)

    def test_explain_a_report_file_with_facts_only(self):
        report = helpers.report_path(*helpers.APEX_HANG)
        log_file = helpers.FIXTURES / "logs" / "Apex01" / "2026-12-15-1.log.gz"
        code, out = self.run_cli("explain", str(report), "--log", str(log_file), "--facts-only")
        self.assertEqual(code, 0)
        self.assertIn("hang (watchdog) at 2026-12-15 09:26:51", out)
        self.assertIn("lithium", out)

    def test_test_message_without_a_webhook(self):
        code, out = self.run_cli("test-message")
        self.assertEqual(code, 1)
        self.assertIn("No webhook is set", out)

    def test_only_one_watcher_at_a_time(self):
        self.home.mkdir(parents=True)
        first, second = cli.Lock(self.home / "watch.lock"), cli.Lock(self.home / "watch.lock")
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_a_restarted_watcher_waits_for_the_old_one_to_let_go(self):
        self.home.mkdir(parents=True)
        old, new = cli.Lock(self.home / "watch.lock"), cli.Lock(self.home / "watch.lock")
        self.assertTrue(old.acquire())
        naps = []

        def nap(seconds):
            naps.append(seconds)
            if len(naps) == 3:
                old.release()  # the old watcher is gone after a moment

        self.assertTrue(new.acquire(wait=30, sleep=nap))
        self.assertEqual(len(naps), 3)
        new.release()

    def test_a_second_watcher_gives_up_and_says_so_in_the_log(self):
        self.home.mkdir(parents=True)
        running = cli.Lock(self.home / "watch.lock")
        self.assertTrue(running.acquire())
        self.addCleanup(running.release)
        with mock.patch.object(cli, "WATCH_LOCK_WAIT", 0.0):
            code, out = self.run_cli("watch")
        self.assertEqual(code, 1)
        self.assertIn("already running", out)
        for handler in list(cli.log.handlers):  # let go of the log file before the folder is removed
            handler.close()
            cli.log.removeHandler(handler)
        self.assertIn("not started: another watcher is running",
                      (self.home / "sentinel.log").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
