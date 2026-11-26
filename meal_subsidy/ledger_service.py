"""Compatibility shim: ledger use-cases live in :mod:`meal_subsidy.services`.

Some callers/tests naturally import ``meal_subsidy.ledger_service``; re-export
the public ledger surface here.
"""

from __future__ import annotations

from .ledger import (  # noqa: F401
    ISSUE,
    NO_RECORD,
    NOT_RECEIVED,
    PENDING,
    RECEIVED,
    REVERSAL,
    STATUS_LABELS,
    LedgerEntry,
    adjudicate_all,
    adjudicate_household,
    check_ledger,
    merge_entries,
    parse_ledger_csv,
    parse_ledger_payload,
    reconcile_street_data,
)
from .services import (  # noqa: F401
    import_ledger,
    import_ledger_csv,
    ledger_state,
    reconcile_street,
)

__all__ = [
    "ISSUE",
    "REVERSAL",
    "RECEIVED",
    "NOT_RECEIVED",
    "PENDING",
    "NO_RECORD",
    "STATUS_LABELS",
    "LedgerEntry",
    "adjudicate_all",
    "adjudicate_household",
    "check_ledger",
    "merge_entries",
    "parse_ledger_csv",
    "parse_ledger_payload",
    "reconcile_street_data",
    "import_ledger",
    "import_ledger_csv",
    "ledger_state",
    "reconcile_street",
]
