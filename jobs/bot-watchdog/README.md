# Bot watchdog

Every 5 minutes, checks that one agent's bot service has a running process, and starts it if not.
It is the service-revive part of upstream's `jobs/resource-watchdog`, and nothing else: no memory,
browser, temp-file or stalled-session checks, and no model calls.

## What one tick does

1. `launchctl print system/<label>` for the agent's bot daemon (`com.cargochief.<agent>`).
2. **Running (has a `pid`)**: nothing, and any open incident is closed.
3. **No PID**: `launchctl kickstart system/<label>` (never `-k`, so it can't signal a running
   process), then re-checks for up to 20 s. At most 6 kickstarts per local day; the count is saved
   before each kickstart.
4. **Alerts**: when a kickstart doesn't bring the service back, when the daily cap is reached, or
   when the label isn't loaded in launchd at all, it runs the privacy-safe status command once per
   incident, as the agent:
   `~agent/.local/share/cargo-chief/home-base-venv/bin/python <root>/claude-home-base/bot.py --request-reboot-status`.
   A new incident won't alert within an hour of the last alert. Every alert is also appended to an
   escalation file, marked `status posted` or `STATUS NOT POSTED`.
5. If `launchctl` itself fails or times out, the tick does nothing, including on the re-check
   after a kickstart. After 3 such ticks in a row it alerts once, because a watchdog that can't see
   the service can't protect it.

It kills nothing. A non-blocking `flock` skips a tick while the previous one still runs, every
subprocess has a timeout, and the whole tick is abandoned after 150 s, with a line in the
escalation file (the worst case without a hang is about 95 s).

### Does the alert work while the bot is down?

Usually. `--request-reboot-status` is a standalone CLI mode of `bot.py`: it loads the agent's
`home-base.env`, posts one fixed message to `AGENT_STATUS_CHANNEL_ID` through the Slack Web API, and
exits. It doesn't need the running server. It does import `bot.py`, so if the bot is down **because**
`bot.py` can't start (bad env file, broken code, missing `AGENT_STATUS_CHANNEL_ID`), the alert fails
for the same reason. That's why every alert also lands in the escalation file.

## Why it runs as root

The agents' bots are LaunchDaemons in the **system** domain (`/Library/LaunchDaemons/com.cargochief.<agent>.plist`),
and the agent accounts aren't administrators. Only root can kickstart a system-domain service, so
this job is a root LaunchDaemon, one per agent. Two rules follow from that:

- **Root runs a root-owned copy**, `/usr/local/libexec/cargo-chief/bot_watchdog.py`, with
  `/usr/bin/python3 -I` and only the standard library. Never point the plist at the agent's
  checkout: the agent can write that file, so root running it would hand the agent root.
- **The alert runs as the agent**, with the agent's uid, gid, no supplementary groups, and `HOME`
  set to the agent's home. Its working directory is the agent's home from the account database,
  never `--root`: the child changes directory before it drops privileges. Root never checks or
  opens a path inside the agent's home, so a symlink there gets root nothing.
- **Install from GitHub, never from the agent's checkout.** The agent can write every file under
  its own home, so copying `bot_watchdog.py` or the plist template from there would let it choose
  what root runs. The install below fetches both at the merged commit with the operator's own
  `gh`.

`WorkingDirectory` is `/`, unlike the other jobs: this one never runs `claude`, so the
home-directory rule in `jobs/README.md` doesn't apply.

## Files

| File | Purpose |
|------|---------|
| `bot_watchdog.py` | The tick. Standard library only; runs on macOS's `/usr/bin/python3` (3.9) |
| `com.cargo-chief.bot-watchdog.daemon.plist` | LaunchDaemon template, every 300 s |

State and logs, all root-only:

| Path | What |
|------|------|
| `/var/db/cargo-chief/bot-watchdog/<agent>/state.json` | Today's kickstart count and the open incident (written atomically) |
| `/var/log/cargo-chief/bot-watchdog.<agent>.log` | Tick log, rotated at 256 KiB with one predecessor kept |
| `/var/log/cargo-chief/bot-watchdog.<agent>.escalation.log` | One line per alert |
| `/var/log/cargo-chief/bot-watchdog.<agent>.launchd.log` | launchd's stdout/stderr; empty unless the script crashes |

