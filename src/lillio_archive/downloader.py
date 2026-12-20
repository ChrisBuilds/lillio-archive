import hashlib
import json
import mimetypes
import os
import random
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from playwright.sync_api import Error as PlaywrightError
from rich import filesize
from rich.progress import (
    BarColumn,
    Progress,
    ProgressColumn,
    Task,
    TaskProgressColumn,
    TimeRemainingColumn,
)
from rich.text import Text

from .browser import LillioBrowser, MediaCandidate
from .config import Config
from .logging_config import get_logger
from .manifest import Manifest, MediaRecord
from .metadata import embed_jpeg_metadata, restore_sidecar, sidecar_error, write_sidecar
from .results import RunResult
from .video_metadata import embed_video_metadata, probe_video

SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
TITLE_SEPARATOR = re.compile(r"[-_.\s]+")
TRANSIENT_STATUSES = {408, 429}
logger = get_logger(__name__)


class ResponseLike(Protocol):
    @property
    def status(self) -> int: ...

    @property
    def ok(self) -> bool: ...

    @property
    def url(self) -> str: ...

    @property
    def headers(self) -> Mapping[str, str]: ...

    def body(self) -> bytes: ...


ManifestRow = sqlite3.Row | Mapping[str, str | int]
MediaGetter = Callable[[str, float], ResponseLike]


class ItemCountColumn(ProgressColumn):
    def render(self, task: Task) -> Text:
        total = int(task.total or 0)
        return Text(f"{int(task.completed)}/{total} items")


class DownloadedBytesColumn(ProgressColumn):
    def render(self, task: Task) -> Text:
        downloaded = int(task.fields.get("downloaded_bytes", 0))
        return Text(f"{filesize.decimal(downloaded)} downloaded")


class ByteThroughputColumn(ProgressColumn):
    def render(self, task: Task) -> Text:
        downloaded = int(task.fields.get("downloaded_bytes", 0))
        elapsed = task.elapsed or 0
        if downloaded <= 0 or elapsed <= 0:
            return Text("-- B/s")
        return Text(f"{filesize.decimal(int(downloaded / elapsed))}/s")


def download_progress(*, disable: bool) -> Progress:
    return Progress(
        TaskProgressColumn(),
        BarColumn(),
        ItemCountColumn(),
        DownloadedBytesColumn(),
        ByteThroughputColumn(),
        TimeRemainingColumn(),
        disable=disable,
    )


def filename_for(url: str, digest: str, content_type: str | None) -> str:
    original = SAFE_NAME.sub("_", Path(urlparse(url).path).name).strip("._")
    extension = mimetypes.guess_extension((content_type or "").split(";")[0]) or ""
    if not original:
        original = f"media{extension}"
    elif not Path(original).suffix and extension:
        original += extension
    return f"{digest[:12]}-{original}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def existing_file_valid(row: ManifestRow) -> bool:
    path = Path(str(row["filename"]))
    return (
        path.is_file()
        and path.stat().st_size == int(row["size_bytes"])
        and sha256_file(path) == str(row["sha256"])
    )


