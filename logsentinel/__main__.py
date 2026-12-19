"""Command line: python -m logsentinel <command>

    once            one check of the servers, then exit
    watch           keep checking (this is what runs in the background)
    status          what is set up and what happened lately
    set-webhook     store the Discord webhook address (typed hidden, never shown)
    setup-api       install what the Claude API path needs (Anthropic's SDK, in a folder of its own)
    set-api-key     store an Anthropic API key, so explanations spend the plan's API credit
    remove-api-key  forget that key again
    test-message    send a test message to Discord
    explain FILE    run a crash report file through the facts and explanation steps
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import logging.handlers
import os
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import (__version__, config, crashreport, explain, facts as facts_mod, logscan, notify, remote, runner,
               secretstore)
from .store import Budget, Store, StoreCounter

log = logging.getLogger("logsentinel")


def say(text: str = "") -> None:
    if sys.stdout is not None:
        try:
            print(text)
        except (OSError, UnicodeEncodeError):
            print(text.encode("ascii", "replace").decode("ascii"))


def setup_logging(cfg: config.Config, console: bool) -> None:
    cfg.home.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    log.handlers.clear()
    handler = logging.handlers.RotatingFileHandler(cfg.log_path, maxBytes=1_000_000, backupCount=2,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    if console and sys.stdout is not None:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        log.addHandler(stream)


WATCH_LOCK_WAIT = 30.0  # seconds a starting watcher waits for an older one to let go


class Lock:
    """Only one watcher (or one-off check) at a time."""

    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def acquire(self, wait: float = 0.0, sleep=time.sleep) -> bool:
        """Take the lock. ``wait``: keep trying for this many seconds before giving up."""
        deadline = time.monotonic() + wait
        while not self._try():
            if time.monotonic() >= deadline:
                return False
            sleep(0.5)
        return True

    def _try(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def release(self) -> None:
        if self.handle is not None:
            self.handle.close()
            self.handle = None


def clear_tmp(cfg: config.Config) -> None:
    """Remove log copies a killed run may have left behind (they hold player names and addresses)."""
    shutil.rmtree(cfg.tmp_path, ignore_errors=True)


def api_python(cfg: config.Config) -> str:
    return explain.api_python(cfg.home, cfg.api_python)


def api_sdk_state(cfg: config.Config) -> str:
    python = api_python(cfg)
    if not python:
        return "NOT set up (run: python -m logsentinel setup-api)"
    try:
        proc = subprocess.run([python, "-I", "-c", "import anthropic; print(anthropic.__version__)"],
                              capture_output=True, text=True, timeout=60, creationflags=explain.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"could not be checked ({type(exc).__name__})"
    if proc.returncode != 0:
        return "the anthropic package is missing (run: python -m logsentinel setup-api)"
    return f"ready (anthropic {proc.stdout.strip()})"


def stored_api_key() -> str:
    """The API key from Credential Manager, '' when there is none or it cannot be read."""
    try:
        return secretstore.read()
    except secretstore.SecretError as exc:
        log.info("the API key could not be read: %s", exc)
        return ""


def make_explainer(cfg: config.Config, store: Store | None) -> explain.Explainer:
    runners = []
    for name in cfg.order:
        if name == "api":
            # Key and helper are looked up at each call, so setting them up later needs no restart.
            runners.append(explain.ApiRunner(cfg.api_model, key=stored_api_key, python=lambda: api_python(cfg),
                                             effort=cfg.api_effort, workdir=cfg.home / "claude-cwd",
                                             timeout=cfg.claude_timeout))
        elif name == "claude":
            runners.append(explain.ClaudeRunner(cfg.claude_model, cfg.claude_path,
                                                cfg.home / "claude-cwd", cfg.claude_timeout))
        elif name == "ollama":
            runners.append(explain.OllamaRunner(cfg.ollama_model, cfg.ollama_url, cfg.ollama_timeout))
    return explain.Explainer(runners, daily_limit=cfg.claude_daily_limit,
                             counter=StoreCounter(store) if store else None, log=log.info,
                             budget=Budget(store, cfg.api_monthly_limit_usd) if store else None)


def make_discord(cfg: config.Config, quiet: bool = False):
    url = config.load_webhook(cfg.home)
    if not url:
        return None
    if not notify.valid_webhook(url):
        if not quiet:
            log.info("the stored webhook is not a Discord webhook address: nothing will be sent")
        return None
    return notify.Discord(url)


def make_sentinel(cfg: config.Config, store: Store) -> runner.Sentinel:
    source = remote.SshRemote(cfg.host, cfg.instances_root, cfg.tmp_path, max_log_mb=cfg.max_log_mb)
    return runner.Sentinel(cfg, source, store, explainer=make_explainer(cfg, store),
                           discord=make_discord(cfg), log=log.info)


# ------------------------------------------------------------------ commands


def cmd_once(cfg: config.Config, args) -> int:
    setup_logging(cfg, console=True)
    lock = Lock(cfg.home / "watch.lock")
    if not lock.acquire():
        say("The watcher is already running and does the checks. Use: python -m logsentinel status")
        return 1
    clear_tmp(cfg)
    store = Store(cfg.state_path)
    try:
        result = make_sentinel(cfg, store).check_once()
        log.info("check: %s", result.summary())
        return 0 if result.reachable else 2
    finally:
        store.close()
        lock.release()


def cmd_watch(cfg: config.Config, args) -> int:
    setup_logging(cfg, console=True)
    lock = Lock(cfg.home / "watch.lock")
    # A restart starts the new watcher while the old one may still be shutting down: give it a moment.
    if not lock.acquire(wait=WATCH_LOCK_WAIT):
        log.info("not started: another watcher is running")
        say("The watcher is already running.")
        return 1
    clear_tmp(cfg)
    store = Store(cfg.state_path)
    sentinel = make_sentinel(cfg, store)
    log.info("watcher started (version %s, every %s s, webhook %s)", __version__, cfg.interval_seconds,
             "set" if sentinel.discord else "NOT set")
    was_reachable = True
    try:
        while True:
            started = time.monotonic()
            try:
                if sentinel.discord is None:
                    # The webhook can be set while the watcher runs.
                    sentinel.discord = make_discord(cfg, quiet=True)
                    if sentinel.discord is not None:
                        log.info("webhook is set now: alerts will be sent")
                result = sentinel.check_once()
                changed = result.baselined or result.created or result.joined or result.sent or result.edited
                if changed or result.notes or result.reachable != was_reachable:
                    log.info("check: %s", result.summary())
                was_reachable = result.reachable
            except Exception:
                log.info("check failed:\n%s", traceback.format_exc())
            time.sleep(max(5.0, cfg.interval_seconds - (time.monotonic() - started)))
    except KeyboardInterrupt:
        log.info("watcher stopped")
        return 0
    finally:
        store.close()
        lock.release()


def claude_login_state(cfg: config.Config) -> str:
    exe = explain.find_claude(cfg.claude_path)
    if not exe:
        return "claude not found"
    try:
        proc = subprocess.run([exe, "auth", "status"], capture_output=True, text=True, timeout=30,
                              env=explain.ClaudeRunner.environment(), stdin=subprocess.DEVNULL,
                              creationflags=explain.CREATE_NO_WINDOW)
        data = json.loads(proc.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return "could not be checked"
    if data.get("loggedIn"):
        return "logged in"
    return "NOT logged in (run `claude auth login` in a terminal; until then the local model is used)"


def ollama_state(cfg: config.Config) -> str:
    ollama = explain.OllamaRunner(cfg.ollama_model, cfg.ollama_url)
    try:
        loaded = [m.get("name") for m in ollama._call("/api/ps").get("models") or []]
        installed = [m.get("name") for m in ollama._call("/api/tags").get("models") or []]
    except explain.ExplainError as exc:
        return f"not reachable ({exc.detail or exc.kind})"
    if cfg.ollama_model in loaded:
        return f"running, {cfg.ollama_model} is loaded"
    if cfg.ollama_model in installed:
        return f"running, {cfg.ollama_model} is installed but not loaded"
    return f"running, but {cfg.ollama_model} is not installed"


def cmd_status(cfg: config.Config, args) -> int:
    say(f"Log Sentinel {__version__}")
    say(f"Data folder:  {cfg.home}")
    url = config.load_webhook(cfg.home)
    state = "set" if notify.valid_webhook(url) else ("set, but not a Discord webhook address" if url else
                                                     "NOT set (run: python -m logsentinel set-webhook)")
    say(f"Webhook:      {state}")
    lock = Lock(cfg.home / "watch.lock")
    running = not lock.acquire()
    lock.release()
    say(f"Watcher:      {'running' if running else 'not running'}")
    say(f"Explains:     {' > '.join(cfg.order) or 'nobody (facts only)'} > facts alone")
    has_key = bool(stored_api_key())
    if "api" in cfg.order:
        say(f"API key:      {'set' if has_key else 'NOT set (run: python -m logsentinel set-api-key)'}")
    elif has_key:
        say('API key:      set, but not used ("api" is not in the order in config.toml)')
    if not args.quick:
        if "api" in cfg.order:
            say(f"API helper:   {api_sdk_state(cfg)}")
        say(f"Claude login: {claude_login_state(cfg)}")
        say(f"Local model:  {ollama_state(cfg)}")
    if not cfg.state_path.is_file():
        say("No check has run yet.")
        return 0
    store = Store(cfg.state_path)
    try:
        budget = Budget(store, cfg.api_monthly_limit_usd)
        if has_key or budget.calls():
            limit = f" of the {budget.limit:g} USD monthly limit" if budget.limit else ""
            say(f"API spend:    about {budget.spent():.2f} USD{limit} this month, {budget.calls()} calls")
        say(f"Last check:   {store.get('last_check', 'never').replace('T', ' ')}")
        since = store.get("unreachable_since")
        if since:
            say(f"Laptop:       NOT reachable since {since.replace('T', ' ')}")
        if store.get("last_error"):
            say(f"Last fault:   {store.get('last_error').replace('T', ' ', 1)} (details in sentinel.log)")
        names = store.instance_names()
        say(f"Instances:    " + (", ".join(
            f"{cfg.display(n)} [{n}] ({store.report_count(n)} reports seen)" if cfg.display(n) != n
            else f"{n} ({store.report_count(n)} reports seen)" for n in names) or "none yet"))
        rows = store.last_incidents(args.last)
        say(f"Incidents (newest first, up to {args.last}):" if rows else "Incidents:    none so far")
        for inc in rows:
            exp = inc.get("explanation") or {}
            line = (f"  #{inc['id']} {inc['last_time'].replace('T', ' ')} {cfg.display(inc['instance'])}: "
                    f"{facts_mod.KIND_LABELS.get(inc['kind'], inc['kind'])}")
            if inc["count"] > 1:
                line += f" x{inc['count']}"
            line += f", {inc['status']}, message {inc['state']}"
            if inc.get("note"):
                line += f" ({inc['note']})"
            say(line)
            say(f"      {exp.get('summary') or facts_mod.plain_summary(facts_mod.Facts.from_dict(inc.get('facts') or {}))}")
    finally:
        store.close()
    return 0


def cmd_set_webhook(cfg: config.Config, args) -> int:
    say("Paste the Discord webhook address and press Enter. It is not shown while you paste.")
    try:
        url = getpass.getpass("Webhook: ").strip()
    except (EOFError, KeyboardInterrupt):
        say("Cancelled. Nothing saved.")
        return 1
    if not notify.valid_webhook(url):
        say("That is not a Discord webhook address (it should start with https://discord.com/api/webhooks/). Nothing saved.")
        return 1
    try:
        notify.Discord(url).send(notify.notice_payload(
            "Log Sentinel is connected to this channel. Crash alerts for the Minecraft servers will arrive here."))
    except notify.DiscordError as exc:
        say(f"Discord did not accept the test message ({exc.status or 'network problem'}). Nothing saved.")
        return 1
    path = config.save_webhook(cfg.home, url)
    say(f"Saved in {path}. A test message was sent to the channel.")
    say("A running watcher picks the address up at its next check.")
    return 0


def cmd_setup_api(cfg: config.Config, args) -> int:
    """Make the private Python environment for the API helper and install Anthropic's SDK in it."""
    target = cfg.home / explain.API_ENV_DIR
    python = explain.api_python(cfg.home)
    if cfg.api_python:
        say(f"config.toml names its own Python for the API ({cfg.api_python}); install the anthropic package there.")
        return 1
    if not python:
        say(f"Making a Python environment in {target} ...")
        cfg.home.mkdir(parents=True, exist_ok=True)
        made = subprocess.run([sys.executable, "-m", "venv", str(target)])
        python = explain.api_python(cfg.home)
        if made.returncode != 0 or not python:
            say("That did not work. Nothing else was changed.")
            return 1
    say("Installing Anthropic's Python package (anthropic) from PyPI ...")
    installed = subprocess.run([python, "-I", "-m", "pip", "install", "--upgrade", "--disable-pip-version-check",
                                "anthropic"])
    if installed.returncode != 0:
        say("The install failed. Check the internet connection and run this again.")
        return 1
    say(f"API helper: {api_sdk_state(cfg)}")
    say("Next: python -m logsentinel set-api-key")
    return 0


