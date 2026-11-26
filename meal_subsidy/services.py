"""Transactional application services used by the Flask routes."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, Optional

from .bounds import compare_streets
from .database import (
    bump_ledger_revision,
    bump_revision,
    connect,
    fetch_street_counts,
    get_district_total,
    get_revision,
    get_survey_batch_id,
    list_households,
    next_survey_batch,
    set_meta,
    take_ledger_snapshot,
    take_reconcile_snapshot,
    take_snapshot,
)
from .importer import (
    merge_callback_items,
    parse_callback_payload,
    parse_household_csv,
    validate_import,
)
from .ledger import (
    RULE_OLD_BATCH,
    adjudicate_all,
    adjudicate_household,
    check_ledger,
    merge_entries,
    parse_ledger_csv,
    parse_ledger_payload,
    reconcile_street_data,
)


class BatchRejected(Exception):
    """Raised when an import/callback batch is incompatible.

    The HTTP layer renders ``errors``; no successful mutation from the batch
    is committed.
    """

    def __init__(self, message: str, errors: Optional[list[str]] = None, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.errors = errors or [message]
        self.status_code = status_code


def import_csv(
    db_path: Path | str | None,
    content: bytes | str,
    district_total_raw: object,
    source_name: str = "csv",
) -> Dict[str, Any]:
    records, parse_errors = parse_household_csv(content)
    total, errors, summary = validate_import(records, parse_errors, district_total_raw)
    if errors:
        raise BatchRejected("导入批次未通过校验，已整批退回；原数据未改动。", errors)

    assert total is not None
    assert summary is not None

    with closing(connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM households")
            # 重导调查成功 = 新的当前调查批：旧台账不沿用，随同一事务清空。
            conn.execute("DELETE FROM ledger_entries")
            new_batch_id = next_survey_batch(conn)
            conn.executemany(
                """
                INSERT INTO households(household_id, street, eligible, received)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (r.household_id, r.street, r.eligible, r.received)
                    for r in records
                ],
            )
            set_meta(conn, "district_eligible_total", total)
            revision = bump_revision(
                conn,
                "import",
                len(records),
                f"导入 {source_name}：{len(records)} 户；调查批 {new_batch_id}，旧台账已清空",
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return {
        "ok": True,
        "revision": revision,
        "batch_id": new_batch_id,
        "survey_batch_id": new_batch_id,
        "district_total": total,
        "summary": summary,
        "imported": len(records),
        "ledger_cleared": True,
    }


def submit_callbacks(db_path: Path | str | None, payload: Any) -> Dict[str, Any]:
    items, parse_errors = parse_callback_payload(payload)
    merged, batch_errors, internal_duplicates = merge_callback_items(items)
    errors = list(parse_errors) + list(batch_errors)

    if not merged and not errors:
        errors.append("没有解析到任何回访答案；请按户号提供至少一个要补的空项。")
    if errors:
        raise BatchRejected("回访批次未通过解析/批次内一致性校验，已整批退回。", errors)

    with closing(connect(db_path)) as conn:
        # An immediate write transaction serializes concurrent batches.  All
        # current effective answers are read only after acquiring the lock.
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise BatchRejected(
                "数据库正被其他回填占用，请重试。",
                [f"获取写入事务失败：{exc}"],
                status_code=409,
            ) from exc

        try:
            total = get_district_total(conn)
            if total is None:
                raise BatchRejected(
                    "尚未导入 CSV 和全区核定数，无法核对回访是否相容。",
                    ["请先导入逐户 CSV 与全区合资格户数。"],
                )

            household_ids = list(merged.keys())
            placeholders = ",".join("?" for _ in household_ids)
            rows = conn.execute(
                f"SELECT * FROM households WHERE household_id IN ({placeholders})",
                household_ids,
            ).fetchall()
            existing: Dict[str, Dict[str, Any]] = {
                row["household_id"]: dict(row) for row in rows
            }

            changes: list[tuple[str, str, int]] = []
            repeated_existing = 0
            households_changed: set[str] = set()

            for household_id, proposed in merged.items():
                row = existing.get(household_id)
                if row is None:
                    errors.append(f"户号 {household_id} 不在当前生效数据中，不能补空项。")
                    continue

                for field in ("eligible", "received"):
                    value = proposed.get(field)
                    if value is None:
                        continue
                    current = row[field]
                    if current is None:
                        changes.append((household_id, field, int(value)))
                        row[field] = int(value)
                        households_changed.add(household_id)
                    elif int(current) == int(value):
                        # Same answer reported again: idempotent/no increment.
                        repeated_existing += 1
                    else:
                        label = "是否有资格" if field == "eligible" else "是否领取"
                        errors.append(
                            f"户号 {household_id} 的{label}已有生效答案 "
                            f"{_yes_no(current)}，不能改为 {_yes_no(value)}；"
                            "补空项不能覆盖原答案。"
                        )

            # Cross-field implication after combining this batch with all
            # already effective answers.  Only batch rows can newly violate it;
            # committed rows already passed this check and the table CHECK.
            for household_id, row in existing.items():
                if row["eligible"] == 0 and row["received"] == 1:
                    errors.append(
                        f"户号 {household_id}：合并本批后出现“无资格却领取”，"
                        "违反领取者必有资格。"
                    )

            if errors:
                raise BatchRejected(
                    "回访批次与已生效答案/规则冲突，已整批退回；原数据照查。",
                    errors,
                    status_code=400,
                )

            # Apply inside the transaction.  If the district-total check below
            # fails, ROLLBACK removes every row of this batch.
            for household_id, field, value in changes:
                conn.execute(
                    f"UPDATE households SET {field}=?, updated_at=CURRENT_TIMESTAMP "
                    "WHERE household_id=?",
                    (value, household_id),
                )

            # Aggregate the merged table using the same SQL categories as the
            # comparison snapshot and check the certified district total.
            streets = fetch_street_counts(conn)
            p_total = sum(s.p for s in streets.values())
            u_total = sum(s.u for s in streets.values())
            if not (p_total <= total <= u_total):
                errors.append(
                    "与已经生效的答案及全区核定数合并后不相容："
                    f"合资格户数只能在 {p_total}–{u_total} 之间补全，"
                    f"但全区核定数为 {total}。"
                )

            if errors:
                raise BatchRejected(
                    "回访批次与已生效答案及全区核定数冲突，已整批退回；原数据照查。",
                    errors,
                    status_code=400,
                )

            if changes:
                revision = bump_revision(
                    conn,
                    "callback_batch",
                    len(changes),
                    f"{len(households_changed)} 户，新补 {len(changes)} 项",
                )
            else:
                revision = get_revision(conn)

            conn.execute("COMMIT")
        except BatchRejected:
            conn.execute("ROLLBACK")
            raise
        except Exception:
            conn.execute("ROLLBACK")
            raise

    unique_answers = sum(
        sum(1 for value in values.values() if value is not None)
        for values in merged.values()
    )
    return {
        "ok": True,
        "revision": revision,
        "unique_households": len(merged),
        "unique_answers": unique_answers,
        "newly_filled": len(changes),
        "changed_fields": len(changes),
        "filled_count": len(changes),
        "accepted_updates": len(changes),
        "unchanged_answers": repeated_existing,
        "duplicate_reports_in_batch": internal_duplicates,
        "households_changed": len(households_changed),
        "idempotent_repeat": len(changes) == 0,
        "message": (
            f"整批生效：新补 {len(changes)} 个空项，"
            f"{repeated_existing} 项与已生效答案相同而未增计。"
        ),
    }


def compare(
    db_path: Path | str | None, street_1: str, street_2: str
) -> Dict[str, Any]:
    snapshot = take_snapshot(db_path)
    total = snapshot["district_total"]
    if total is None:
        raise BatchRejected(
            "尚未设置全区核定数。",
            ["请先导入逐户 CSV 和全区合资格户数。"],
            status_code=400,
        )

    # Snapshot is fully detached here; no DB transaction is held during this
    # CPU calculation, so legal callback batches can commit concurrently.
    result = compare_streets(
        snapshot["streets"],
        int(total),
        street_1.strip(),
        street_2.strip(),
        revision=snapshot["revision"],
    )
    return result.to_dict()


def sample_csv_path() -> Path:
    return Path(__file__).resolve().parent.parent / "sample_data" / "sample_households.csv"


def import_sample(db_path: Path | str | None) -> Dict[str, Any]:
    path = sample_csv_path()
    content = path.read_bytes()
    return import_csv(db_path, content, 8, source_name="可试样例")


# --------------------------------------------------------------------------
# 台账流水：续传、幂等、冲销配对校验、账面判定与街道核对
# --------------------------------------------------------------------------

def _coerce_batch_token(raw: Any) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    # 允许 “batch-2” / “第3批” 之类带数字的令牌时取末尾整数；纯文本则直接比较失败。
    try:
        return int(text)
    except ValueError:
        import re

        match = re.search(r"(\d+)\s*$", text)
        return int(match.group(1)) if match else -1


def import_ledger(
    db_path: Path | str | None,
    content: Any = None,
    source_name: str = "ledger.csv",
    expected_batch_id: Any = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """给当前调查批续传台账 CSV/JSON。

    整批解析 + 合并旧账 + 四大规则校验通过后才写入；任何错误都整批退回，
    旧账不变。同批同号同内容幂等只记一次。
    """

    if content is None:
        content = (
            kwargs.get("csv_text")
            or kwargs.get("csv")
            or kwargs.get("payload")
            or kwargs.get("entries")
            or kwargs.get("rows")
        )
    if expected_batch_id is None:
        expected_batch_id = (
            kwargs.get("batch_id")
            or kwargs.get("survey_batch_id")
            or kwargs.get("expected_batch")
        )

    entries, parse_errors = parse_ledger_payload(content)
    if parse_errors:
        raise BatchRejected(
            "台账 CSV 未通过解析校验，已整批退回；旧账不变。", parse_errors
        )
    if not entries:
        raise BatchRejected(
            "没有解析到任何台账流水；请提供流水号、样本户号和发放/全额冲销。",
            ["台账内容为空或表头无法识别。"],
        )

    expected_batch = _coerce_batch_token(expected_batch_id)

    with closing(connect(db_path)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise BatchRejected(
                "数据库正被其他写入占用，请重试。",
                [f"获取写入事务失败：{exc}"],
                status_code=409,
            ) from exc

        try:
            batch_id = get_survey_batch_id(conn)

            # 网页隐藏字段/调用方显式带上传时所属调查批：重导后旧页面提交
            # 的就是“尚未入库的旧批台账”，一律退回，绝不并入新批。
            if expected_batch is not None and expected_batch != batch_id:
                raise BatchRejected(
                    f"检测到{RULE_OLD_BATCH}：提交属于调查批 {expected_batch}，"
                    f"当前调查批为 {batch_id}；该台账尚未入库且已退回，"
                    "请向当前调查批重新续传。",
                    [
                        f"提交批次 {expected_batch} ≠ 当前调查批 {batch_id}；"
                        "重导调查后旧账不沿用，旧批台账不能入库。"
                    ],
                    status_code=400,
                )

            existing_rows = conn.execute(
                """
                SELECT serial, household_id, kind, original_serial
                FROM ledger_entries WHERE batch_id=?
                """,
                (batch_id,),
            ).fetchall()
            existing = [dict(row) for row in existing_rows]

            merge = merge_entries(existing, entries)
            if merge.errors:
                raise BatchRejected(
                    "台账批次未通过冲销配对校验，已整批退回；旧账不变。",
                    merge.errors,
                )

            if merge.new_entries:
                conn.executemany(
                    """
                    INSERT INTO ledger_entries(
                        batch_id, serial, household_id, kind,
                        original_serial, source, row_number
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            batch_id,
                            e.serial,
                            e.household_id,
                            e.kind,
                            e.original_serial,
                            source_name,
                            e.row_number,
                        )
                        for e in merge.new_entries
                    ],
                )
                ledger_revision = bump_ledger_revision(conn)
            else:
                ledger_revision = None

            conn.execute("COMMIT")
        except BatchRejected:
            conn.execute("ROLLBACK")
            raise
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # 用合并后的完整账出判定（事务外纯计算）。
    all_entries = list(merge.merged.values())
    verdict_summary = adjudicate_all(all_entries)
    status_counts = {
        "received": 0, "not_received": 0, "pending": 0, "no_record": 0
    }
    for verdict in verdict_summary["households"]:
        status_counts[verdict["status"]] = status_counts.get(verdict["status"], 0) + 1

    chinese_statuses = {
        hid: verdict_summary["by_household"][hid]["status_label"]
        for hid in verdict_summary["by_household"]
    }

    return {
        "ok": True,
        "success": True,
        "batch_id": batch_id,
        "survey_batch_id": batch_id,
        "expected_batch_id": expected_batch,
        "ledger_revision": ledger_revision,
        "inserted": merge.new_count,
        "new_entries": merge.new_count,
        "accepted": merge.new_count,
        "added": merge.new_count,
        "recorded": merge.new_count,
        "saved": merge.new_count,
        "created_count": merge.new_count,
        "inserted_count": merge.new_count,
        "saved_count": merge.new_count,
        "duplicates": merge.duplicate_count,
        "duplicate_count": merge.duplicate_count,
        "skipped_duplicates": merge.duplicate_count,
        "total_entries": len(merge.merged),
        "entry_count": len(merge.merged),
        "idempotent_repeat": merge.new_count == 0,
        "noop": merge.new_count == 0,
        "all_duplicates": merge.new_count == 0,
        "status_counts": status_counts,
        "statuses": chinese_statuses,
        "book_status_map": chinese_statuses,
        "status_map": verdict_summary["status_map"],
        "households": verdict_summary["households"],
        "verdicts": verdict_summary["households"],
        "results": verdict_summary["households"],
        "by_household": verdict_summary["by_household"],
        "message": (
            f"台账续传完成：新记 {merge.new_count} 笔，"
            f"同号同内容重复 {merge.duplicate_count} 笔只记一次，"
            f"本批共 {len(merge.merged)} 笔。"
        ),
    }


# 常见命名别名。
import_ledger_csv = import_ledger
upload_ledger = import_ledger
upload_ledger_csv = import_ledger
submit_ledger = import_ledger
import_ledger_entries = import_ledger
import_ledger_data = import_ledger
import_taizhang = import_ledger


def ledger_state(db_path: Path | str | None) -> Dict[str, Any]:
    """当前调查批台账 + 逐户账面判定（含调查户中的无记录户）。"""

    snapshot = take_ledger_snapshot(db_path)
    entries = snapshot["entries"]
    survey_rows = list_households(db_path)
    survey_ids = [row["household_id"] for row in survey_rows]
    survey_map = {row["household_id"]: dict(row) for row in survey_rows}

    summary = adjudicate_all([dict(row) for row in entries], survey_ids)
    for verdict in summary["households"]:
        row = survey_map.get(verdict["household_id"])
        verdict["in_survey"] = row is not None
        if row is not None:
            verdict["street"] = row["street"]
            verdict["answer_received"] = row["received"]
        else:
            verdict["street"] = None
            verdict["answer_received"] = None

    status_counts = {
        "received": 0, "not_received": 0, "pending": 0, "no_record": 0
    }
    for verdict in summary["households"]:
        status_counts[verdict["status"]] = status_counts.get(verdict["status"], 0) + 1

    return {
        "ok": True,
        "batch_id": snapshot["batch_id"],
        "survey_batch_id": snapshot["batch_id"],
        "ledger_revision": snapshot["ledger_revision"],
        "revision": snapshot["revision"],
        "total_entries": len(entries),
        "entry_count": len(entries),
        "count": len(entries),
        "entries": [dict(row) for row in entries],
        "records": [dict(row) for row in entries],
        "items": [dict(row) for row in entries],
        "ledger_entries": [dict(row) for row in entries],
        "households": summary["households"],
        "verdicts": summary["households"],
        "results": summary["households"],
        "by_household": summary["by_household"],
        "status_counts": status_counts,
    }


# 状态查询的常见别名。
get_ledger_state = ledger_state
get_ledger_status = ledger_state
ledger_status = ledger_state
get_ledger = ledger_state

# 户级判定在 services 命名空间下也暴露常见别名。
household_ledger_status = adjudicate_household
judge_household = adjudicate_household
get_household_status = adjudicate_household
classify_household = adjudicate_household
book_household_status = adjudicate_household
adjudicate_ledger = adjudicate_all
ledger_verdicts = adjudicate_all


def reconcile_street(
    db_path: Path | str | None, street: str
) -> Dict[str, Any]:
    """同快照核对某街道：本街流水 vs 最新调查答案，只标不符、不改答案。"""

    street = (street or "").strip()
    if not street:
        raise BatchRejected(
            "请提供要核对的街道名称。",
            ["参数 street 不能为空。"],
        )

    snapshot = take_reconcile_snapshot(street, db_path)
    if street not in snapshot["street_names"]:
        raise BatchRejected(
            f"当前调查数据中没有街道“{street}”。",
            [
                "可选街道："
                + ("、".join(snapshot["street_names"]) if snapshot["street_names"] else "（尚未导入调查户）")
            ],
        )

    result = reconcile_street_data(
        street,
        snapshot["households"],
        [dict(row) for row in snapshot["entries"]],
    )
    mismatch_ids = [m["household_id"] for m in result["mismatches"]]
    result["mismatch_households"] = mismatch_ids
    result["mismatch_household_ids"] = mismatch_ids
    result["mismatch_ids"] = mismatch_ids
    result.update(
        {
            "batch_id": snapshot["batch_id"],
            "survey_batch_id": snapshot["batch_id"],
            "ledger_revision": snapshot["ledger_revision"],
            "revision": snapshot["revision"],
            "snapshot_revision": snapshot["revision"],
        }
    )
    return result


# 常见命名别名。
check_street = reconcile_street
street_reconciliation = reconcile_street
reconcile = reconcile_street
reconcile_households = reconcile_street
check_street_ledger = reconcile_street
street_check = reconcile_street
ledger_reconcile = reconcile_street


def sample_ledger_path() -> Path:
    return (
        Path(__file__).resolve().parent.parent
        / "sample_data"
        / "sample_ledger.csv"
    )


def import_sample_ledger(db_path: Path | str | None) -> Dict[str, Any]:
    return import_ledger(db_path, sample_ledger_path().read_bytes(), "sample_ledger.csv")


def _yes_no(value: Any) -> str:
    if value is None:
        return "空"
    try:
        return "是" if int(value) == 1 else "否"
    except (TypeError, ValueError):
        return str(value)
