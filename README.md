# zy-note-sync

A personal AI client for CloudNotes: it reads the pages of notes in a source folder,
sends each page to an OpenAI-compatible model, renders the reply into page images, and
writes them back to CloudNotes as a single multi-page note.

> For use only with accounts and school services you are authorized to access.
> It does not bypass official services.

**Contents**

- [1. Quick start](#1-quick-start)
- [2. Configuration](#2-configuration)
- [3. Linux server with bootstrap](#3-linux-server-with-bootstrap)
- [4. Maintenance](#4-maintenance)
- [5. How it works](#5-how-it-works)
- [6. Development & tests](#6-development--tests)

---

## 1. Quick start

Requires Python **3.11+**.

### 1.1 Install

**Windows (PowerShell)**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
zy-note-sync -h
```

**Linux** (for a server, use `deploy/bootstrap.sh install` — see section 3):

```bash
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -e .
```

### 1.2 Save your account credentials (once)

```bash
zy-note-sync setup --school YOUR_SCHOOL --username YOUR_ACCOUNT
# You will be prompted for the password (no echo); it is stored in the OS keyring, not a plain file
```

### 1.3 Configure a model (once)

An **alias** binds a provider + model + reasoning effort. Notes only ever refer to the alias.

```bash
# Add a provider (prompts for the API key once)
zy-note-sync ai-provider add-provider --id ds --base-url https://api.deepseek.com

# Bind aliases; --default makes it the default
zy-note-sync ai-provider set-alias 快 --provider ds --model deepseek-chat --effort none --default
zy-note-sync ai-provider set-alias 深 --provider ds --model deepseek-chat --effort high

zy-note-sync ai-provider list          # verify provider / aliases / key configured
```

### 1.4 Configure a task (once)

Tells the tool which folder to read, where to write replies, and which notes to match.

```bash
zy-note-sync task set --school YOUR_SCHOOL --username YOUR_ACCOUNT \
  --source "subject/notes" --target "drafts" --pattern ".*" --max-pages 10

zy-note-sync task show
```

### 1.5 First run

```bash
zy-note-sync run --login-check              # verify login only; no requests to cloud data

zy-note-sync run --max-pages 1 --trace      # run the task from task.json, process 1 page, trace every step
```

`run` performs one round and exits — it is not a daemon. Once it works, set up a schedule
(section 3 on Linux, or run manually).

---

## 2. Configuration

### 2.1 Aliases (model selection)

An alias = **provider + model + reasoning effort**. Any page can choose an alias with
`!model <alias>`; if omitted, the alias from the note's previous page is reused; otherwise
the default alias is used.

```bash
zy-note-sync ai-provider list                       # providers and aliases (no keys shown)
zy-note-sync ai-provider list-alias                 # aliases only
zy-note-sync ai-provider set-alias 推理 --provider ds --model deepseek-reasoner --effort medium
zy-note-sync ai-provider set-default --alias 快
zy-note-sync ai-provider set-key --id ds            # change API key only
zy-note-sync ai-provider remove-alias 推理
zy-note-sync ai-provider remove-provider --id ds    # also removes its aliases and key
```

Reasoning effort values: `none` (no `reasoning_effort` sent) / `low` / `medium` / `high` / `max`.

To use one model at two effort levels, create two aliases (e.g. `快` = none, `深` = high)
and pick per page with `!model`.

**Token limits** (optional, per alias):

| Flag | Default | Meaning |
|---|---|---|
| `--context-window-tokens` | `262144` | Context window used to trim history; **must match the model's real window** |
| `--max-output-tokens` | **not sent** | Leaves the limit to the provider. Avoid fixing it: `max_tokens` covers reasoning + answer, and reasoning can consume a small value |

If a reply is truncated (`finish_reason=length`) it is **never uploaded**; the page stays
`pending_ai` and is retried on the next run. The error tells you to lower reasoning effort
or raise that alias's `max_output_tokens`.

### 2.2 Page commands (written in source note pages)

| Syntax | Effect |
|---|---|
| `!model <alias>` | Use this alias for this page (once per page) |
| `!image` | Also send the full-page thumbnail even when the page has text |
| Other text | Used as the prompt for this turn |

When an image is attached:

| Page content | Default behavior |
|---|---|
| Has text | Text only; add `!image` to include the page image |
| No text (handwriting / image only) | **Automatically** attaches the full-page thumbnail with a default prompt |
| Text + `!image` | Text and thumbnail together |

All aliases are treated as image-capable; there is no separate vision/text model flag.

### 2.3 Task configuration (`task.json`)

`run` with no task flags reads `~/.zhongyu-note-sync/task.json`, written by `task set`:

```bash
zy-note-sync task set --school YOUR_SCHOOL --username YOUR_ACCOUNT \
  --source "subject/notes" --target "drafts" --pattern ".*" --max-pages 10
zy-note-sync task show
zy-note-sync task clear
```

| Field | Meaning |
|---|---|
| `--school` / `--username` | School code and account (matching the credentials saved by `setup`) |
| `--source` | Source folder path (e.g. `c/i`) |
| `--target` | Target folder for reply notes (e.g. `c/o`) |
| `--pattern` | Python regex matching source note names, default `.*` |
| `--max-pages` | Max new pages processed per run (default 10; 0 = unlimited) |
| `--settle-seconds` | Wait this many seconds after the latest source note/resource modification before processing it (default 120; 0 = off). Newly edited notes are skipped without creating state or calling the model |

Temporary override: `run` also accepts an explicit full set of
`--school --username --source --target --pattern` flags.

### 2.4 Where credentials live

| Platform | Account password / API keys |
|---|---|
| Windows | OS credential manager (`keyring`) |
| Linux desktop | system keyring (SecretService) |
| Headless Linux server | falls back to `~/.zhongyu-note-sync/secrets.json` (mode 600) |
| Nothing on disk | `ZY_NOTE_SYNC_SECRET_BACKEND=env` + `ZY_NOTE_SYNC_PASSWORD` / `ZY_NOTE_SYNC_AI_KEY_<ID>` |

`ai.json` only contains base URLs, aliases and token limits — **no secrets**.

---

## 3. Linux server with bootstrap

`deploy/bootstrap.sh` handles only two things: **installing the environment** and
**configuring a systemd timer**. Accounts, models and task parameters are configured by
running the installed `zy-note-sync` inside the venv (steps 1.2–1.4).

Concise operational reference: [docs/deploy-linux.md](docs/deploy-linux.md).

### 3.1 Install

```bash
git clone <your repo> ~/zy-note-sync
cd ~/zy-note-sync
./deploy/bootstrap.sh install      # python3 -m venv .venv + dependencies + render self-check
```

`install` picks a Python ≥3.11, creates `.venv`, probes domestic pip mirrors (`--mirror` to
override), installs dependencies and runs a Typst render self-check (tables / formulas / Mermaid).

You do not need to `source .venv/bin/activate` for the timer: systemd invokes the absolute
path `.venv/bin/zy-note-sync`.

### 3.2 Configure the schedule

```bash
./deploy/bootstrap.sh configure
```

Five interactive steps (press Enter to keep the current value):

```
[1/5] Active hours     default 07:00-23:00 (wrap past midnight / all day supported)
[2/5] Interval         default 30 minutes
[3/5] Jitter           default 5 minutes (random delay after each trigger)
[4/5] Request delay    default 10 seconds (random 0.5~N s before each API request; can be off)
[5/5] Settle window    default 120 seconds (wait after latest source edit; 0 = off)
```

Non-interactive:

```bash
./deploy/bootstrap.sh configure \
  --active-hours 07:00-23:00 --interval 30m --jitter 5m --request-delay 10 \
  --settle-seconds 120
```

This writes and enables `/etc/systemd/system/zy-note-sync.service` and `.timer`.
`ExecStart` is `/home/.../.venv/bin/zy-note-sync run --settle-seconds 120 --request-delay 10`; the timer uses
timezone-qualified `OnCalendar` (default `Asia/Shanghai`), `RandomizedDelaySec` and
`Persistent=true`, and `Type=oneshot` prevents overlapping runs.

### 3.3 Configure account / model / task (not done by bootstrap)

```bash
cd ~/zy-note-sync
.venv/bin/zy-note-sync setup --school YOUR_SCHOOL --username YOUR_ACCOUNT
.venv/bin/zy-note-sync ai-provider add-provider --id ds --base-url https://api.deepseek.com
.venv/bin/zy-note-sync ai-provider set-alias 快 --provider ds --model <MODEL> --default
.venv/bin/zy-note-sync task set --school YOUR_SCHOOL --username YOUR_ACCOUNT \
  --source c/i --target c/o --pattern ".*" --max-pages 10 --settle-seconds 120
.venv/bin/zy-note-sync run --login-check
```

On first server run, consider `chmod 600 ~/.zhongyu-note-sync/secrets.json` (file backend).
With the `env` backend keys live only in environment variables.

### 3.4 Status and logs

```bash
./deploy/bootstrap.sh status           # schedule content, next trigger, task.json, stop lock, code version
./deploy/bootstrap.sh log              # last 200 lines of service log
./deploy/bootstrap.sh log -f           # follow (Ctrl+C to exit)
./deploy/bootstrap.sh log -n 50 --since today
./deploy/bootstrap.sh log --timer      # timer unit logs
```

Equivalent systemd commands: `systemctl list-timers zy-note-sync.timer`,
`journalctl -u zy-note-sync -f`.

### 3.5 Emergency stop: create a note named `c/stop`

To pause without logging in to the server, **create a note named `stop` under folder `c`**
in CloudNotes.

- The next `run` sees it, writes the local lock `~/.zhongyu-note-sync/stop`, and exits immediately;
- **while locked, `run` sends no requests at all** (it exits before login; the timer still wakes but only reads local files);
- Resume manually: delete/rename the cloud note, then run `zy-note-sync run --resume` (clears the lock and re-checks the cloud).

To stop the timer completely: `sudo systemctl disable --now zy-note-sync.timer`;
re-enable with `sudo systemctl enable --now zy-note-sync.timer`.

### 3.6 Uninstall

```bash
./deploy/bootstrap.sh uninstall --dry-run   # preview
./deploy/bootstrap.sh uninstall             # disable/remove units (keep venv and local data)
./deploy/bootstrap.sh uninstall --purge     # also remove .venv and ~/.zhongyu-note-sync (asks twice)
```

---

## 4. Maintenance

### 4.1 Command cheat sheet

```bash
# Local state (read-only, offline)
zy-note-sync status
zy-note-sync status --json
zy-note-sync status --tables --rows 5
zy-note-sync status --sql "SELECT source_file_id, page_index, status, error FROM pages;"

# List resources and OSS keys of a source note (read-only)
zy-note-sync resources --school YOUR_SCHOOL --username YOUR_ACCOUNT --source c/i

# Mark existing pages as processed (no AI call; skip historical pages)
zy-note-sync mark-seen --school YOUR_SCHOOL --username YOUR_ACCOUNT \
  --source c/i --target c/o --pattern ".*" --dry-run

# Manual run (outside the timer)
zy-note-sync run --max-pages 1 --trace
zy-note-sync run --request-delay 10          # add request spacing for a manual run
```

### 4.2 Common maintenance tasks

**Re-deliver a page** (re-render/re-upload after fixing rendering or upload):

```bash
zy-note-sync status --allow-write --sql "
UPDATE pages SET status='pending_upload', error=NULL
 WHERE output_name LIKE 'note-第2页%' AND status='complete';"

zy-note-sync run --max-pages 1 --trace
```

Resuming assigns a new `fileId` and recreates the output note (delete the old one in the app
if you like). The reply text is stored, so only rendering + upload happen — no new AI call.

**Clear or clean state**

```bash
zy-note-sync status --clear --dry-run           # count first
zy-note-sync status --clear --yes               # clear all (add --purge-media to drop cached images)
zy-note-sync status --remove-source 31b2ebc6    # remove one source note's state (id substring)
zy-note-sync status --remove-target fb1c0d      # remove all notes bound to a target folder
```

Deleting a `pages` row makes that page "unprocessed": the next `run` will analyze it again
(and call the model again). Deleting the `sessions` row forgets the target folder binding.

**Change task / schedule**

```bash
zy-note-sync task set --source NEW_SRC --target NEW_DST --pattern ".*"
./deploy/bootstrap.sh configure --interval 2h
```

Note: a source note is **bound** to the target folder on first processing. Changing
`--target` later errors if that note still has pending work (to avoid splitting a conversation
across folders); clear its state first with `status --remove-source <id>`.

**Upgrade**

```bash
cd ~/zy-note-sync && git pull
./deploy/bootstrap.sh install      # when dependencies or bundled assets changed
./deploy/bootstrap.sh status       # shows code version (git short hash)
```

**Stop / uninstall**

```bash
sudo systemctl stop zy-note-sync.timer        # temporary stop
./deploy/bootstrap.sh uninstall               # remove schedule permanently (keeps data)
```

### 4.3 File locations

| Path (under `~/.zhongyu-note-sync/`) | Content | Back up |
|---|---|---|
| `state.sqlite3` | sessions, per-page turn state, full reply text | yes (private data) |
| `ai.json` | provider URLs, aliases, token limits (no secrets) | yes |
| `task.json` | task settings (account, source/target folders, pattern) | yes |
| `secrets.json` | credentials (file backend only, mode 600) | carefully |
| `conversation-media/` | cached page thumbnails | optional |
| `stop` | emergency-stop lock (created when cloud `c/stop` fires) | no |

### 4.4 Troubleshooting

| Symptom | Fix |
|---|---|
| `task config not found` | run `zy-note-sync task set ...` first |
| No password in credentials | run `zy-note-sync setup --school ... --username ...` |
| Login expired | rerun `setup`: it updates the password and clears the token cache |
| Schedule not firing | `./deploy/bootstrap.sh status`, `./deploy/bootstrap.sh log --timer` |
| Rendering glitches | pre-processing handles region normalization; re-deliver the page as in 4.2 |
| Duplicate primary key during upload | handled automatically (new `fileId`); check logs if it persists |
| Logs not visible | `sudo usermod -aG systemd-journal $USER` then re-login |

Errors are written to the `error` column of that page in the state DB — query it with
`zy-note-sync status --sql "... error ..."`.

---

## 5. How it works

### 5.1 One run

1. Read the source folder and match source notes by `--pattern`;
2. For each source note, fetch its resources and extract text from each page;
3. For each **unprocessed** page (`pageIndex` not recorded), start one turn:
   - parse page commands and decide whether to attach an image;
   - send the note's conversation history + this page's content to the chosen alias;
   - render the reply into **N page images** (1668×873) and upload them as a **single** new note in the target folder;
4. Turn state is persisted per page: `pending_ai` → `pending_upload` → `complete`.
   Any failure keeps the state; the next run resumes incomplete turns first
   (`pending_upload` only re-renders and re-uploads, no new model call).
5. A source note keeps one persistent conversation (multi-page context), bound to the target
   folder on first sight; changing folders requires clearing its state.

Reply note names are `{source name}-第N页`; when source names collide, a 6-char source id
suffix is added. Reordering/editing/deleting processed pages does not start new turns;
`complete` pages are never re-uploaded.

### 5.2 Output page format

One reply = one note; each page is 7 objects (`page_router.bin`, `header.bin`, `snapshot.bin`,
`router.bin`, `{uuid}_file.bin`, `screenshot.png` + body image). Canvas 2200×1309, body image
1668×873 = display size so the app pastes it 1:1 without rescaling. Key constraints live in the
docstrings of `python_note_sync/page_geometry.py` and `page_builder.py`:

- `outRect` gives only size `(0,0,2000,1047)`; position goes in the `matrix` translation `(100,131)`;
- `matrix` is uniform, `perSp2 = 1`;
- `FileInfo.validate = sha256(body image)`, `router` file entry = `sha256(file.bin)`;
- white paper with `lineColor = 0` (no grid); `command.bin` / `matrix.bin` not uploaded; no `data.mdb` written.

### 5.3 Typesetting (Typst pipeline)

`Markdown → page images` is fully offline using bundled components (no browser, no system LaTeX):

- `cmarker`: CommonMark (headings/lists/tables/quotes/code) → Typst
- `mitex`: LaTeX math (`\(...\)` / `\[...\]`, plus `\ce{}` chemistry rewriting)
- `merman`: ` ```mermaid ` diagrams
- Fonts: Source Han Serif for body, Noto Sans Mono CJK for code (bundled)
- `ppi=72` makes 1pt == 1px, so PNG pixels match page size exactly; Typst handles pagination, orphan lines, tables

Pre-processing is region-based (code / math / prose): math newlines folded, `\\[2mm]` spacing
dropped, `\tag{...}` numbers right-aligned to the page edge, CJK bold delimiter fixes. If the page
fails to compile, math is degraded to plain text once so a single formula never loses a paid reply.

---

## 6. Development & tests

All tests are offline (fonts and Typst packages are bundled in the repo):

```bash
python -m unittest discover -s tests -t .
```

Currently 300 tests. Test modules cover:

- `test_geometry.py` — protobuf round-trips, paper fields, image box + matrix translation, image size parsing
- `test_page_builder.py` — 7-object assembly, digest chain, thumbnail geometry, size/ratio validation, resource entries
- `test_upload_wire.py` — request sequence (1 STS + 7N PUT + 2 POST), STS/OSS signatures, encrypted payloads, note payload
- `test_render.py`, `test_render_structure.py`, `test_math_newlines.py` — page size, pagination, Typst pipeline, CJK bold, math normalization, `\tag` numbering
- `test_upload_rebuild.py`, `test_client_cache.py` — re-delivery/primary-key handling, directory listing cache
- `test_ai_config.py` — provider/alias config, validation, request payloads, image messages, truncation diagnostics
- `test_secrets.py`, `test_task_config.py`, `test_stop_switch.py`, `test_clock.py`, `test_crypto.py` — credentials, task config, emergency stop, clocks, crypto
- `test_cli_run.py` — `run` wiring, argument validation, login-check, state maintenance
- `test_page_input.py`, `test_basics.py` — page text extraction, page commands, db tools, state lifecycle, reply naming
- `test_imports.py`, `test_portability.py` — missing-import guard, cross-platform path handling

```
python_note_sync/
  cli.py             CLI entry (setup / task / ai-provider / run / status / ...)
  task_config.py     task config (task.json)
  runner.py          main flow: scan → turns → render → upload
  typst_render.py    Markdown → page images (Typst pipeline + region preprocessing)
  page_geometry.py   protobuf read/write (size box / matrix / paper)
  page_builder.py    7-object assembly, digest chain, thumbnail, multi-page upload
  transport.py       STS, OSS direct upload, encrypted payloads, resource writes
  client.py          CloudNotes API client
  state.py           local SQLite state DB
  stop_switch.py     cloud c/stop emergency stop
  ai_provider.py     provider registry and message building
  secrets.py         cross-platform credential layer (keyring / file / env)
  crypto.py / clock.py / models.py / note_text.py / page_commands.py / db_tools.py
  fonts/ typst_packages/ templates/   bundled fonts, Typst packages, page templates
deploy/bootstrap.sh  Linux install + systemd timer script
docs/deploy-linux.md Linux server operations guide
tests/               offline test suite
```

---

## License & disclaimer

MIT — see [LICENSE](LICENSE). Third-party licenses are included in the repo
(`python_note_sync/fonts/*-LICENSE.txt`, `python_note_sync/typst_packages/**/LICENSE`,
`python_note_sync/AI_HELPER_LICENSE`).

Provided as-is for personal use. Respect the terms of your school and CloudNotes service;
automated calls carry a risk of being flagged as scripting — use at your own risk.
