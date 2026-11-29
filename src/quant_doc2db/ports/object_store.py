from pathlib import Path
from typing import Protocol

from quant_doc2db.contracts.common import ArtifactRef


class ObjectStore(Protocol):
    def put_bytes(
        self, raw: bytes, *, media_type: str, content_schema_version: str | None = None
    ) -> ArtifactRef: ...

    def put_file(
        self, path: Path, *, media_type: str, content_schema_version: str | None = None
    ) -> ArtifactRef: ...

    def get_bytes(self, sha256: str) -> bytes: ...
