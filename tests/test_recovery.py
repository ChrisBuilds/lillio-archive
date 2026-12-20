import json
import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from test_metadata import MINIMAL_JPEG
from test_reliability import candidate

from lillio_archive import downloader
from lillio_archive.archive import export_archive, reconcile_archive, verify_archive
from lillio_archive.config import Config
from lillio_archive.downloader import download_discovered, valid_archive_source_keys
from lillio_archive.logging_config import redact
from lillio_archive.manifest import Manifest
from lillio_archive.metadata import sidecar_path
from lillio_archive.photos import import_photos
from lillio_archive.storage import archive_lock, atomic_text


@pytest.fixture
def cfg(tmp_path):
    return Config(
        download_dir=tmp_path / "archive",
        artifact_dir=tmp_path / "reports",
        export_dir=tmp_path / "exports",
        photos_album="Example",
    )


def response(body=MINIMAL_JPEG):
    return SimpleNamespace(
        ok=True,
        status=200,
        headers={"content-type": "image/jpeg"},
        url="https://example.test/123.image",
        body=lambda: body,
        dispose=Mock(),
    )


def feed(*items) -> Any:
    return SimpleNamespace(
        discover_media=lambda: list(items),
        context=SimpleNamespace(
            request=SimpleNamespace(get=Mock(return_value=response()))
        ),
    )


@pytest.fixture
def archive(cfg):
    result = download_discovered(feed(candidate()), cfg)
    assert result.counts == {"downloaded": 1}, result.items
    assert result.transferred_bytes == len(MINIMAL_JPEG)
    assert result.items[0].filename
    return Path(result.items[0].filename)


def test_reconcile_detects_and_applies(cfg, archive):
    export_archive(cfg)
    snapshot = next((cfg.export_dir / "latest").iterdir())
    old = snapshot.read_bytes()
    changed = candidate(title="Revised", activity_date="2025-12-24")
    assert reconcile_archive(cfg, [changed], apply=False).counts == {"drift": 1}
    assert archive.exists()
    result = reconcile_archive(cfg, [changed], apply=True)
    assert result.counts == {"reconciled": 1}
    assert not archive.exists()
    assert snapshot.read_bytes() == old
    assert reconcile_archive(cfg, [changed], apply=False).counts == {"unchanged": 1}
    assert verify_archive(cfg).counts == {"verified": 1}


