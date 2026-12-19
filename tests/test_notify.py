import io
import json
import unittest
import urllib.error

import helpers
from logsentinel import explain, facts, logscan, notify

# Shaped like a webhook address, but not a real one.
HOOK = "https://discord.com/api/webhooks/123456789012345678/" + "A" * 68


def build(which, log=None, display=""):
    instance, name = which
    ctx = logscan.find_context(helpers.log_lines(instance, log), name, log) if log else None
    return facts.build_from_text(helpers.report_text(instance, name), name, ctx, instance, display)


def explanation(**changes):
    data = {
        "summary": "The server froze for a minute and the watchdog stopped it.",
        "suspects": [{"name": "lithium", "kind": "mod", "why": "Its code is on the stack.", "confidence": "medium"}],
        "try_next": ["Update lithium."],
        "source": "Claude Sonnet",
    }
    data.update(changes)
    return explain.Explanation(**data)


def embed_size(payload):
    e = payload["embeds"][0]
    return (len(e["title"]) + len(e["description"]) + len(e["footer"]["text"])
            + sum(len(x["name"]) + len(x["value"]) for x in e["fields"]))


class Payload(unittest.TestCase):
    def setUp(self):
        self.hang = build(helpers.APEX_HANG, "2026-12-15-1.log.gz", "Oakvale 4")

    def test_recovered_hang_with_explanation(self):
        view = notify.View(facts=self.hang, explanation=explanation(), status="recovered", recovered_at="09:27:40")
        p = notify.build_payload(view)
        self.assertEqual(
            p["content"], "**Oakvale 4** froze and was shut down by the watchdog at 09:26. Back up at 09:27."
        )
        self.assertEqual(p["allowed_mentions"], {"parse": []})
        e = p["embeds"][0]
        self.assertEqual(e["title"], "Oakvale 4 (Apex01): hang (watchdog)")
        self.assertEqual(e["color"], notify.ORANGE)
        self.assertTrue(e["timestamp"].startswith("2026-12-15T09:26:51"))
        names = [x["name"] for x in e["fields"]]
        self.assertEqual(names, ["Status", "Suspects, most likely first", "Worth trying", "Facts", "Log"])
        fields = {x["name"]: x["value"] for x in e["fields"]}
        self.assertIn("1. **lithium** (mod, medium confidence)", fields["Suspects, most likely first"])
        self.assertIn("On the stack: lithium", fields["Facts"])
        self.assertIn("Froze at 09:25:50", fields["Facts"])
        self.assertIn("Players online: 1 (Playe08)", fields["Facts"])
        self.assertIn("A single server tick took 60.00 seconds", fields["Log"])
        self.assertIn("Claude Sonnet", e["footer"]["text"])

    def test_facts_only_and_not_back_up(self):
        view = notify.View(facts=self.hang, status="down", down_minutes=6)
        p = notify.build_payload(view)
        e = p["embeds"][0]
        self.assertTrue(p["content"].endswith("NOT back up."))
        self.assertEqual(e["color"], notify.RED)
        self.assertEqual(e["description"], facts.plain_summary(self.hang))
        self.assertEqual([x["name"] for x in e["fields"]], ["Status", "Facts", "Log"])
        self.assertIn("NOT back up 6 min after the crash", e["fields"][0]["value"])
        self.assertIn("No explanation", e["footer"]["text"])

    def test_local_model_is_labelled_as_a_rough_guess(self):
        view = notify.View(facts=self.hang, explanation=explanation(source="local model qwen3:4b-instruct"))
        footer = notify.build_payload(view)["embeds"][0]["footer"]["text"]
        self.assertIn("local model qwen3:4b-instruct", footer)
        self.assertIn("rough guess", footer)

    def test_crash_loop_and_late_are_shown(self):
        f = build(helpers.CROSS_PORT_START, "2026-03-11-1.log.gz", "Oakvale 3")
        view = notify.View(facts=f, count=6, first_time="22:25:02", last_time="22:26:58", late=True,
                           status="unknown")
        p = notify.build_payload(view)
        self.assertIn("6 times so far", p["content"])
        self.assertIn("(found late)", p["content"])
        status = p["embeds"][0]["fields"][0]["value"]
        self.assertIn("Same crash 6 times between 22:25:02 and 22:26:58.", status)
        self.assertIn("Found late", status)

    def test_mod_ids_are_not_turned_into_italics(self):
        f = build(helpers.BMC_CLASS_MISSING, "2026-06-06-9.log.gz", "Oakvale: BMC4")
        fields = {x["name"]: x["value"] for x in notify.build_payload(notify.View(facts=f))["embeds"][0]["fields"]}
        self.assertIn("design\\_decor", fields["Facts"])
        self.assertIn("create\\_dd", fields["Facts"])

    def test_text_written_to_ai_tools_gets_a_warning(self):
        f = build(helpers.BMC_CLASS_MISSING, "2026-06-06-9.log.gz")
        fields = {x["name"]: x["value"] for x in notify.build_payload(notify.View(facts=f))["embeds"][0]["fields"]}
        self.assertIn("text written to AI tools", fields["Warning"])
        self.assertNotIn("Warning", [x["name"] for x in notify.build_payload(notify.View(facts=self.hang))["embeds"][0]["fields"]])

    def test_every_real_report_fits_discord_limits(self):
        long_exp = explanation(
            summary="s" * 300,
            suspects=[{"name": "n" * 60, "kind": "other", "why": "w" * 220, "confidence": "low"}] * 4,
            try_next=["t" * 180] * 4,
        )
        logs = {}
        for instance, path in helpers.all_logs():
            for ep in logscan.episodes(helpers.log_lines(instance, path.name)):
                if ep.report_name:
                    logs[ep.report_name] = logscan.context_from_episode(ep, path.name)
        for instance, path in helpers.all_reports():
            text = path.read_text(encoding="utf-8", errors="replace")
            f = facts.build_from_text(text, path.name, logs.get(path.name), instance, "A display name")
            for exp in (None, long_exp):
                view = notify.View(facts=f, explanation=exp, count=25, first_time="19:46:40",
                                   last_time="19:58:15", status="down", down_minutes=6, late=True)
                p = notify.build_payload(view)
                with self.subTest(report=path.name, explained=bool(exp)):
                    e = p["embeds"][0]
                    self.assertLessEqual(len(p["content"]), 2000)
                    self.assertLessEqual(len(e["title"]), 256)
                    self.assertLessEqual(len(e["description"]), 4096)
                    self.assertLessEqual(len(e["fields"]), 25)
                    for x in e["fields"]:
                        self.assertTrue(x["value"])
                        self.assertLessEqual(len(x["value"]), 1024)
                    self.assertLessEqual(embed_size(p), 6000)
                    json.dumps(p)
                    self.assertLessEqual(len(notify.plain_payload(view)["content"]), 2000)

    def test_hostile_report_text_cannot_ping_or_break_out(self):
        report_lines = helpers.report_text(*helpers.CROSS_XBACKUP).splitlines()
        report_lines[6] = "java.lang.RuntimeException: @everyone ``` see https://evil.example/x <@1234>"
        f = facts.build_from_text("\n".join(report_lines), helpers.CROSS_XBACKUP[1], None, "Crossroads01")
        self.assertIn("RuntimeException", f.exception)
        text = json.dumps(notify.build_payload(notify.View(facts=f)))
        for bad in ("@everyone", "https://evil", "<@1234>"):
            self.assertNotIn(bad, text)
        self.assertEqual(text.count("```"), 0)

    def test_notice(self):
        p = notify.notice_payload("Log Sentinel test @everyone https://x.example")
        self.assertNotIn("@everyone", p["content"])
        self.assertNotIn("https://", p["content"])
        self.assertEqual(p["allowed_mentions"], {"parse": []})


