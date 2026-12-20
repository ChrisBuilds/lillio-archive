import json
from datetime import date
from pathlib import Path

from .archive import _finish_move, _prepare_move
from .config import Config
from .downloader import sha256_file
from .logging_config import get_logger
from .manifest import Manifest
from .metadata import embed_jpeg_metadata, sidecar_path, write_sidecar
from .video_metadata import embed_video_metadata

logger = get_logger(__name__)


def _correct_future_date(value: str, today: date) -> str:
    parsed = date.fromisoformat(value)
    while parsed > today:
        # February 29 has no matching day in the preceding year.
        try:
            parsed = parsed.replace(year=parsed.year - 1)
        except ValueError:
            parsed = parsed.replace(year=parsed.year - 1, day=28)
    return parsed.isoformat()


def repair_future_archive_dates(config: Config, *, today: date | None = None) -> int:
    reference = today or date.today()
    if not config.manifest_path.exists():
        logger.info("No manifest found; no archive dates require repair")
        return 0

    repaired = 0
    with Manifest(config.manifest_path) as manifest:
        _finish_move(manifest)
        for row in list(manifest.all()):
            old_date = row["activity_date"]
            if not old_date or old_date <= reference.isoformat():
                continue
            new_date = _correct_future_date(old_date, reference)
            old = Path(row["filename"])
            new = (
                config.download_dir
                / new_date
                / old.name.replace(old_date + "_", new_date + "_", 1)
            )
            new.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                stage = _prepare_move(manifest, old, new, row["sha256"])
                metadata = json.loads(sidecar_path(old).read_text())
                metadata["activity_date"] = new_date
                write_sidecar(stage, metadata)
                if stage.suffix.lower() in {".jpg", ".jpeg", ".mov", ".mp4", ".m4v"}:
                    embed = (
                        embed_video_metadata
                        if stage.suffix.lower() in {".mov", ".mp4", ".m4v"}
                        else embed_jpeg_metadata
                    )
                    if not embed(
                        stage,
                        title=row["title"],
                        description=row["description"],
                        activity_date=new_date,
                    ):
                        raise ValueError("Could not update embedded date")
                stage.replace(new)
                sidecar_path(stage).replace(sidecar_path(new))
                manifest.set_state(
                    "move", json.dumps([str(old), str(new), "committed"])
                )
                manifest.update(
                    row["source_key"],
                    activity_date=new_date,
                    filename=str(new),
                    sha256=sha256_file(new),
                    size_bytes=new.stat().st_size,
                )
            except Exception:
                manifest.connection.rollback()
                _finish_move(manifest)
                raise
            _finish_move(manifest)
            repaired += 1
    return repaired
