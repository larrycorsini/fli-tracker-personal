#!/bin/bash
# Fli-Tracker daily flight search
# Runs at 6:00 AM via launchd (com.larry.fli-tracker.daily-search)
#
# Publish: after generate_flight_report.py, commits changed public/ report pages
# (index, heatmap, history, manifest) and pushes to remote `personal` branch `main`.
# Netlify is Git-linked and auto-deploys on push — no Netlify CLI required.
#
# Git push from launchd runs non-interactively. Ensure remote `personal` auth works
# without prompts: SSH URL + ssh-agent/deploy key, or HTTPS + osxkeychain helper.
# Check: git remote get-url personal
# Verify: GIT_TERMINAL_PROMPT=0 git push personal main --dry-run
#
# iMessage alerts: set FLI_ALERT_PHONE in the launchd plist EnvironmentVariables
# (~/Library/LaunchAgents/com.larry.fli-tracker.daily-search.plist). Do not commit
# the phone number to the repo. Without it, alert.py skips alerts (non-fatal).
#
# seats.aero awards (find_deals.py): launchd does NOT read .env — copy
# SEATS_AERO_API_KEY into the plist EnvironmentVariables (same block as FLI_ALERT_PHONE).
# For manual Terminal runs, use gitignored .env (see .env.example); python-dotenv loads it
# from the project root. After editing the plist: launchctl bootout/bootstrap (see below).
#
# Example plist keys (replace paths and phone with your values):
#   ProgramArguments: /Users/larry/.local/bin/fli-tracker-daily-search.sh
#   WorkingDirectory: /Users/larry/Projects/Fli-tracker
#   (launcher outside ~/Documents — macOS blocks launchd from exec'ing scripts in Documents)
#   EnvironmentVariables: FLI_ALERT_PHONE → +1XXXXXXXXXX
#                        SEATS_AERO_API_KEY → (your Pro API key)
#   StartCalendarInterval: Hour=6, Minute=0
# Reload: launchctl bootout gui/501/com.larry.fli-tracker.daily-search
#         launchctl bootstrap gui/501 ~/Library/LaunchAgents/com.larry.fli-tracker.daily-search.plist

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT="$SCRIPT_DIR"
LOG_DIR="$PROJECT/logs"
LOG_FILE="$LOG_DIR/daily_flight_search.log"
UV="${UV:-$(command -v uv || true)}"
# seats.aero subscription ended; ignore any stale key in launchd plist.
export SEATS_AERO_DISABLED=1

mkdir -p "$LOG_DIR"
cd "$PROJECT" || exit 1

# Single-run lock: a manual catch-up overlapping the launchd run would
# interleave checkpoint writes and competing git pushes.
LOCK_DIR="$PROJECT/.daily-search.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  # Steal a stale lock (SIGKILL/reboot skips the EXIT trap): dead PID or
  # older than 6 hours means no live run holds it.
  lock_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || echo "")"
  lock_age=$(( $(date +%s) - $(stat -f%m "$LOCK_DIR" 2>/dev/null || echo 0) ))
  if [[ -n "$lock_pid" ]] && ! kill -0 "$lock_pid" 2>/dev/null; then
    echo "WARN: stealing stale daily-search lock (pid=${lock_pid:-unknown} age=${lock_age}s)" >>"$LOG_FILE"
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR" || exit 1
  else
    echo "ERROR: another daily search run holds $LOCK_DIR — exiting" >>"$LOG_FILE"
    exit 1
  fi
fi
echo $$ >"$LOCK_DIR/pid"
trap '[[ "$(cat "$LOCK_DIR/pid" 2>/dev/null)" == "$$" ]] && rm -rf "$LOCK_DIR" 2>/dev/null' EXIT

# Rotate the log when it passes ~5 MB so it cannot grow forever.
if [[ -f "$LOG_FILE" ]] && [[ $(stat -f%z "$LOG_FILE" 2>/dev/null || echo 0) -gt 5242880 ]]; then
  mv "$LOG_FILE" "$LOG_FILE.1"
fi

exec >>"$LOG_FILE" 2>&1

echo "=== Fli-Tracker run at $(date) ==="

if [[ -z "$UV" ]]; then
  echo "ERROR: uv not found on PATH"
  exit 1
fi

deploy_public_via_git() {
  local report_date remote_url
  report_date="$(date +%Y-%m-%d)"
  remote_url="$(git remote get-url personal 2>/dev/null || echo "personal (unknown)")"

  if [[ "$(git branch --show-current)" != "main" ]]; then
    echo "ERROR: checkout is not on main — skipping daily commit/push"
    return 1
  fi

  local public_files=(public/index.html public/heatmap.html public/history.html public/manifest.json public/sw.js public/_headers public/data/flights.json public/data/premium-deals.json public/data/prior_prices.json)
  git add "${public_files[@]}"

  if git diff --staged --quiet -- "${public_files[@]}"; then
    echo "INFO: No public/ changes to commit — skipping git push"
    return 0
  fi

  # Commit only the report paths, never anything else already staged.
  if ! git commit -m "chore: daily flight report ${report_date}" -- "${public_files[@]}"; then
    echo "ERROR: git commit failed"
    return 1
  fi

  if ! git push personal main; then
    echo "ERROR: git push personal main failed — GitHub will not have the report until push succeeds"
    echo "INFO: Remote personal URL: ${remote_url} (launchd needs non-interactive SSH or credential helper)"
    return 1
  fi

  echo "INFO: Pushed to personal/main — Git-linked Netlify build publishes it"
  # No CLI deploy here: it raced the Git-linked build (two production
  # deploys, last finisher wins) and failed the script even when the
  # Git build would publish. The push alone is the deploy trigger.
  return 0
}

if ! git pull --rebase --autostash personal main; then
  git rebase --abort 2>/dev/null || true
  echo "ERROR: git pull --rebase personal main failed — resolve divergence manually"
  exit 1
fi

SEARCH_OK=0
"$UV" run --frozen python find_direct.py --force && SEARCH_OK=1 || echo "ERROR: find_direct.py failed"

if [[ "$SEARCH_OK" -eq 1 ]]; then
  DEALS_START=$(date +%s)
  "$UV" run --frozen python find_deals.py || echo "WARN: find_deals.py failed (non-fatal)"
  DEALS_ELAPSED=$(( $(date +%s) - DEALS_START ))
  echo "INFO: find_deals.py finished in ${DEALS_ELAPSED}s"
  "$UV" run --frozen python generate_flight_report.py || {
    echo "ERROR: generate_flight_report.py failed"
    exit 1
  }
  if ! deploy_public_via_git; then
    echo "ERROR: Git deploy failed (search and report succeeded)"
    exit 1
  fi
  # Alert only after the site is live, so links never point at stale data
  # and dedupe state is not burned on a failed deploy.
  "$UV" run --frozen python alert.py || echo "WARN: alert.py failed (non-fatal)"
else
  echo "ERROR: Skipping report generation and deploy due to search failure"
  exit 1
fi

echo "=== Done at $(date) ==="
