import subprocess
from pathlib import Path

from .config import Config
from .manifest import Manifest
from .results import RunResult

SCRIPT = """
on run argv
    set albumName to item 1 of argv
    set fileList to {}
    repeat with p in rest of argv
        set end of fileList to POSIX file (contents of p) as alias
    end repeat
    tell application "Photos"
        if not (exists album albumName) then make new album named albumName
        set added to import fileList into album albumName skip check duplicates false
        return count of added
    end tell
end run
"""


def import_photos(
    config: Config, batch: Path | None, *, retry: bool = False
) -> RunResult:
    if batch is None or not config.photos_album.strip():
        raise ValueError("Specify --batch and configure photos-album")
    folder = batch.resolve(strict=True)
    if (
        folder.parent != config.export_dir.resolve()
        or not folder.name[:8].isdigit()
        or not folder.is_dir()
    ):
        raise ValueError("Expected a timestamped export directory")
    files = sorted(
        p
        for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() != ".json" and p.name != ".DS_Store"
    )
    supported = {".jpg", ".jpeg", ".png", ".heic", ".mov", ".mp4", ".m4v"}
    if not files or any(
        p.is_symlink() or p.suffix.lower() not in supported for p in files
    ):
        raise ValueError("Empty batch or unsupported media")
    key = (str(folder.parent), folder.name, config.photos_album)
    result = RunResult(
        "import-photos", filters={"batch": folder.name, "submitted": len(files)}
    )
    with Manifest(config.manifest_path) as manifest:
        db = manifest.connection
        batch_row = db.execute(
            "SELECT state FROM batches WHERE root=? AND batch=?", key[:2]
        ).fetchone()
        if batch_row and batch_row[0] != "published":
            raise ValueError("Unpublished export")
        previous = db.execute(
            "SELECT state,imported FROM imports WHERE root=? AND batch=? AND album=?",
            key,
        ).fetchone()
        if previous:
            if previous[0] == "complete":
                result.add(source_key=folder.name, status="skipped")
                result.filters["imported"] = previous[1]
                return result
            if not retry:
                raise RuntimeError("Check Photos before using --retry-import")
        db.execute("INSERT OR REPLACE INTO imports VALUES (?,?,?,'started',NULL)", key)
        db.commit()
        try:
            process = subprocess.run(
                ["osascript", "-", config.photos_album, *map(str, files)],
                input=SCRIPT,
                text=True,
                capture_output=True,
                check=True,
            )
            count = int(process.stdout.strip())
        except (OSError, ValueError, subprocess.CalledProcessError):
            result.add(
                source_key=folder.name,
                status="failed",
                message="Import outcome unknown. Check Photos before retrying.",
            )
            return result
        complete = count == len(files)
        db.execute(
            "UPDATE imports SET state=?,imported=? "
            "WHERE root=? AND batch=? AND album=?",
            ("complete" if complete else "partial", count, *key),
        )
        db.commit()
        result.filters["imported"] = count
        result.add(
            source_key=folder.name,
            status="imported" if complete else "failed",
            message=f"Photos returned {count} of {len(files)} items",
        )
    return result
