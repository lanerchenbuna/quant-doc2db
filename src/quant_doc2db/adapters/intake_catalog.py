"""Development intake journal: immutable checksummed records under an exclusive POSIX lock."""

import fcntl
import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError

from quant_doc2db.adapters.object_store import ensure_directory, immutable_write, read_regular
from quant_doc2db.application.canonical import canonical_bytes
from quant_doc2db.application.source_errors import SourceError
from quant_doc2db.contracts.errors import ErrorCode
from quant_doc2db.contracts.intake import IntakeRecord


class LocalIntakeCatalog:
    def __init__(self, root: Path) -> None:
        if root.is_symlink():
            raise SourceError(ErrorCode.STORAGE_FAILED, "SYMLINK_CATALOG_ROOT")
        self.root = root.absolute()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        ensure_directory(self.root)
        fd = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def list_records(self) -> list[IntakeRecord]:
        directory = self.root / "records"
        if directory.is_symlink():
            raise SourceError(ErrorCode.STORAGE_FAILED, "SYMLINK_CATALOG_DIRECTORY")
        records = []
        for path in sorted(directory.glob("*.json")):
            raw = read_regular(path, 8 * 1024 * 1024)
            if hashlib.sha256(raw).hexdigest() != path.stem:
                raise SourceError(ErrorCode.OBJECT_INTEGRITY_FAILED, "INTAKE_RECORD_HASH_MISMATCH")
            try:
                records.append(IntakeRecord.model_validate_json(raw))
            except ValidationError as exc:
                raise SourceError(
                    ErrorCode.OBJECT_INTEGRITY_FAILED, "INTAKE_RECORD_INVALID"
                ) from exc
        return records

    def append(self, record: IntakeRecord) -> None:
        raw = canonical_bytes(record)
        immutable_write(self.root / "records" / f"{hashlib.sha256(raw).hexdigest()}.json", raw)
