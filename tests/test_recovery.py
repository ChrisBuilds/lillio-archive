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
    present = {archive.name: ["one"]}
    monkeypatch.setattr(
        "lillio_archive.photos.inventory",
        Mock(side_effect=[{}, {}, {}, {}, present, present]),
    )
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


def test_partial_album_retry_only_sends_missing(cfg, monkeypatch):
    from lillio_archive.photos import verify_photos

    items = [candidate(activity_id=str(i), title=f"test{i}") for i in range(3)]
    download_discovered(feed(*items), cfg)
    folder = cfg.export_dir / export_archive(cfg).filters["batch"]
    paths = sorted(folder.iterdir())
    complete = {p.name: [str(i)] for i, p in enumerate(paths)}
    partial = dict(list(complete.items())[:2])
    mock = Mock(side_effect=[{}, partial, partial, complete, complete])
    monkeypatch.setattr("lillio_archive.photos.inventory", mock)
    runner = Mock(
        side_effect=[SimpleNamespace(stdout="2"), SimpleNamespace(stdout="1")]
    )
    monkeypatch.setattr("lillio_archive.photos.subprocess.run", runner)
    assert import_photos(cfg, folder).failed
    result = import_photos(cfg, folder, retry=True)
    assert not result.failed and result.filters["confirmed"] == 3
    assert runner.call_args.args[0][3:] == [str(paths[2])]
    assert verify_photos(cfg).counts == {"matched": 3}


def test_tampered_export_never_reaches_photos(cfg, archive, monkeypatch):
    folder = cfg.export_dir / export_archive(cfg, link_mode="copy").filters["batch"]
    (folder / archive.name).write_bytes(b"altered")
    mock = Mock()
    monkeypatch.setattr("lillio_archive.photos.inventory", mock)
    with pytest.raises(ValueError, match="ledger"):
        import_photos(cfg, folder)
    mock.assert_not_called()


def test_cleanup_only_known_staging(cfg, archive, monkeypatch):
    from lillio_archive.archive import cleanup_exports

    with monkeypatch.context() as patch:
        patch.setattr(
            "lillio_archive.archive._transfer_file", Mock(side_effect=OSError)
        )
        with pytest.raises(OSError):
            export_archive(cfg)
    stage = next(cfg.export_dir.glob(".building-*"))
    (stage / "unknown").write_text("unrelated")
    assert cleanup_exports(cfg, apply=True).failed
    (stage / "unknown").unlink()
    assert cleanup_exports(cfg).counts == {"planned": 1}
    assert stage.exists()
    assert cleanup_exports(cfg, apply=True).counts == {"cleaned": 1}
    assert archive.exists() and not stage.exists()