class WebhookAddress(unittest.TestCase):
    def test_accepts_discord_webhooks(self):
        for url in (
            HOOK,
            HOOK.replace("discord.com", "discordapp.com"),
            HOOK.replace("/api/", "/api/v10/"),
            HOOK.replace("discord.com", "canary.discord.com"),
            "  " + HOOK + "\n",
        ):
            self.assertTrue(notify.valid_webhook(url), url)

    def test_refuses_everything_else(self):
        for url in (
            "",
            None,
            "http://discord.com/api/webhooks/123456789012345678/" + "A" * 68,
            HOOK.replace("discord.com", "discord.com.evil.example"),
            HOOK.replace("discord.com", "evil.example"),
            HOOK + "/slack",
            HOOK + "?wait=true",
            HOOK.replace("webhooks", "channels"),
            "https://discord.com/api/webhooks/abc/" + "A" * 68,
            "https://example.com/?u=" + HOOK,
        ):
            self.assertFalse(notify.valid_webhook(url), url)
        with self.assertRaises(ValueError):
            notify.Discord("https://evil.example/hook")


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return json.dumps(self.body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, body):
    return urllib.error.HTTPError("https://discord.com/x", code, "err", {}, io.BytesIO(json.dumps(body).encode()))


class Sending(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.replies = []
        self.slept = []

        def opener(req, timeout=0):
            self.requests.append(req)
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return FakeResponse(reply)

        self.discord = notify.Discord(HOOK, opener=opener, sleep=self.slept.append)

    def body(self, i=-1):
        return json.loads(self.requests[i].data.decode())

    def test_send_returns_the_message_id(self):
        self.replies = [{"id": "998877665544332211"}]
        mid = self.discord.send({"content": "hello"})
        req = self.requests[0]
        self.assertEqual(mid, "998877665544332211")
        self.assertEqual(req.full_url, HOOK + "?wait=true")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("User-agent"), notify.USER_AGENT)
        self.assertNotIn("flags", self.body())

    def test_silent_sets_the_flag(self):
        self.replies = [{"id": "1234567"}]
        self.discord.send({"content": "hello"}, silent=True)
        self.assertEqual(self.body()["flags"], 4096)

    def test_edit_patches_the_same_message(self):
        self.replies = [{}]
        self.discord.edit("998877665544332211", {"content": "new", "username": "Log Sentinel"})
        req = self.requests[0]
        self.assertEqual(req.get_method(), "PATCH")
        self.assertEqual(req.full_url, HOOK + "/messages/998877665544332211")
        self.assertEqual(self.body(), {"content": "new"})
        with self.assertRaises(ValueError):
            self.discord.edit("../../other", {"content": "x"})

    def test_rate_limit_waits_and_retries_once(self):
        self.replies = [http_error(429, {"retry_after": 1.5}), {"id": "1234567"}]
        self.assertEqual(self.discord.send({"content": "x"}), "1234567")
        self.assertEqual(self.slept, [1.5])
        self.replies = [http_error(429, {"retry_after": 900}), http_error(429, {"retry_after": 900})]
        with self.assertRaises(notify.DiscordError):
            self.discord.send({"content": "x"})
        self.assertEqual(self.slept, [1.5, 10.0])

    def test_refused_embed_falls_back_to_text(self):
        self.replies = [http_error(400, {"embeds": ["bad"]}), {"id": "1234567"}]
        mid = self.discord.send({"content": "x", "embeds": [{}]}, fallback={"content": "plain"})
        self.assertEqual(mid, "1234567")
        self.assertEqual(self.body(), {"content": "plain"})

    def test_deleted_webhook_is_a_permanent_error_without_the_address(self):
        self.replies = [http_error(404, {"message": "Unknown Webhook " + HOOK})]
        with self.assertRaises(notify.DiscordError) as caught:
            self.discord.send({"content": "x"})
        self.assertTrue(caught.exception.permanent)
        self.assertNotIn("A" * 20, str(caught.exception))
        self.assertNotIn("A" * 20, repr(self.discord))

    def test_network_problem(self):
        self.replies = [urllib.error.URLError("no route to host")]
        with self.assertRaises(notify.DiscordError) as caught:
            self.discord.send({"content": "x"})
        self.assertEqual(caught.exception.status, 0)
        self.assertFalse(caught.exception.permanent)


if __name__ == "__main__":
    unittest.main()