## Install (once per agent, from an administrator account)

Run this from the operator's terminal, signed in to `gh` as the operator. Paste the whole block:
the subshell's `set -e` stops at the first failed step, so a bad fetch, a leftover placeholder or a
plist that doesn't lint installs nothing. Set `SHA` to the merge commit that is on `main`.

```bash
(
set -euo pipefail
AGENT=ned                  # then lisa
SHA=FULL_40_CHAR_MERGE_SHA   # the merge commit on main
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "set SHA to the full merge commit"; exit 1; }
ROOT=/Users/$AGENT/Code/cargo_chief
LABEL=com.cargochief.$AGENT
LIBEXEC=/usr/local/libexec/cargo-chief
sudo test -f /Library/LaunchDaemons/$LABEL.plist   # the bot daemon must exist

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
for f in bot_watchdog.py com.cargo-chief.bot-watchdog.daemon.plist; do
  gh api -H "Accept: application/vnd.github.raw" \
    "repos/Cargo-Chief/claude-home-base/contents/jobs/bot-watchdog/$f?ref=$SHA" > "$TMP/$f"
done
/usr/bin/python3 -m py_compile "$TMP/bot_watchdog.py"

# Root-owned copy, shared by both agents.
sudo install -d -o root -g wheel -m 755 "$LIBEXEC"
sudo install -o root -g wheel -m 755 "$TMP/bot_watchdog.py" "$LIBEXEC/bot_watchdog.py"
sudo install -d -o root -g wheel -m 700 /var/log/cargo-chief /var/db/cargo-chief

# Dry run: expect "dry run outcome for system/com.cargochief.<agent>: running".
sudo /usr/bin/python3 -I "$LIBEXEC/bot_watchdog.py" --agent "$AGENT" --label "$LABEL" --root "$ROOT" --dry-run

sed -e "s|YOUR_AGENT|$AGENT|g" -e "s|BOT_LABEL_PLACEHOLDER|$LABEL|g" -e "s|CARGO_CHIEF_ROOT_PLACEHOLDER|$ROOT|g" \
  "$TMP/com.cargo-chief.bot-watchdog.daemon.plist" > "$TMP/rendered.plist"
if grep -q "PLACEHOLDER\|YOUR_" "$TMP/rendered.plist"; then echo "unrendered placeholder"; exit 1; fi
plutil -lint "$TMP/rendered.plist"
sudo install -o root -g wheel -m 644 "$TMP/rendered.plist" /Library/LaunchDaemons/com.cargo-chief.bot-watchdog.$AGENT.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/com.cargo-chief.bot-watchdog.$AGENT.plist
sudo launchctl print system/com.cargo-chief.bot-watchdog.$AGENT | grep -E "state =|runs =|last exit"
)
```

The dry run doesn't kickstart, alert or write `state.json`. It does create the state and log
directories, `tick.lock` and the log file.

The first tick runs 5 minutes after loading. After it, `runs = 1` and `last exit code = 0`, and the
log has no `ERROR` lines:

```bash
sudo tail /var/log/cargo-chief/bot-watchdog.<agent>.log
```

### Operating it

- **Stopping the bot on purpose**: boot out the watchdog first
  (`sudo launchctl bootout system/com.cargo-chief.bot-watchdog.$AGENT`), or it will kickstart a
  stopped bot, or alert once that the label isn't loaded.
- **After an alert**: read the escalation file, fix the cause, and check the bot with
  `sudo launchctl print system/$LABEL`. Once the bot is running again the next tick closes the
  incident. To allow more kickstarts today, delete `state.json`.
- **Updating**: re-run the fetch and the `sudo install` of `bot_watchdog.py` from the block above
  with the new `SHA`. The next tick uses it.
- **Removing**: `sudo launchctl bootout system/com.cargo-chief.bot-watchdog.$AGENT`, then delete
  the plist, `/var/db/cargo-chief/bot-watchdog/$AGENT` and its logs.

Change the cap, cooldown or recheck window by adding `--max-kickstarts`, `--alert-cooldown` or
`--recheck-seconds` to the plist's arguments.