def test_date_repair_rolls_back(cfg, archive, monkeypatch):
    from lillio_archive.repair import repair_future_archive_dates

    before = archive.read_bytes()
    monkeypatch.setattr(Manifest, "update", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        repair_future_archive_dates(cfg, today=date(2025, 1, 1))
    monkeypatch.undo()
    assert archive.read_bytes() == before and not verify_archive(cfg).failed


def test_sync_resumes_unpublished_and_noop(cfg, archive):
    from lillio_archive.sync import sync_archive

    def download():
        return download_discovered(feed(candidate()), cfg)

    assert sync_archive(cfg, download).counts["exported"] == 1
    first = (cfg.export_dir / "latest").resolve()
    assert sync_archive(cfg, download).counts == {"skipped": 1, "verified": 1}
    assert first == (cfg.export_dir / "latest").resolve()


def test_sync_photos_recovers_after_failure(cfg, monkeypatch):
    from lillio_archive.sync import sync_archive

    def download():
        return download_discovered(feed(candidate()), cfg)

    monkeypatch.setattr("lillio_archive.photos.inventory", Mock(side_effect=OSError))
    assert sync_archive(cfg, download, photos=True).failed
    path = next((cfg.export_dir / "latest").iterdir())
    monkeypatch.setattr(
        "lillio_archive.photos.inventory", lambda album: {path.name: ["id"]}
    )
    result = sync_archive(cfg, download, photos=True)
    assert not result.failed and result.counts["matched"] == 1
    assert result.filters["stages"][0]["command"] == "import-photos"


def test_incremental_backup_and_isolated_restore(cfg, tmp_path):
    from dataclasses import replace

    from lillio_archive.backup import create_backup, restore_backup

    cfg = replace(cfg, preserve_originals=True)
    repo = tmp_path / "backup"
    path = Path(str(download_discovered(feed(candidate()), cfg).items[0].filename))
    original = next((cfg.download_dir / ".originals").iterdir())
    assert original.read_bytes() == MINIMAL_JPEG != path.read_bytes()
    first = create_backup(cfg, repo)
    blobs = set((repo / "objects").iterdir())
    assert all(not p.samefile(path) for p in blobs)
    second = create_backup(cfg, repo)
    assert first != second and set((repo / "objects").iterdir()) == blobs
    assert restore_backup(repo) == 4
    dest = tmp_path / "restored"
    restore_backup(repo, first, dest)
    restored = replace(cfg, download_dir=dest)
    assert verify_archive(restored).counts == {"verified": 1}
    with pytest.raises(ValueError):
        restore_backup(repo, first, cfg.download_dir)
    original.write_bytes(b"damaged")
    assert verify_archive(cfg).failed and not verify_archive(restored).failed
    with pytest.raises(ValueError):
        create_backup(cfg, repo)
    next(iter(blobs)).write_bytes(b"broken")
    with pytest.raises(ValueError, match="checksum"):
        restore_backup(repo, first, tmp_path / "bad")
    assert not (tmp_path / "bad").exists()


def test_backup_cli_dry_run(cfg, archive, tmp_path):
    from lillio_archive.cli import parser, run

    args = ["--destination", str(tmp_path / "backup")]
    before = cfg.manifest_path.read_bytes()
    for command in (["backup"], ["verify-backup"], ["restore", "--dry-run"]):
        assert run(parser().parse_args(command + args), cfg) == 0
    assert cfg.manifest_path.read_bytes() == before


def test_gpg_snapshot(cfg, archive, tmp_path, monkeypatch):
    import shutil
    import subprocess
    from tempfile import TemporaryDirectory

    from lillio_archive.backup import create_backup, restore_backup

    if not shutil.which("gpg"):
        pytest.skip("GPG unavailable")
    with TemporaryDirectory(dir="/tmp") as home:
        monkeypatch.setenv("GNUPGHOME", home)
        recipient = "test@example.test"
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
                "--quick-gen-key",
                recipient,
                "rsa2048",
                "encr",
                "1d",
            ],
            check=True,
            capture_output=True,
        )
        repo = tmp_path / "encrypted"
        name = create_backup(cfg, repo, recipient)
        assert (
            name.endswith(".gpg")
            and archive.name.encode() not in (repo / name).read_bytes()
        )
        assert restore_backup(repo, name, tmp_path / "restored") == 3
        with pytest.raises(ValueError):
            create_backup(cfg, repo)


def test_album_audit_discrepancies(cfg, archive, monkeypatch):
    from lillio_archive.photos import verify_photos

    folder = cfg.export_dir / export_archive(cfg).filters["batch"]
    responses = [
        {archive.name: ["one"]},
        {archive.name: ["other"]},
        {archive.name: ["one", "two"]},
        {"other.jpg": ["three"]},
    ]
    monkeypatch.setattr("lillio_archive.photos.inventory", Mock(side_effect=responses))
    assert import_photos(cfg, folder).counts == {"skipped": 1}
    assert verify_photos(cfg).counts == {"changed": 1}
    assert verify_photos(cfg).counts == {"duplicate": 1}
    result = verify_photos(cfg)
    assert result.failed and result.counts == {"missing": 1, "unexpected": 1}