def cmd_set_api_key(cfg: config.Config, args) -> int:
    if not secretstore.supported():
        say("Storing the key needs Windows Credential Manager.")
        return 1
    python = api_python(cfg)
    if not python:
        say("Run this first: python -m logsentinel setup-api")
        return 1
    say("Paste the Anthropic API key and press Enter. It is not shown while you paste.")
    say("Use a key made for Log Sentinel alone, in the Console organisation your plan's API credit is linked to.")
    try:
        key = getpass.getpass("API key: ").strip()
    except (EOFError, KeyboardInterrupt):
        say("Cancelled. Nothing saved.")
        return 1
    if key.startswith("sk-ant-admin"):
        say("That is an Admin key. It cannot run a model and it can manage the whole organisation: "
            "do not use it here. Nothing saved.")
        return 1
    if not key.startswith("sk-ant-") or len(key) < 40 or any(c.isspace() for c in key):
        say("That does not look like an Anthropic API key (it should start with sk-ant-). Nothing saved.")
        return 1
    say("Checking the key with one very small request...")
    probe = explain.ApiRunner("claude-haiku-5-5", key=lambda: key, python=python, effort="",
                              workdir=cfg.home / "claude-cwd", timeout=90, system="", structured=False,
                              max_tokens=1024)
    problem = None
    try:
        probe.run("Reply with the single word OK.")
    except explain.ExplainError as exc:
        problem = exc
    if probe.last_cost:
        store = Store(cfg.state_path)
        try:
            Budget(store, cfg.api_monthly_limit_usd).add(probe.last_cost)
        finally:
            store.close()
    if problem is not None and problem.kind == "auth":
        say("Anthropic refused the key. Nothing saved.")
        return 1
    if problem is not None and problem.kind in ("timeout", "unavailable"):
        say(f"The key could not be checked ({problem}). Nothing saved; try again.")
        return 1
    try:
        secretstore.write(key)
    except secretstore.SecretError as exc:
        say(f"Could not store the key: {exc}")
        return 1
    say(f"Saved in Windows Credential Manager as '{secretstore.API_KEY_TARGET}'. "
        "A running watcher uses it from the next crash on.")
    if problem is not None and problem.kind == "credit":
        say("BUT: the key is good and its organisation has no credit right now.")
        say("Claim the plan's API credit for that organisation: claude.ai, Settings, Billing, API credits.")
        say("Until then the explanations come from the plan login, then the local model.")
    else:
        say("The key works.")
    if "api" not in cfg.order:
        say('Note: "api" is not in the order in config.toml, so the key is not used yet.')
    return 0


