import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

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
    scope = (str(config.export_dir.resolve()), config.photos_album)
    history = {
        name: (uid, digest)
        for name, uid, digest in m.connection.execute(
            "SELECT name,photo_id,digest FROM photo_baselines WHERE root=? AND album=?",
            scope,
        )
    }
    return history | {
        name: (uid, digest)
        for name, uid, digest in m.connection.execute(
            "SELECT name,photo_id,digest FROM album_items "
            "JOIN batch_items USING(root,batch,name) "
            "WHERE root=? AND album=? ORDER BY batch",
            scope,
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


EXPORT_ORIGINALS = """
on run argv
    set dest to POSIX file (item 1 of argv) as alias
    set selectedItems to {}
    tell application "Photos"
        repeat with uid in rest of argv
            set end of selectedItems to media item id (contents of uid)
        end repeat
        with timeout of 600 seconds
            export selectedItems to dest with using originals
        end timeout
    end tell
end run
"""


def original_hashes(folder: Path, ids: list[str]) -> dict[str, str]:
    subprocess.run(
        ["osascript", "-", str(folder), *ids],
        input=EXPORT_ORIGINALS,
        text=True,
        capture_output=True,
        check=True,
    )
    return {
        p.name: sha256_file(p)
        for p in folder.iterdir()
        if not p.is_symlink() and p.is_file()
    }


def reconcile_photos(config: Config, *, apply: bool = False) -> RunResult:
    """Bind historical album IDs only after comparing unmodified originals."""
    result = RunResult("reconcile-photos", filters={"apply": apply})
    album = config.photos_album
    root = str(config.export_dir.resolve())
    members = inventory(album)
    with Manifest(config.manifest_path, snapshot=not apply) as m:
        known = _history(m, config)
        rows = list(m.all())
        names = Counter(Path(row["filename"]).name for row in rows)
        ids = Counter(uid for values in members.values() for uid in values)
        pending = []
        for row in rows:
            path = Path(row["filename"])
            name = path.name
            matches = members.get(name, [])
            digest = row["sha256"]
            if not matches:
                status = "missing"
            elif names[name] != 1 or len(matches) != 1 or ids[matches[0]] != 1:
                status = "duplicate"
            elif name in known:
                status = "matched" if known[name] == (matches[0], digest) else "changed"
            elif not path.is_file() or path.is_symlink() or sha256_file(path) != digest:
                status = "corrupt"
            else:
                pending.append((row["source_key"], name, matches[0], digest))
                continue
            result.add(source_key=row["source_key"], filename=name, status=status)
        for name in members.keys() - names.keys():
            result.add(source_key=name, status="unexpected")
        if not pending:
            return result

        config.artifact_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        confirmed = []
        for start in range(0, len(pending), 50):
            chunk = pending[start : start + 50]
            try:
                with TemporaryDirectory(dir=config.artifact_dir) as folder:
                    hashes = original_hashes(Path(folder), [item[2] for item in chunk])
            except (OSError, subprocess.CalledProcessError):
                result.add(
                    source_key="photos",
                    status="failed",
                    message="Cannot read Photos originals. Check Photos access.",
                )
                return result
            for key, name, uid, digest in chunk:
                if hashes.get(name) == digest:
                    confirmed.append((key, name, uid, digest))
                else:
                    result.add(
                        source_key=key,
                        filename=name,
                        status="changed" if name in hashes else "missing",
                    )
        if apply and confirmed:
            current = inventory(album)
            if current != members:
                result.add(
                    source_key="photos",
                    status="failed",
                    message="Album changed during comparison. Retry.",
                )
                return result
            m.connection.executemany(
                "INSERT INTO photo_baselines VALUES (?,?,?,?,?)",
                [
                    (root, album, name, uid, digest)
                    for _, name, uid, digest in confirmed
                ],
            )
            m.connection.commit()
        for key, name, _, _ in confirmed:
            result.add(
                source_key=key, filename=name, status="recorded" if apply else "planned"
            )
    return result
