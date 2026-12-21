# Daily status

Each weekday at 6:00 AM local time, this job posts the agent's status to a team channel:
- what it did on the previous working day (Monday's post covers Friday to Sunday);
- what it finished: tickets that reached Testing or later, and deploys and merged PRs for work
  with no ticket or a ticket at Testing or later. A merged PR whose ticket is still To Do or In
  Progress is not finished; it is listed as working on (when its thread is active) and blocked
  (when it waits), and as open but idle when neither holds;
- what it is working on now: only work whose Slack thread ran a turn in the last 24 hours
  (`ACTIVE_WINDOW_SECONDS`);
- what is open but idle, with the date it was last worked;
- the overall status of each epic its named tickets belong to: the epic's own status and how many
  of its child tickets sit in each status (left out when no ticket has an epic parent);
- what is blocked, including work waiting on a person's answer or test;
- what is waiting on the operator, with the operator @-mentioned; these items also appear under
  blocked. Each drafted section lists at most 10 items: blocked leaves out operator items first,
  then the least recently worked, and waiting on the operator keeps its 10 most recently worked.
  Blocked items the harness adds (step 4) sit outside that limit: at most 10 more, then one
  "more blocked threads" line.

## How it works

1. `daily-status.sh` runs as the agent's own principal, from the agent's home-base clone. It works
   out the window and creates `work/daily-status/<date>/`.
   It writes `threads.json` (`daily_status.py threads`), which lists the agent's live Slack thread
   workspaces with their permalinks, bundles, `TASK.md` status lines, `blocked` flag and transcript
   directories. Transcripts carry no thread ID, so this is how blocked and waiting items get a link
   to their thread. The renderer marks any such item that has no thread link.

   Threads come from the job's workspace root and every root a room in `model-config.json`
   configures (an unreadable config scans the job's root only). The roots come from
   `cargo_chief_safety.agent_thread_roots`, which the bot's own thread listing also uses. A thread
   found under several roots is listed once: the newest state's fields, `blocked` if any copy is,
   and every copy's transcript directories, the newest's first. Each thread's `state.json` keeps
   `bundles`, the last 10 bundles it was bound to: a release keeps them, binding a bundle drops it
   from this agent's own other threads' lists (not another agent's), and a handoff moves it off the
   source's. So a thread whose bundle was released, torn down or rebound mid-session still lists
   that bundle's transcript directory, and still has the bundle's `TASK.md` read while it exists. A
   bundle any thread under that root now holds, another agent's included, is left to that thread.
   Known limit: a bundle another agent later binds, parks and releases stays in this agent's old
   thread's list, so its `TASK.md` can still mark that thread blocked; agents normally run on
   separate roots. State files are read with no-follow, non-blocking opens (a symlink or FIFO is
   skipped) and rewritten atomically through a temporary file. Transcripts of Codex fallback turns
   live under Codex's own home and are not listed.
2. **Author pass.** `claude -p` gathers facts from records:
   - GitHub, through the App wrapper;
   - Jira, through `jira_service.py`, including the parent epic of each ticket and all of that
     epic's children. Every pass runs with `CARGO_CHIEF_JIRA_READ_ONLY` set, so the wrapper
     refuses writes. The job will not start when the wrapper's source lacks that switch (a marker
     check, not a test of the refusal). The pass still has Bash, so this guards the wrapper, not
     the shell;
   - the agent's bundle `TASK.md` files;
   - the agent's own transcripts, used only to find blocked or waiting items.

   It writes `draft.json` (`daily-status/v3`): seven sections of one-line items, each with at most
   three links.
3. **Review pass.** A second `claude -p` checks the draft against the rules for a public channel. It
   writes `review.json` with the draft's SHA-256, which the script computes and passes in.
   If it withholds the draft, a revision pass (`status-revise-prompt.md`) rewrites or drops only
   the items its reasons name, and a fresh review checks the new draft. That happens once: a second
   withhold stands. The first verdict is kept as `review-1.json`.
4. **Post.** `bot.py --post-daily-status <run dir>` posts exactly one message:
   - the rendered status, when the draft validates and the verdict is `clear` for that exact hash;
   - otherwise a fixed withheld notice, or a fixed unavailable notice when there is no draft.

   Before rendering, it re-reads thread activity itself, never from `threads.json`, which a model
   pass can write. A turn is a Claude `INTERACTION` or Codex `FALLBACK_INTERACTION` line in the
   harness audit log (rotated copies included). Bundle and stop bookkeeping also touches a thread's
   `state.json`, so that file does not count. A "Working on now" item stays there only if it links
   a thread with a turn in the window; any other item moves to "Open, idle" with the date of its
   thread's last turn, "no recent turn", or "no thread linked". If activity cannot be read, the
   post still goes out with the draft's own sorting, and the reason goes to the job log.

   The harness also adds a fixed "Blocked" item, linking the thread, for every blocked or parked
   thread that no Blocked or Waiting on item links. Blocked or parked means a `TASK.md` of the
   thread (its current bundle's, a bundle in its history, or the thread workspace's own) has any
   `Status: blocked`, `Status: parked` or `Disposition: parked` line anywhere in its first 1 MiB, or
   the docs plan the thread last parked on (`parked_plan` in `state.json`, set when the harness
   consumes a docs-plan parking record, cleared by a later `TASK.md` one, and moved with the bundle
   on a handoff) still has `readiness: paused`. The plan path follows the parking validator's rule
   and the same frontmatter check (`plan_frontmatter_paused`). The plan is read from its docs
   worktree, or from the same path in the shared `docs` clone once that worktree is gone. Every read opens without following a symlink below the
   root's `worktrees` or `docs`, refuses anything but a regular file (a FIFO never hangs the job),
   and stops at 1 MiB: `TASK.md` is read up to 1 MiB, and a plan over 1 MiB is not read at all, so
   it counts as not paused (the parking check refuses such a plan too). It adds at most 10, then one line counting the rest. A DM thread is listed
   without a link. Only this agent's own threads are scanned, under the roots above. Nothing from
   `TASK.md` or the plan itself reaches the post.

   It writes a `posted` marker, so a launchd re-fire does not post twice.

Claude never posts to Slack. The harness renders every heading, mention and link. Links must be a
Cargo-Chief PR, a CN ticket or a Slack thread permalink. Item text is escaped, so it cannot mention
anyone or broadcast. A thread session that runs `--post-daily-status` is refused.

## Configuration

Add both keys to the bot's secret env file (`~/.config/cargo-chief/home-base.env`), and invite the
app to the channel:

```bash
TEAM_STATUS_CHANNEL_ID=C...        # the status channel's ID
TEAM_STATUS_MENTION_USER_ID=U...   # who "waiting on" items mention
```

## Install (headless service principal)

Render `com.cargo-chief.daily-status.daemon.plist` by replacing:
- `YOUR_USERNAME` (it is also in the label, so each agent gets its own job);
- `YOUR_GROUP`;
- `CARGO_CHIEF_ROOT_PLACEHOLDER`.

Then install it as a root-owned LaunchDaemon, as the diary job does:

```bash
plutil -lint /path/to/rendered.plist
sudo install -o root -g wheel -m 644 /path/to/rendered.plist \
  /Library/LaunchDaemons/com.cargo-chief.daily-status.<user>.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/com.cargo-chief.daily-status.<user>.plist
```

Preflight, as the agent: `jobs/daily-status/daily-status.sh --dry-run` prints `STATUS_DRY_RUN_OK`
with the window it would cover. It checks the files, tools, harness credential and the Jira wrapper's read-only switch without
running a model or posting. A failed read-only check also writes a `PREFLIGHT FAILED` line to the log.

For a live run, use `sudo launchctl kickstart system/com.cargo-chief.daily-status.<user>`. It posts
today's status, unless a status for today was already posted. The log is
`~/.local/state/cargo-chief/home-base/logs/daily-status.log` (mode 0600), beside the service logs,
so the operator account that reads those reads it too. It records process status and, for a failed
model pass, the last line of that pass's output, which is normally the CLI's error. Each pass's full
output is in the run directory (`author.out`, `review.out`). When a pass stopped on a Claude usage
limit, the post says so instead of the generic unavailable line. The job runs on Claude only; it
has no Codex fallback.
