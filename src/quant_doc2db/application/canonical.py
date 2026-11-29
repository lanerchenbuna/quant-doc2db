"""source_metadata_c14n.v1: sorted UTF-8 JSON, explicit nulls, UTC microseconds."""

import json
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel


def canonical_bytes(value: Any) -> bytes:
    def convert(item: Any) -> Any:
        if isinstance(item, BaseModel):
            return convert(item.model_dump(mode="python"))
        if isinstance(item, datetime):
            if item.tzinfo is None or item.utcoffset() is None:
                raise ValueError("canonical metadata requires aware timestamps")
            return item.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        if isinstance(item, date):
            return item.isoformat()
        if isinstance(item, UUID):
            return str(item)
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                raise ValueError("canonical metadata requires text keys")
            return {key: convert(child) for key, child in item.items()}
        if isinstance(item, tuple | list):
            return [convert(child) for child in item]
        if item is None or isinstance(item, str | bool | int):
            return item
        raise ValueError("unsupported canonical metadata value")

    return json.dumps(
        convert(value), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
