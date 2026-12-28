import csv
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .logging_config import redact, sanitize
from .storage import atomic_text, write_text


@dataclass
class ItemResult:
    source_key: str
    status: str
    filename: str | None = None
    bytes: int = 0
    message: str | None = None


@dataclass
class RunResult:
    command: str
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    finished_at: str | None = None
    filters: dict[str, Any] = field(default_factory=dict)
    items: list[ItemResult] = field(default_factory=list)

    transferred_bytes: int = 0

    def add(self, **values: Any) -> None:
        if values.get("message"):
            values["message"] = redact(values["message"])
        self.items.append(ItemResult(**values))

    @property
    def counts(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for item in self.items:
            result[item.status] = result.get(item.status, 0) + 1
        return result

    @property
    def failed(self) -> bool:
        errors = {"failed", "corrupt"}
        if self.command in {"verify-photos", "reconcile-photos"}:
            errors.update(
                {"missing", "duplicate", "unexpected", "incomplete", "changed"}
            )
        return any(item.status in errors for item in self.items)

    def finish(self) -> None:
        self.finished_at = datetime.now(UTC).isoformat()

    def write(self, directory: Path) -> tuple[Path, Path]:
        self.finish()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = self.started_at.replace(":", "").replace("+00:00", "Z")
        stem = f"{stamp}-{self.command}"
        json_path = directory / f"{stem}.json"
        csv_path = directory / f"{stem}.csv"
        payload = sanitize(asdict(self))
        payload["counts"] = self.counts
        write_text(json_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        with atomic_text(csv_path) as stream:
            writer = csv.DictWriter(
                stream,
                fieldnames=[
                    "source_key",
                    "status",
                    "filename",
                    "bytes",
                    "message",
                ],
            )
            writer.writeheader()
            writer.writerows(payload["items"])
        json_path.chmod(0o600)
        csv_path.chmod(0o600)
        return json_path, csv_path
