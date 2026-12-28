# Lillio Archive

Lillio Archive is a local, incremental archive utility for photos and videos
available through an authorized Lillio parent account.

> [!IMPORTANT]
> This is an unofficial community project. It is not affiliated with, endorsed
> by, or supported by Lillio. Use it only with an account and media you are
> authorized to access.

The tool never asks for or stores a password. Authentication happens in a
persistent local Chromium profile. Browser data, downloaded media, manifests,
logs, reports, and exports are excluded from Git.

## Agent-First Usage

This project was written primarily by AI coding agents and is most easily used
with an agent operating on the user's behalf. For the best experience, clone
the repository, point your coding agent at the project directory, and ask it to
set up, inspect, download, verify, reconcile, or export the archive as needed.

[`AGENTS.md`](AGENTS.md) gives agents project-specific operating and debugging
instructions, including guidance for adapting the browser integration if
Lillio changes its web application. Every operation is also available through
the documented CLI for users who prefer to run commands directly.

## Requirements

- macOS or Linux
- Python 3.11 or newer
- Chromium installed through Playwright
- `ffmpeg` and `ffprobe` for video metadata

Install `ffmpeg` with Homebrew on macOS:

```bash
brew install ffmpeg
```

On Debian or Ubuntu:

```bash
sudo apt-get install ffmpeg
```

## Installation

With `uv`:

```bash
git clone https://github.com/ChrisBuilds/lillio-archive.git
cd lillio-archive
uv sync --extra test
uv run playwright install chromium
```

