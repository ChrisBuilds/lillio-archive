import csv
import json
import os
import shutil
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

import piexif

from .browser import MediaCandidate
from .config import Config
from .downloader import sha256_file, title_filename, validated_file
from .logging_config import get_logger
from .manifest import Manifest
from .metadata import embed_jpeg_metadata, sidecar_error, sidecar_path, write_sidecar
from .results import RunResult
from .storage import atomic_text
from .video_metadata import embed_video_metadata, probe_video, tools_available

logger = get_logger(__name__)


def _create_export_batch(root: Path) -> tuple[str, Path]:
    stem = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%fZ")
    for suffix in range(1000):
        name = stem if suffix == 0 else f"{stem}-{suffix}"
        path = root / (".building-" + name)
        if (root / name).exists():
            continue
        try:
            path.mkdir(mode=0o700)
            return name, path
        except FileExistsError:
            continue
    raise RuntimeError("Could not allocate a unique media export batch")


def _transfer_file(source: Path, target: Path, link_mode: str) -> str:
    if link_mode == "copy":
        shutil.copy2(source, target)
        return "copy"
    if link_mode == "hardlink":
        os.link(source, target)
        return "hardlink"
    try:
        os.link(source, target)
        return "hardlink"
    except OSError:
        shutil.copy2(source, target)
        return "copy"


def _metadata_limitations(path: Path) -> str:
    if path.suffix.lower() in {".jpg", ".jpeg", ".mov", ".mp4", ".m4v"}:
        return ""
    return "embedded metadata support varies; canonical metadata is in the sidecar"


def verify_archive(config: Config, *, force: bool = True) -> RunResult:
    result = RunResult(command="verify")
    referenced: set[Path] = set()
    with Manifest(config.manifest_path) as manifest:
        for key, digest in manifest.connection.execute("SELECT * FROM originals"):
            original = config.download_dir / ".originals" / digest
            referenced.add(original.resolve())
            if (
                not original.is_file()
                or original.is_symlink()
                or sha256_file(original) != digest
            ):
                result.add(
                    source_key=key,
                    status="corrupt",
                    message="Original missing or damaged",
                )
        integrity = manifest.integrity_check()
        if integrity != "ok":
            result.add(source_key="manifest", status="corrupt", message=integrity)
        for row in manifest.all():
            path = Path(row["filename"])
            referenced.add(path.resolve())
            referenced.add(sidecar_path(path).resolve())
            errors = []
            if not path.is_file():
                errors.append("media missing")
            else:
                if path.stat().st_size != row["size_bytes"]:
                    errors.append("size mismatch")
                if not validated_file(manifest, row, force=force):
                    errors.append("hash mismatch")
            problem = sidecar_error(path, row["source_key"])
            if problem:
                errors.append(problem)
            if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg"}:
                try:
                    exif = piexif.load(str(path))
                    if row["activity_date"] and not exif["Exif"].get(
                        piexif.ExifIFD.DateTimeOriginal
                    ):
                        errors.append("JPEG date metadata missing")
                except Exception:
                    errors.append("JPEG metadata invalid")
            if path.is_file() and path.suffix.lower() in {".mov", ".mp4", ".m4v"}:
                if not tools_available():
                    errors.append("ffmpeg/ffprobe unavailable")
                else:
                    tags = probe_video(path)
                    if not tags:
                        errors.append("video metadata missing")
                    elif row["activity_date"] and not str(
                        tags.get("creation_time", "")
                    ).startswith(row["activity_date"]):
                        errors.append("video creation date mismatch")
            status = "corrupt" if errors else "verified"
            result.add(
                source_key=row["source_key"],
                status=status,
                filename=str(path),
                bytes=path.stat().st_size if path.is_file() else 0,
                message="; ".join(errors) or None,
            )
            manifest.update(
                row["source_key"],
                verification_state=status,
                failure_details="; ".join(errors) or None,
            )

    if config.download_dir.exists():
        for path in config.download_dir.rglob("*"):
            resolved_path = path.resolve()
            if not path.is_file() or resolved_path == config.manifest_path.resolve():
                continue
            if path.name == ".DS_Store":
                continue
            if resolved_path not in referenced:
                result.add(
                    source_key=f"orphan:{path}",
                    status="corrupt",
                    filename=str(path),
                    message="orphaned file",
                )
    result.finish()
    return result


