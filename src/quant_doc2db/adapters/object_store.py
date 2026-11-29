"""Content-addressed POSIX store. Durable publication uses no-overwrite hard links."""

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

from quant_doc2db.application.source_errors import SourceError
from quant_doc2db.contracts.common import ArtifactRef
from quant_doc2db.contracts.errors import ErrorCode

MAX_OBJECT_BYTES = 128 * 1024 * 1024


def check_digest(value: str) -> None:
    if re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise SourceError(ErrorCode.SOURCE_INPUT_INVALID, "INVALID_OBJECT_DIGEST")


def fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_directory(path: Path) -> None:
    if path.is_symlink():
        raise SourceError(ErrorCode.STORAGE_FAILED, "SYMLINK_STORAGE_DIRECTORY")
    if not path.exists():
        ensure_directory(path.parent)
        try:
            path.mkdir()
        except FileExistsError:
            pass
        fsync_directory(path.parent)
    if not path.is_dir() or path.is_symlink():
        raise SourceError(ErrorCode.STORAGE_FAILED, "INVALID_STORAGE_DIRECTORY")


def read_regular(path: Path, max_bytes: int = MAX_OBJECT_BYTES) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            details = os.fstat(handle.fileno())
            if not stat.S_ISREG(details.st_mode) or details.st_size > max_bytes:
                raise SourceError(ErrorCode.SOURCE_INPUT_INVALID, "INVALID_FILE_TYPE_OR_SIZE")
            raw = handle.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise SourceError(ErrorCode.SOURCE_INPUT_INVALID, "OBJECT_TOO_LARGE")
            return raw
    except OSError as exc:
        raise SourceError(ErrorCode.STORAGE_FAILED, "FILE_UNREADABLE") from exc


def immutable_write(path: Path, raw: bytes) -> None:
    """Stage, fsync, link-if-absent, fsync directory; never truncate an existing object."""
    ensure_directory(path.parent)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".staging-", delete=False
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(raw)
            handle.flush()
            os.fchmod(handle.fileno(), 0o400)
            os.fsync(handle.fileno())
        try:
            os.link(temp_path, path)
        except FileExistsError:
            if read_regular(path) != raw:
                raise SourceError(
                    ErrorCode.OBJECT_INTEGRITY_FAILED, "EXISTING_OBJECT_MISMATCH"
                ) from None
        fsync_directory(path.parent)
    except OSError as exc:
        raise SourceError(ErrorCode.STORAGE_FAILED, "OBJECT_WRITE_FAILED", retryable=True) from exc
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


class LocalObjectStore:
    def __init__(self, root: Path, *, max_bytes: int = MAX_OBJECT_BYTES) -> None:
        if root.is_symlink():
            raise SourceError(ErrorCode.STORAGE_FAILED, "SYMLINK_STORAGE_ROOT")
        self.root = root.absolute()
        self.max_bytes = max_bytes

    def _path(self, digest: str) -> Path:
        check_digest(digest)
        for path in (self.root, self.root / "sha256", self.root / "sha256" / digest[:2]):
            if path.is_symlink():
                raise SourceError(ErrorCode.STORAGE_FAILED, "SYMLINK_STORAGE_DIRECTORY")
        return self.root / "sha256" / digest[:2] / digest

    def put_bytes(
        self, raw: bytes, *, media_type: str, content_schema_version: str | None = None
    ) -> ArtifactRef:
        if not raw or len(raw) > self.max_bytes:
            raise SourceError(ErrorCode.SOURCE_INPUT_INVALID, "INVALID_OBJECT_SIZE")
        digest = hashlib.sha256(raw).hexdigest()
        immutable_write(self._path(digest), raw)
        return ArtifactRef(
            schema_version="artifact_ref.v1",
            uri=f"sha256:{digest}",
            sha256=digest,
            byte_length=len(raw),
            media_type=media_type,
            content_schema_version=content_schema_version,
        )

    def put_file(
        self, path: Path, *, media_type: str, content_schema_version: str | None = None
    ) -> ArtifactRef:
        return self.put_bytes(
            read_regular(path, self.max_bytes),
            media_type=media_type,
            content_schema_version=content_schema_version,
        )

    def get_bytes(self, sha256: str) -> bytes:
        raw = read_regular(self._path(sha256), self.max_bytes)
        if hashlib.sha256(raw).hexdigest() != sha256:
            raise SourceError(ErrorCode.OBJECT_INTEGRITY_FAILED, "OBJECT_HASH_MISMATCH")
        return raw