@pytest.mark.parametrize("rename", [True, False])
def test_reconcile_interrupt_before_commit(cfg, archive, monkeypatch, rename):
    old = archive.read_bytes()
    changed = candidate(title="Other" if rename else "Title", description="changed")
    with monkeypatch.context() as patch:
        patch.setattr(Manifest, "update", Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            reconcile_archive(cfg, [changed], apply=True)
    assert reconcile_archive(cfg, [candidate()], apply=True).counts == {"unchanged": 1}
    assert archive.read_bytes() == old
    assert verify_archive(cfg).counts == {"verified": 1}


def test_recovery_skips_no_page_after_failure(cfg, archive):
    older = candidate(activity_id="124", title="Earlier")
    browser = feed(candidate(), older)
    browser.context.request.get.side_effect = RuntimeError("test")
    assert download_discovered(browser, cfg).failed
    assert not valid_archive_source_keys(cfg)
    assert download_discovered(feed(candidate()), cfg).failed
    assert download_discovered(feed(candidate(), older), cfg).counts == {
        "skipped": 1,
        "downloaded": 1,
    }
    assert valid_archive_source_keys(cfg) == {"123:image", "124:image"}


def test_interrupt_persists_work(cfg):
    browser = feed(candidate())
    browser.context.request.get.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        download_discovered(browser, cfg)
    with Manifest(cfg.manifest_path) as m:
        assert m.pending() == {"123:image"}
    assert download_discovered(feed(candidate()), cfg).counts == {"downloaded": 1}


def test_safe_watermark(cfg):
    start = "2025-12-23T12:00:00+00:00"
    download_discovered(feed(), cfg, started_at=start)
    download_discovered(feed(), cfg, since=date(2026, 1, 1))
    with Manifest(cfg.manifest_path) as m:
        assert m.state("watermark") == start
    assert download_discovered(feed(candidate()), cfg, new_only=True).counts == {
        "downloaded": 1
    }


def test_sidecar_and_dry_run(cfg, archive):
    side = sidecar_path(archive)
    side.unlink()
    assert not valid_archive_source_keys(cfg)
    before = cfg.manifest_path.read_bytes()
    assert download_discovered(feed(candidate()), cfg, dry_run=True).counts == {
        "planned": 1
    }
    assert cfg.manifest_path.read_bytes() == before and not side.exists()
    assert download_discovered(feed(candidate()), cfg).counts == {"repaired": 1}
    assert json.loads(side.read_text())["title"] == "Title"
    side.write_text("[]")
    assert verify_archive(cfg).counts == {"corrupt": 1}
    assert download_discovered(feed(candidate()), cfg).failed
    assert side.read_text() == "[]"


def test_failed_publication_retry(cfg, archive, monkeypatch):
    original = os.replace

    def fail(src, dst):
        if Path(dst).name == "latest":
            raise OSError("simulated")
        return original(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(OSError):
            export_archive(cfg)
    with Manifest(cfg.manifest_path) as m:
        assert m.get_export("123:image") is None
    assert export_archive(cfg).counts == {"exported": 1}
    assert export_archive(cfg, include_sidecars=True).counts == {"exported": 1}
    assert sidecar_path(cfg.export_dir / "latest" / archive.name).exists()


def test_redacted_storage_and_reports(cfg, archive):
    secret = (
        "https://example.test/a?private=hidden\nAuthor"
        + "ization: Bearer hidden\nCookie: a=1; b=hidden"
    )
    assert "hidden" not in redact(secret)
    archive.unlink()
    browser = feed(candidate())
    browser.context.request.get.side_effect = RuntimeError(secret)
    result = download_discovered(browser, cfg)
    assert result.failed
    for path in result.write(cfg.report_dir):
        assert "hidden" not in path.read_text()
    with Manifest(cfg.manifest_path) as m:
        assert "hidden" not in dict(next(iter(m.all())))["failure_details"]


def test_duplicate_and_skips(cfg, archive):
    duplicate = candidate(activity_id="456")
    browser = feed(duplicate)
    assert download_discovered(browser, cfg).counts == {"duplicate": 1}
    browser.context.request.get.return_value.dispose.assert_called_once()
    assert download_discovered(browser, cfg).counts == {"skipped": 1}
    browser.context.request.get.assert_called_once()
    with Manifest(cfg.manifest_path) as m:
        assert (
            m.connection.execute("SELECT bytes FROM runs ORDER BY id DESC").fetchone()[
                0
            ]
            == 0
        )


def test_cache_and_force(cfg, archive, monkeypatch):
    valid_archive_source_keys(cfg)
    spy = Mock(wraps=downloader.sha256_file)
    monkeypatch.setattr(downloader, "sha256_file", spy)
    download_discovered(feed(candidate()), cfg)
    spy.assert_not_called()
    verify_archive(cfg)
    spy.assert_called_once()
    archive.write_bytes(b"x" * archive.stat().st_size)
    assert not valid_archive_source_keys(cfg)


def test_invalid_media_released(cfg):
    browser = feed(candidate())
    bad = response(b"truncated")
    browser.context.request.get.return_value = bad
    assert download_discovered(browser, cfg).failed
    bad.dispose.assert_called_once()
    assert not list(cfg.download_dir.rglob("*.jpg"))


def test_lock_and_atomic_write(tmp_path):
    with archive_lock(tmp_path), pytest.raises(RuntimeError), archive_lock(tmp_path):
        pass
    path = tmp_path / "side"
    path.write_text("old")
    with pytest.raises(OSError), atomic_text(path) as stream:
        stream.write("new")
        raise OSError
    assert path.read_text() == "old"


def test_photos_counts_and_idempotence(cfg, archive, monkeypatch):
    batch = cfg.export_dir / export_archive(cfg).filters["batch"]
    runner = Mock(
        side_effect=[SimpleNamespace(stdout="0"), SimpleNamespace(stdout="1")]
    )
    monkeypatch.setattr("lillio_archive.photos.subprocess.run", runner)
    result = import_photos(cfg, batch)
    assert result.failed and result.filters["imported"] == 0
    with pytest.raises(RuntimeError):
        import_photos(cfg, batch)
    assert import_photos(cfg, batch, retry=True).filters["imported"] == 1
    assert import_photos(cfg, batch).counts == {"skipped": 1}
    assert runner.call_count == 2


def test_previous_schema_upgrades_without_changing_records(cfg, archive):
    import sqlite3
    from contextlib import closing

    export_archive(cfg)
    original = archive.read_bytes()
    with closing(sqlite3.connect(cfg.manifest_path)) as db:
        media = db.execute("SELECT * FROM media").fetchall()
        exports = db.execute("SELECT * FROM exports").fetchall()
        runs = db.execute("SELECT * FROM runs").fetchall()
        for table in (
            "state",
            "pending",
            "validation",
            "aliases",
            "imports",
            "batches",
        ):
            db.execute(f"DROP TABLE {table}")
        db.commit()
    for _ in range(2):
        with Manifest(cfg.manifest_path) as manifest:
            db = manifest.connection
            for name, expected in (
                ("media", media),
                ("exports", exports),
                ("runs", runs),
            ):
                assert [
                    tuple(r) for r in db.execute(f"SELECT * FROM {name}")
                ] == expected
    assert archive.read_bytes() == original


def test_cli_resumes_interrupted_discovery(cfg, archive, monkeypatch):
    from lillio_archive.cli import parser, run

    args = parser().parse_args(["download"])

    def interrupt(config, operation, *, archived_source_keys):
        assert archived_source_keys == {"123:image"}
        raise KeyboardInterrupt

    monkeypatch.setattr("lillio_archive.cli._with_browser", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(args, cfg)

    def resume(config, operation, *, archived_source_keys):
        assert not archived_source_keys
        return operation(feed(candidate()))

    monkeypatch.setattr("lillio_archive.cli._with_browser", resume)
    assert run(args, cfg) == 0
    assert valid_archive_source_keys(cfg) == {"123:image"}


def test_no_watermark_on_incomplete_scan(cfg):
    browser = feed(candidate())
    browser.truncated = True
    assert download_discovered(browser, cfg).failed
    with Manifest(cfg.manifest_path) as manifest:
        assert manifest.state("watermark") is None


def test_invalid_video_not_committed(cfg):
    browser = feed(candidate(media_type="video"))
    bad = response(b"not a movie")
    bad.url = "https://example.test/1.video"
    bad.headers = {"content-type": "video/mp4"}
    browser.context.request.get.return_value = bad
    assert download_discovered(browser, cfg).failed
    assert not list(cfg.download_dir.rglob("*.mp4"))
    bad.dispose.assert_called_once()


def test_inspection_sanitizes_nested_attributes(cfg):
    from lillio_archive.browser import LillioBrowser

    report = {
        "links": [{"href": "https://example.test/a?private=hidden"}],
        "cookie": "hidden",
    }
    path = LillioBrowser(cfg).write_inspection(report)
    assert "hidden" not in path.read_text()
