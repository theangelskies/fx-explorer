#!/usr/bin/env bash
# Daily data check: import what is new, then let the data steward look at the data.
#
#   scripts/daily-check.sh          (run by cron or a systemd timer: see docs/scheduling.md)
#
# The steward runs even if the import failed: that is exactly when its report matters.
# It runs with --dry-run, so it can only READ and write its report (it never imports by itself).
# Needs: the database running (docker compose up -d) and a model key in .env.
set -u                              # using an unset variable is an error, not an empty string
cd "$(dirname "$0")/.."             # go to the repo root, whatever folder we were started from:
                                    # the app reads .env from the current folder
mkdir -p logs
UV="${UV:-$HOME/.local/bin/uv}"     # cron has a tiny PATH, so use the full path to uv

{
  echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) daily check ==="
  "$UV" run python -m fx_explorer import --incremental
  import_status=$?                  # $? is the exit code of the last command: 0 means success
  echo "import exit code: $import_status"

  "$UV" run python -m fx_explorer steward --dry-run
  steward_status=$?
  echo "steward exit code: $steward_status"

  # Fail (non-zero) if either step failed, so a timer or mail can notice.
  [ "$import_status" -eq 0 ] && [ "$steward_status" -eq 0 ]
} >> logs/daily-check.log 2>&1      # everything printed above goes to one log file