def cmd_remove_api_key(cfg: config.Config, args) -> int:
    try:
        removed = secretstore.delete()
    except secretstore.SecretError as exc:
        say(f"Could not remove the key: {exc}")
        return 1
    say("The API key is removed from Credential Manager." if removed else "No API key was stored.")
    if removed:
        say("To make it useless everywhere, also delete it in the Anthropic Console.")
    return 0


def _sample_view() -> notify.View | None:
    fixtures = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
    report = fixtures / "crash-reports" / "Apex01" / "crash-2026-12-15_09.26.51-server.txt"
    log_file = fixtures / "logs" / "Apex01" / "2026-12-15-1.log.gz"
    if not report.is_file():
        return None
    ctx = logscan.find_context(remote._read_lines(log_file), report.name, log_file.name) if log_file.is_file() else None
    text = report.read_text(encoding="utf-8", errors="replace")
    facts = facts_mod.build(crashreport.parse(text, report.name), ctx, "Apex01", "Oakvale 4 (TEST, old crash)",
                            report_lines=text.splitlines())
    return notify.View(facts=facts, status="recovered", recovered_at="09:27:40")


def cmd_test_message(cfg: config.Config, args) -> int:
    discord = make_discord(cfg)
    if discord is None:
        say("No webhook is set. Run: python -m logsentinel set-webhook")
        return 1
    try:
        if args.sample:
            view = _sample_view()
            if view is None:
                say("The sample crash report is not there (tests/fixtures). Sending a plain test instead.")
                discord.send(notify.notice_payload("Log Sentinel test message."))
            else:
                discord.send(notify.build_payload(view), fallback=notify.plain_payload(view))
        else:
            discord.send(notify.notice_payload("Log Sentinel test message."))
    except notify.DiscordError as exc:
        say(f"Sending failed: {exc}")
        return 1
    say("Sent.")
    return 0