def _prepare_move(manifest: Manifest, old: Path, new: Path, digest: str) -> Path:
    if sha256_file(old) != digest:
        raise ValueError("Refusing to reconcile corrupt media")
    if old != new and (new.exists() or sidecar_path(new).exists()):
        raise FileExistsError("Reconcile destination exists")
    folder = manifest.path.parent / ".reconcile-work"
    if folder.exists():
        raise FileExistsError(folder)
    manifest.set_state("move", json.dumps([str(old), str(new), "prepared"]))
    manifest.connection.commit()
    folder.mkdir(mode=0o700)
    stage = folder / ("media" + old.suffix)
    if old == new:
        os.link(old, folder / "original")
        if sidecar_path(old).exists():
            os.link(sidecar_path(old), folder / "original.json")
    shutil.copy2(old, stage)
    return stage


def _finish_move(manifest: Manifest) -> None:
    journal = manifest.state("move")
    if not journal:
        return
    original, target, status = json.loads(journal)
    old, new = Path(original), Path(target)
    folder = manifest.path.parent / ".reconcile-work"
    if status == "prepared" and old == new:
        for name, dest in (("original", old), ("original.json", sidecar_path(old))):
            backup = folder / name
            if backup.exists():
                backup.replace(dest)
    elif old != new:
        obsolete = old if status == "committed" else new
        obsolete.unlink(missing_ok=True)
        sidecar_path(obsolete).unlink(missing_ok=True)
    if folder.exists():
        stage = folder / ("media" + old.suffix)
        for temp in (
            folder / (".media.metadata" + old.suffix),
            stage,
            sidecar_path(stage),
            folder / "original",
            folder / "original.json",
        ):
            temp.unlink(missing_ok=True)
        folder.rmdir()
    manifest.set_state("move", None)
    manifest.connection.commit()


def reconcile_archive(
    config: Config,
    candidates: Iterable[MediaCandidate],
    *,
    apply: bool,
) -> RunResult:
    result = RunResult(command="reconcile", filters={"apply": apply})
    upstream = {item.source_key: item for item in candidates}
    with Manifest(config.manifest_path, snapshot=not apply) as manifest:
        if apply:
            _finish_move(manifest)
        existing = {row["source_key"]: row for row in manifest.all()}
        for source_key, row in existing.items():
            candidate = upstream.get(source_key)
            if candidate is None:
                result.add(
                    source_key=source_key,
                    status="missing_upstream",
                    filename=row["filename"],
                )
                continue
            if candidate.activity_date_source != "journal_api":
                result.add(
                    source_key=source_key,
                    status="failed",
                    filename=row["filename"],
                    message="authoritative journal API date unavailable",
                )
                continue
            changes = {}
            comparisons = {
                "source_url": candidate.source_url,
                "activity_date": candidate.activity_date,
                "activity_date_source": candidate.activity_date_source,
                "title": candidate.title,
                "description": candidate.description,
                "list_date": candidate.list_date,
                "created_at": candidate.created_at,
                "updated_at": candidate.updated_at,
                "metadata_fingerprint": candidate.metadata_fingerprint,
            }
            for name, value in comparisons.items():
                if row[name] != value:
                    changes[name] = value
            if not changes:
                if apply:
                    manifest.update(
                        source_key,
                        last_seen_at=datetime.now(UTC).isoformat(),
                    )
                result.add(
                    source_key=source_key,
                    status="unchanged",
                    filename=row["filename"],
                )
                continue
            if apply:
                old_path = Path(row["filename"])
                new_name = title_filename(
                    title=candidate.title,
                    activity_date=candidate.activity_date,
                    activity_id=candidate.activity_id,
                    fallback_filename=old_path.name,
                )
                new_path = (
                    config.download_dir
                    / (candidate.activity_date or "unknown-date")
                    / new_name
                )
                try:
                    new_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    stage = _prepare_move(manifest, old_path, new_path, row["sha256"])
                    embedded = embed_jpeg_metadata(
                        stage,
                        title=candidate.title,
                        description=candidate.description,
                        activity_date=candidate.activity_date,
                    )
                    if candidate.media_type == "video":
                        embedded = embed_video_metadata(
                            stage,
                            title=candidate.title,
                            description=candidate.description,
                            activity_date=candidate.activity_date,
                        )
                    if (
                        stage.suffix.lower()
                        in {".jpg", ".jpeg", ".mov", ".mp4", ".m4v"}
                        and not embedded
                    ):
                        raise ValueError("Could not embed changed metadata")
                    write_sidecar(
                        stage,
                        {
                            "activity_date": candidate.activity_date,
                            "activity_date_source": candidate.activity_date_source,
                            "activity_id": candidate.activity_id,
                            "created_at": candidate.created_at,
                            "description": candidate.description,
                            "embedded_in_media": embedded,
                            "list_date": candidate.list_date,
                            "media_type": candidate.media_type,
                            "source_url": candidate.source_url,
                            "title": candidate.title,
                            "updated_at": candidate.updated_at,
                        },
                    )
                    changes.update(
                        {
                            "filename": str(new_path),
                            "sha256": sha256_file(stage),
                            "size_bytes": stage.stat().st_size,
                            "last_seen_at": datetime.now(UTC).isoformat(),
                            "failure_details": None,
                        }
                    )
                    stage.replace(new_path)
                    sidecar_path(stage).replace(sidecar_path(new_path))
                    manifest.set_state(
                        "move", json.dumps([str(old_path), str(new_path), "committed"])
                    )
                    manifest.update(source_key, **changes)
                except Exception as error:
                    manifest.connection.rollback()
                    _finish_move(manifest)
                    result.add(
                        source_key=source_key, status="failed", message=str(error)
                    )
                    continue
                _finish_move(manifest)
                status = "reconciled"
            else:
                status = "drift"
            result.add(
                source_key=source_key,
                status=status,
                filename=changes.get("filename", row["filename"]),
                message=", ".join(sorted(changes)),
            )
        aliases = {
            r[0]: r[1]
            for r in manifest.connection.execute(
                "SELECT aliases.source_key,fingerprint FROM aliases "
                "JOIN media USING(sha256)"
            )
        }
        for source_key in upstream.keys() - existing.keys():
            if aliases.get(source_key) == upstream[source_key].metadata_fingerprint:
                result.add(source_key=source_key, status="duplicate")
                continue
            result.add(source_key=source_key, status="new_upstream")
    result.finish()
    return result


