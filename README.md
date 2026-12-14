# Beaverstash

Backup tool for web projects on a server: dumps the project's MySQL database
(read-only), zips the selected folders (e.g. `media/`), keeps the last 3 local
copies, and delivers the zip by email (Gmail app password, split into parts if
too large) and/or Google Drive. Projects and every run are tracked in
Beaverstash's own MySQL database. Runs unattended via cron.

## Setup (per server)

```bash
git clone <your-repo> beaverstash && cd beaverstash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env   # fill in DB + Gmail values
.venv/bin/python backup.py init-db      # creates metadata DB + schema (all migrations)
.venv/bin/python backup.py doctor       # verify mysqldump, DB, disk
.venv/bin/python backup.py test-email you@example.com
```

### Upgrading an existing install

Schema changes are versioned migrations recorded in the metadata DB's
`schema_migrations` table. Deploying a new version is:

```bash
git pull
.venv/bin/pip install -r requirements.txt   # only if dependencies changed
.venv/bin/python backup.py migrate --status # show current + pending migrations
.venv/bin/python backup.py migrate          # apply pending migrations
.venv/bin/python backup.py doctor           # confirms schema version is current
```

`migrate` runs each pending migration once, in order, under a MySQL advisory
lock (safe if cron overlaps). `--backup` dumps the metadata DB to
`backups/_metadata/` (mode 600) before applying. `--check` exits 1 when
migrations are pending, so it can gate a deploy script. If a deploy forgets to
run `migrate`, the next backup run applies pending migrations automatically —
but the explicit step is recommended so failures are visible.

### MySQL users

- **Metadata user** (`DB_USER`): full rights on the `beaverstash` DB only.
- **Dump user** (`DUMP_DB_USER`, recommended): read-only on each project DB —
  `GRANT SELECT, SHOW VIEW, TRIGGER, LOCK TABLES ON <project_db>.* TO ...`.
  Beaverstash never writes to project databases; dumps use
  `mysqldump --single-transaction`.

### Gmail

Use an [app password](https://myaccount.google.com/apppasswords)
(2FA required) in `GMAIL_APP_PASSWORD` — your normal password won't work.

### Google Drive (first time only, interactive)

1. Google Cloud Console → create project → enable **Drive API** →
   OAuth consent (person­al account) → create **Desktop app** OAuth client →
   download JSON as `credentials.json` in this folder.
2. Run once in a terminal with a browser:
   `backup.py test-drive --interactive`
3. `token.json` is cached; cron uploads then run headlessly.

## Add a project

```bash
.venv/bin/python backup.py add-project
```

All choice points (folder picker, database picker, delivery method,
yes/no confirmations, and bare `python backup.py`) use an arrow-key menu on
a terminal — ↑/↓ navigate, **Enter select** (folders: → open, ← back) — with
a numbered/y-n fallback when piped.

`python backup.py` opens a full-screen interactive menu (alternate screen, so
results open on their own screen instead of piling up below the menu):

- **↑/↓** move, **Enter** opens the selected screen, **←/Esc** goes back,
  **q** quits. The cursor is remembered when you return to a menu.
- Simple results (project lists, runs, emails, help, doctor) open in a
  scrollable text screen (↑/↓, PgUp/PgDn); backups and the setup wizard hand
  the terminal back so their output and prompts work normally.
- **Edit project**, **Delete project**, **Back up one project**, **Retry a
  failed delivery**, and the history filters show a **list of projects** —
  project names never have to be typed. Edit/delete return to the project
  list afterwards, so you can keep working or press ← to go back.

Interactive wizard: project name → full path → folder picker → database picker (already-claimed
databases are marked `[USED by project: …]`) → delivery (local / email /
Drive / both) → keep-count, split size, optional zip password.

Help is still available from the shell: `python backup.py help` lists every
command; `python backup.py help <command>` shows that command's options and
examples (same as `python backup.py <command> --help`). The interactive
**Help** screen wraps both in a scrollable view.

## Backup (cron)

```bash
.venv/bin/python backup.py run --all          # or: run <project-name>
.venv/bin/python backup.py run <name> --dry-run
```

Suggested crontab line (nightly 02:00):

```
0 2 * * * cd /path/to/beaverstash && .venv/bin/python backup.py run --all >> logs/cron.log 2>&1
```

Each run produces one zip — `backups/<project>/<project>_YYYY-MM-DD_HHMMSS.zip`
— containing the selected folders, `database.sql`, and `manifest.json`.
Only the last 3 zips are kept locally. Email delivery splits oversized zips
into numbered parts and sends **one separate email per part** (Gmail's 25 MB
message limit applies per email), all **threaded into a single Gmail
conversation** (same subject + `References` headers; part 1 is the root, the
rest are `Re:` replies), with a styled HTML report + reassembly instructions
in each. Drive copies are kept indefinitely. Every run (success/failure/partial)
is recorded in the `backup_runs` table and reported by email when email
delivery is configured.

Projects that deliver to Drive only also get a short notification email after
the upload (success with the Drive link, or failure with the error). It goes to
the project's `email_to` if set, else `NOTIFICATION_EMAIL`, else the Gmail
account itself. Every outgoing email is recorded in the `email_log` table with
its subject, content, status (`pending` / `success` / `failed`) and the SMTP
error when delivery failed:

```bash
backup.py list-emails [project] [--limit N]   # status, subject, error per email
backup.py show-email <id>                      # one email with its stored content
```

### If delivery partially fails

Delivery state (which email parts were sent, the thread id, chunk size, and
Drive status) is stored on the run's `backup_runs` row, so an incomplete
delivery can be resumed **without re-dumping or re-zipping**:

```bash
backup.py retry-delivery <project>            # latest incomplete run
backup.py retry-delivery <project> --run-id N # a specific run
```

Only the missing email parts are re-sent (into the same thread), and the
Drive upload is skipped if the file is already complete there — Drive uploads
are resumable per chunk with retry/backoff and idempotent by filename+size.
Within a run, failed parts get extra retry rounds automatically
(`DELIVERY_RETRIES`, default 1). The zip must still exist locally (retry
before rotation pushes it out of the last 3).

## Other commands

```
backup.py list-projects
backup.py edit-project <name>
backup.py delete-project <name>     # zip files on disk are kept
backup.py list-backups [project]    # recent runs from the metadata DB
backup.py list-emails [project]     # emails sent (status, subject, error)
backup.py show-email <id>           # full content of one recorded email
backup.py migrate [--status|--check] [--backup]  # schema migrations
backup.py retry-delivery <project>  # re-send only failed parts / finish Drive upload
backup.py doctor                    # mysqldump / DB / Gmail / Drive / disk / paths
backup.py test-email <address>
backup.py test-drive [--interactive]
```

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Layout

```
backup.py               CLI entry point
beaverstash/config.py   .env settings
beaverstash/db.py       MySQL metadata (projects, folders, runs, emails)
beaverstash/migrations.py  versioned metadata schema migrations
beaverstash/wizard.py   interactive add/edit project flows
beaverstash/picker.py   terminal folder browser (arrow keys + numbered fallback)
beaverstash/ui.py       full-screen interactive menu shell (alternate screen, screens, back)
beaverstash/backup.py   dump + zip + rotate + deliver orchestration
beaverstash/mailer.py   Gmail SMTP + report formatting
beaverstash/drive.py    Google Drive OAuth2 uploads
```
