# Running the data check automatically

`scripts/daily-check.sh` does two things: it runs `import --incremental`, then `steward --dry-run` (read-only: the steward can look and write its report, but never imports by itself). Output goes to `logs/daily-check.log`, the steward's transcript to `logs/steward/`, its report to `docs/data-reports/`.

**Requirements:** the database must be running (`docker compose up -d`) and `.env` must hold your model key. The steward uses about 4 to 12 model requests per run, which fits the OpenRouter free tier (about 50 per day) once a day.

Test it by hand first: `scripts/daily-check.sh`, then read `logs/daily-check.log`.

## Option A: cron (simple)

```
crontab -e
```

and add this one line at the end:

```
30 19 * * 1-5 /home/angie/projects/fx-explorer/scripts/daily-check.sh
```

What each part means:

| Part | Meaning |
|---|---|
| `30` | minute 30 |
| `19` | hour 19 (7 pm, 24-hour clock, your laptop's local time) |
| `*` | every day of the month |
| `*` | every month |
| `1-5` | Monday to Friday (0 or 7 is Sunday) |
| `/home/angie/.../daily-check.sh` | the full path of the script: cron has no idea where you are, so always use full paths |

The script itself already handles the rest cron does not give you: it goes to the project folder (so `.env` is found), uses the full path of `uv` (cron's `PATH` is tiny), and appends everything to a log file.

**The catch:** cron only runs while the laptop is **on**. If it is asleep or off at 19:30, that day is simply skipped.

## Option B: a systemd user timer (better for a laptop)

A timer with `Persistent=true` runs a missed job as soon as the laptop wakes up.

Create `~/.config/systemd/user/fx-daily-check.service`:

```ini
[Unit]
Description=fx-explorer daily data check

[Service]
Type=oneshot
ExecStart=/home/angie/projects/fx-explorer/scripts/daily-check.sh
```

and `~/.config/systemd/user/fx-daily-check.timer`:

```ini
[Unit]
Description=Run the fx-explorer data check on weekday evenings

[Timer]
OnCalendar=Mon..Fri 19:30
Persistent=true

[Install]
WantedBy=timers.target
```

Then:

```bash
systemctl --user daemon-reload
systemctl --user enable --now fx-daily-check.timer
systemctl --user list-timers            # shows when it runs next
systemctl --user start fx-daily-check.service   # run it right now to test
journalctl --user -u fx-daily-check     # what it printed
```

(Optional: `loginctl enable-linger $USER` lets user timers run even when you are not logged in.)

Use **one** of the two options, not both.

## Reading the result

* `docs/data-reports/<date>.md`: the steward's report (look at **Needs human** first).
* `logs/daily-check.log`: import output, the steward's summary, and the exit codes.
* `logs/steward/*.json`: the full transcript: every tool call and result.

If the steward could not finish (model down, step limit), the report is clearly marked **INCOMPLETE** and written by the program, so a day never passes with no record.
