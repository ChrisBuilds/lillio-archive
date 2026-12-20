"""Independent, incremental snapshots. Only manifest-owned content is copied."""

import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
from argparse import Namespace
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import Config
from .downloader import sha256_file
from .logging_config import get_logger
from .manifest import Manifest
from .metadata import sidecar_error, sidecar_path
from .storage import archive_lock, write_text

log = get_logger(__name__)


def _gpg(source: Path, target: Path, recipient: str | None) -> None:
    options = ["--recipient", recipient, "--encrypt"] if recipient else ["--decrypt"]
    with target.open("xb") as output:
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--no-tty",
                "--output",
                "-",
                *options,
                "--",
                str(source),
            ],
            check=True,
            stdout=output,
            stderr=subprocess.PIPE,
        )


def _read(source: Path, digest: str, temp: Path) -> Path:
    if source.is_symlink() or not source.is_file():
        raise ValueError("Missing backup object")
    if source.suffix == ".gpg":
        temp.unlink(missing_ok=True)
        _gpg(source, temp, None)
        source = temp
    if sha256_file(source) != digest:
        raise ValueError("Backup checksum mismatch")
    return source


def _files(m: Manifest, root: Path):
    if m.integrity_check() != "ok" or m.state("move"):
        raise ValueError("Unsafe manifest state")
    for row in m.all():
        path = Path(row["filename"])
        if sidecar_error(path, row["source_key"]):
            raise ValueError("Invalid sidecar")
        yield path, row["sha256"]
        yield sidecar_path(path), None
    for (digest,) in m.connection.execute("SELECT DISTINCT digest FROM originals"):
        if not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Invalid digest")
        yield root / ".originals" / digest, digest


def create_backup(config: Config, repo: Path, recipient: str | None = None) -> str:
    if recipient is not None and not recipient.strip():
        raise ValueError("An encryption recipient is required")
    if not config.manifest_path.is_file():
        raise ValueError("Missing archive")
    repo.mkdir(parents=True, exist_ok=True, mode=0o700)
    suffix = ".gpg" if recipient else ""
    mode = hashlib.sha256(recipient.encode()).hexdigest() if recipient else "plain"
    with (
        archive_lock(repo),
        TemporaryDirectory(dir=repo) as stage,
        TemporaryDirectory() as scratch,
    ):
        work = Path(stage)
        local = Path(scratch)
        marker = repo / "mode"
        if marker.is_symlink() or (not marker.exists() and (repo / "objects").exists()):
            raise ValueError("Cannot confirm backup encryption settings")
        if marker.exists() and marker.read_text() != mode:
            raise ValueError("Use a separate repository for each encryption setting")
        write_text(marker, mode)
        objects = repo / "objects"
        if objects.is_symlink():
            raise ValueError("Unexpected object directory")
        objects.mkdir(mode=0o700, exist_ok=True)
        index = {}
        with Manifest(config.manifest_path, snapshot=True) as m:
            db = local / "manifest.sqlite3"
            with closing(sqlite3.connect(db)) as dest:
                m.connection.backup(dest)
            for path, expected in [(db, None), *_files(m, config.download_dir)]:
                name = (
                    db.name
                    if path == db
                    else str(path.resolve().relative_to(config.download_dir.resolve()))
                )
                if path.is_symlink() or (
                    path != db and path.absolute() != path.resolve()
                ):
                    raise ValueError("Archive symlinks cannot be backed up")
                digest = sha256_file(path)
                if expected and digest != expected:
                    raise ValueError("Corrupt archive file")
                index[name] = digest
                target = objects / (digest + suffix)
                if not target.exists():
                    staged = work / target.name
                    if recipient:
                        _gpg(path, staged, recipient)
                    else:
                        shutil.copyfile(path, staged)
                    staged.chmod(0o600)
                    _read(staged, digest, local / "check")
                    staged.replace(target)
                else:
                    _read(target, digest, local / "check")
        metadata = local / "index"
        write_text(
            metadata,
            json.dumps(
                {"root": str(config.download_dir.resolve()), "files": index},
                sort_keys=True,
            ),
        )
        digest = sha256_file(metadata)
        name = (
            datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ-") + digest + ".json" + suffix
        )
        staged = work / name
        if recipient:
            _gpg(metadata, staged, recipient)
        else:
            shutil.copyfile(metadata, staged)
        staged.chmod(0o600)
        _read(staged, digest, local / "check")
        staged.replace(repo / name)
        return name


