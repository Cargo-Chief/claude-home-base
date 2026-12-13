#!/usr/bin/env bash
# Daily Diary — runs nightly via launchd (e.g. 3:30 AM).
# Analyzes the day's conversations and writes an introspective diary entry.
#
# Setup: replace the placeholders in diary-prompt.md, copy this script to
# ~/scripts/daily-diary.sh, and schedule com.claude.daily-diary.plist.

export HOME="/Users/YOUR_USERNAME"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

set -uo pipefail
umask 077

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
    DRY_RUN=true
elif [[ $# -ne 0 ]]; then
    echo "usage: $0 [--dry-run]" >&2
    exit 2
fi

DATE=$(date +%Y-%m-%d)
WORKSPACE_ROOT="${CARGO_CHIEF_ROOT:?CARGO_CHIEF_ROOT must be set for the governed diary session}"
IDENTITY_DIR="${CARGO_CHIEF_IDENTITY_DIR:-$HOME/.local/share/cargo-chief/identity}"
CANONICAL_IDENTITY_DIR="$HOME/.local/share/cargo-chief/identity"

if [[ "$IDENTITY_DIR" != "$CANONICAL_IDENTITY_DIR" ]]; then
	echo "CARGO_CHIEF_IDENTITY_DIR must equal $CANONICAL_IDENTITY_DIR" >&2
	exit 2
fi
HOME_BASE_DIR="${CARGO_CHIEF_HOME_BASE_DIR:-$WORKSPACE_ROOT/claude-home-base}"
DIARY_DIR="$IDENTITY_DIR/diary"
DIARY_FILE="$DIARY_DIR/$DATE.md"
AUTHOR_PROMPT_FILE="$HOME/scripts/diary-prompt.md"
REVIEW_PROMPT_FILE="$HOME/scripts/diary-review-prompt.md"
LOG_FILE="$HOME/scripts/diary-cron.log"
TIMEOUT="${DIARY_TIMEOUT_SECONDS:-2700}"  # 45 minutes — kill the run if it hangs
KILL_GRACE="${DIARY_KILL_GRACE_SECONDS:-30}"  # seconds between TERM and KILL
SAMPLE_SECONDS="${DIARY_SAMPLE_SECONDS:-3}"  # stack sample before a timeout kill; 0 skips it
if [[ ! "$TIMEOUT" =~ ^[1-9][0-9]*$ || ! "$KILL_GRACE" =~ ^[1-9][0-9]*$ ]]; then
    echo "DIARY_TIMEOUT_SECONDS and DIARY_KILL_GRACE_SECONDS must be positive integers" >&2
    exit 2
fi
if [[ ! "$SAMPLE_SECONDS" =~ ^(0|[1-9][0-9]?)$ ]] || (( SAMPLE_SECONDS > 30 )); then
    echo "DIARY_SAMPLE_SECONDS must be an integer from 0 to 30" >&2
    exit 2
fi
PIPELINE="$HOME_BASE_DIR/diary_pipeline.py"
# claude runs with the bot's token: launchd does not start this job with it, and the fallback login expires
HOME_BASE_PYTHON="$HOME/.local/share/cargo-chief/home-base-venv/bin/python"
CREDENTIAL_WRAPPER="$HOME_BASE_DIR/with_harness_credential.py"

for required in "$AUTHOR_PROMPT_FILE" "$REVIEW_PROMPT_FILE" "$PIPELINE" "$CREDENTIAL_WRAPPER"; do
    if [[ ! -r "$required" ]]; then
        echo "Diary pipeline file is missing or unreadable: $required" >&2
        exit 2
    fi
done
if [[ ! -x "$HOME_BASE_DIR/search/agent_identity_search.sh" ]]; then
    echo "Identity search wrapper is missing or not executable" >&2
    exit 2
fi
if ! python3 "$HOME_BASE_DIR/agent_identity.py" --root "$IDENTITY_DIR" check >/dev/null; then
    echo "Identity store validation failed" >&2
    exit 2
fi
if ! command -v claude >/dev/null; then
    echo "Claude CLI is unavailable" >&2
    exit 2
fi
if [[ ! -x "$HOME_BASE_PYTHON" ]]; then
    echo "Home-base Python is missing: $HOME_BASE_PYTHON" >&2
    exit 2
fi
credential_available() {
    "$HOME_BASE_PYTHON" "$CREDENTIAL_WRAPPER" --check
}

if $DRY_RUN; then
    if ! credential_available; then
        echo "Harness credential is unavailable; claude would fall back to an expiring login" >&2
        exit 2
    fi
    printf 'DIARY_DRY_RUN_OK date=%s target=%s\n' "$DATE" "$DIARY_FILE"
    exit 0
fi

touch "$LOG_FILE"
chmod 600 "$LOG_FILE"
if [[ $(wc -c < "$LOG_FILE") -gt 1048576 ]]; then
    mv "$LOG_FILE" "$LOG_FILE.1"
    : > "$LOG_FILE"
    chmod 600 "$LOG_FILE" "$LOG_FILE.1"
fi

# Idempotency guard: skip if today's diary already exists (e.g. re-fire, manual run)
if [ -f "$DIARY_FILE" ]; then
    echo "[$DATE] Diary already exists, skipping." >> "$LOG_FILE"
    exit 0
fi

if ! credential_available 2>> "$LOG_FILE"; then
    echo "[$DATE] ERROR: harness credential unavailable; refusing to run claude on a fallback login" >> "$LOG_FILE"
    exit 2
fi

echo "[$DATE] Starting diary generation..." >> "$LOG_FILE"

if ! STAGE_DIR=$(python3 "$PIPELINE" prepare --root "$IDENTITY_DIR" --date "$DATE"); then
    echo "[$DATE] ERROR: could not prepare quarantined diary candidates" >> "$LOG_FILE"
    exit 1
fi

still_running() {
    kill -0 "$1" 2>/dev/null
}

group_alive() {
    kill -0 -- "-$1" 2>/dev/null
}

# Samples the hung step's leader and up to four group members into a private file, in parallel and
# within a fixed wall clock, so a stuck sampler can never hold up the kill.
record_stacks() {
    local phase="$1" leader="$2" out p entry waited=0 samplers=()
    command -v sample >/dev/null 2>&1 || return 0
    (( SAMPLE_SECONDS > 0 )) || return 0
    out="$HOME/scripts/diary-stacks-$DATE-${phase// /-}.txt"
    : > "$out"
    for p in $(printf '%s\n' "$leader" $(pgrep -g "$leader" 2>/dev/null) | awk '!seen[$0]++' | head -n 5); do
        sample "$p" "$SAMPLE_SECONDS" -file "$out.$p" >/dev/null 2>&1 &
        samplers+=("$!:$p")
    done
    while (( waited < SAMPLE_SECONDS + 20 )); do
        local busy=0
        for entry in "${samplers[@]}"; do
            still_running "${entry%%:*}" && busy=1
        done
        (( busy )) || break
        sleep 1
        waited=$((waited + 1))
    done
    for entry in "${samplers[@]}"; do
        kill -KILL "${entry%%:*}" 2>/dev/null
        p="${entry##*:}"
        if [[ -s "$out.$p" ]]; then
            { echo "=== pid $p"; cat "$out.$p"; } >> "$out"
        else
            echo "=== pid $p: no sample captured" >> "$out"
        fi
        rm -f "$out.$p"
    done
    echo "[$DATE] TIMEOUT: $phase stack samples of ${#samplers[@]} process(es) written to $out" >> "$LOG_FILE"
}

# Runs in the background: TERM after TIMEOUT, KILL after KILL_GRACE, and logs what actually happened.
# run_guarded starts the step as its own process group, so signals to -pid reach every descendant.
timeout_watchdog() {
    local phase="$1"
    local pid="$2"
    local waited=0
    local sleeper=""
    trap 'kill "$sleeper" 2>/dev/null; exit 0' TERM
    sleep "$TIMEOUT" &
    sleeper=$!
    wait "$sleeper"
    # Past the deadline, finish escalating and logging even if run_guarded's cleanup signals us.
    trap '' TERM
    still_running "$pid" || exit 0
    record_stacks "$phase" "$pid"
    if ! still_running "$pid"; then
        echo "[$DATE] TIMEOUT: $phase finished on its own while it was being sampled" >> "$LOG_FILE"
        exit 0
    fi
    kill -TERM -- "-$pid" 2>/dev/null
    echo "[$DATE] TIMEOUT: $phase sent TERM after ${TIMEOUT}s" >> "$LOG_FILE"
    while (( waited < KILL_GRACE )) && still_running "$pid"; do
        sleep 1
        waited=$((waited + 1))
    done
    if ! still_running "$pid"; then
        echo "[$DATE] TIMEOUT: $phase exited after TERM" >> "$LOG_FILE"
    else
        kill -KILL -- "-$pid" 2>/dev/null
        waited=0
        while (( waited < 5 )) && still_running "$pid"; do
            sleep 1
            waited=$((waited + 1))
        done
        if still_running "$pid"; then
            echo "[$DATE] TIMEOUT: $phase still alive after KILL (pid $pid)" >> "$LOG_FILE"
            exit 0
        fi
        echo "[$DATE] TIMEOUT: $phase killed with KILL after ignoring TERM for ${KILL_GRACE}s" >> "$LOG_FILE"
    fi
    # Descendants can outlive the model; sweep its process group.
    if group_alive "$pid"; then
        kill -KILL -- "-$pid" 2>/dev/null
        sleep 1
        if group_alive "$pid"; then
            echo "[$DATE] TIMEOUT: $phase left processes alive in group $pid after KILL" >> "$LOG_FILE"
        else
            echo "[$DATE] TIMEOUT: $phase left processes behind; killed them with KILL" >> "$LOG_FILE"
        fi
    fi
}

# Runs one step (a function that execs its program) under the timeout watchdog.
run_guarded() {
    local phase="$1"
    shift
    # Job control gives the step and the watchdog each their own process group.
    set -m
    ("$@") &
    local step_pid=$!
    timeout_watchdog "$phase" "$step_pid" &
    local watchdog_pid=$!
    set +m
    wait "$step_pid" 2>/dev/null
    local step_status=$?
    kill "$watchdog_pid" 2>/dev/null
    wait "$watchdog_pid" 2>/dev/null
    # Catches a sleeper orphaned when the cancel beat the watchdog's trap.
    kill -TERM -- "-$watchdog_pid" 2>/dev/null
    if [[ $step_status -ne 0 ]]; then
        echo "[$DATE] ERROR: $phase exited with status $step_status" >> "$LOG_FILE"
        return "$step_status"
    fi
}

# exec so the watchdog's TERM reaches claude rather than an intermediate subshell
claude_step() {
    cd "$WORKSPACE_ROOT" && exec "$HOME_BASE_PYTHON" "$CREDENTIAL_WRAPPER" -- \
        claude -p --permission-mode auto "$1" \
        >/dev/null 2>> "$LOG_FILE"
}

run_model() {
    run_guarded "$1" claude_step "$2"
}

index_step() {
    CARGO_CHIEF_IDENTITY_DIR="$IDENTITY_DIR" exec "$HOME_BASE_DIR/search/agent_identity_search.sh" index \
        >> "$LOG_FILE" 2>&1
}

discard_candidates() {
    python3 "$PIPELINE" discard --root "$IDENTITY_DIR" --date "$DATE" >/dev/null 2>&1 || \
        echo "[$DATE] ERROR: failed to discard rejected candidates at $STAGE_DIR" >> "$LOG_FILE"
}

AUTHOR_PROMPT=$(sed -e "s/DATE_PLACEHOLDER/$DATE/g" \
    -e "s|IDENTITY_DIR_PLACEHOLDER|$IDENTITY_DIR|g" \
    -e "s|STAGE_DIR_PLACEHOLDER|$STAGE_DIR|g" "$AUTHOR_PROMPT_FILE")
if ! run_model "diary author" "$AUTHOR_PROMPT"; then
    discard_candidates
    exit 1
fi

REVIEW_PROMPT=$(sed -e "s/DATE_PLACEHOLDER/$DATE/g" \
    -e "s|IDENTITY_DIR_PLACEHOLDER|$IDENTITY_DIR|g" \
    -e "s|STAGE_DIR_PLACEHOLDER|$STAGE_DIR|g" "$REVIEW_PROMPT_FILE")
if ! run_model "diary reviewer" "$REVIEW_PROMPT"; then
    discard_candidates
    exit 1
fi

if ! python3 "$PIPELINE" promote --root "$IDENTITY_DIR" --date "$DATE" >/dev/null; then
    echo "[$DATE] ERROR: independent diary review did not produce a valid all-clear receipt" >> "$LOG_FILE"
    discard_candidates
    exit 1
fi

if ! run_guarded "private identity index" index_step; then
    echo "[$DATE] ERROR: private identity indexing failed" >> "$LOG_FILE"
    exit 1
fi

echo "[$DATE] Diary generation complete." >> "$LOG_FILE"
