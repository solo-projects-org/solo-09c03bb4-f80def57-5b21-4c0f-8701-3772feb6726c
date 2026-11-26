"""SQLite connection, schema and consistent read snapshots."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, Optional

from .bounds import StreetCounts, aggregate_records

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS households (
    household_id TEXT PRIMARY KEY,
    street TEXT NOT NULL,
    eligible INTEGER CHECK (eligible IS NULL OR eligible IN (0, 1)),
    received INTEGER CHECK (received IS NULL OR received IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (NOT (eligible = 0 AND received = 1))
);

CREATE INDEX IF NOT EXISTS idx_households_street ON households(street);

CREATE TABLE IF NOT EXISTS revision_log (
    revision INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    changed_fields INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    serial TEXT NOT NULL,
    household_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'reversal')),
    original_serial TEXT,
    source TEXT NOT NULL DEFAULT '',
    row_number INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(batch_id, serial)
);

CREATE INDEX IF NOT EXISTS idx_ledger_batch_household
    ON ledger_entries(batch_id, household_id);
CREATE INDEX IF NOT EXISTS idx_ledger_batch_original
    ON ledger_entries(batch_id, original_serial);

-- 兼容直接查库的其他常见命名（只读视图，底表唯一）。
CREATE VIEW IF NOT EXISTS ledger AS
SELECT
    id, batch_id, serial,
    serial AS serial_no, serial AS flow_no, serial AS transaction_no,
    household_id, household_id AS hh_id, household_id AS household,
    kind, kind AS txn_type, kind AS entry_type, kind AS type,
    original_serial, original_serial AS original_id,
    original_serial AS original_no, original_serial AS ref_serial,
    source, row_number, created_at
FROM ledger_entries;

CREATE VIEW IF NOT EXISTS ledger_records AS SELECT * FROM ledger_entries;
CREATE VIEW IF NOT EXISTS ledger_transactions AS SELECT * FROM ledger_entries;
CREATE VIEW IF NOT EXISTS transactions AS SELECT * FROM ledger_entries;
"""

AGGREGATE_SQL = """
    SELECT
        street,
        COUNT(*) AS total,
        COALESCE(SUM(CASE WHEN received = 1 THEN 1 ELSE 0 END), 0) AS a,
        COALESCE(SUM(CASE WHEN eligible = 1 AND received = 0 THEN 1 ELSE 0 END), 0) AS b,
        COALESCE(SUM(CASE WHEN eligible = 1 AND received IS NULL THEN 1 ELSE 0 END), 0) AS d,
        COALESCE(SUM(CASE WHEN eligible IS NULL AND received = 0 THEN 1 ELSE 0 END), 0) AS f,
        COALESCE(SUM(CASE WHEN eligible IS NULL AND received IS NULL THEN 1 ELSE 0 END), 0) AS g,
        COALESCE(SUM(CASE WHEN eligible = 0 THEN 1 ELSE 0 END), 0) AS x
    FROM households
    GROUP BY street
    ORDER BY street
"""


def fetch_street_counts(conn: sqlite3.Connection) -> Dict[str, StreetCounts]:
    rows = conn.execute(AGGREGATE_SQL).fetchall()
    return aggregate_records([dict(row) for row in rows])



def database_path() -> Path:
    raw = os.environ.get("DATABASE_PATH")
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent.parent / "data" / "subsidy.db"


def connect(path: os.PathLike[str] | str | None = None) -> sqlite3.Connection:
    db_path = Path(path) if path is not None else database_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path),
        timeout=30.0,
        isolation_level=None,  # explicit BEGIN IMMEDIATE / COMMIT
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        # Some restricted filesystems do not support WAL; DELETE still works.
        conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(path: os.PathLike[str] | str | None = None) -> None:
    db_path = Path(path) if path is not None else database_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(db_path)) as conn:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('dataset_revision', '0')"
        )
        # 当前调查批台账批次号：尚未导入调查时为 0；每次成功（重）导调查 +1，
        # 并清空旧台账。回访补答案不改变它。
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('survey_batch_id', '0')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('ledger_revision', '0')"
        )


def get_meta(conn: sqlite3.Connection, key: str, default: Optional[str] = None) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return None if row is None else row["value"]


def get_revision(conn: sqlite3.Connection) -> int:
    value = get_meta(conn, "dataset_revision", "0") or "0"
    try:
        return int(value)
    except ValueError:
        return 0