def validated_file(
    manifest: Manifest, row: sqlite3.Row, *, force: bool = False
) -> bool:
    path = Path(row["filename"])
    try:
        stat = path.stat()
        if stat.st_size != row["size_bytes"] or not path.is_file():
            return False
        stamp = str(
            (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        )
        params = (row["source_key"], stamp, row["sha256"])
        db = manifest.connection
        if (
            not force
            and db.execute(
                "SELECT 1 FROM validation WHERE source_key=? AND stamp=? AND sha256=?",
                params,
            ).fetchone()
        ):
            return True
        if not existing_file_valid(row):
            return False
        db.execute("INSERT OR REPLACE INTO validation VALUES (?,?,?)", params)
        return True
    except OSError:
        return False


def valid_archive_source_keys(config: Config, *, dry_run: bool = False) -> set[str]:
    if not config.manifest_path.exists():
        return set()
    with Manifest(config.manifest_path, snapshot=dry_run) as manifest:
        if manifest.state("move"):
            raise RuntimeError(
                "Interrupted reconciliation. Resume reconcile --apply first."
            )
        if manifest.state("scan") or manifest.pending():
            return set()
        keys = set()
        for row in manifest.all():
            if not validated_file(manifest, row) or sidecar_error(
                Path(row["filename"]), row["source_key"]
            ):
                manifest.connection.commit()
                return set()
            keys.add(row["source_key"])
        manifest.connection.commit()
        keys.update(
            r[0]
            for r in manifest.connection.execute(
                "SELECT aliases.source_key FROM aliases JOIN media USING(sha256)"
            )
        )
    logger.info(
        "Validated %d archived media item(s) for incremental pagination",
        len(keys),
    )
    return keys


def response_filename(
    response: ResponseLike,
    source_url: str,
    digest: str,
) -> str:
    disposition = response.headers.get("content-disposition", "")
    match = re.search(
        r"""filename\*?=(?:UTF-8''|["']?)([^"';]+)""",
        disposition,
        re.IGNORECASE,
    )
    if match:
        name = SAFE_NAME.sub("_", match.group(1)).strip("._")
        if name:
            return f"{digest[:12]}-{name}"
    return filename_for(source_url, digest, response.headers.get("content-type"))


def title_filename(
    *,
    title: str | None,
    activity_date: str | None,
    activity_id: str,
    fallback_filename: str,
) -> str:
    suffix = Path(fallback_filename).suffix.lower()
    normalized = SAFE_NAME.sub("-", title or "").strip("-._")
    normalized = TITLE_SEPARATOR.sub("-", normalized)[:100].rstrip("-")
    return (
        "_".join(
            [
                activity_date or "unknown-date",
                normalized or "untitled",
                activity_id,
            ]
        )
        + suffix
    )


def candidate_in_range(
    candidate: MediaCandidate,
    *,
    since: date | None,
    until: date | None,
    created_after: datetime | None,
) -> bool:
    activity = (
        date.fromisoformat(candidate.activity_date) if candidate.activity_date else None
    )
    if since and (activity is None or activity < since):
        return False
    if until and (activity is None or activity > until):
        return False
    if created_after:
        if not candidate.created_at:
            return True
        created = datetime.fromisoformat(candidate.created_at)
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if created < created_after:
            return False
    return True


def _dispose(response: ResponseLike) -> None:
    dispose = getattr(response, "dispose", None)
    if dispose:
        try:
            dispose()
        except PlaywrightError:
            logger.warning("Unable to release media response")


def request_with_retry(
    get_media: MediaGetter,
    candidate: MediaCandidate,
    config: Config,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> ResponseLike:
    last_error: Exception | None = None
    for attempt in range(config.retry_count + 1):
        try:
            response = get_media(candidate.source_url, 60_000)
            if response.url.endswith("/login") or "text/html" in response.headers.get(
                "content-type", ""
            ):
                _dispose(response)
                raise RuntimeError("Lillio session expired during media download")
            if response.ok:
                return response
            _dispose(response)
            if response.status not in TRANSIENT_STATUSES and response.status < 500:
                raise RuntimeError(f"Media request failed with HTTP {response.status}")
            last_error = RuntimeError(
                f"Transient media response HTTP {response.status}"
            )
        except PlaywrightError as error:
            last_error = error
        if attempt < config.retry_count:
            delay = config.retry_delay * (2**attempt) + random.uniform(0, 0.25)
            logger.warning(
                "Retrying activity %s after attempt %d/%d in %.2fs: %s",
                candidate.activity_id,
                attempt + 1,
                config.retry_count + 1,
                delay,
                last_error,
            )
            sleep(delay)
    raise RuntimeError(
        f"Media request failed after {config.retry_count + 1} attempts: {last_error}"
    )


def _write_media(
    response: ResponseLike,
    candidate: MediaCandidate,
    config: Config,
    result: RunResult,
    manifest: Manifest,
) -> tuple[Path, int, str]:
    body = response.body()
    result.transferred_bytes += len(body)
    if not body:
        raise RuntimeError("Downloaded media response was empty")
    content_type = response.headers.get("content-type", "")
    if not content_type.startswith(candidate.media_type + "/"):
        raise RuntimeError(f"Unexpected media content type: {content_type!r}")
    raw_digest = hashlib.sha256(body).hexdigest()
    fallback = response_filename(response, candidate.source_url, raw_digest)
    if Path(fallback).suffix.lower() in {".image", ".video", ""}:
        suffix = mimetypes.guess_extension(content_type.split(";")[0])
        if suffix:
            fallback = str(Path(fallback).with_suffix(suffix))
    filename = title_filename(
        title=candidate.title,
        activity_date=candidate.activity_date,
        activity_id=candidate.activity_id,
        fallback_filename=fallback,
    )
    destination = config.download_dir / (candidate.activity_date or "unknown-date")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination.chmod(0o700)
    path = destination / filename
    temporary = destination / f".{Path(filename).stem}.part{Path(filename).suffix}"
    if temporary.is_symlink():
        raise ValueError("Unexpected temporary symlink")
    try:
        temporary.write_bytes(body)
        temporary.chmod(0o600)
        embedded = embed_jpeg_metadata(
            temporary,
            title=candidate.title,
            description=candidate.description,
            activity_date=candidate.activity_date,
        )
        if candidate.media_type == "video":
            embedded = embed_video_metadata(
                temporary,
                title=candidate.title,
                description=candidate.description,
                activity_date=candidate.activity_date,
            )

            tags = probe_video(temporary)
            if tags is None or (
                candidate.activity_date
                and not str(tags.get("creation_time", "")).startswith(
                    candidate.activity_date
                )
            ):
                raise ValueError("Invalid video or missing creation metadata")
        elif content_type.split(";")[0] == "image/jpeg" and (
            not embedded or not body.endswith(b"\xff\xd9")
        ):
            raise ValueError("Invalid JPEG or missing metadata")
        if config.preserve_originals:
            from tempfile import NamedTemporaryFile

            folder = config.download_dir / ".originals"
            if folder.is_symlink():
                raise ValueError("Unexpected originals symlink")
            folder.mkdir(mode=0o700, exist_ok=True)
            original = folder / raw_digest
            if original.exists():
                if original.is_symlink() or sha256_file(original) != raw_digest:
                    raise ValueError("Stored original is corrupt")
            else:
                with NamedTemporaryFile(dir=folder, delete=False) as f:
                    f.write(body)
                Path(f.name).replace(original)
            manifest.connection.execute(
                "INSERT OR IGNORE INTO originals VALUES (?,?)",
                (candidate.source_key, raw_digest),
            )
            manifest.connection.commit()
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    sidecar = write_sidecar(
        path,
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
    final_size = path.stat().st_size
    final_hash = sha256_file(path)
    logger.debug("Wrote media=%s sidecar=%s", path, sidecar)
    return path, final_size, final_hash


def download_discovered(
    browser: LillioBrowser,
    config: Config,
    *,
    since: date | None = None,
    until: date | None = None,
    new_only: bool = False,
    dry_run: bool = False,
    full_scan: bool = False,
    started_at: str | None = None,
) -> RunResult:
    result = RunResult(
        command="download",
        filters={
            "since": since.isoformat() if since else None,
            "until": until.isoformat() if until else None,
            "new": new_only,
            "dry_run": dry_run,
            "full_scan": full_scan,
        },
    )
    with Manifest(config.manifest_path, snapshot=dry_run) as manifest:
        if manifest.state("move"):
            raise RuntimeError(
                "Interrupted reconciliation. Resume reconcile --apply first."
            )
        if started_at:
            result.started_at = started_at
        db = manifest.connection
        outstanding = manifest.pending()
        created_after = None
        if new_only and not outstanding and not manifest.state("recovering"):
            previous = manifest.state("watermark")
            if previous:
                created_after = datetime.fromisoformat(previous)
        candidates = [
            item
            for item in browser.discover_media()
            if (item.source_key in outstanding and not since and not until)
            or candidate_in_range(
                item,
                since=since,
                until=until,
                created_after=created_after,
            )
        ]
        db.executemany(
            "INSERT OR IGNORE INTO pending VALUES (?)",
            [(c.source_key,) for c in candidates],
        )
        db.commit()
        progress = download_progress(disable=not sys.stdout.isatty())
        with progress:
            task = progress.add_task(
                "Archiving",
                total=len(candidates),
                downloaded_bytes=0,
            )
            for candidate in candidates:
                row = manifest.get(candidate.source_key)
                if not row:
                    alias = db.execute(
                        "SELECT media.* FROM aliases JOIN media USING(sha256) "
                        "WHERE aliases.source_key=? AND aliases.fingerprint=?",
                        (candidate.source_key, candidate.metadata_fingerprint),
                    ).fetchone()
                    if alias and validated_file(manifest, alias):
                        result.add(
                            source_key=candidate.source_key,
                            status="skipped",
                            filename=alias["filename"],
                            bytes=alias["size_bytes"],
                        )
                        progress.advance(task)
                        continue
                if row and validated_file(manifest, row, force=full_scan):
                    path = Path(row["filename"])
                    problem = sidecar_error(path, candidate.source_key)
                    if problem:
                        try:
                            if problem != "sidecar missing":
                                raise ValueError(
                                    problem + "; manual inspection required"
                                )
                            if not dry_run:
                                restore_sidecar(row)
                            result.add(
                                source_key=candidate.source_key,
                                status="planned" if dry_run else "repaired",
                                filename=str(path),
                                message="restore missing sidecar",
                            )
                        except Exception as error:
                            result.add(
                                source_key=candidate.source_key,
                                status="failed",
                                message=str(error),
                            )
                        progress.advance(task)
                        continue
                    result.add(
                        source_key=candidate.source_key,
                        status="skipped",
                        filename=row["filename"],
                        bytes=row["size_bytes"],
                    )
                    manifest.update(
                        candidate.source_key,
                        last_seen_at=datetime.now(UTC).isoformat(),
                    )
                    progress.advance(task)
                    continue
                if dry_run:
                    result.add(
                        source_key=candidate.source_key,
                        status="planned",
                        message="would download or repair",
                    )
                    progress.advance(task)
                    continue
                try:
                    response = request_with_retry(
                        lambda url, timeout: browser.context.request.get(
                            url,
                            timeout=timeout,
                        ),
                        candidate,
                        config,
                    )
                    try:
                        path, size, digest = _write_media(
                            response, candidate, config, result, manifest
                        )
                    finally:
                        _dispose(response)
                    progress.update(
                        task,
                        downloaded_bytes=(result.transferred_bytes),
                    )
                    if manifest.contains_hash(digest) and not row:
                        result.add(
                            source_key=candidate.source_key,
                            status="duplicate",
                            filename=str(path),
                            bytes=size,
                        )
                        db.execute(
                            "INSERT OR REPLACE INTO aliases VALUES (?,?,?)",
                            (
                                candidate.source_key,
                                digest,
                                candidate.metadata_fingerprint,
                            ),
                        )
                        db.commit()
                        path.unlink(missing_ok=True)
                        path.with_name(f"{path.name}.json").unlink(missing_ok=True)
                    else:
                        if not row:
                            manifest.set_state("needs_export", "1")
                        manifest.add(
                            MediaRecord(
                                source_key=candidate.source_key,
                                source_url=candidate.source_url,
                                activity_date=candidate.activity_date,
                                activity_date_source=candidate.activity_date_source,
                                media_type=response.headers.get("content-type"),
                                title=candidate.title,
                                description=candidate.description,
                                filename=str(path),
                                sha256=digest,
                                size_bytes=size,
                                list_date=candidate.list_date,
                                created_at=candidate.created_at,
                                updated_at=candidate.updated_at,
                                metadata_fingerprint=candidate.metadata_fingerprint,
                                last_seen_at=datetime.now(UTC).isoformat(),
                                verification_state="unverified",
                            )
                        )
                        result.add(
                            source_key=candidate.source_key,
                            status="downloaded" if row is None else "repaired",
                            filename=str(path),
                            bytes=size,
                        )
                except Exception as error:
                    logger.error("Activity %s failed: %s", candidate.activity_id, error)
                    if row:
                        manifest.update(
                            candidate.source_key,
                            failure_details=str(error),
                            verification_state="failed",
                        )
                    result.add(
                        source_key=candidate.source_key,
                        status="failed",
                        message=str(error),
                    )
                progress.advance(task)

        if getattr(browser, "truncated", False):
            result.add(
                source_key="pagination",
                status="failed",
                message="Pagination limit reached; older media may remain",
            )
        db.executemany(
            "DELETE FROM pending WHERE source_key=?",
            [
                (item.source_key,)
                for item in result.items
                if item.status in {"downloaded", "repaired", "duplicate", "skipped"}
            ],
        )
        if not since and not until:
            for key in manifest.pending() - {c.source_key for c in candidates}:
                result.add(
                    source_key=key,
                    status="failed",
                    message="Pending item absent from feed",
                )
            if not result.failed:
                manifest.set_state("scan", None)
                manifest.set_state("recovering", None)
                manifest.set_state("watermark", result.started_at)
        result.finish()
        if not dry_run:
            manifest.record_run(
                command="download",
                started_at=result.started_at,
                finished_at=result.finished_at or result.started_at,
                filters_json=json.dumps(result.filters),
                totals_json=json.dumps(result.counts),
                bytes_count=result.transferred_bytes,
                status="failed" if result.failed else "success",
            )
    return result
