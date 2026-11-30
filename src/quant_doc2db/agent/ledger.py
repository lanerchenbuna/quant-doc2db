"""Append-only research records. Model-supported claims are not financial PASS facts."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quant_doc2db.agent.model import canonical, object_hash
from quant_doc2db.contracts.agent import AgentTask, ExtractionRecord, RecordCheck


class ResearchLedger:
    def __init__(self, path: Path | str = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.execute("""CREATE TABLE IF NOT EXISTS agent_release (
            release_id TEXT PRIMARY KEY, source_ref TEXT NOT NULL, source_sha256 TEXT NOT NULL,
            public_at TEXT NOT NULL, received_at TEXT NOT NULL, available_at TEXT NOT NULL,
            record_id TEXT NOT NULL, record_sha256 TEXT NOT NULL, check_sha256 TEXT NOT NULL,
            record_json TEXT NOT NULL, check_json TEXT NOT NULL)""")

    def close(self) -> None:
        self.connection.close()

    def publish(self, task: AgentTask, record: ExtractionRecord, check: RecordCheck) -> str:
        if not task.allow_publish or task.public_available_at is None:
            raise ValueError("PUBLICATION_NOT_AUTHORIZED_OR_TIME_UNKNOWN")
        record_hash = object_hash(record.model_dump(mode="json"))
        if (
            check.status != "SUPPORTED"
            or record.issues
            or check.record_id != record.record_id
            or check.record_sha256 != record_hash
            or check.source_sha256 != record.source_sha256
            or set(check.semantic_verdicts) != set(record.fields)
            or any(v != "supported" for v in check.semantic_verdicts.values())
            or any(f.evidence is None for f in record.fields.values())
        ):
            raise ValueError("PUBLICATION_REQUIRES_CURRENT_SUPPORTED_RECEIPT")
        now = datetime.now(UTC)
        if task.public_available_at > now or task.received_at > now:
            raise ValueError("FUTURE_SOURCE_TIME")
        release_id = object_hash(
            {
                "source_ref": task.source_ref,
                "record": record_hash,
                "public_at": task.public_available_at.isoformat(),
            }
        )
        with self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO agent_release VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    release_id,
                    task.source_ref,
                    record.source_sha256,
                    task.public_available_at.astimezone(UTC).isoformat(),
                    task.received_at.astimezone(UTC).isoformat(),
                    now.isoformat(),
                    record.record_id,
                    record_hash,
                    object_hash(check.model_dump(mode="json")),
                    canonical(record.model_dump(mode="json")).decode(),
                    canonical(check.model_dump(mode="json")).decode(),
                ),
            )
        return release_id

    def query(self, cutoff: datetime) -> list[dict[str, Any]]:
        if cutoff.tzinfo is None:
            raise ValueError("ASOF_REQUIRES_TIMEZONE")
        stamp = cutoff.astimezone(UTC).isoformat()
        rows = self.connection.execute(
            """SELECT release_id, source_ref, public_at, received_at,
            available_at, record_json, check_json FROM agent_release
            WHERE public_at <= ? AND received_at <= ? AND available_at <= ?
            ORDER BY available_at, release_id""",
            (stamp, stamp, stamp),
        ).fetchall()
        return [
            {
                "release_id": r[0],
                "source_ref": r[1],
                "public_available_at": r[2],
                "received_at": r[3],
                "available_at": r[4],
                "record": json.loads(r[5]),
                "check": json.loads(r[6]),
            }
            for r in rows
        ]