def get_district_total(conn: sqlite3.Connection) -> Optional[int]:
    value = get_meta(conn, "district_eligible_total")
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return None


def get_survey_batch_id(conn: sqlite3.Connection) -> int:
    """当前调查批代号。成功重导调查时递增；回访补答案不改变它。"""

    value = get_meta(conn, "survey_batch_id", "0") or "0"
    try:
        return int(value)
    except ValueError:
        return 0


def get_ledger_revision(conn: sqlite3.Connection) -> int:
    value = get_meta(conn, "ledger_revision", "0") or "0"
    try:
        return int(value)
    except ValueError:
        return 0


def next_survey_batch(conn: sqlite3.Connection) -> int:
    new_batch = get_survey_batch_id(conn) + 1
    set_meta(conn, "survey_batch_id", new_batch)
    return new_batch


def bump_ledger_revision(conn: sqlite3.Connection) -> int:
    new_revision = get_ledger_revision(conn) + 1
    set_meta(conn, "ledger_revision", new_revision)
    return new_revision


def set_meta(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        """
        INSERT INTO meta(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        (key, str(value)),
    )


def bump_revision(conn: sqlite3.Connection, kind: str, changed_fields: int, detail: str = "") -> int:
    current = get_revision(conn)
    new_revision = current + 1
    set_meta(conn, "dataset_revision", new_revision)
    conn.execute(
        "INSERT INTO revision_log(revision, kind, changed_fields, detail) VALUES (?, ?, ?, ?)",
        (new_revision, kind, changed_fields, detail),
    )
    return new_revision


def take_snapshot(path: os.PathLike[str] | str | None = None) -> Dict[str, Any]:
    """Read one revision/total/aggregate snapshot and release the database.

    Calculation happens after this function returns, so a long bounds
    computation never holds a SQLite read transaction or blocks writers.
    """

    db_path = Path(path) if path is not None else database_path()
    with closing(connect(db_path)) as conn:
        conn.execute("BEGIN")
        try:
            revision = get_revision(conn)
            total = get_district_total(conn)
            streets = fetch_street_counts(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return {"revision": revision, "district_total": total, "streets": streets}


def dataset_status(path: os.PathLike[str] | str | None = None) -> Dict[str, Any]:
    db_path = Path(path) if path is not None else database_path()
    if not db_path.exists():
        return {
            "initialized": False,
            "has_data": False,
            "revision": 0,
            "batch_id": None,
            "survey_batch_id": None,
            "ledger_revision": 0,
            "ledger_entry_count": 0,
            "district_total": None,
            "household_count": 0,
            "streets": [],
        }

    with closing(connect(db_path)) as conn:
        conn.execute("BEGIN")
        try:
            revision = get_revision(conn)
            batch_id = get_survey_batch_id(conn)
            ledger_revision = get_ledger_revision(conn)
            total = get_district_total(conn)
            household_count = conn.execute("SELECT COUNT(*) FROM households").fetchone()[0]
            ledger_entry_count = conn.execute(
                "SELECT COUNT(*) FROM ledger_entries WHERE batch_id=?",
                (batch_id,),
            ).fetchone()[0]
            street_rows = conn.execute(
                "SELECT street, COUNT(*) AS n FROM households GROUP BY street ORDER BY street"
            ).fetchall()
            eligible_yes = conn.execute(
                "SELECT COUNT(*) FROM households WHERE eligible=1"
            ).fetchone()[0]
            eligible_no = conn.execute(
                "SELECT COUNT(*) FROM households WHERE eligible=0"
            ).fetchone()[0]
            eligible_blank = conn.execute(
                "SELECT COUNT(*) FROM households WHERE eligible IS NULL"
            ).fetchone()[0]
            received_yes = conn.execute(
                "SELECT COUNT(*) FROM households WHERE received=1"
            ).fetchone()[0]
            received_no = conn.execute(
                "SELECT COUNT(*) FROM households WHERE received=0"
            ).fetchone()[0]
            received_blank = conn.execute(
                "SELECT COUNT(*) FROM households WHERE received IS NULL"
            ).fetchone()[0]
            street_counts = fetch_street_counts(conn) if household_count else {}
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    feasible = None
    minimum_eligible = maximum_eligible = None
    if street_counts and total is not None:
        minimum_eligible = sum(s.p for s in street_counts.values())
        maximum_eligible = sum(s.u for s in street_counts.values())
        feasible = minimum_eligible <= total <= maximum_eligible

    return {
        "initialized": True,
        "has_data": household_count > 0,
        "revision": revision,
        "batch_id": batch_id,
        "survey_batch_id": batch_id,
        "current_batch_id": batch_id,
        "ledger_revision": ledger_revision,
        "ledger_entry_count": ledger_entry_count,
        "district_total": total,
        "household_count": household_count,
        "streets": [row["street"] for row in street_rows],
        "street_counts": [dict(row) for row in street_rows],
        "eligible_yes": eligible_yes,
        "eligible_no": eligible_no,
        "eligible_blank": eligible_blank,
        "received_yes": received_yes,
        "received_no": received_no,
        "received_blank": received_blank,
        "minimum_eligible": minimum_eligible,
        "maximum_eligible": maximum_eligible,
        "feasible": feasible,
    }


def list_households(
    path: os.PathLike[str] | str | None = None,
    street: Optional[str] = None,
    limit: Optional[int] = None,
) -> list[sqlite3.Row]:
    with closing(connect(path)) as conn:
        if street:
            query = "SELECT * FROM households WHERE street=? ORDER BY household_id"
            params: tuple[Any, ...] = (street,)
        else:
            query = "SELECT * FROM households ORDER BY household_id"
            params = ()
        if limit is not None:
            query += " LIMIT ?"
            params = params + (int(limit),)  # type: ignore[operator]
        return list(conn.execute(query, params).fetchall())


def list_ledger_entries(
    path: os.PathLike[str] | str | None = None,
    batch_id: Optional[int] = None,
) -> list[sqlite3.Row]:
    """列出当前（或指定）调查批的台账流水，按户号/流水号排序。"""

    with closing(connect(path)) as conn:
        if batch_id is None:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='survey_batch_id'"
            ).fetchone()
            batch_id = int(row["value"]) if row is not None else 0
        return list(
            conn.execute(
                """
                SELECT * FROM ledger_entries
                WHERE batch_id=?
                ORDER BY household_id,
                         CASE kind WHEN 'issue' THEN 0 ELSE 1 END,
                         serial
                """,
                (batch_id,),
            ).fetchall()
        )


def take_ledger_snapshot(
    path: os.PathLike[str] | str | None = None,
) -> Dict[str, Any]:
    """单次只读快照：批次号、台账版本与全部台账流水。"""

    db_path = Path(path) if path is not None else database_path()
    with closing(connect(db_path)) as conn:
        conn.execute("BEGIN")
        try:
            batch_id = get_survey_batch_id(conn)
            ledger_revision = get_ledger_revision(conn)
            revision = get_revision(conn)
            entries = list(
                conn.execute(
                    "SELECT * FROM ledger_entries WHERE batch_id=? ORDER BY household_id, serial",
                    (batch_id,),
                ).fetchall()
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {
        "batch_id": batch_id,
        "survey_batch_id": batch_id,
        "ledger_revision": ledger_revision,
        "revision": revision,
        "entries": entries,
    }


def take_reconcile_snapshot(
    street: str,
    path: os.PathLike[str] | str | None = None,
) -> Dict[str, Any]:
    """同一只读快照内取：本街最新调查答案 + 本街样本户的台账流水。

    “本街流水”通过本街样本户号集合限定，SQL 不会读取其他街道户的流水。
    """

    db_path = Path(path) if path is not None else database_path()
    with closing(connect(db_path)) as conn:
        conn.execute("BEGIN")
        try:
            batch_id = get_survey_batch_id(conn)
            ledger_revision = get_ledger_revision(conn)
            revision = get_revision(conn)
            households = list(
                conn.execute(
                    "SELECT * FROM households WHERE street=? ORDER BY household_id",
                    (street,),
                ).fetchall()
            )
            street_names = [
                r["street"]
                for r in conn.execute(
                    "SELECT DISTINCT street FROM households ORDER BY street"
                ).fetchall()
            ]
            ids = [r["household_id"] for r in households]
            entries: list[sqlite3.Row] = []
            if ids:
                placeholders = ",".join("?" for _ in ids)
                entries = list(
                    conn.execute(
                        f"""
                        SELECT * FROM ledger_entries
                        WHERE batch_id=? AND household_id IN ({placeholders})
                        ORDER BY household_id, serial
                        """,
                        [batch_id, *ids],
                    ).fetchall()
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return {
        "batch_id": batch_id,
        "survey_batch_id": batch_id,
        "ledger_revision": ledger_revision,
        "revision": revision,
        "street": street,
        "street_names": street_names,
        "households": households,
        "entries": entries,
    }
