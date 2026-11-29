"""Checksummed atomic migrations, plus strict structural adoption of the v0.2 baseline."""

import hashlib
import json
from importlib.resources import files
from typing import Any

from psycopg import sql

from quant_doc2db.application.database import Connection, DatabaseError, transaction

MIGRATION_LOCK = 8172291201
RESOURCES = files("quant_doc2db.migrations")


def catalog(conn: Connection) -> dict[str, Any]:
    queries = {
        "relations": """
SELECT c.relname, c.relkind, c.relpersistence, c.relrowsecurity,
c.relforcerowsecurity, c.reloptions FROM pg_class c JOIN pg_namespace n
ON n.oid=c.relnamespace WHERE n.nspname='quant_doc2db' ORDER BY
c.relname
""",
        "columns": """
SELECT c.relname,a.attname,a.attnum,format_type(a.atttypid,a.atttypmod)
AS type,
a.attnotnull,a.attidentity,a.attgenerated,pg_get_expr(d.adbin,d.adrelid)
AS default_expr FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
JOIN pg_namespace n ON n.oid=c.relnamespace LEFT JOIN pg_attrdef d ON
d.adrelid=a.attrelid AND d.adnum=a.attnum WHERE n.nspname='quant_doc2db'
AND c.relkind IN ('r','p','v','m','f') AND a.attnum>0 AND NOT
a.attisdropped ORDER BY c.relname,a.attnum
""",
        "constraints": """SELECT c.relname,k.conname,k.contype,k.convalidated,
            pg_get_constraintdef(k.oid) AS definition FROM pg_constraint k
            JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='quant_doc2db' ORDER BY c.relname,k.conname""",
        "indexes": """
SELECT c.relname,i.indisvalid,i.indisready,pg_get_indexdef(i.indexrelid)
AS definition FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN
pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='quant_doc2db'
ORDER BY c.relname
""",
        "triggers": """SELECT c.relname,t.tgname,t.tgenabled,pg_get_triggerdef(t.oid) AS definition
            FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='quant_doc2db' AND NOT t.tgisinternal ORDER BY c.relname,t.tgname""",
        "functions": """
SELECT p.proname,pg_get_function_identity_arguments(p.oid) AS args,
pg_get_functiondef(p.oid) AS definition FROM pg_proc p JOIN pg_namespace
n ON n.oid=p.pronamespace WHERE n.nspname='quant_doc2db' ORDER BY
p.proname,args
""",
        "policies": """
SELECT * FROM pg_policies WHERE schemaname='quant_doc2db' ORDER BY
tablename,policyname
""",
        "sequences": """SELECT sequencename,data_type::text,start_value,min_value,max_value,
            increment_by,cycle,cache_size FROM pg_sequences
            WHERE schemaname='quant_doc2db' ORDER BY sequencename""",
        "types": """
SELECT t.typname,t.typtype FROM pg_type t JOIN pg_namespace n ON
n.oid=t.typnamespace WHERE n.nspname='quant_doc2db' ORDER BY t.typname
""",
    }
    return {name: conn.execute(sql.SQL(query)).fetchall() for name, query in queries.items()}


def migration_files() -> list[tuple[int, str, str, str]]:
    result = []
    manifest = json.loads(RESOURCES.joinpath("manifest.json").read_text())
    for entry in manifest:
        name = entry["file"]
        raw = RESOURCES.joinpath(name).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != entry["sha256"]:
            raise DatabaseError("MIGRATION_PACKAGE_CHECKSUM_MISMATCH")
        result.append((entry["version"], name, digest, raw.decode("utf-8")))
    if [item[0] for item in result] != list(range(1, len(result) + 1)):
        raise DatabaseError("MIGRATION_SEQUENCE_INVALID")
    return result


def migrate(dsn: str, *, adopt_baseline: bool = False) -> list[int]:
    migrations = migration_files()
    with transaction(dsn) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        if conn.info.server_version // 10000 != 17:
            raise DatabaseError("MIGRATIONS_REQUIRE_POSTGRESQL_17")
        schema_exists = conn.execute(
            "SELECT 1 FROM pg_namespace WHERE nspname='quant_doc2db'"
        ).fetchone()
        ledger_exists = conn.execute(
            "SELECT to_regclass('quant_doc2db.schema_migrations') AS name"
        ).fetchone()
        adopted = False
        if schema_exists and ledger_exists and ledger_exists["name"] is None:
            if not adopt_baseline:
                raise DatabaseError("EXISTING_SCHEMA_REQUIRES_BASELINE_ADOPTION")
            expected = json.loads(RESOURCES.joinpath("baseline_catalog.pg17.json").read_text())
            if catalog(conn) != expected:
                raise DatabaseError("BASELINE_STRUCTURE_MISMATCH")
            adopted = True
        if not schema_exists:
            conn.execute(sql.SQL(migrations[0][3]))
        conn.execute("""
CREATE TABLE IF NOT EXISTS quant_doc2db.schema_migrations ( version
integer PRIMARY KEY, filename text NOT NULL, sha256 text NOT NULL,
adopted boolean NOT NULL, installed_at timestamptz NOT NULL DEFAULT
clock_timestamp())
""")
        applied = conn.execute(
            "SELECT version,filename,sha256 FROM quant_doc2db.schema_migrations ORDER BY version"
        ).fetchall()
        expected_rows = [{"version": v, "filename": n, "sha256": h} for v, n, h, _ in migrations]
        if applied != expected_rows[: len(applied)]:
            raise DatabaseError("MIGRATION_HISTORY_MISMATCH")
        completed = []
        for version, name, digest, statement in migrations[len(applied) :]:
            if version != 1:
                conn.execute(sql.SQL(statement))
            elif schema_exists and not adopted:
                raise DatabaseError("BASELINE_LEDGER_MISSING")
            conn.execute(
                """
INSERT INTO
quant_doc2db.schema_migrations(version,filename,sha256,adopted) VALUES
(%s,%s,%s,%s)
""",
                (version, name, digest, adopted and version == 1),
            )
            completed.append(version)
        return completed


def migration_status(dsn: str) -> list[dict[str, Any]]:
    with transaction(dsn) as conn:
        present = conn.execute(
            "SELECT to_regclass('quant_doc2db.schema_migrations') AS name"
        ).fetchone()
        if present is None or present["name"] is None:
            return []
        return conn.execute(
            """
SELECT version,filename,sha256,adopted FROM
quant_doc2db.schema_migrations ORDER BY version
"""
        ).fetchall()
