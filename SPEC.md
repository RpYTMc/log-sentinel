# Log Sentinel: spec v1

Watches the Minecraft servers on the laptop for crashes, works out the
likely cause and sends one Discord message. It only reads. It never restarts a
server, never touches a mod and never writes to the laptop.

## Pipeline

1. **Collect** (read-only SSH: the host alias from `config.toml`, a login that can only read).
   One listing per check: for every instance folder that has a `Minecraft`
   folder, the names and sizes in `crash-reports` and `logs`. Then it fetches
   only new crash reports and the new bytes of `logs\latest.log` (or the log
   that was just rotated to `.log.gz`). Paths are checked in code against an
   allowlist; nothing else is ever requested:
   - `C:\AMPDatastore\Instances\<name>\Minecraft\crash-reports\crash-*.txt`
   - `C:\AMPDatastore\Instances\<name>\Minecraft\logs\latest.log`
   - `C:\AMPDatastore\Instances\<name>\Minecraft\logs\*.log.gz`

2. **Detect** (code only).
   - a new crash report file
   - log lines: watchdog (`A single server tick took N seconds`),
     `Failed to initialize server`, `Mod Loading has failed`,
     `This crash report has been saved to` (links a log to its report)
   - a log signal with no crash report still becomes an incident

3. **Facts** (code only): instance, time, kind (crash, watchdog hang, startup
   failure, mod loading error), exception and message, loader, Minecraft and
   Java version, heap, players online, suspected mods (the report's own
   `Suspected Mods`, `-- MOD x --` failure sections, mod ids in the stack
   matched against the report's mod list), top stack frames, last log lines
   before the crash, and for a hang: when the tick froze and what the server
   thread was doing. Plus a signature used for grouping.

4. **Explain**: facts plus a trimmed excerpt go to Claude Sonnet with no
   tools. It returns one line on what happened, ranked suspects and what a
   human should try.
   - Order: Claude through the API (`api`), Claude through `claude -p --model
     sonnet` on the plan login (`claude`), local Ollama, then the facts alone.
     The message says which one wrote the explanation.
   - `api` exists to spend the monthly API credit of the plan. That credit pays
     for the Claude API and not for Claude Code, so this path does not use the
     `claude` command: one request (`claude-sonnet-5-5`, effort medium, answer
     shape fixed by the API, server-side fallback for declined requests) is made
     through Anthropic's Python SDK by `apicall.py` in a short process of its
     own. The SDK lives in a private environment in the data folder, so the
     watcher stays standard library only. The API key is in Windows Credential
     Manager and goes into the environment of that one process only. Without a
     key the path is passed over. It has its own daily call limit and a monthly
     cost limit; no credit, a refused key, the limit or any error moves on to
     the next in the order.
   - Log text is untrusted. Only structured lines are sent (exception, stack
     frames, key/value details, timestamped log lines); free-text comment
     lines are never sent. The model gets no tools. Its answer must match a
     JSON shape and is checked in code: a suspect mod must exist in the
     report's mod list, text is cut to length, links and mentions are removed.
     The facts from step 3 are always shown next to the explanation, so a
     misled model cannot hide them.

5. **Notify**: one Discord webhook message per incident. Same instance and
   same signature within 15 minutes is one incident: the first crash is sent at
   once, repeats edit that message (count and last time) instead of posting
   again. The webhook address is read from a file outside the repo.

   After a crash the watcher checks whether the server came back up (a "Done"
   line after the crash, also when the log has rolled over at midnight since).
   The message is edited with the result. No restart after 6 minutes, or a
   crash loop that has gone on for 6 minutes, counts as "not back up" and gets
   one more short message. At night (23:00 to 07:00) nothing is sent until the
   result is known: back up by itself means one silent message, not back up
   means one normal message. If the laptop cannot be reached for 30 minutes,
   one notice says so, and one more when it is back.

6. **Hook for other programs**: every incident is appended to `events.jsonl` with a
   `speech` field (one sentence ready to be spoken), and an optional
   `on_incident` command from the config is run with the incident as JSON on
   stdin.

7. **State**: SQLite outside the repo: seen crash reports, log positions,
   incidents, Discord message ids. The first run only records what exists; it
   sends nothing for old crashes.

## Layout

- Code: package `logsentinel`, Python 3.11+,
  standard library only.
- Data, outside the repo: `%USERPROFILE%\.log-sentinel\` (`config.toml`,
  `webhook.env`, `state.db`, `events.jsonl`, `sentinel.log`).
- Tests: `python -m unittest discover -s tests`, against the 60 real crash
  reports copied from the laptop on 2026-12-18 (`tests/fixtures`).

## Commands

`python -m logsentinel <command>`

- `once`: one check
- `watch`: check every 60 s until stopped
- `status`: what is watched, last check, last incidents, which explainer works
- `set-webhook`: asks for the Discord webhook address (hidden), tests it, saves it
- `setup-api`: makes the private environment and installs the `anthropic` package
- `set-api-key`: asks for the API key (hidden), checks it with one tiny request,
  stores it in Credential Manager; `remove-api-key` forgets it
- `test-message`: sends a sample alert
- `explain FILE [--log FILE]`: run steps 2 to 4 on a local crash report and
  print the message, sending nothing

## Out of scope

A second server machine, any fix or restart, the AMP API, Factorio.

## Private data

The fixtures are real: they hold player names, coordinates and paths. Do not
publish this repo without scrubbing them.
