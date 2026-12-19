# Deploying on a Linux server

Operations guide for running `zy-note-sync` on a headless Linux server with a systemd timer.

Requirements:

- Python **3.11+**
- Outbound HTTPS (443) to the CloudNotes API / OSS and your AI provider
- A non-root user for the service (e.g. `notesync`); `sudo` for installing units
- Storage for `~/.zhongyu-note-sync/` (state DB, config, cached images)

`deploy/bootstrap.sh` only handles **environment install** and **systemd schedule**.
Accounts, models and task parameters are configured with the installed `zy-note-sync`.

---

## 1. Clone and install

```bash
git clone <your repo> ~/zy-note-sync
cd ~/zy-note-sync

./deploy/bootstrap.sh check      # optional: verify Python >= 3.11 and venv support
./deploy/bootstrap.sh install    # python3 -m venv .venv + pip install -e . + render self-check
```

Options for `install`:

| Flag | Default | Meaning |
|---|---|---|
| `--mirror NAME` | `auto` | pip mirror: `auto` / `tuna` / `aliyun` / `ustc` / `huawei` / `tencent` / `official` / URL |
| `--secret-backend B` | auto | `keyring` / `file` / `env` (written into the unit) |
| `--user NAME` | current user | service run user |
| `-q, --quiet` | off | steps only |

If `python3-venv` is missing:

```bash
sudo apt update && sudo apt install -y python3 python3-venv    # Debian / Ubuntu
sudo dnf install -y python3                                      # RHEL / Fedora
```

---

## 2. Configure the schedule

```bash
./deploy/bootstrap.sh configure
```

Five interactive steps (Enter keeps the current value):

```
[1/5] Active hours    default 07:00-23:00  (supports wrap past midnight; 00:00-24:00 = all day)
[2/5] Interval        default 30 minutes   (10m / 30m / 1h / 2h / custom)
[3/5] Jitter          default 5 minutes    (random delay after each trigger; 0 = none)
[4/5] Request delay   default 10 seconds   (random 0.5~N s before each API request; 0 = off)
[5/5] Settle window   default 120 seconds  (wait after latest source edit; 0 = off)
```

Non-interactive equivalent:

```bash
./deploy/bootstrap.sh configure \
  --active-hours 07:00-23:00 --interval 30m --jitter 5m --request-delay 10 \
  --settle-seconds 120 --active-tz Asia/Shanghai
```

Preview without writing:

```bash
./deploy/bootstrap.sh configure --dry-run
```

This writes and enables `/etc/systemd/system/zy-note-sync.service` and
`/etc/systemd/system/zy-note-sync.timer`. The timer's `OnCalendar` is derived from active hours
+ interval (with a timezone suffix, default `Asia/Shanghai`); `RandomizedDelaySec` comes from
jitter (`0` omitted); `Persistent=true`; `Type=oneshot` prevents overlapping runs.
`ExecStart` is the absolute venv path plus `--settle-seconds N` (always written, so
`0` stays off even if task.json has a non-zero default) and `--request-delay N` when N > 0.

---

## 3. Configure account, model and task

Run as the same user that will run the service:

```bash
cd ~/zy-note-sync
.venv/bin/zy-note-sync setup --school YOUR_SCHOOL --username YOUR_ACCOUNT
.venv/bin/zy-note-sync ai-provider add-provider --id ds --base-url https://api.deepseek.com
.venv/bin/zy-note-sync ai-provider set-alias 快 --provider ds --model <MODEL> --default
.venv/bin/zy-note-sync task set --school YOUR_SCHOOL --username YOUR_ACCOUNT \
  --source c/i --target c/o --pattern ".*" --max-pages 10 --settle-seconds 120
.venv/bin/zy-note-sync run --login-check
```

- Headless servers have no D-Bus: credentials automatically fall back to
  `~/.zhongyu-note-sync/secrets.json`. Restrict it: `chmod 600 ~/.zhongyu-note-sync/secrets.json`.
- To keep secrets out of files entirely, use the `env` backend:

```ini
Environment=ZY_NOTE_SYNC_SECRET_BACKEND=env
Environment=ZY_NOTE_SYNC_PASSWORD=...
Environment=ZY_NOTE_SYNC_AI_KEY_DS=sk-...
```

  Add these under `[Service]` in `/etc/systemd/system/zy-note-sync.service` (mode 600 if in a
  separate file), then `sudo systemctl daemon-reload`.

