from contextlib import AbstractContextManager
from typing import Protocol

from quant_doc2db.contracts.intake import IntakeRecord


class IntakeCatalog(Protocol):
    def transaction(self) -> AbstractContextManager[None]: ...

    def list_records(self) -> list[IntakeRecord]: ...

    def append(self, record: IntakeRecord) -> None: ...
