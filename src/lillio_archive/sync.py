from collections.abc import Callable

from .archive import export_archive, verify_archive
from .config import Config
from .manifest import Manifest
from .photos import import_photos, verify_photos
from .results import RunResult


def sync_archive(
    config: Config, download: Callable[[], RunResult], *, photos: bool = False
) -> RunResult:
    if photos and not config.photos_album.strip():
        raise ValueError("Configure photos-album")
    stages = []
    result = RunResult("sync", filters={"stages": stages})

    def record(step: RunResult) -> bool:
        stages.append(
            {"command": step.command, "counts": step.counts, "filters": step.filters}
        )
        result.transferred_bytes += step.transferred_bytes
        result.items.extend(step.items)
        return not step.failed

    stage = "recovery"
    try:
        if photos:
            with Manifest(config.manifest_path) as m:
                batches = m.connection.execute(
                    "SELECT batch FROM imports WHERE root=? "
                    "AND album=? AND state!='complete' ORDER BY batch",
                    (str(config.export_dir.resolve()), config.photos_album),
                ).fetchall()
            for (name,) in batches:
                if not record(
                    import_photos(config, config.export_dir / name, retry=True)
                ):
                    return result
        stage = "download"
        downloaded = download()
        success = record(downloaded)
        stage = "verify"
        if not record(verify_archive(config)) or not success:
            return result
        with Manifest(config.manifest_path) as m:
            pending = m.state("needs_export")
        if pending or downloaded.counts.get("downloaded"):
            stage = "export"
            exported = export_archive(config, queue_photos=photos)
            if not record(exported):
                return result
            if photos and exported.counts.get("exported"):
                stage = "import"
                if not record(
                    import_photos(
                        config,
                        config.export_dir / exported.filters["batch"],
                        retry=True,
                    )
                ):
                    return result
        if photos:
            stage = "verify-photos"
            if not record(verify_photos(config)):
                result.add(
                    source_key=stage, status="failed", message="Album discrepancies"
                )
    except Exception as error:
        result.add(source_key=stage, status="failed", message=str(error))
    return result