def export_archive(
    config: Config,
    *,
    link_mode: str = "auto",
    include_sidecars: bool = False,
    queue_photos: bool = False,
) -> RunResult:
    if link_mode not in {"auto", "hardlink", "copy"}:
        raise ValueError("link_mode must be auto, hardlink, or copy")
    verification = verify_archive(config, force=False)
    result = RunResult(
        command="export",
        filters={
            "link_mode": link_mode,
            "include_sidecars": include_sidecars,
        },
    )
    if verification.failed:
        for item in verification.items:
            if item.status in {"failed", "corrupt"}:
                result.add(
                    source_key=item.source_key,
                    status=item.status,
                    filename=item.filename,
                    bytes=item.bytes,
                    message=item.message,
                )
        result.finish()
        return result
    config.export_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    config.export_dir.chmod(0o700)
    root = config.export_dir
    latest = root / "latest"
    if latest.exists() and not latest.is_symlink():
        raise RuntimeError(f"Cannot replace non-symlink export path: {latest}")
    batch_name, staging = _create_export_batch(root)
    batch_dir = root / batch_name
    result.filters["batch"] = batch_name
    report = config.report_dir / f"media-export-{batch_name}.csv"
    with Manifest(config.manifest_path) as manifest:
        db = manifest.connection
        # Incomplete batches never contribute to the skip ledger.
        db.execute(
            "UPDATE batches SET state='interrupted' WHERE root=? AND state='building'",
            (str(root),),
        )
        db.execute(
            "INSERT INTO batches VALUES (?,?,'building')", (str(root), batch_name)
        )
        db.commit()
        with atomic_text(report) as stream:
            writer = csv.writer(stream)
            writer.writerow(
                [
                    "source_key",
                    "status",
                    "filename",
                    "bytes",
                    "sha256",
                    "mime_type",
                    "activity_date",
                    "transfer_method",
                    "metadata_limitations",
                ]
            )
            for row in manifest.all():
                source = Path(row["filename"])
                key = row["source_key"]
                previous = manifest.get_export(key)
                paths = [root / source.name]
                if previous and previous["sha256"] == row["sha256"]:
                    paths.insert(0, Path(previous["filename"]))
                for target in paths:
                    if not target.is_relative_to(root) or not target.is_file():
                        continue
                    if target.stat().st_size != row["size_bytes"]:
                        continue
                    if (
                        not target.samefile(source)
                        and sha256_file(target) != row["sha256"]
                    ):
                        continue
                    if include_sidecars and (
                        not sidecar_path(target).is_file()
                        or sidecar_path(target).read_bytes()
                        != sidecar_path(source).read_bytes()
                    ):
                        continue
                    status = "skipped"
                    method = ""
                    if target.parent == root:
                        method = "legacy"
                        manifest.record_export(
                            source_key=key,
                            sha256=row["sha256"],
                            filename=str(target),
                            batch="legacy",
                            commit=False,
                        )
                    break
                else:
                    staged = staging / source.name
                    if staged.exists():
                        staged = (
                            staging
                            / f"{source.stem}-{key.split(':')[0]}{source.suffix}"
                        )
                    if staged.exists():
                        raise FileExistsError(staged)
                    method = _transfer_file(source, staged, link_mode)
                    if include_sidecars:
                        _transfer_file(
                            sidecar_path(source), sidecar_path(staged), link_mode
                        )
                    target = batch_dir / staged.name
                    db.execute(
                        "INSERT INTO batch_items VALUES (?,?,?,?,?)",
                        (str(root), batch_name, target.name, key, row["sha256"]),
                    )
                    status = "exported"
                    manifest.record_export(
                        source_key=key,
                        sha256=row["sha256"],
                        filename=str(target),
                        batch=batch_name,
                        commit=False,
                    )
                result.add(
                    source_key=key,
                    status=status,
                    filename=str(target),
                    bytes=row["size_bytes"],
                    message=method or None,
                )
                writer.writerow(
                    [
                        key,
                        status,
                        os.path.relpath(target, root),
                        row["size_bytes"],
                        row["sha256"],
                        row["media_type"] or "",
                        row["list_date"] or row["activity_date"] or "",
                        method,
                        _metadata_limitations(source),
                    ]
                )
        manifest.set_state("needs_export", None)
        if queue_photos and result.counts.get("exported"):
            db.execute(
                "INSERT INTO imports VALUES (?,?,?,'queued',NULL)",
                (str(root.resolve()), batch_name, config.photos_album),
            )
        staging.rename(batch_dir)
        temporary = root / f".latest-{batch_name}"
        temporary.symlink_to(batch_name, target_is_directory=True)
        try:
            os.replace(temporary, latest)
        finally:
            temporary.unlink(missing_ok=True)
        db.execute(
            "UPDATE batches SET state='published' WHERE root=? AND batch=?",
            (str(root), batch_name),
        )
        db.commit()
    logger.info("Media export batch ready: %s", batch_dir)
    result.finish()
    return result


