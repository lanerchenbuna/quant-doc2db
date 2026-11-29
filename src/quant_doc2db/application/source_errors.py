from quant_doc2db.contracts.errors import ErrorCode, ErrorReport


class SourceError(Exception):
    def __init__(self, code: ErrorCode, reason: str, *, retryable: bool = False) -> None:
        self.report = ErrorReport(
            error_code=code, stage="ingest", retryable=retryable, reason_code=reason
        )
        super().__init__(reason)