- `run` without task flags reads `~/.zhongyu-note-sync/task.json` written by `task set`.

---

## 4. Status and logs

```bash
./deploy/bootstrap.sh status           # unit content, next trigger, task.json, stop lock, code version
./deploy/bootstrap.sh log              # last 200 lines of the service log
./deploy/bootstrap.sh log -f           # follow (Ctrl+C to exit)
./deploy/bootstrap.sh log -n 50 --since today
./deploy/bootstrap.sh log --timer      # timer unit logs
```

Equivalent systemd commands:

```bash
systemctl list-timers zy-note-sync.timer
journalctl -u zy-note-sync -f
```

If journalctl reports permission issues:

```bash
sudo usermod -aG systemd-journal $USER    # re-login afterwards
```

---

## 5. Emergency stop (cloud note `c/stop`)

Create a note named `stop` under folder `c` in CloudNotes.

- The next run writes the local lock `~/.zhongyu-note-sync/stop` and exits immediately.
- While locked `run` sends no requests (exits before login; the timer still wakes).
- Resume: remove/rename the cloud note, then clear the local lock with
  `.venv/bin/zy-note-sync run --resume`.

Stop / resume the timer itself:

```bash
sudo systemctl disable --now zy-note-sync.timer
sudo systemctl enable  --now zy-note-sync.timer
```

---

## 6. Change schedule / upgrade

```bash
# change schedule (rewrites the unit and re-enables the timer)
./deploy/bootstrap.sh configure --interval 2h --jitter 3m

# upgrade
cd ~/zy-note-sync && git pull
./deploy/bootstrap.sh install
./deploy/bootstrap.sh status      # confirm code version
```

---

## 7. Uninstall

```bash
./deploy/bootstrap.sh uninstall --dry-run
./deploy/bootstrap.sh uninstall            # stop + remove units; keeps venv and local data
./deploy/bootstrap.sh uninstall --purge    # also remove .venv and ~/.zhongyu-note-sync
```

---

## 8. Backup

| Path (under `~/.zhongyu-note-sync/`) | Content | Back up |
|---|---|---|
| `state.sqlite3` | sessions, per-page state, replies | yes |
| `ai.json` | providers, aliases, token limits | yes |
| `task.json` | account, source/target, pattern, max pages | yes |
| `secrets.json` | credentials (file backend only, mode 600) | carefully |
| `conversation-media/` | cached page thumbnails | optional |

---

## 9. Cron alternative (without systemd)

```cron
*/30 7-23 * * *  cd /home/notesync/zy-note-sync && \
  PYTHONUNBUFFERED=1 LANG=C.UTF-8 \
  flock -n /tmp/zy-note-sync.lock \
  ./.venv/bin/zy-note-sync run --request-delay 10 \
  >> /home/notesync/zy-note-sync.log 2>&1
```

`flock -n` prevents overlapping runs (systemd's oneshot unit already does this).
Use local timezone for the cron schedule (cron uses system time).

---

## 10. Common issues

| Symptom | Fix |
|---|---|
| `task config not found` | run `zy-note-sync task set ...` |
| No password in credentials | run `zy-note-sync setup ...` |
| Log shows repeated skips / timer not firing | `./deploy/bootstrap.sh status`; `./deploy/bootstrap.sh log --timer` |
| `NoKeyringError` / keyring unavailable | credentials should auto-fallback to `file`; force with `--secret-backend file` or `ZY_NOTE_SYNC_SECRET_BACKEND=file` |
| `HTTP 500` on CloudNotes APIs | check system clock (`date -u`) is correct; the daily key uses Beijing time (UTC+8) |
| OSS `403 AccessDenied` (SessionPolicy) | check date prefix/timezone (Beijing time); ensure the system clock is correct |
| `Duplicate entry ... ezy_notes.PRIMARY` | handled automatically with a new `fileId`; check logs if it repeats |
| `Permission denied` writing state DB | ensure `ReadWritePaths` contains `~/.zhongyu-note-sync` |
| Missing fonts / placeholders | verify package data (`pip show -f zhongyu-note-sync`) or rerun `./deploy/bootstrap.sh install` |
