"""CLI commands for W3.1 native PDF parsing (DocumentIR.v1) and coordinate backprojection."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID, uuid4

from quant_doc2db.application.contracts import ContractError, parse_contract, read_contract_bytes
from quant_doc2db.contracts.errors import ErrorCode, ErrorReport
from quant_doc2db.contracts.ir import DocumentIR
from quant_doc2db.parsing.adapter import ParseError, ParserConfig, PdfPlumberParserAdapter
from quant_doc2db.parsing.backproject import Backprojector
from quant_doc2db.parsing.localizer import StatementLocalizer
from quant_doc2db.validation.compiler import RuleCompileError, RuleCompiler

DEFAULT_RULES_PATH = Path("rules/balance_sheet.yaml")

_INPUT_REASON_CODES: frozenset[str] = frozenset(
    {
        "PDF_FILE_NOT_FOUND",
        "PDF_SIGNATURE_INVALID",
        "PDF_SOURCE_HASH_MISMATCH",
        "BACKPROJECT_SOURCE_HASH_MISMATCH",
        "BACKPROJECT_CELL_NOT_FOUND",
        "BACKPROJECT_PAGE_OUT_OF_RANGE",
    }
)


def add_parse_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parse_cmd = commands.add_parser(
        "parse",
        help="Parse a native PDF into versioned DocumentIR.v1 with page prefiltering",
    )
    parse_cmd.add_argument("pdf_path", type=Path, help="Path to input PDF")
    parse_cmd.add_argument(
        "--document-version-id",
        type=UUID,
        default=None,
        help="UUID for DocumentIR.document_version_id (defaults to a random UUIDv4)",
    )
    parse_cmd.add_argument(
        "--source-sha256",
        type=str,
        default=None,
        help="Optional expected SHA-256 of raw PDF bytes",
    )
    parse_cmd.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write DocumentIR.v1 JSON to file and emit diagnostics JSON on stdout",
    )
    parse_cmd.add_argument(
        "--max-selected-pages",
        type=int,
        default=8,
        help="Maximum balance-sheet pages parsed into cell grids (default: 8)",
    )
    parse_cmd.add_argument(
        "--disable-sparse-fallback",
        action="store_true",
        help="Disable X-band sparse-table reconstruction when ruled grid detection misses",
    )

    bp_cmd = commands.add_parser(
        "backproject",
        help="Backproject a DocumentIR.v1 cell bbox onto original PDF coordinates and re-read text",
    )
    bp_cmd.add_argument("pdf_path", type=Path, help="Path to original PDF")
    bp_cmd.add_argument("--ir", required=True, type=Path, help="Path to document_ir.v1.json")
    bp_cmd.add_argument("--page", required=True, type=int, help="1-based physical page number")
    bp_cmd.add_argument("--table-id", required=True, type=str, help="IRTable.table_id")
    bp_cmd.add_argument("--cell-id", required=True, type=str, help="IRCell.cell_id")
    bp_cmd.add_argument(
        "--crop-output",
        type=Path,
        default=None,
        help="Optional path (e.g. under artifacts/) to save annotated PNG crop",
    )
    bp_cmd.add_argument(
        "--margin-pt",
        type=float,
        default=1.5,
        help="Point margin around recovered native bbox when re-reading text (default: 1.5)",
    )

    loc_cmd = commands.add_parser(
        "localize",
        help="Localize multi-level headers, 5-role evidence, and structural issues",
    )
    loc_cmd.add_argument("ir_path", type=Path, help="Path to document_ir.v1.json")
    loc_cmd.add_argument(
        "--pdf",
        dest="pdf_path",
        type=Path,
        default=None,
        help="Optional original PDF path to verify every bound CellRef via backprojection",
    )
    loc_cmd.add_argument(
        "--rules",
        type=Path,
        default=DEFAULT_RULES_PATH,
        help="Path to rules/balance_sheet.yaml",
    )
    loc_cmd.add_argument(
        "--candidate-output",
        type=Path,
        default=None,
        help="Optional path to write localized raw_candidate.v1.json",
    )
    loc_cmd.add_argument(
        "--issuer-id",
        type=UUID,
        default=None,
        help="Optional issuer UUID when writing --candidate-output",
    )
    loc_cmd.add_argument(
        "--role",
        choices=("current", "comparative"),
        default="current",
        help="Target column role when writing --candidate-output (default: current)",
    )


def run_parse_command(args: argparse.Namespace) -> int:
    try:
        if args.command == "parse":
            doc_ver_id = args.document_version_id or uuid4()
            cfg = ParserConfig(
                max_selected_pages=args.max_selected_pages,
                enable_sparse_fallback=not args.disable_sparse_fallback,
            )
            adapter = PdfPlumberParserAdapter(cfg)
            ir, diag = adapter.parse(
                args.pdf_path,
                document_version_id=doc_ver_id,
                source_bytes_sha256=args.source_sha256,
            )
            has_statement = any(t.kind == "statement" for p in ir.pages for t in p.tables)
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(ir.model_dump_json(indent=2) + "\n", encoding="utf-8")
                summary = {
                    "status": "parsed" if has_statement else "staged_or_out_of_scope",
                    "schema_version": ir.schema_version,
                    "document_version_id": str(ir.document_version_id),
                    "source_bytes_sha256": ir.source_bytes_sha256,
                    "parser_name": ir.parser_name,
                    "parser_revision": ir.parser_revision,
                    "parse_config_hash": ir.parse_config_hash,
                    "total_pages": diag.total_pages,
                    "selected_pages": list(diag.selected_pages),
                    "ruled_table_pages": list(diag.ruled_table_pages),
                    "sparse_fallback_pages": list(diag.sparse_fallback_pages),
                    "continuation_links": [list(pair) for pair in diag.continuation_links],
                    "ir_byte_length": diag.ir_byte_length,
                    "issues": [iss.model_dump(mode="json") for iss in ir.issues],
                    "output_path": str(args.output),
                }
                print(json.dumps(summary, ensure_ascii=False))
            else:
                print(ir.model_dump_json())
            return 0 if has_statement else 4

        if args.command == "localize":
            ir_bytes = read_contract_bytes(args.ir_path)
            doc = parse_contract(ir_bytes)
            if not isinstance(doc, DocumentIR):
                raise ContractError("LOCALIZE_REQUIRES_DOCUMENT_IR")
            ruleset = RuleCompiler.compile_file(args.rules)
            if args.candidate_output is not None:
                cand, loc_report = StatementLocalizer.extract_localized_candidate(
                    doc,
                    ruleset,
                    raw_ir_bytes=ir_bytes,
                    issuer_id=args.issuer_id,
                    target_role=args.role,
                    pdf_path=args.pdf_path,
                )
                args.candidate_output.parent.mkdir(parents=True, exist_ok=True)
                args.candidate_output.write_text(
                    cand.model_dump_json(indent=2) + "\n", encoding="utf-8"
                )
            else:
                loc_report = StatementLocalizer.localize(doc, ruleset, raw_ir_bytes=ir_bytes)
            print(loc_report.model_dump_json())
            return 0 if loc_report.status == "READY" else 4

        doc = parse_contract(read_contract_bytes(args.ir))
        if not isinstance(doc, DocumentIR):
            raise ContractError("BACKPROJECT_REQUIRES_DOCUMENT_IR")
        report = Backprojector.verify_cell(
            args.pdf_path,
            doc,
            physical_page=args.page,
            table_id=args.table_id,
            cell_id=args.cell_id,
            crop_output=args.crop_output,
            margin_pt=args.margin_pt,
        )
        print(report.model_dump_json())
        return 0 if report.text_verified else 4
    except ContractError as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2
    except RuleCompileError as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2
    except ParseError as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2 if exc.report.reason_code in _INPUT_REASON_CODES else 3
    except ValueError:
        err = ErrorReport(
            error_code=ErrorCode.PARSE_FAILED,
            stage="parse",
            retryable=False,
            reason_code="INVALID_PARSE_PARAMETERS",
        )
        print(err.model_dump_json(), file=sys.stderr)
        return 2
    except Exception:
        err = ErrorReport(
            error_code=ErrorCode.PARSE_FAILED,
            stage="parse",
            retryable=False,
            reason_code="UNEXPECTED_PARSE_RUNTIME_ERROR",
        )
        print(err.model_dump_json(), file=sys.stderr)
        return 3
