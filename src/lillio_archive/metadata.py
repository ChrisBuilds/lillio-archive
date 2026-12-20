import json
from datetime import datetime
from pathlib import Path
from typing import Any

import piexif

from .logging_config import get_logger
from .storage import write_text

logger = get_logger(__name__)


def sidecar_path(media_path: Path) -> Path:
    return media_path.with_name(f"{media_path.name}.json")


def write_sidecar(media_path: Path, metadata: dict[str, Any]) -> Path:
    path = sidecar_path(media_path)
    write_text(
        path, json.dumps(metadata, indent=2, ensure_ascii=True, sort_keys=True) + "\n"
    )
    path.chmod(0o600)
    logger.debug("Wrote metadata sidecar: %s", path)
    return path


def embed_jpeg_metadata(
    path: Path,
    *,
    title: str | None,
    description: str | None,
    activity_date: str | None,
) -> bool:
    if path.suffix.lower() not in {".jpg", ".jpeg"}:
        return False

    try:
        exif_dict = piexif.load(str(path))
        zeroth = exif_dict.setdefault("0th", {})
        exif = exif_dict.setdefault("Exif", {})
        if title:
            zeroth[piexif.ImageIFD.XPTitle] = (title + "\0").encode("utf-16le")
        if description:
            zeroth[piexif.ImageIFD.ImageDescription] = description.encode("utf-8")
            zeroth[piexif.ImageIFD.XPComment] = (description + "\0").encode("utf-16le")
        if activity_date:
            timestamp = datetime.strptime(activity_date, "%Y-%m-%d").strftime(
                "%Y:%m:%d 00:00:00"
            )
            exif[piexif.ExifIFD.DateTimeOriginal] = timestamp.encode("ascii")
            exif[piexif.ExifIFD.DateTimeDigitized] = timestamp.encode("ascii")
        piexif.insert(piexif.dump(exif_dict), str(path))
        logger.debug("Embedded JPEG EXIF metadata: %s", path)
        return True
    except (OSError, ValueError, piexif.InvalidImageDataError) as error:
        logger.warning("Could not embed JPEG metadata in %s: %s", path, error)
        return False


def sidecar_error(path: Path, key: str) -> str | None:
    side = sidecar_path(path)
    if not side.is_file():
        return "sidecar missing"
    try:
        data = json.loads(side.read_text())
        if not isinstance(data, dict):
            return "sidecar invalid"
        if data.get("activity_id") != key.split(":")[0]:
            return "sidecar activity mismatch"
    except (OSError, ValueError, RecursionError):
        return "sidecar invalid"
    return None


def restore_sidecar(row) -> None:
    activity_id, media_type = row["source_key"].split(":", 1)
    data = {
        k: row[k]
        for k in (
            "activity_date",
            "activity_date_source",
            "created_at",
            "description",
            "list_date",
            "source_url",
            "title",
            "updated_at",
        )
    }
    data.update(activity_id=activity_id, media_type=media_type, embedded_in_media=None)
    write_sidecar(Path(row["filename"]), data)