def archive_report(config: Config) -> RunResult:
    result = RunResult(command="report")
    with Manifest(config.manifest_path) as manifest:
        for row in manifest.all():
            result.add(
                source_key=row["source_key"],
                status=row["verification_state"] or "unverified",
                filename=row["filename"],
                bytes=row["size_bytes"],
                message=row["failure_details"],
            )
    result.finish()
    return result


def cleanup_exports(config: Config, *, apply: bool = False) -> RunResult:
    """Only discard tracked, unpublished staging directories with intact sources."""
    import re

    result = RunResult("cleanup-exports", filters={"apply": apply})
    root = config.export_dir
    with Manifest(config.manifest_path, snapshot=not apply) as manifest:
        db = manifest.connection
        sources = {
            Path(row["filename"]).name: Path(row["filename"]) for row in manifest.all()
        }
        sources.update(
            {sidecar_path(p).name: sidecar_path(p) for p in list(sources.values())}
        )
        for (name,) in db.execute(
            "SELECT batch FROM batches WHERE root=? "
            "AND state IN ('building','interrupted')",
            (str(root),),
        ).fetchall():
            if not re.fullmatch(r"\d{8}-\d{6}-\d{6}Z(?:-\d+)?", name):
                continue
            folder = root / (".building-" + name)
            if folder.is_symlink() or not folder.is_dir():
                continue
            if (root / "latest").resolve() == folder.resolve():
                continue
            if any(
                p.is_symlink()
                or not p.is_file()
                or p.name not in sources
                or not sources[p.name].is_file()
                or sha256_file(p) != sha256_file(sources[p.name])
                for p in folder.iterdir()
            ):
                result.add(
                    source_key=name, status="failed", message="Unmatched files retained"
                )
                continue
            if apply:
                shutil.rmtree(folder)
                db.execute(
                    "UPDATE batches SET state='cleaned' WHERE root=? AND batch=?",
                    (str(root), name),
                )
                db.commit()
            result.add(source_key=name, status="cleaned" if apply else "planned")
    return result