def cmd_explain(cfg: config.Config, args) -> int:
    path = Path(args.file)
    if not path.is_file():
        say(f"File not found: {path}")
        return 1
    text = path.read_text(encoding="utf-8", errors="replace")
    ctx = None
    if args.log:
        ctx = logscan.find_context(remote._read_lines(Path(args.log)), path.name, Path(args.log).name)
        if ctx is None:
            say("(the log does not mention this crash report; going on without log lines)")
    instance = args.instance or path.parent.name
    facts = facts_mod.build(crashreport.parse(text, path.name), ctx, instance, cfg.display(instance),
                            report_lines=text.splitlines())
    say(f"{facts.title}: {facts_mod.KIND_LABELS.get(facts.kind, facts.kind)} at {facts.time.replace('T', ' ')}")
    say(f"Facts:  {facts_mod.plain_summary(facts)}")
    if facts.stack_mods:
        say("        on the stack: " + ", ".join(f"{s['id']} ({s['evidence']})" for s in facts.stack_mods[:5]))
    for fm in facts.failed_mods[:5]:
        say(f"        failed mod: {fm['id']} {fm['needs'] or fm['missing_class'] or fm['failure']}")
    if facts.ai_notes:
        say(f"        WARNING: the file has text written to AI tools: {facts.ai_notes[0][:100]}")
    exp = None
    if not args.facts_only:
        store = Store(cfg.state_path)  # so the daily limit and the API spend are counted
        try:
            explainer = make_explainer(cfg, store)
            exp = explainer.explain(facts)
        finally:
            store.close()
        for error in explainer.last_errors:
            say(f"        ({error})")
        if exp is None:
            say("No model answered: the alert would carry the facts alone.")
        else:
            say(f"\nExplained by {exp.source}:")
            say(f"  {exp.summary}")
            for i, s in enumerate(exp.suspects, 1):
                say(f"  {i}. {s['name']} ({s['kind']}, {s['confidence']}): {s['why']}")
            for step in exp.try_next:
                say(f"  - {step}")
    if args.send:
        discord = make_discord(cfg)
        if discord is None:
            say("No webhook is set, so nothing was sent.")
            return 1
        facts.display = f"{facts.display} (TEST)"
        view = notify.View(facts=facts, explanation=exp, status="unknown")
        discord.send(notify.build_payload(view), fallback=notify.plain_payload(view))
        say("\nSent to Discord as a test.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m logsentinel", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--home", help="data folder (default: %%USERPROFILE%%\\.log-sentinel)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("once", help="one check, then exit")
    sub.add_parser("watch", help="keep checking")
    status = sub.add_parser("status", help="what is set up and what happened lately")
    status.add_argument("--quick", action="store_true", help="skip the Claude and local model checks")
    status.add_argument("--last", type=int, default=5, help="how many incidents to list")
    sub.add_parser("set-webhook", help="store the Discord webhook address")
    sub.add_parser("setup-api", help="install what the Claude API path needs")
    sub.add_parser("set-api-key", help="store an Anthropic API key (spends the plan's API credit)")
    sub.add_parser("remove-api-key", help="forget the stored API key")
    test = sub.add_parser("test-message", help="send a test message to Discord")
    test.add_argument("--sample", action="store_true", help="send a full sample crash message")
    exp = sub.add_parser("explain", help="explain one crash report file")
    exp.add_argument("file")
    exp.add_argument("--log", help="the server log that goes with it (latest.log or a .log.gz)")
    exp.add_argument("--instance", help="instance name (default: the folder the file is in)")
    exp.add_argument("--facts-only", action="store_true", help="do not ask a model")
    exp.add_argument("--send", action="store_true", help="also send the result to Discord as a test")
    args = parser.parse_args(argv)
    try:
        cfg = config.load(Path(args.home) if args.home else None)
    except (ValueError, OSError) as exc:
        say(f"Cannot read the settings: {exc}")
        return 1
    commands = {"once": cmd_once, "watch": cmd_watch, "status": cmd_status, "set-webhook": cmd_set_webhook,
                "setup-api": cmd_setup_api, "set-api-key": cmd_set_api_key,
                "remove-api-key": cmd_remove_api_key,
                "test-message": cmd_test_message, "explain": cmd_explain}
    return commands[args.command](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
