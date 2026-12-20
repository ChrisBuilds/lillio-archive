import subprocess
from pathlib import Path

from .config import Config
from .downloader import sha256_file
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


INVENTORY = """
on run argv
    set albumName to item 1 of argv
    tell application "Photos"
        if not (exists album albumName) then return ""
        set namesList to filename of every media item of album albumName
        set idList to id of every media item of album albumName
    end tell
    set rowsList to {}
    repeat with i from 1 to count namesList
        set end of rowsList to (item i of idList) & tab & (item i of namesList)
    end repeat
    set AppleScript's text item delimiters to linefeed
    return rowsList as text
end run
"""


def inventory(album: str) -> dict[str, list[str]]:
    if not album.strip():
        raise ValueError("Configure photos-album")
    raw = subprocess.run(
        ["osascript", "-", album],
        input=INVENTORY,
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    members: dict[str, list[str]] = {}
    for line in raw.splitlines():
        if not line:
            continue
        uid, name = line.split("\t", 1)
        members.setdefault(name, []).append(uid)
    return members


def _history(m: Manifest, config: Config) -> dict[str, tuple[str, str]]:
    # A filename alone cannot establish that an edited export is in Photos.
    return {
        name: (uid, digest)
        for name, uid, digest in m.connection.execute(
            "SELECT name,photo_id,digest FROM album_items "
            "JOIN batch_items USING(root,batch,name) "
            "WHERE root=? AND album=? ORDER BY batch",
            (str(config.export_dir.resolve()), config.photos_album),
        )
    }


def verify_photos(config: Config) -> RunResult:
    result = RunResult("verify-photos")
    members = inventory(config.photos_album)
    with Manifest(config.manifest_path, snapshot=True) as m:
        known = _history(m, config)
        for row in m.all():
            name = Path(row["filename"]).name
            matches = members.pop(name, [])
            status = (
                "matched"
                if len(matches) == 1
                else "duplicate"
                if matches
                else "missing"
            )
            if (
                len(matches) == 1
                and name in known
                and known[name] != (matches[0], row["sha256"])
            ):
                status = "changed"
            result.add(source_key=row["source_key"], status=status, filename=name)
        for name in members:
            result.add(source_key=name, status="unexpected")
        for batch, state in m.connection.execute(
            "SELECT batch,state FROM imports WHERE root=? AND album=? "
            "AND state!='complete' ",
            (str(config.export_dir.resolve()), config.photos_album),
        ):
            result.add(source_key=batch, status="incomplete", message=state)
    return result


def checked_files(m: Manifest, folder: Path) -> list[Path]:
    key = (str(folder.parent), folder.name)
    db = m.connection
    row = db.execute(
        "SELECT state FROM batches WHERE root=? AND batch=?", key
    ).fetchone()
    if row and row[0] != "published":
        raise ValueError("Unpublished export")
    expected = dict(
        db.execute("SELECT name,digest FROM batch_items WHERE root=? AND batch=?", key)
    )
    if not expected:
        expected = {
            Path(p).name: h
            for p, h in db.execute(
                "SELECT filename,sha256 FROM exports WHERE batch=?", (folder.name,)
            )
            if Path(p).resolve().parent == folder
        }
    files = sorted(
        p
        for p in folder.iterdir()
        if p.suffix.lower() != ".json" and p.name != ".DS_Store"
    )
    supported = {".jpg", ".jpeg", ".png", ".heic", ".mov", ".mp4", ".m4v"}
    if (
        not expected
        or {p.name for p in files} != set(expected)
        or any(
            p.is_symlink()
            or not p.is_file()
            or p.suffix.lower() not in supported
            or sha256_file(p) != expected[p.name]
            for p in files
        )
    ):
        raise ValueError("Export contents differ from ledger or unsupported media")
    return files


def import_photos(
    config: Config, batch: Path | None, *, retry: bool = False
) -> RunResult:
    if batch is None or not config.photos_album.strip():
        raise ValueError("Specify batch and album")
    folder = batch.resolve(strict=True)
    if folder.parent != config.export_dir.resolve() or not folder.name[:8].isdigit():
        raise ValueError("Expected timestamped export")
    key = (str(folder.parent), folder.name, config.photos_album)
    result = RunResult("import-photos", filters={"batch": folder.name, "imported": 0})
    with Manifest(config.manifest_path) as m:
        db = m.connection
        files = checked_files(m, folder)
        before = inventory(config.photos_album)
        previous = db.execute(
            "SELECT state FROM imports WHERE root=? AND batch=? AND album=?", key
        ).fetchone()
        known = _history(m, config)
        for path in files:
            ids = before.get(path.name, [])
            if (
                ids
                and path.name in known
                and known[path.name] != (ids[0], sha256_file(path))
            ):
                raise ValueError(
                    "Photos identity or export hash changed. Review before import."
                )
        missing = [p for p in files if p.name not in before]
        if previous and missing and not retry:
            raise RuntimeError("Check Photos before using --retry-import")
        if any(len(before.get(p.name, [])) > 1 for p in files):
            raise ValueError("Ambiguous album filenames")
        result.filters["submitted"] = len(missing)
        after = before
        if missing:
            db.execute(
                "INSERT OR REPLACE INTO imports VALUES (?,?,?,'started',NULL)", key
            )
            db.commit()
            try:
                for start in range(0, len(missing), 100):
                    chunk = missing[start : start + 100]
                    proc = subprocess.run(
                        ["osascript", "-", config.photos_album, *map(str, chunk)],
                        input=SCRIPT,
                        text=True,
                        capture_output=True,
                        check=True,
                    )
                    result.filters["imported"] += int(proc.stdout.strip())
                after = inventory(config.photos_album)
            except (OSError, ValueError, subprocess.CalledProcessError):
                result.add(
                    source_key=folder.name,
                    status="failed",
                    message="Check Photos before retrying",
                )
                return result
        confirmed = 0
        for p in files:
            ids = after.get(p.name, [])
            if len(ids) == 1:
                confirmed += 1
                db.execute(
                    "INSERT OR REPLACE INTO album_items VALUES(?,?,?,?,?)",
                    (*key, p.name, ids[0]),
                )
                status = "skipped" if p.name in before else "imported"
            else:
                status = "failed"
            result.add(source_key=p.name, status=status)
        result.filters["confirmed"] = confirmed
        db.execute(
            "INSERT OR REPLACE INTO imports VALUES(?,?,?,?,?)",
            (*key, "complete" if confirmed == len(files) else "partial", confirmed),
        )
        db.commit()
    return result
