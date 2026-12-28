import argparse
import json
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TypeVar

from . import __version__
from .archive import (
    archive_report,
    cleanup_exports,
    export_archive,
    reconcile_archive,
    verify_archive,
)
from .backup import backup_command
from .browser import LillioBrowser
from .config import Config, load_config
from .downloader import download_discovered, valid_archive_source_keys
from .logging_config import configure_logging
from .manifest import Manifest
from .photos import import_photos, reconcile_photos, verify_photos
from .repair import repair_future_archive_dates
from .results import RunResult
from .storage import archive_lock
from .sync import sync_archive

T = TypeVar("T")


def iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD") from error


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description="Archive media from an authorized Lillio parent account."
    )
    result.add_argument(
        "command",
        choices=(
            "inspect",
            "download",
            "verify",
            "reconcile",
            "export",
            "report",
            "repair-dates",
            "import-photos",
            "verify-photos",
            "reconcile-photos",
            "sync",
            "backup",
            "verify-backup",
            "restore",
            "cleanup-exports",
        ),
    )
    result.add_argument("--config", type=Path, default=Path("lillio-archive.toml"))
    result.add_argument("--destination", type=Path)
    result.add_argument("--restore-dir", type=Path)
    result.add_argument("--snapshot")
    result.add_argument("--encrypt-to")
    result.add_argument(
        "--preserve-originals", action=argparse.BooleanOptionalAction, default=None
    )
    result.add_argument("--photos", action="store_true")
    result.add_argument("--photos-album")
    result.add_argument("--batch", type=Path)
    result.add_argument("--retry-import", action="store_true")
    result.add_argument("--base-url")
    result.add_argument("--profile-dir", type=Path)
    result.add_argument("--download-dir", type=Path)
    result.add_argument("--artifact-dir", type=Path)
    result.add_argument("--export-dir", type=Path)
    result.add_argument("--max-expand-actions", type=int)
    result.add_argument("--retry-count", type=int)
    result.add_argument("--retry-delay", type=float)
    result.add_argument("--since", type=iso_date)
    result.add_argument("--until", type=iso_date)
    result.add_argument("--new", action="store_true")
    result.add_argument(
        "--full-scan",
        action="store_true",
        help="load all historical pages instead of stopping at an archived page",
    )
    result.add_argument("--dry-run", action="store_true")
    result.add_argument("--apply", action="store_true")
    result.add_argument(
        "--link-mode",
        choices=("auto", "hardlink", "copy"),
        default="auto",
    )
    result.add_argument("--include-sidecars", action="store_true")
    browser = result.add_mutually_exclusive_group()
    browser.add_argument("--headless", action="store_true")
    browser.add_argument("--visible", action="store_true")
    verbosity = result.add_mutually_exclusive_group()
    verbosity.add_argument("-v", "--verbose", action="store_true")
    verbosity.add_argument("-q", "--quiet", action="store_true")
    result.add_argument("--log-file", type=Path)
    result.add_argument("--no-log-file", action="store_true")
    return result


def _with_browser(
    config: Config,
    operation: Callable[[LillioBrowser], T],
    *,
    archived_source_keys: set[str] | None = None,
    expand: bool = True,
) -> T:
    initial = (
        replace(config, browser_mode="headless")
        if config.browser_mode == "auto"
        else config
    )
    try:
        with LillioBrowser(initial) as browser:
            browser.open()
            browser.wait_for_authenticated_feed()
            if expand:
                browser.expand_feed(archived_source_keys=archived_source_keys)
            return operation(browser)
    except RuntimeError as error:
        if str(error) != "authentication_required" or config.browser_mode != "auto":
            raise
    logging.getLogger("lillio_archive.cli").info(
        "Saved session expired; reopening a visible browser for login"
    )
    with LillioBrowser(replace(config, browser_mode="visible")) as browser:
        browser.open()
        browser.wait_for_authenticated_feed()
        if expand:
            browser.expand_feed(archived_source_keys=archived_source_keys)
        return operation(browser)


def _record_result(config: Config, result: RunResult) -> None:
    if result.finished_at is None:
        result.finish()
    with Manifest(config.manifest_path) as manifest:
        manifest.record_run(
            command=result.command,
            started_at=result.started_at,
            finished_at=result.finished_at or result.started_at,
            filters_json=json.dumps(result.filters, sort_keys=True),
            totals_json=json.dumps(result.counts, sort_keys=True),
            bytes_count=result.transferred_bytes
            if result.command == "sync"
            else sum(item.bytes for item in result.items),
            status="failed" if result.failed else "success",
        )