With a virtual environment and `pip`:

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
playwright install chromium
```

Commands below use `uv run`. In an activated environment, omit `uv run`.

## First Run

Inspect the first authenticated feed page without expanding history or downloading media:

```bash
uv run lillio-archive inspect
```

If the saved session is unavailable, Chromium opens visibly. Sign in normally,
navigate to the activity feed, then return to the terminal. The inspection
report is structural and redacted.

Download the archive:

```bash
uv run lillio-archive download
```

Media is stored under `downloads/YYYY-MM-DD/`. Filenames contain the
authoritative date, sanitized post title, and stable activity ID:

```text
downloads/2025-01-15/2025-01-15_Art-Project_100001.jpg
```

Each file has a JSON sidecar with its title, description, activity ID, source
timestamps, and media type. JPEG metadata is updated without recompressing the
image. Videos are remuxed with `ffmpeg -codec copy` to add title, description,
and creation time without re-encoding.

Routine downloads reuse a previous SHA-256 check while the file's device,
inode, size, modification time and change time match. A missing or changed file
invalidates this shortcut. The `verify` command always reads and hashes every
archived file. Export also checks sidecars and embedded metadata.

A normal run stops at a fully archived page. An interrupted scan, a pending
download or a known file gap disables early stopping. Rerun `download` without
filters to recover. Pending items absent from the feed remain in the report.
Use `--full-scan` to check older history, including possible gaps from versions
that did not record pending work. Raise `--max-expand-actions` if pagination
reaches its limit. Date filters search the full feed. The optional `--new`
cutoff uses the start of the last successful unrestricted discovery. Filtered
runs never advance it.

The CLI takes an exclusive lock on the archive directory. Schema upgrades add
recovery tables on first use. Download dry runs and reconciliation audits use
an in-memory manifest snapshot. They still create diagnostic reports.
Download reports distinguish transferred response bytes from stored file sizes.
A missing sidecar is rebuilt from the manifest if its media hash matches.
Malformed or mismatched sidecars are retained for manual inspection.

```bash
uv run lillio-archive download --since 2025-01-01
uv run lillio-archive download --until 2025-12-31
uv run lillio-archive download --new
uv run lillio-archive download --dry-run
uv run lillio-archive download --full-scan
```

## Routine synchronization

```bash
uv run lillio-archive sync
uv run lillio-archive sync --photos
uv run lillio-archive verify-photos
```

Choose one sync mode. Both run incremental discovery and full archive
verification under one lock. A successful download with new media triggers
an export. A pending export from a previous download also qualifies. An
up-to-date archive with no pending work leaves `latest` unchanged. JSON
reports include counts for each stage, including any recovered imports.

On macOS, `sync --photos` first recovers queued or incomplete imports for
the configured album. It checks the actual files against the export ledger,
submits missing filenames only and audits the album after synchronization.
Plain sync does not queue Photos imports. Use `import-photos` for an existing
export. A sync failure returns a nonzero status. Check the report and rerun
the same command after addressing the cause.

`verify-photos` checks album membership without modifying Photos. The first
comparison uses filenames. Later comparisons also check recorded Photos IDs
and the associated export hashes when available. This does not read original
bytes out of Photos. The report flags missing, unexpected, ambiguous and
changed items, plus incomplete batches. Use a dedicated album to avoid
unrelated items. No command removes items from Photos.

### Scheduled Photos runs

Run `sync --photos` weekly with the configured dedicated album. For a monthly
history check, run the following from the same project and user account.

```bash
uv run lillio-archive sync --photos --full-scan && uv run lillio-archive reconcile
```

The full scan can recover older media. The second command reads the full feed
again to report metadata differences. Review drift and missing upstream items
even when it exits successfully. Keep `--apply` out of scheduled tasks.
For each sync, read the ordered `filters.stages` in its JSON report. Counts at
the top level combine actions on the same files.

### Link historical Photos imports

For items imported before the Photos ledger existed, preview and then record
verified matches once. Use the same album and export root as regular sync.

```bash
uv run lillio-archive reconcile-photos
uv run lillio-archive reconcile-photos --apply
uv run lillio-archive verify-photos
```

The preview uses an in-memory manifest. Both passes ask Photos for unmodified
originals in private temporary batches of up to 50 files under the artifact
directory. Photos may need to fetch originals from iCloud. Temporary copies
are removed after comparison. Neither pass imports media or edits the album.

For each untracked item, a unique filename and Photos ID plus matching SHA-256
hashes for the local file, manifest and Photos original are required. The
preview reports `planned`. Applying records confirmed IDs and digests in the
local manifest, leaving existing identities intact. A nonzero exit can include
successful matches alongside unresolved items. Review the private report before
retrying. Subsequent checks of recorded items use IDs and manifest hashes
without exporting the originals again.

## Preservation and recovery

To keep the original response bytes before embedding metadata, set
`preserve-originals = true` in local configuration or pass
`--preserve-originals` to download or sync. This is off by default. Future
downloads and repairs store independent originals under
`downloads/.originals/` keyed by SHA-256. Identical originals share storage.
Already archived files are left alone. Verification checks retained originals.

Choose a mounted, independent drive with space for a full initial copy.
Keep the backup destination outside the project. Replace the sample paths.

```bash
uv run lillio-archive backup --destination /Volumes/Backup/Lillio
uv run lillio-archive verify-backup --destination /Volumes/Backup/Lillio
uv run lillio-archive restore --destination /Volumes/Backup/Lillio --dry-run
uv run lillio-archive restore --destination /Volumes/Backup/Lillio --restore-dir ~/Recovered-Lillio
uv run lillio-archive verify --download-dir ~/Recovered-Lillio
```

Each backup publishes a timestamped index under `.lillio-backup/` after
checking the copied objects. Snapshots share unchanged objects within the
backup. They never hardlink to the live archive. The snapshot includes a
consistent SQLite copy with history, tracked media, JSON sidecars and retained
originals. Browser sessions, configuration files, reports, export directories
and untracked files are excluded. Treat all backups as private. Keep the whole
repository together, including older objects referenced by newer snapshots.

Verification and restore default to the latest snapshot. Use `--snapshot`
with the exact index filename printed by backup to select a version. Both
verification and dry-run restore stage a full temporary copy, so allow enough
temporary disk space. Restore requires a new directory with an existing
parent. It rewrites media paths in the restored copy and refuses to overwrite
an existing directory. Use separate profile, artifact and export paths when
operating a restored archive independently.

Backups default to plaintext. To encrypt, choose a fresh destination and add
`--encrypt-to YOUR_GPG_KEY_FINGERPRINT` to every backup. GnuPG must be
installed with a usable recipient and matching private key available to
decrypt for verification. Keep a separate secure recovery copy of your key.
File contents and the index are encrypted. Object hashes, sizes and snapshot
times remain visible. Use trusted backup storage.

## Archive Commands

```bash
uv run lillio-archive verify
uv run lillio-archive reconcile
uv run lillio-archive reconcile --apply
uv run lillio-archive report
uv run lillio-archive repair-dates
```

- `verify` checks the database, media, sizes, hashes, sidecars, embedded
  metadata, and orphan files.
- `reconcile` audits the local archive against authoritative Lillio metadata.
  Add `--apply` to update local metadata and filenames. If interrupted, rerun
  the authorized apply command to recover the staged change before downloading.
- `report` writes JSON and CSV archive summaries.
- `repair-dates` preserves compatibility with archives created before
  authoritative year handling was added.

## Generic Export

`export` creates timestamped, media-only batches under `exports/media/`.
Only new or changed media is included. The relative `latest` symlink switches to a complete
batch before the export ledger commits. Rerun `export` after a failed transfer
or publication. Uncommitted items are eligible again. Interrupted directories
are retained for inspection. Preview with `cleanup-exports`. Add `--apply`
to remove tracked, unpublished staging directories only when their files
match existing archive files. Unknown files and published batches are retained. Import only a successfully reported batch.

```bash
uv run lillio-archive export
uv run lillio-archive export --link-mode copy
uv run lillio-archive export --include-sidecars
```

Link modes:

- `auto` tries a hard link and falls back to a copy.
- `hardlink` requires hard-link support and fails otherwise.
- `copy` always creates independent files.

Add `--include-sidecars` for systems that can consume adjacent JSON metadata.
Each batch has a detailed `media-export-*.csv` report under
`artifacts/reports/`.

The output is ordinary filesystem media suitable for manual import into Apple
Photos, Google Photos, Immich, PhotoPrism, Synology Photos, or another archive.
For Apple Photos, use manual import or the optional macOS command below.

### Apple Photos on macOS

Configure `photos-album` under `[lillio-archive]` in the ignored local TOML file,
or set `LILLIO_ARCHIVE_PHOTOS_ALBUM`. Use the exact directory reported by a
successful export. For example, replace the sample timestamp here.

```bash
uv run lillio-archive import-photos --batch exports/media/20260101-120000-000000Z
```

This explicitly invokes Photos, creates the configured album if needed and
keeps duplicate checking enabled. The import ledger tracks each directory
and album separately. A completed import is skipped on subsequent calls.
After a partial import, check the album and repeat the command with
`--retry-import`. The report distinguishes files submitted, items returned by
Photos and total confirmed album members for the batch. An export must still
match its recorded filenames and hashes. Legacy batches require matching
export ledger entries. Export and download never start Photos automatically.

## Configuration

Copy the example and adjust it locally:

```bash
cp lillio-archive.example.toml lillio-archive.toml
```

Precedence is CLI flags, `LILLIO_ARCHIVE_*` environment variables,
`lillio-archive.toml`, then built-in defaults. Paths in TOML are relative to
the configuration file. Other relative paths use the current working
directory. `~` is expanded.

```toml
[lillio-archive]
browser-mode = "auto"
profile-dir = ".lillio-profile"
download-dir = "downloads"
artifact-dir = "artifacts"
export-dir = "exports/media"
max-expand-actions = 500
retry-count = 3
retry-delay = 1.0
```

All paths can also be supplied directly:

```bash
uv run lillio-archive download \
  --profile-dir ~/.local/share/lillio-archive/profile \
  --download-dir ~/Pictures/lillio-archive \
  --artifact-dir ~/.local/state/lillio-archive
```

## Logging And Privacy

Normal output reports stages and progress. Detailed logs default to
`artifacts/lillio-archive.log`; use `--no-log-file` to disable them. URL query
strings and common credential fields are redacted.

```bash
uv run lillio-archive download --verbose
uv run lillio-archive download --quiet
uv run lillio-archive inspect --no-log-file
```

The project does not bypass login, access controls, CAPTCHAs, or rate limits.
Review reports before sharing them because post titles and local filenames may
still be personally meaningful.

## Continuous integration and releases

CI runs the synthetic suite on Linux and macOS with Python 3.11 and 3.14.
Set `LILLIO_TEST_BROWSER=1` after installing Playwright Chromium to run the
offline browser test locally. The encryption test uses a disposable GnuPG home
when GnuPG is installed. CI uploads coverage XML per environment. CodeQL and
the locked dependency audit run on pull requests, main pushes and weekly.
Dependabot checks uv and Actions dependencies weekly.

A pushed version tag matching the package version (for example `v0.1.0`)
publishes a GitHub release with a wheel, source archive and SHA-256 checksums
after the CI matrix succeeds. Ordinary pushes do not publish releases.
