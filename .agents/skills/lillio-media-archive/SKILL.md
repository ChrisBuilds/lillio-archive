---
name: lillio-media-archive
description: Run or recover an authorized Lillio Archive sync to Apple Photos, audit the monthly feed, or check historical album identities on macOS.
---

# Lillio Archive and Photos

Read the repository AGENTS.md and work from its root. Confirm the intended album
is configured without exposing private settings. Check ffmpeg and ffprobe.
Use the installed environment with `uv run --offline --no-sync lillio-archive`.

- For weekly or routine Photos synchronization, run `sync --photos` once.
  It resumes queued imports and pending exports. Zero new downloads with no
  pending work leaves the export alone. Avoid separate export or import steps.
- For a monthly full scan, run `sync --photos --full-scan`. On success run
  `reconcile` and report metadata drift and upstream differences. For a
  read-only upstream audit alone, run only `reconcile`.
- For an album audit, use `verify-photos`. To compare untracked historical
  originals, preview `reconcile-photos`. Only with authorization to record
  matches, run `reconcile-photos --apply` and then `verify-photos`. Never
  substitute `reconcile --apply`, which rewrites archive data.

If authentication expires, direct the user to the visible browser. On failure,
inspect the private report and resolve the cause before retrying the same
command. Report authentication, ordered JSON `filters.stages` counts, transferred
bytes, album results, discrepancies and report paths without private item details.
