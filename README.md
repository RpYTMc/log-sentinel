# Log Sentinel

Watches Minecraft servers on another machine for crashes, works out the likely
cause and sends one Discord message per crash.

It was written for AMP instances that run on a laptop at home, watched from a
desktop PC over a read-only SSH login. That is why the docs and the code call the
server machine "the laptop".

It never fixes anything. It only reads: no restarts, no mod removal, no writes to
the server. See [SPEC.md](SPEC.md) for the design.

## What it does

1. **Finds the crash (code only).** Every minute it lists the crash reports and log
   sizes of each instance over the read-only SSH login `amp-laptop`. A new crash
   report, a watchdog hang or a "Failed to initialize server" becomes an incident.
   The facts are pulled out by code: instance, time, exception, failed mods, mod
   ids on the stack, the last log lines before the crash.
2. **Explains it.** The facts and a trimmed excerpt go to Claude Sonnet with no
   tools. Three ways are tried in order: the Claude API paid from an API key (this
   spends the monthly API credit of the plan, see below), then `claude -p` on the
   plan login, then the local Ollama model. If none answers, the message carries
   the facts alone. Log text is treated as data: lines written to AI tools are cut
   out and flagged, and the answer is checked against the facts before it is shown.
3. **Tells you.** One Discord message per crash. A crash loop is one message that
   is updated. The message is edited when the server is back up, and a second
   short message follows if it is still down after 6 minutes.

Night rule (23:00 to 07:00): if the server restarted by itself you get one silent
message; if it did not, you get a normal loud one.

## Files it reads on the laptop

Only these, under `C:\AMPDatastore\Instances\<instance>\Minecraft\`:

- `crash-reports\crash-*.txt`
- `logs\latest.log`
- `logs\*.log.gz`

Nothing else can be asked for: file names are checked against fixed patterns in
[logsentinel/paths.py](logsentinel/paths.py), and the only remote commands are a
directory listing and `findstr` ([logsentinel/remote.py](logsentinel/remote.py)).

## Set up

Python 3.12. The watcher needs no extra packages.

0. The server machine: Log Sentinel reaches it as an SSH host alias from
   `~/.ssh/config` (`amp-laptop` unless you set `host`), with a key and no
   password prompt. Give that login read access only.
1. Settings: copy [config.example.toml](config.example.toml) to
   `%USERPROFILE%\.log-sentinel\config.toml` and edit it.
2. Discord: create a webhook in the channel (Channel settings, Integrations,
   Webhooks, New Webhook, Copy Webhook URL), then run this and paste the address
   when asked. It is not shown, a test message is sent, and it is saved in
   `%USERPROFILE%\.log-sentinel\webhook.env`, outside this folder.

   ```powershell
   python -m logsentinel set-webhook
   ```

3. Claude (optional but better explanations): log in once.

   ```powershell
   claude auth login
   ```

4. Start it at every logon (hidden, about 34 MB of memory):

   ```powershell
   .\tools\install-task.ps1
   ```

5. The plan's API credit (optional): see the next section.

## Spending the plan's API credit

Max, Ultra and Team plans include a monthly credit for the Claude API. It pays for
API requests made with an API key. It does not pay for Claude Code, so `claude -p`
never spends it, with or without a key. To have the explanations paid from it:

1. Claim the credit once, in a web browser: claude.ai, Settings, Billing, API
   credits, and link a Console organisation. A plan links to one organisation and
   only support can change it later.
2. In that organisation (platform.claude.com) create an API key for Log Sentinel
   alone. A workspace of its own with a spend limit keeps it apart from other uses.
3. Install the API helper. This makes `%USERPROFILE%\.log-sentinel\api-env` and
   installs Anthropic's `anthropic` package there, apart from the system Python:

   ```powershell
   python -m logsentinel setup-api
   ```

4. Store the key. It is typed hidden, checked with one tiny request and kept in
   Windows Credential Manager (`LogSentinel/anthropic-api-key`):

   ```powershell
   python -m logsentinel set-api-key
   ```

What it does with the key:

- The key is read when a crash needs explaining and handed to one short helper
  process ([logsentinel/apicall.py](logsentinel/apicall.py)). It is in no file, no
  setting, no log line and no environment variable of your user. A global
  `ANTHROPIC_API_KEY` would make Claude Code itself bill the Console organisation.
- The request has no tools. A request the model's safety checks decline is run
  again by Anthropic on the model they recommend for it (`fallbacks`).
- `api_monthly_limit_usd` (25 by default) stops the API path for the month once
  it has cost about that much; `claude_daily_limit` caps the calls per day. The
  cost is worked out from the tokens of each answer. The bill itself is on the
  Billing page of the Console.
- No key, no credit left, limit reached, key refused, API down: the next way in
  the order is used, so an alert never waits on this.

## Commands

Run them in this folder.

| Command | What it does |
|---|---|
| `python -m logsentinel status` | What is set up, whether the watcher runs, the last incidents |
| `python -m logsentinel once` | One check, then exit (not while the watcher runs) |
| `python -m logsentinel watch` | The watcher itself, in the foreground |
| `python -m logsentinel set-webhook` | Store the Discord webhook address |
| `python -m logsentinel setup-api` | Install Anthropic's package for the API path |
| `python -m logsentinel set-api-key` | Store the API key (typed hidden) |
| `python -m logsentinel remove-api-key` | Forget the API key |
| `python -m logsentinel test-message --sample` | Send a sample crash message to Discord |
| `python -m logsentinel explain FILE --log LOGFILE` | Explain a crash report file you have locally |
| `Stop-ScheduledTask -TaskName "Log Sentinel"; Start-ScheduledTask -TaskName "Log Sentinel"` | Restart the watcher, for example after an update (the new one waits up to 30 s for the old one to stop) |
| `.\tools\uninstall-task.ps1` | Stop the watcher and remove its task |

## Where things are

| What | Where |
|---|---|
| Settings | `%USERPROFILE%\.log-sentinel\config.toml` |
| Webhook address | `%USERPROFILE%\.log-sentinel\webhook.env` (or the variable `LOGSENTINEL_WEBHOOK_URL`) |
| API key | Windows Credential Manager, entry `LogSentinel/anthropic-api-key` |
| API helper (Python with the `anthropic` package) | `%USERPROFILE%\.log-sentinel\api-env` |
| What was seen and sent, calls and API cost | `%USERPROFILE%\.log-sentinel\state.db` |
| Its own log | `%USERPROFILE%\.log-sentinel\sentinel.log` |
| Events for other programs | `%USERPROFILE%\.log-sentinel\events.jsonl` |

Set `LOGSENTINEL_HOME` to use another folder.

## Hook for other programs

Every event (`crash`, `recovered`, `down`) is appended to `events.jsonl` as one
JSON object per line. The `speech` field is a short sentence made to be spoken,
`quiet_hours` says whether it happened at night. To have a program called
directly, set `on_incident` in `config.toml`: it is run without a shell and gets
the same JSON on standard input.

## Tests

```powershell
python -m unittest discover -s tests
```

The fixtures in `tests/fixtures` are 60 real crash reports and 17 real logs from
a private server. Player names, player UUIDs and IP addresses in them were
replaced with stand-ins.

## Not in this version

- More than one server machine.
- Watching a dev server for the exceptions of one mod.
- Speaking the alerts: the hook is there, nothing listens to it yet.

## License

MIT, see [LICENSE](LICENSE).
