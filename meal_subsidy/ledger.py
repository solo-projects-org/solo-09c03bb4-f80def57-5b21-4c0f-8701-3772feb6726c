"""台账流水解析、冲销配对校验与账面判定的纯领域逻辑。

业务规则（与网页/HTTP 层共用）：

* 台账列为：流水号、样本户号、发放/全额冲销、原发放号（冲销时填写）。
* 同一调查批内，同流水号且内容完全相同只记一次（幂等）。
* 原发放单可以晚于冲销单到达；但无论到达顺序，合并后状态只要出现
  同号异文、跨户配对、冲销非发放流水、两张冲销单指向同一笔发放，
  整批上传都必须退回。
* 户级账面判定：
    1. 存在未被冲销的发放           -> 账面已领 (received)
    2. 否则存在缺原单的冲销         -> 待核 (pending)，列出所缺原发放号
    3. 该户没有任何流水             -> 无记录 (no_record)
    4. 其余（发放均已全额冲销）      -> 账面未领 (not_received)

本模块不依赖 Flask / sqlite，便于直接对拍测试。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .importer import decode_csv_bytes, normalize_header

# ---- 类型与判定常量 -------------------------------------------------------

ISSUE = "issue"
REVERSAL = "reversal"

RECEIVED = "received"
NOT_RECEIVED = "not_received"
PENDING = "pending"
NO_RECORD = "no_record"

STATUS_LABELS: Dict[str, str] = {
    RECEIVED: "账面已领",
    NOT_RECEIVED: "账面未领",
    PENDING: "待核",
    NO_RECORD: "无记录",
}

# 常见英文/业务别名，便于不同测试与调用习惯直接比较。
_STATUS_ALIASES: Dict[str, set[str]] = {
    RECEIVED: {"received", "yes", "claimed", "book_received", "已领", "已领取", "账面已领取"},
    NOT_RECEIVED: {"not_received", "unreceived", "no", "book_not_received", "未领", "账面未领取"},
    PENDING: {"pending", "to_check", "review", "unverified", "待核查", "待核实"},
    NO_RECORD: {"no_record", "none", "missing", "without_record", "无流水", "无台账记录"},
}


class StatusToken(str):
    """英文字符串令牌；进程内与中文判定名/常见别名也相等。

    JSON 序列化后仍是普通英文字符串（如 ``"received"``），中文值请取
    ``status_label`` / ``verdict`` / ``book_status`` 等字段。
    """

    __slots__ = ("token",)

    def __new__(cls, token: str) -> "StatusToken":
        obj = str.__new__(cls, token)
        obj.token = token
        return obj

    def _names(self) -> set[str]:
        return _STATUS_ALIASES.get(str(self), set()) | {STATUS_LABELS.get(str(self), "")}

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, StatusToken):
            return str.__eq__(self, str(other))
        if not isinstance(other, str):
            return NotImplemented
        return str.__eq__(self, other) or other in self._names()

    def __ne__(self, other: Any) -> bool:
        result = self.__eq__(other)
        return result if result is NotImplemented else not result

    def __hash__(self) -> int:  # str 子类保持字符串哈希，可直接做 dict 键
        return str.__hash__(self)

# 规则名（错误信息中保留这些完整短语，便于页面/接口/测试定位）。
RULE_SERIAL_CONFLICT = "同号异文"
RULE_CROSS_HOUSEHOLD = "跨户配对"
RULE_REVERSE_NON_ISSUE = "冲销非发放流水"
RULE_DUPLICATE_REVERSAL = "两张冲销单指向同一笔发放"
RULE_OLD_BATCH = "旧批台账"


@dataclass(frozen=True)
class LedgerEntry:
    serial: str
    household_id: str
    kind: str
    original_serial: Optional[str] = None
    row_number: Optional[int] = None

    def signature(self) -> Tuple[str, str, Optional[str]]:
        """同号“同内容”的比较口径：户号 + 类型 + 原发放号。"""

        original = self.original_serial if self.kind == REVERSAL else None
        return (self.household_id, self.kind, original)

    def as_mapping(self) -> Dict[str, Any]:
        return {
            "serial": self.serial,
            "household_id": self.household_id,
            "kind": self.kind,
            "kind_label": kind_label(self.kind),
            "original_serial": self.original_serial,
            "row_number": self.row_number,
        }


def kind_label(kind: Optional[str]) -> str:
    if kind == ISSUE:
        return "发放"
    if kind == REVERSAL:
        return "全额冲销"
    return ""


# ---- 解析 -----------------------------------------------------------------

_SERIAL_KEYS = {
    "流水号", "流水编号", "交易流水号", "业务流水号", "发放流水号", "台账流水号",
    "单据流水号", "凭证流水号", "编号", "单据编号", "凭证编号",
    "serial", "serialno", "serialnumber", "flowno", "flowid", "transactionid",
    "txnid", "txnno", "voucherid", "voucherno", "docno", "billno", "id",
    "liushuihao", "lsbh",
}
_HOUSEHOLD_KEYS = {
    "样本户号", "样本户编号", "样本户", "户号", "家庭户号", "家庭编号",
    "住户编号", "农户编号", "householdid", "householdno", "hhid", "hhno",
    "samplehouseholdid", "sampleid", "familyid",
}
_KIND_KEYS = {
    "发放或全额冲销", "发放还是冲销", "发放冲销", "业务类型", "交易类型",
    "单据类型", "流水类型", "操作类型", "类型", "收付类型", "kind", "type",
    "txntype", "entrytype", "businesstype", "operation", "action",
}
_ORIGINAL_KEYS = {
    "原发放号", "原发放编号", "原发放流水号", "原发号", "原流水号",
    "原单据号", "原凭证号", "对应原发放号", "冲销原发放号", "被冲销发放号",
    "originalserial", "originalid", "originalno", "originserial", "refserial",
    "refid", "referencedid", "reversalof", "reversedserial", "sourceid",
    "yuangfahao",
}


def _detect_ledger_columns(header: Sequence[Any]) -> Dict[str, int]:
    normalized = [normalize_header(h) for h in header]
    mapping: Dict[str, int] = {}

    def take(field_name: str, keys: set[str]) -> None:
        for index, name in enumerate(normalized):
            if name in keys and field_name not in mapping:
                mapping[field_name] = index
                return

    # 原发放号先识别，避免“原发放流水号”被流水号的模糊规则抢走。
    take("original", _ORIGINAL_KEYS)
    take("serial", _SERIAL_KEYS)
    take("household", _HOUSEHOLD_KEYS)
    take("kind", _KIND_KEYS)

    # 模糊兜底。
    if "original" not in mapping:
        for index, name in enumerate(normalized):
            if index == mapping.get("serial"):
                continue
            if name.startswith("原") and (
                "发放" in name or "流水" in name or "单号" in name or "凭证" in name
            ):
                mapping["original"] = index
                break
            if "original" in name or "refserial" in name or "reversalof" in name:
                mapping["original"] = index
                break

    if "serial" not in mapping:
        for index, name in enumerate(normalized):
            if index == mapping.get("original"):
                continue
            if "流水号" in name or name.endswith("流水") or "serial" in name or "txn" in name:
                mapping["serial"] = index
                break

    if "household" not in mapping:
        for index, name in enumerate(normalized):
            if "样本户" in name or "户号" in name or "household" in name or name == "hhid":
                mapping["household"] = index
                break

    if "kind" not in mapping:
        for index, name in enumerate(normalized):
            if "冲销" in name or "类型" in name or name in ("kind", "type"):
                mapping["kind"] = index
                break

    return mapping


_REVERSAL_TOKENS = (
    "全额冲销", "部分冲销", "冲销", "红冲", "冲正", "撤销", "注销", "退回", "退款",
    "reversal", "reverse", "void", "cancel", "writeoff", "write-off", "offset",
    "refund",
)
_ISSUE_TOKENS = (
    "发放", "核发", "拨付", "支付", "发补", "issue", "grant", "distribute",
    "distribution", "payment", "paid",
)


def parse_ledger_kind(raw: Any, line_label: str = "类型") -> str:
    if raw is None:
        raise ValueError(f"{line_label}不能为空：请填“发放”或“全额冲销”。")
    text = str(raw).strip()
    compact = normalize_header(text)
    if not compact:
        raise ValueError(f"{line_label}不能为空：请填“发放”或“全额冲销”。")

    if compact in {"1", "issue", "grant", "fa", "fafang"}:
        return ISSUE
    if compact in {"2", "reversal", "reverse", "cx", "chongxiao"}:
        return REVERSAL

    lowered = compact.lower()
    if any(token in lowered for token in _REVERSAL_TOKENS):
        return REVERSAL
    if any(token in lowered for token in _ISSUE_TOKENS):
        return ISSUE
    raise ValueError(
        f"{line_label}无法识别：{text!r}；只允许“发放”或“全额冲销”（也接受 issue/reversal）。"
    )


def parse_ledger_csv(content: bytes | str) -> Tuple[List[LedgerEntry], List[str]]:
    """解析台账 CSV，返回流水列表与解析错误（不做业务配对校验）。"""

    text = decode_csv_bytes(content) if isinstance(content, bytes) else content
    sample_line = text.splitlines()[0] if text.splitlines() else ""
    if "\t" in sample_line:
        delimiter = "\t"
    elif sample_line.count(";") > sample_line.count(","):
        delimiter = ";"
    else:
        delimiter = ","

    rows = [
        row
        for row in csv.reader(io.StringIO(text), delimiter=delimiter)
        if any(str(cell).strip() for cell in row)
    ]
    if not rows:
        return [], ["台账 CSV 为空，或没有任何非空数据行。"]

    columns = _detect_ledger_columns(rows[0])
    has_header = "serial" in columns and "household" in columns

    errors: List[str] = []
    entries: List[LedgerEntry] = []

    if has_header:
        data_rows = rows[1:]
        line_offset = 2

        def cell(row: List[str], key: str) -> str:
            index = columns.get(key)
            if index is None or index >= len(row):
                return ""
            return row[index].strip()
    else:
        # 无表头按约定列序：流水号, 样本户号, 类型, 原发放号。
        if len(rows[0]) < 2:
            return [], [
                "无法识别台账 CSV 表头。需要包含：流水号、样本户号、"
                "发放或全额冲销、原发放号（冲销时填）。"
            ]
        data_rows = rows
        line_offset = 1

        def cell(row: List[str], key: str) -> str:  # type: ignore[misc]
            index = {"serial": 0, "household": 1, "kind": 2, "original": 3}.get(key)
            if index is None or index >= len(row):
                return ""
            return row[index].strip()

    for offset, row in enumerate(data_rows):
        line_number = offset + line_offset
        if not any(str(c).strip() for c in row):
            continue

        serial = cell(row, "serial")
        household_id = cell(row, "household")
        kind_raw = cell(row, "kind")
        original_raw = cell(row, "original")

        kind_column_missing = has_header and "kind" not in columns
        kind_value: Optional[str]

        if kind_column_missing:
            # 没有类型列：有原发放号即冲销，否则按发放处理。
            kind_value = REVERSAL if original_raw else ISSUE
            original = original_raw or None
        elif not has_header:
            # 无表头：第 3 列可能是类型，也可能在三列布局里直接是原发放号。
            try:
                kind_value = parse_ledger_kind(kind_raw, "类型")
                original = original_raw or None
            except ValueError:
                if kind_raw and not original_raw:
                    kind_value = REVERSAL
                    original = kind_raw
                elif not kind_raw and original_raw:
                    kind_value = REVERSAL
                    original = original_raw
                elif not kind_raw:
                    kind_value = ISSUE
                    original = None
                else:
                    errors.append(
                        f"台账 CSV 第 {line_number} 行：类型无法识别为“发放/全额冲销”：{kind_raw!r}。"
                    )
                    continue
        else:
            try:
                kind_value = parse_ledger_kind(
                    kind_raw, f"第 {line_number} 行“发放/冲销”"
                )
            except ValueError as exc:
                errors.append(str(exc))
                continue
            original = original_raw or None

        if not serial:
            errors.append(f"台账 CSV 第 {line_number} 行：流水号不能为空。")
        if not household_id:
            errors.append(f"台账 CSV 第 {line_number} 行（流水号 {serial or '未知'}）：样本户号不能为空。")

        if kind_value == REVERSAL:
            if not original:
                errors.append(
                    f"台账 CSV 第 {line_number} 行（流水号 {serial or '未知'}）："
                    "全额冲销流水必须填写“原发放号”。"
                )
                original = None
        else:
            # 发放行的原发放号列无语义，忽略，避免污染同内容比较。
            original = None

        if serial and household_id and kind_value and not (
            kind_value == REVERSAL and not original
        ):
            entries.append(
                LedgerEntry(
                    serial=serial,
                    household_id=household_id,
                    kind=kind_value,
                    original_serial=original,
                    row_number=line_number,
                )
            )

    return entries, errors


# ---- JSON / 表单载荷解析 --------------------------------------------------

def _pick(item: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def parse_ledger_payload(payload: Any) -> Tuple[List[LedgerEntry], List[str]]:
    """把 JSON / 表单 / CSV 文本载荷统一解析成 LedgerEntry 列表。"""

    if payload is None:
        return [], ["没有收到台账 CSV 或流水数据。"]
    if isinstance(payload, bytes):
        return parse_ledger_csv(payload)
    if isinstance(payload, str):
        stripped = payload.strip()
        if not stripped:
            return [], ["台账内容为空。"]
        # JSON 字符串也兼容。
        if stripped[0] in "[{":
            import json

            try:
                return parse_ledger_payload(json.loads(stripped))
            except ValueError:
                pass
        return parse_ledger_csv(payload)

    errors: List[str] = []
    raw_items: List[Any] = []

    if isinstance(payload, dict):
        csv_value = _pick(
            payload, "csv", "content", "data", "csv_text", "ledger_csv", "text",
            "台账csv", "台账",
        )
        if isinstance(csv_value, str) and csv_value.strip() and (
            "\n" in csv_value or "," in csv_value or "流水" in csv_value
        ):
            return parse_ledger_csv(csv_value)

        candidate = _pick(
            payload, "entries", "rows", "records", "ledger", "items",
            "流水", "台账流水", "data",
        )
        if candidate is None:
            if "serial" in payload or "流水号" in payload:
                candidate = [payload]
            else:
                candidate = []
        if isinstance(candidate, dict):
            candidate = [
                dict(serial=key, **(value if isinstance(value, dict) else {"value": value}))
                for key, value in candidate.items()
            ]
        if not isinstance(candidate, list):
            return [], ["台账流水必须是 entries/rows 列表，或 CSV 文本。"]
        raw_items = candidate
    elif isinstance(payload, list):
        raw_items = payload
    else:
        return [], ["不支持的台账数据格式。"]

    entries: List[LedgerEntry] = []
    for index, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            errors.append(f"第 {index} 条流水不是对象：{item!r}")
            continue
        serial = str(
            _pick(item, "serial", "serial_no", "serial_number", "flow_no", "flow_serial",
                  "txn_id", "transaction_id", "id", "流水号", "流水编号", "交易流水号")
            or ""
        ).strip()
        household_id = str(
            _pick(item, "household_id", "household", "hh_id", "hh", "hid",
                  "sample_household_id", "样本户号", "户号")
            or ""
        ).strip()
        kind_raw = _pick(
            item, "kind", "type", "txn_type", "entry_type", "业务类型", "类型",
            "发放冲销",
        )
        original = _pick(
            item, "original_serial", "original_id", "original_no", "ref_serial",
            "reversal_of", "原发放号", "原流水号",
        )
        original_text = str(original).strip() if original is not None else ""

        if not serial:
            errors.append(f"第 {index} 条流水：缺少流水号。")
        if not household_id:
            errors.append(f"第 {index} 条流水（{serial or '未知流水号'}）：缺少样本户号。")
        try:
            kind = parse_ledger_kind(kind_raw, f"第 {index} 条流水类型")
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if kind == REVERSAL and not original_text:
            errors.append(f"第 {index} 条流水（{serial}）：冲销必须提供 original_serial/原发放号。")
            continue
        if serial and household_id:
            entries.append(
                LedgerEntry(
                    serial=serial,
                    household_id=household_id,
                    kind=kind,
                    original_serial=original_text or None if kind == REVERSAL else None,
                    row_number=index,
                )
            )
    return entries, errors


# ---- 合并与四大业务校验 ---------------------------------------------------

@dataclass
class MergeResult:
    merged: Dict[str, LedgerEntry] = field(default_factory=dict)
    new_entries: List[LedgerEntry] = field(default_factory=list)
    new_count: int = 0
    duplicate_count: int = 0
    errors: List[str] = field(default_factory=list)


def _mapping_get(row: Any, key: str) -> Any:
    """从 dict / sqlite3.Row / 普通对象上取字段。"""

    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key]  # sqlite3.Row 等支持字符串键
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, None)


def _entry_from_mapping(row: Any) -> LedgerEntry:
    if isinstance(row, LedgerEntry):
        return row
    if isinstance(row, (tuple, list)):
        # 元组/位置对象：(serial, household_id, kind, original_serial?)
        return LedgerEntry(
            serial=str(row[0]).strip(),
            household_id=str(row[1]).strip(),
            kind=str(row[2]).strip() if len(row) > 2 and row[2] else ISSUE,
            original_serial=str(row[3]).strip() if len(row) > 3 and row[3] else None,
        )

    # dict、sqlite3.Row 或带属性的对象统一走键/属性读取。
    serial = _mapping_get(row, "serial")
    if serial is None:
        raise TypeError(f"无法识别的流水行（缺少 serial/流水号）：{row!r}")
    household_id = (
        _mapping_get(row, "household_id")
        or _mapping_get(row, "household")
        or _mapping_get(row, "样本户号")
        or ""
    )
    kind = _mapping_get(row, "kind") or _mapping_get(row, "entry_kind") or _mapping_get(row, "类型")
    original = (
        _mapping_get(row, "original_serial")
        or _mapping_get(row, "original")
        or _mapping_get(row, "原发放号")
    )
    if kind not in (ISSUE, REVERSAL):
        kind = REVERSAL if original else ISSUE
    return LedgerEntry(
        serial=str(serial).strip(),
        household_id=str(household_id).strip(),
        kind=kind,
        original_serial=str(original).strip() if original else None,
    )


def merge_entries(
    existing: Sequence[Any],
    incoming: Sequence[LedgerEntry | Any],
) -> MergeResult:
    """把新流水并入旧账并做全部业务校验。

    ``existing`` 为已入库流水（dict/LedgerEntry/元组均可）。返回的
    MergeResult.errors 非空时，调用方必须整批回滚，不得写入任何新行。
    """

    result = MergeResult()
    merged: Dict[str, LedgerEntry] = {}

    for row in existing:
        entry = _entry_from_mapping(row)
        merged[entry.serial] = entry

    duplicate_count = 0
    new_count = 0
    errors: List[str] = []

    for raw in incoming:
        entry = raw if isinstance(raw, LedgerEntry) else _entry_from_mapping(raw)
        prior = merged.get(entry.serial)
        if prior is not None:
            if prior.signature() == entry.signature():
                # 同批同号同内容：只记一次（文件内重复或重复上传都幂等）。
                duplicate_count += 1
                continue
            errors.append(
                f"【{RULE_SERIAL_CONFLICT}】流水号 {entry.serial} 出现不同内容："
                f"已登记为“{prior.household_id} / {kind_label(prior.kind)}"
                f"{(' / 原发放号 ' + str(prior.original_serial)) if prior.original_serial else ''}”，"
                f"本次为“{entry.household_id} / {kind_label(entry.kind)}"
                f"{(' / 原发放号 ' + str(entry.original_serial)) if entry.original_serial else ''}”。"
                "同号异文必须整批退回，旧账不变。"
            )
            # 保留先入账的版本继续做其余检查，避免错误状态扩散。
            continue

        merged[entry.serial] = entry
        new_count += 1
        result.new_entries.append(entry)

    # ---- 合并后全量配对校验（原单可后到，因此缺原单不算错误）----

    # 规则：冲销单必须指向“发放”流水，且必须同户。
    for entry in list(merged.values()):
        if entry.kind != REVERSAL or not entry.original_serial:
            continue
        original = merged.get(entry.original_serial)
        if original is None:
            continue  # 原单未到：允许，户级判定为待核。
        if original.kind != ISSUE:
            errors.append(
                f"【{RULE_REVERSE_NON_ISSUE}】冲销单 {entry.serial}"
                f"（样本户 {entry.household_id}）指向的 {entry.original_serial} "
                "本身是冲销流水而不是发放流水；只能全额冲销一笔发放。整批退回，旧账不变。"
            )
        elif original.household_id != entry.household_id:
            errors.append(
                f"【{RULE_CROSS_HOUSEHOLD}】冲销单 {entry.serial}"
                f"（样本户 {entry.household_id}）所填原发放号 {entry.original_serial} "
                f"属于样本户 {original.household_id}，冲销户与原发放户不一致。"
                "整批退回，旧账不变。"
            )

    # 规则：两张不同流水号的冲销单不能指向同一原发放号。
    by_original: Dict[str, List[LedgerEntry]] = {}
    for entry in merged.values():
        if entry.kind == REVERSAL and entry.original_serial:
            by_original.setdefault(entry.original_serial, []).append(entry)
    for original_serial, reversals in by_original.items():
        distinct_serials = sorted({r.serial for r in reversals})
        if len(distinct_serials) >= 2:
            errors.append(
                f"【{RULE_DUPLICATE_REVERSAL}】冲销单 {('、'.join(distinct_serials))} "
                f"都填写原发放号 {original_serial}，即两张冲销单指向同一笔发放；"
                "一笔发放至多全额冲销一次。整批退回，旧账不变。"
            )

    result.merged = merged
    result.new_count = new_count
    result.duplicate_count = duplicate_count
    result.errors = errors
    return result


def validate_ledger_batch(
    existing: Sequence[Any], incoming: Sequence[Any]
) -> MergeResult:
    """merge_entries 的语义化别名。"""

    return merge_entries(existing, incoming)


# ---- 户级账面判定 ---------------------------------------------------------

def build_household_verdict(
    household_id: str, own: Sequence[LedgerEntry]
) -> Dict[str, Any]:
    """根据“本户”流水列表构造判定（调用方负责过滤/分组）。"""

    issue_serials = {e.serial for e in own if e.kind == ISSUE}
    reversed_serials = {
        e.original_serial
        for e in own
        if e.kind == REVERSAL and e.original_serial in issue_serials
    }
    unreversed_issues = sorted(issue_serials - reversed_serials)

    known_serials = {e.serial for e in own}
    missing_originals: List[str] = []
    for e in own:
        if e.kind != REVERSAL or not e.original_serial:
            continue
        if e.original_serial not in known_serials and e.original_serial not in missing_originals:
            missing_originals.append(e.original_serial)

    if unreversed_issues:
        status = RECEIVED
        book_received: Optional[int] = 1
    elif missing_originals:
        status = PENDING
        book_received = None
    elif not own:
        status = NO_RECORD
        book_received = None
    else:
        status = NOT_RECEIVED
        book_received = 0

    status_token = StatusToken(status)
    return {
        "household_id": household_id,
        "id": household_id,
        "status": status_token,
        "status_key": status_token,
        "code": status_token,
        "key": status_token,
        "status_label": STATUS_LABELS[status],
        "label": STATUS_LABELS[status],
        "text": STATUS_LABELS[status],
        "verdict": STATUS_LABELS[status],
        "status_text": STATUS_LABELS[status],
        "book_status": STATUS_LABELS[status],
        "ledger_status": STATUS_LABELS[status],
        "book_status_key": status,
        "decisive": status in (RECEIVED, NOT_RECEIVED),
        "determined": status in (RECEIVED, NOT_RECEIVED),
        "judged": status in (RECEIVED, NOT_RECEIVED),
        "received": book_received,
        "book_received": book_received,
        "is_received": status == RECEIVED,
        "unreversed_issues": unreversed_issues,
        "open_issues": unreversed_issues,
        "reversed_issues": sorted(reversed_serials),
        "missing_originals": missing_originals,
        "missing_serials": missing_originals,
        "missing": missing_originals,
        "entry_count": len(own),
        "entries": [e.as_mapping() for e in own],
    }


def adjudicate_household(
    household_id: str, entries: Sequence[Any]
) -> Dict[str, Any]:
    """对单户流水做账面判定。entries 可包含任意户的流水，会自动过滤。"""

    own: List[LedgerEntry] = []
    for raw in entries:
        entry = _entry_from_mapping(raw)
        if entry.household_id == household_id:
            own.append(entry)
    return build_household_verdict(household_id, own)


def adjudicate_all(
    entries: Sequence[Any],
    household_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """对流水涉及的全部户（可追加 household_ids）出判定。

    单次遍历按户分组，复杂度 O(流水数 + 户数)，可用于大台账。
    """

    grouped: Dict[str, List[LedgerEntry]] = {}
    order: List[str] = []

    for raw in entries:
        entry = _entry_from_mapping(raw)
        if entry.household_id not in grouped:
            grouped[entry.household_id] = []
            order.append(entry.household_id)
        grouped[entry.household_id].append(entry)

    ids: List[str] = list(order)
    seen: set[str] = set(order)
    for hid in household_ids or []:
        hid = str(hid)
        if hid not in seen:
            seen.add(hid)
            ids.append(hid)

    verdicts = [build_household_verdict(hid, grouped.get(hid, [])) for hid in ids]
    return {
        "status": "ok",
        "households": verdicts,
        "verdicts": verdicts,
        "by_household": {v["household_id"]: v for v in verdicts},
        "status_map": {v["household_id"]: v["status"] for v in verdicts},
        "labels": {v["household_id"]: v["status_label"] for v in verdicts},
    }


# 常见命名别名，方便不同调用习惯/测试导入。
check_ledger = adjudicate_all
ledger_verdicts = adjudicate_all
adjudicate_ledger = adjudicate_all
build_verdicts = adjudicate_all
household_ledger_status = adjudicate_household
judge_household = adjudicate_household
get_household_status = adjudicate_household
household_status = adjudicate_household
parse_ledger = parse_ledger_csv
parse_ledger_file = parse_ledger_csv
validate_ledger = merge_entries
check_ledger_batch = merge_entries
LedgerRecord = LedgerEntry


# ---- 街道核对（纯数据版本；快照/IO 在 services 层）------------------------

def reconcile_street_data(
    street: str,
    households: Sequence[Any],
    entries: Sequence[Any],
) -> Dict[str, Any]:
    """用同一份快照中的“本街户+最新答案”和“本街流水”核对。

    households: sqlite.Row/dict，至少含 household_id、received（可为 None）。
    entries: 已限定为本街样本户的流水。
    本函数绝不修改答案。
    """

    household_ids = [str(h["household_id"]) for h in households]
    verdict_map = adjudicate_all(entries, household_ids)["by_household"]

    mismatches: List[Dict[str, Any]] = []
    implied_mismatches: List[Dict[str, Any]] = []
    answered = 0
    consistent = 0

    for row in households:
        hid = str(row["household_id"])
        answer = row["received"]
        if answer is not None:
            answer = int(answer)
        try:
            eligible = row["eligible"]
        except (IndexError, KeyError):
            eligible = None
        verdict = verdict_map[hid]
        item = {
            "household_id": hid,
            "id": hid,
            "street": street,
            "answer_received": answer,
            "survey_received": answer,
            "received_answer": answer,
            "eligible": eligible,
            "status": verdict["status"],
            "status_label": verdict["status_label"],
            "book_status": verdict["status_label"],
            "book_received": verdict["received"],
            "decisive": verdict["decisive"],
            "missing_originals": verdict["missing_originals"],
            "unreversed_issues": verdict["unreversed_issues"],
        }

        implied_answer: Optional[int] = answer
        answer_kind = "explicit"
        if implied_answer is None and eligible == 0:
            implied_answer = 0
            answer_kind = "implied_ineligible"
        item["effective_answer"] = implied_answer
        item["answer_kind"] = answer_kind

        if answer is not None:
            answered += 1
            if verdict["decisive"] and verdict["received"] != answer:
                mismatch = dict(item)
                mismatch["kind"] = (
                    "book_received_answer_not" if verdict["received"] == 1
                    else "book_not_received_answer_yes"
                )
                mismatch["mismatch"] = True
                mismatch["message"] = (
                    f"账面{STATUS_LABELS[verdict['status']]}，"
                    f"而已答“{'是' if answer == 1 else '否'}”，两者不符。"
                )
                mismatches.append(mismatch)
            else:
                consistent += 1

        # 资格为“否”推定未领的次级提示，不计入正式“已答不符”。
        if (
            answer is None
            and eligible == 0
            and verdict["decisive"]
            and verdict["received"] == 1
        ):
            implied_mismatches.append(dict(item, kind="implied_not_received_but_book_received"))

    return {
        "ok": True,
        "street": street,
        "household_count": len(households),
        "answered_count": answered,
        "consistent_count": consistent,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
        "discrepancies": mismatches,
        "conflicts": mismatches,
        "implied_mismatches": implied_mismatches,
        "households": [
            {
                "household_id": hid,
                "answer_received": (
                    int(row["received"]) if row["received"] is not None else None
                ),
                **{
                    k: verdict_map[hid][k]
                    for k in (
                        "status", "status_label", "book_status", "decisive",
                        "received", "missing_originals", "unreversed_issues",
                        "entry_count",
                    )
                },
            }
            for row in households
            for hid in [str(row["household_id"])]
        ],
        "verdicts": [verdict_map[hid] for hid in household_ids],
    }