def test_inspect_skips_expansion(cfg, monkeypatch):
    from unittest.mock import MagicMock

    from lillio_archive.cli import parser, run

    browser = MagicMock()
    browser.write_inspection.return_value = cfg.artifact_dir / "sample.json"
    factory = MagicMock()
    factory.return_value.__enter__.return_value = browser
    monkeypatch.setattr("lillio_archive.cli.LillioBrowser", factory)
    assert run(parser().parse_args(["inspect"]), cfg) == 0
    browser.expand_feed.assert_not_called()


def test_backup_switches_and_sensitive_boundaries(cfg, archive, tmp_path):
    from lillio_archive.cli import parser, run

    with pytest.raises(ValueError, match="outside"):
        run(
            parser().parse_args(["backup", "--destination", str(cfg.download_dir)]), cfg
        )
    with pytest.raises(ValueError, match="recipient"):
        run(
            parser().parse_args(
                ["backup", "--destination", str(tmp_path), "--encrypt-to", ""]
            ),
            cfg,
        )
    assert archive.exists()


def test_changed_snapshot_preserves_first_version(cfg, archive, tmp_path):
    from lillio_archive.backup import create_backup, restore_backup

    repo = tmp_path / "copies"
    first = create_backup(cfg, repo)
    before = archive.read_bytes()
    assert reconcile_archive(cfg, [candidate(title="New")], apply=True).counts == {
        "reconciled": 1
    }
    second = create_backup(cfg, repo)
    dest = tmp_path / "old"
    restore_backup(repo, first, dest)
    assert (dest / archive.relative_to(cfg.download_dir)).read_bytes() == before
    new = tmp_path / "new"
    restore_backup(repo, second, new)
    assert next(new.rglob("*.jpg")).read_bytes() != before


def test_historical_photos_baseline(cfg, archive, monkeypatch):
    from lillio_archive import photos

    members = {archive.name: ["first"]}
    monkeypatch.setattr(photos, "inventory", lambda album: members)

    def export(args, **kwargs):
        assert args[3:] == ["first"]
        (Path(args[2]) / archive.name).write_bytes(archive.read_bytes())

    runner = Mock(side_effect=export)
    monkeypatch.setattr(photos.subprocess, "run", runner)
    assert photos.reconcile_photos(cfg).counts == {"planned": 1}
    with Manifest(cfg.manifest_path) as m:
        assert not photos._history(m, cfg)
    assert photos.reconcile_photos(cfg, apply=True).counts == {"recorded": 1}
    assert photos.reconcile_photos(cfg, apply=True).counts == {"matched": 1}
    assert runner.call_count == 2
    assert not list(cfg.artifact_dir.glob("tmp*"))
    members[archive.name] = ["replacement"]
    assert photos.verify_photos(cfg).counts == {"changed": 1}
    assert photos.reconcile_photos(cfg, apply=True).failed
    with Manifest(cfg.manifest_path) as m:
        assert photos._history(m, cfg)[archive.name][0] == "first"


@pytest.mark.parametrize(
    "problem", ["missing", "duplicate", "changed", "failed", "race", "corrupt"]
)
def test_photos_baseline_rejects_uncertain_identity(cfg, archive, monkeypatch, problem):
    from lillio_archive import photos

    members = {archive.name: ["first"]}
    if problem == "missing":
        members.clear()
    if problem == "duplicate":
        members[archive.name].append("second")
    if problem == "corrupt":
        archive.write_bytes(b"broken")
    monkeypatch.setattr(photos, "inventory", Mock(side_effect=[members, {}]))
    hashes = Mock(
        return_value={
            archive.name: "other"
            if problem == "changed"
            else downloader.sha256_file(archive)
        }
    )
    if problem == "failed":
        hashes.side_effect = OSError
    monkeypatch.setattr(photos, "original_hashes", hashes)
    result = photos.reconcile_photos(cfg, apply=True)
    assert result.failed
    assert result.counts == {"failed" if problem == "race" else problem: 1}
    with Manifest(cfg.manifest_path) as m:
        assert not photos._history(m, cfg)