def _download(args: argparse.Namespace, config: Config) -> RunResult:
    started = datetime.now(UTC).isoformat()
    archived_source_keys = (
        None
        if args.full_scan or args.since or args.until
        else valid_archive_source_keys(config, dry_run=args.dry_run)
    )
    if not args.dry_run:
        with Manifest(config.manifest_path) as manifest:
            if manifest.state("scan"):
                manifest.set_state("recovering", started)
            manifest.set_state("scan", started)
            manifest.connection.commit()
    return _with_browser(
        config,
        lambda browser: download_discovered(
            browser,
            config,
            since=args.since,
            until=args.until,
            new_only=args.new,
            dry_run=args.dry_run,
            full_scan=args.full_scan,
            started_at=started,
        ),
        archived_source_keys=archived_source_keys,
    )


def run(args: argparse.Namespace, config: Config) -> int:
    if args.photos and args.command != "sync":
        raise ValueError("--photos requires sync")
    if args.encrypt_to is not None and args.command != "backup":
        raise ValueError("--encrypt-to requires backup")
    if args.dry_run and args.command not in {"download", "restore"}:
        raise ValueError("--dry-run is only valid for download or restore")
    if args.command in {"backup", "verify-backup", "restore"}:
        if not args.destination:
            raise ValueError("Specify --destination backup repository")
        return backup_command(config, args)
    with archive_lock(config.download_dir):
        return _run_locked(args, config)


def _run_locked(args: argparse.Namespace, config: Config) -> int:
    logger = logging.getLogger("lillio_archive.cli")
    logger.info("Starting command: %s", args.command)
    result: RunResult | None = None

    if args.command == "repair-dates":
        repaired = repair_future_archive_dates(config)
        result = RunResult(command="repair-dates")
        result.add(source_key="archive", status="repaired", message=str(repaired))
    if args.command == "verify-photos":
        result = verify_photos(config)
    elif args.command == "reconcile-photos":
        result = reconcile_photos(config, apply=args.apply)
    elif args.command == "cleanup-exports":
        result = cleanup_exports(config, apply=args.apply)
    elif args.command == "import-photos":
        result = import_photos(config, args.batch, retry=args.retry_import)
    elif args.command == "verify":
        result = verify_archive(config)
    elif args.command == "report":
        result = archive_report(config)
    elif args.command == "export":
        result = export_archive(
            config,
            link_mode=args.link_mode,
            include_sidecars=args.include_sidecars,
        )
    elif args.command == "inspect":

        def inspect(browser: LillioBrowser) -> RunResult:
            path = browser.write_inspection(browser.inspect())
            inspection = RunResult(command="inspect")
            inspection.add(
                source_key="feed",
                status="inspected",
                filename=str(path),
            )
            return inspection

        result = _with_browser(config, inspect, expand=False)
    elif args.command == "download":
        result = _download(args, config)
    elif args.command == "sync":
        result = sync_archive(
            config, lambda: _download(args, config), photos=args.photos
        )
    elif args.command == "reconcile":

        def reconcile(browser: LillioBrowser) -> RunResult:
            if browser.truncated:
                raise RuntimeError("Incomplete feed. Increase --max-expand-actions.")
            return reconcile_archive(config, browser.discover_media(), apply=args.apply)

        result = _with_browser(config, reconcile)

    assert isinstance(result, RunResult)
    json_path, csv_path = result.write(config.report_dir)
    if args.command not in {"download", "verify-photos"} and (
        args.command not in {"cleanup-exports", "reconcile", "reconcile-photos"}
        or args.apply
    ):
        _record_result(config, result)
    logger.info("Reports: %s and %s", json_path, csv_path)
    logger.info("Summary: %s", result.counts)
    if args.command in {"download", "sync"}:
        logger.info("Transferred %d bytes", result.transferred_bytes)
    if args.command == "sync":
        for step in result.filters["stages"]:
            logger.info("%s: %s", step["command"], step["counts"])
    if args.command == "import-photos":
        logger.info("Import totals: %s", result.filters)
        for item in result.items:
            if item.message:
                logger.info("%s", item.message)
    return 1 if result.failed else 0


def main() -> None:
    args = parser().parse_args()
    browser_mode = "headless" if args.headless else "visible" if args.visible else None
    config = load_config(
        path=args.config,
        overrides={
            "base_url": args.base_url,
            "photos_album": args.photos_album,
            "preserve_originals": args.preserve_originals,
            "profile_dir": args.profile_dir,
            "download_dir": args.download_dir,
            "artifact_dir": args.artifact_dir,
            "export_dir": args.export_dir,
            "browser_mode": browser_mode,
            "max_expand_actions": args.max_expand_actions,
            "retry_count": args.retry_count,
            "retry_delay": args.retry_delay,
        },
    )
    log_path = None if args.no_log_file else args.log_file or config.log_path
    logger = configure_logging(
        verbose=args.verbose, quiet=args.quiet, log_file=log_path
    )
    logger.info("Lillio Archive %s", __version__)
    try:
        raise SystemExit(run(args, config))
    except KeyboardInterrupt:
        logger.warning("Cancelled by user")
        raise SystemExit(130) from None
    except Exception as error:
        logger.error("Command failed: %s", error)
        logger.debug("Unhandled exception details", exc_info=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