def restore_backup(
    repo: Path, name: str | None = None, target: Path | None = None
) -> int:
    versions = sorted(
        p.name
        for p in repo.glob("*.json*")
        if re.fullmatch(r"\d{8}T\d{12}Z-[0-9a-f]{64}\.json(?:\.gpg)?", p.name)
    )
    if not versions or name and name not in versions:
        raise ValueError("Unknown snapshot")
    version = name or versions[-1]
    if target and (
        target.exists()
        or target.is_symlink()
        or target.resolve().is_relative_to(repo.resolve())
    ):
        raise ValueError("Restore requires a new directory outside backup storage")
    suffix = ".gpg" if version.endswith(".gpg") else ""
    if (repo / "objects").is_symlink():
        raise ValueError("Unexpected object directory")
    with TemporaryDirectory(dir=target.parent if target else None) as stage:
        folder = Path(stage)
        metadata = json.loads(
            _read(
                repo / version, version.split("-")[1][:64], folder / "index"
            ).read_text()
        )
        index = metadata["files"]
        old = Path(metadata["root"])
        files = folder / "archive"
        files.mkdir(mode=0o700)
        for rel, digest in index.items():
            if (
                Path(rel).is_absolute()
                or ".." in Path(rel).parts
                or not re.fullmatch("[a-f0-9]{64}", digest)
            ):
                raise ValueError("Invalid index")
            source = _read(
                repo / "objects" / (digest + suffix), digest, folder / "check"
            )
            out = files / rel
            out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copyfile(source, out)
            out.chmod(0o600)
        db = files / "manifest.sqlite3"
        if not db.is_file():
            raise ValueError("Missing database")
        with Manifest(db) as m:
            mappings = []
            for row in list(m.all()):
                path = Path(row["filename"])
                relative = (
                    path.relative_to(old)
                    if path.is_absolute()
                    else path.relative_to(old.name)
                )
                if ".." in relative.parts:
                    raise ValueError("Unsafe path")
                mappings.append((relative, row["source_key"]))
                m.update(row["source_key"], filename=str(files / relative))
            for path, digest in _files(m, files):
                if not path.is_file() or (digest and sha256_file(path) != digest):
                    raise ValueError("Incomplete snapshot")
            if target:
                for relative, key in mappings:
                    m.update(key, filename=str(target.resolve() / relative))
        if target:
            if target.exists():
                raise FileExistsError(target)
            files.rename(target)
        return len(index)


def backup_command(config: Config, args: Namespace) -> int:
    repo = args.destination.expanduser().resolve() / ".lillio-backup"
    protected = [
        config.download_dir,
        config.artifact_dir,
        config.profile_dir,
        config.export_dir,
    ]
    target = args.restore_dir.expanduser().absolute() if args.restore_dir else None
    for root in protected:
        if repo.is_relative_to(root.resolve()) or (
            target and target.resolve().is_relative_to(root.resolve())
        ):
            raise ValueError(
                "Choose a location outside the active archive and runtime directories"
            )
    if repo.is_symlink():
        raise ValueError("Unexpected repository symlink")
    if args.command == "backup":
        with archive_lock(config.download_dir):
            name = create_backup(config, repo, args.encrypt_to)
        log.info("Verified snapshot %s", name)
    else:
        if args.command == "restore" and not args.dry_run and not target:
            raise ValueError("Specify --restore-dir")
        restore = target if args.command == "restore" and not args.dry_run else None
        count = restore_backup(repo, args.snapshot, restore)
        log.info(
            "Verified %d objects%s", count, " and restored archive" if restore else ""
        )
    return 0
