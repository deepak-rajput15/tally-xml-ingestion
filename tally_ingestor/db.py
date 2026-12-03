"""SQLite persistence, migration runner, and atomic content-hash idempotency."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional, Tuple
import uuid

from tally_ingestor.encoding import IssueRecord
from tally_ingestor.errors import NotFoundError
from tally_ingestor.xml_parser import ParsedTallyDocument


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TallyRepository:
    """Thread-safe SQLite repository with atomic content-hash deduplication."""

    def __init__(self, db_path: str, migrations_dir: Path) -> None:
        self.db_path = db_path
        self.migrations_dir = migrations_dir

    def _connect(self) -> sqlite3.Connection:
        db_file = Path(self.db_path)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 15000;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def migrate(self) -> List[str]:
        """Apply pending SQL migrations in deterministic filename order."""
        applied: List[str] = []
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                """
            )
            existing = {
                row["version"]
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for sql_file in sorted(self.migrations_dir.glob("*.sql")):
                version = sql_file.name
                if version in existing:
                    continue
                sql = sql_file.read_text(encoding="utf-8")
                conn.executescript(sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, _utc_now_iso()),
                )
                applied.append(version)
            return applied
        finally:
            conn.close()

    def _import_row_to_upload_response(self, row: sqlite3.Row, *, duplicate: bool) -> Dict[str, Any]:
        return {
            "importId": row["id"],
            "documentType": row["document_type"],
            "status": row["status"],
            "duplicate": duplicate,
            "summary": {
                "vouchers": row["voucher_count"],
                "ledgerEntries": row["ledger_entry_count"],
                "inventoryEntries": row["inventory_entry_count"],
                "warnings": row["warning_count"],
                "errors": row["error_count"],
            },
        }

    def persist_or_get_import(
        self,
        *,
        content_hash: str,
        original_filename: Optional[str],
        raw_bytes: bytes,
        detected_encoding: str,
        parsed: ParsedTallyDocument,
        issues: List[IssueRecord],
    ) -> Tuple[Dict[str, Any], bool]:
        """Atomically persist a new import or return the existing import for identical bytes.

        Returns (upload_response_dict, is_new).
        """
        conn = self._connect()
        try:
            # Fast read path for already-committed duplicates.
            existing = conn.execute(
                "SELECT * FROM imports WHERE content_hash = ?",
                (content_hash,),
            ).fetchone()
            if existing is not None:
                return self._import_row_to_upload_response(existing, duplicate=True), False

            voucher_count = len(parsed.vouchers)
            ledger_entry_count = sum(len(v.ledger_entries) for v in parsed.vouchers)
            inventory_entry_count = sum(len(v.inventory_entries) for v in parsed.vouchers)
            warning_count = sum(1 for i in issues if i.severity == "warning")
            error_count = sum(1 for i in issues if i.severity == "error")

            import_id = str(uuid.uuid4())
            now = _utc_now_iso()

            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing_locked = conn.execute(
                    "SELECT * FROM imports WHERE content_hash = ?",
                    (content_hash,),
                ).fetchone()
                if existing_locked is not None:
                    conn.execute("ROLLBACK;")
                    return (
                        self._import_row_to_upload_response(existing_locked, duplicate=True),
                        False,
                    )

                conn.execute(
                    """
                    INSERT INTO imports (
                        id, content_hash, document_type, status, detected_encoding,
                        original_filename, byte_size, voucher_count, ledger_entry_count,
                        inventory_entry_count, warning_count, error_count, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        import_id,
                        content_hash,
                        parsed.document_type,
                        "completed",
                        detected_encoding,
                        original_filename,
                        len(raw_bytes),
                        voucher_count,
                        ledger_entry_count,
                        inventory_entry_count,
                        warning_count,
                        error_count,
                        now,
                    ),
                )

                conn.execute(
                    """
                    INSERT INTO raw_uploads (import_id, content_hash, raw_bytes, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (import_id, content_hash, sqlite3.Binary(raw_bytes), now),
                )

                if parsed.tally_response is not None:
                    tr = parsed.tally_response
                    conn.execute(
                        """
                        INSERT INTO tally_responses (
                            import_id, business_status, created_count, altered_count,
                            deleted_count, ignored_count, errors_count, line_error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            import_id,
                            tr.business_status,
                            tr.counters.get("CREATED"),
                            tr.counters.get("ALTERED"),
                            tr.counters.get("DELETED"),
                            tr.counters.get("IGNORED"),
                            tr.counters.get("ERRORS"),
                            tr.line_error,
                        ),
                    )

                for idx, issue in enumerate(issues):
                    conn.execute(
                        """
                        INSERT INTO import_issues (
                            import_id, severity, code, message, path, voucher_index, position
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            import_id,
                            issue.severity,
                            issue.code,
                            issue.message,
                            issue.path,
                            issue.voucher_index,
                            idx,
                        ),
                    )

                for idx, node in enumerate(parsed.unknown_nodes):
                    conn.execute(
                        """
                        INSERT INTO unknown_nodes (
                            import_id, voucher_index, node_path, tag_name, position
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            import_id,
                            node.voucher_index,
                            node.node_path,
                            node.tag_name,
                            idx,
                        ),
                    )

                for voucher in parsed.vouchers:
                    cur = conn.execute(
                        """
                        INSERT INTO vouchers (
                            import_id, voucher_index, attr_vchtype, attr_action,
                            date, voucher_type, voucher_number, party_ledger_name, narration
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            import_id,
                            voucher.voucher_index,
                            voucher.attr_vchtype,
                            voucher.attr_action,
                            voucher.date,
                            voucher.voucher_type,
                            voucher.voucher_number,
                            voucher.party_ledger_name,
                            voucher.narration,
                        ),
                    )
                    voucher_id = cur.lastrowid

                    for le in voucher.ledger_entries:
                        le_cur = conn.execute(
                            """
                            INSERT INTO ledger_entries (
                                voucher_id, position, source_tag, ledger_name,
                                is_deemed_positive, amount
                            ) VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                voucher_id,
                                le.position,
                                le.source_tag,
                                le.ledger_name,
                                le.is_deemed_positive,
                                le.amount,
                            ),
                        )
                        le_id = le_cur.lastrowid

                        for bill in le.bill_allocations:
                            conn.execute(
                                """
                                INSERT INTO bill_allocations (
                                    ledger_entry_id, position, name, bill_type, amount
                                ) VALUES (?, ?, ?, ?, ?)
                                """,
                                (le_id, bill.position, bill.name, bill.bill_type, bill.amount),
                            )

                        for bank in le.bank_allocations:
                            conn.execute(
                                """
                                INSERT INTO bank_allocations (
                                    ledger_entry_id, position, date, name, transaction_type, amount
                                ) VALUES (?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    le_id,
                                    bank.position,
                                    bank.date,
                                    bank.name,
                                    bank.transaction_type,
                                    bank.amount,
                                ),
                            )

                        for rate in le.rate_details:
                            conn.execute(
                                """
                                INSERT INTO rate_details (
                                    ledger_entry_id, position, duty_head, rate
                                ) VALUES (?, ?, ?, ?)
                                """,
                                (le_id, rate.position, rate.duty_head, rate.rate),
                            )

                    for inv in voucher.inventory_entries:
                        inv_cur = conn.execute(
                            """
                            INSERT INTO inventory_entries (
                                voucher_id, position, source_tag, stock_item_name,
                                is_deemed_positive, actual_qty, billed_qty, rate, amount
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                voucher_id,
                                inv.position,
                                inv.source_tag,
                                inv.stock_item_name,
                                inv.is_deemed_positive,
                                inv.actual_qty,
                                inv.billed_qty,
                                inv.rate,
                                inv.amount,
                            ),
                        )
                        inv_id = inv_cur.lastrowid

                        for batch in inv.batch_allocations:
                            conn.execute(
                                """
                                INSERT INTO batch_allocations (
                                    inventory_entry_id, position, godown_name, batch_name,
                                    actual_qty, billed_qty, amount
                                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    inv_id,
                                    batch.position,
                                    batch.godown_name,
                                    batch.batch_name,
                                    batch.actual_qty,
                                    batch.billed_qty,
                                    batch.amount,
                                ),
                            )

                        for acct in inv.accounting_allocations:
                            acct_cur = conn.execute(
                                """
                                INSERT INTO accounting_allocations (
                                    inventory_entry_id, position, ledger_name,
                                    is_deemed_positive, amount
                                ) VALUES (?, ?, ?, ?, ?)
                                """,
                                (
                                    inv_id,
                                    acct.position,
                                    acct.ledger_name,
                                    acct.is_deemed_positive,
                                    acct.amount,
                                ),
                            )
                            acct_id = acct_cur.lastrowid

                            for rate in acct.rate_details:
                                conn.execute(
                                    """
                                    INSERT INTO rate_details (
                                        accounting_allocation_id, position, duty_head, rate
                                    ) VALUES (?, ?, ?, ?)
                                    """,
                                    (acct_id, rate.position, rate.duty_head, rate.rate),
                                )

                        for rate in inv.rate_details:
                            conn.execute(
                                """
                                INSERT INTO rate_details (
                                    inventory_entry_id, position, duty_head, rate
                                ) VALUES (?, ?, ?, ?)
                                """,
                                (inv_id, rate.position, rate.duty_head, rate.rate),
                            )

                conn.execute("COMMIT;")
                created = conn.execute(
                    "SELECT * FROM imports WHERE id = ?",
                    (import_id,),
                ).fetchone()
                return self._import_row_to_upload_response(created, duplicate=False), True

            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK;")
                winner = conn.execute(
                    "SELECT * FROM imports WHERE content_hash = ?",
                    (content_hash,),
                ).fetchone()
                if winner is None:
                    raise
                return self._import_row_to_upload_response(winner, duplicate=True), False
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    def get_import_details(self, import_id: str) -> Dict[str, Any]:
        """Fetch metadata, summary, warnings/errors, and optional tallyResponse details."""
        conn = self._connect()
        try:
            imp = conn.execute(
                "SELECT * FROM imports WHERE id = ?",
                (import_id,),
            ).fetchone()
            if imp is None:
                raise NotFoundError(f"Import '{import_id}' was not found", code="import_not_found")

            issue_rows = conn.execute(
                """
                SELECT severity, code, message, path, voucher_index
                FROM import_issues
                WHERE import_id = ?
                ORDER BY position ASC
                """,
                (import_id,),
            ).fetchall()

            warnings: List[Dict[str, Any]] = []
            errors: List[Dict[str, Any]] = []
            for row in issue_rows:
                item: Dict[str, Any] = {
                    "code": row["code"],
                    "message": row["message"],
                }
                if row["path"] is not None:
                    item["path"] = row["path"]
                if row["voucher_index"] is not None:
                    item["voucherIndex"] = row["voucher_index"]
                if row["severity"] == "warning":
                    warnings.append(item)
                else:
                    errors.append(item)

            payload: Dict[str, Any] = {
                "importId": imp["id"],
                "documentType": imp["document_type"],
                "status": imp["status"],
                "contentHash": imp["content_hash"],
                "detectedEncoding": imp["detected_encoding"],
                "summary": {
                    "vouchers": imp["voucher_count"],
                    "ledgerEntries": imp["ledger_entry_count"],
                    "inventoryEntries": imp["inventory_entry_count"],
                    "warnings": imp["warning_count"],
                    "errors": imp["error_count"],
                },
                "warnings": warnings,
                "errors": errors,
            }

            if imp["document_type"] == "tallyResponse":
                tr = conn.execute(
                    "SELECT * FROM tally_responses WHERE import_id = ?",
                    (import_id,),
                ).fetchone()
                if tr is not None:
                    counters: Dict[str, str] = {}
                    for col, key in (
                        ("created_count", "CREATED"),
                        ("altered_count", "ALTERED"),
                        ("deleted_count", "DELETED"),
                        ("ignored_count", "IGNORED"),
                        ("errors_count", "ERRORS"),
                    ):
                        if tr[col] is not None:
                            counters[key] = tr[col]
                    payload["tallyResponse"] = {
                        "businessStatus": tr["business_status"],
                        "counters": counters,
                        "lineError": tr["line_error"],
                    }

            return payload
        finally:
            conn.close()

    def get_import_vouchers(self, import_id: str) -> Dict[str, Any]:
        """Reconstruct normalized vouchers strictly following NORMALIZED_DATA_CONTRACT.md."""
        conn = self._connect()
        try:
            imp = conn.execute(
                "SELECT id, content_hash, document_type FROM imports WHERE id = ?",
                (import_id,),
            ).fetchone()
            if imp is None:
                raise NotFoundError(f"Import '{import_id}' was not found", code="import_not_found")

            if imp["document_type"] == "tallyResponse":
                return {"items": [], "count": 0}

            voucher_rows = conn.execute(
                """
                SELECT * FROM vouchers
                WHERE import_id = ?
                ORDER BY voucher_index ASC
                """,
                (import_id,),
            ).fetchall()

            if not voucher_rows:
                return {"items": [], "count": 0}

            issue_rows = conn.execute(
                """
                SELECT code, message, path, voucher_index
                FROM import_issues
                WHERE import_id = ? AND severity = 'warning' AND voucher_index IS NOT NULL
                ORDER BY position ASC
                """,
                (import_id,),
            ).fetchall()
            warnings_by_vidx: Dict[int, List[Dict[str, Any]]] = {}
            for w in issue_rows:
                w_item: Dict[str, Any] = {"code": w["code"], "message": w["message"]}
                if w["path"] is not None:
                    w_item["path"] = w["path"]
                warnings_by_vidx.setdefault(w["voucher_index"], []).append(w_item)

            items: List[Dict[str, Any]] = []
            for v_row in voucher_rows:
                v_id = v_row["id"]
                v_idx = v_row["voucher_index"]

                attributes: Dict[str, str] = {}
                if v_row["attr_vchtype"] is not None:
                    attributes["VCHTYPE"] = v_row["attr_vchtype"]
                if v_row["attr_action"] is not None:
                    attributes["ACTION"] = v_row["attr_action"]

                ledger_rows = conn.execute(
                    """
                    SELECT * FROM ledger_entries
                    WHERE voucher_id = ?
                    ORDER BY position ASC
                    """,
                    (v_id,),
                ).fetchall()

                ledger_entries: List[Dict[str, Any]] = []
                for le_row in ledger_rows:
                    le_id = le_row["id"]
                    bills = [
                        {
                            "name": b["name"],
                            "billType": b["bill_type"],
                            "amount": b["amount"],
                        }
                        for b in conn.execute(
                            """
                            SELECT name, bill_type, amount
                            FROM bill_allocations
                            WHERE ledger_entry_id = ?
                            ORDER BY position ASC
                            """,
                            (le_id,),
                        ).fetchall()
                    ]
                    banks = [
                        {
                            "date": b["date"],
                            "name": b["name"],
                            "transactionType": b["transaction_type"],
                            "amount": b["amount"],
                        }
                        for b in conn.execute(
                            """
                            SELECT date, name, transaction_type, amount
                            FROM bank_allocations
                            WHERE ledger_entry_id = ?
                            ORDER BY position ASC
                            """,
                            (le_id,),
                        ).fetchall()
                    ]
                    le_rates = [
                        {"dutyHead": r["duty_head"], "rate": r["rate"]}
                        for r in conn.execute(
                            """
                            SELECT duty_head, rate
                            FROM rate_details
                            WHERE ledger_entry_id = ?
                            ORDER BY position ASC
                            """,
                            (le_id,),
                        ).fetchall()
                    ]
                    ledger_entries.append(
                        {
                            "sourceTag": le_row["source_tag"],
                            "ledgerName": le_row["ledger_name"],
                            "isDeemedPositive": le_row["is_deemed_positive"],
                            "amount": le_row["amount"],
                            "billAllocations": bills,
                            "bankAllocations": banks,
                            "rateDetails": le_rates,
                        }
                    )

                inv_rows = conn.execute(
                    """
                    SELECT * FROM inventory_entries
                    WHERE voucher_id = ?
                    ORDER BY position ASC
                    """,
                    (v_id,),
                ).fetchall()

                inventory_entries: List[Dict[str, Any]] = []
                for inv_row in inv_rows:
                    inv_id = inv_row["id"]
                    batches = [
                        {
                            "godownName": b["godown_name"],
                            "batchName": b["batch_name"],
                            "actualQty": b["actual_qty"],
                            "billedQty": b["billed_qty"],
                            "amount": b["amount"],
                        }
                        for b in conn.execute(
                            """
                            SELECT godown_name, batch_name, actual_qty, billed_qty, amount
                            FROM batch_allocations
                            WHERE inventory_entry_id = ?
                            ORDER BY position ASC
                            """,
                            (inv_id,),
                        ).fetchall()
                    ]

                    acct_rows = conn.execute(
                        """
                        SELECT * FROM accounting_allocations
                        WHERE inventory_entry_id = ?
                        ORDER BY position ASC
                        """,
                        (inv_id,),
                    ).fetchall()
                    acct_allocs: List[Dict[str, Any]] = []
                    for acct_row in acct_rows:
                        acct_rates = [
                            {"dutyHead": r["duty_head"], "rate": r["rate"]}
                            for r in conn.execute(
                                """
                                SELECT duty_head, rate
                                FROM rate_details
                                WHERE accounting_allocation_id = ?
                                ORDER BY position ASC
                                """,
                                (acct_row["id"],),
                            ).fetchall()
                        ]
                        acct_allocs.append(
                            {
                                "ledgerName": acct_row["ledger_name"],
                                "isDeemedPositive": acct_row["is_deemed_positive"],
                                "amount": acct_row["amount"],
                                "rateDetails": acct_rates,
                            }
                        )

                    inv_rates = [
                        {"dutyHead": r["duty_head"], "rate": r["rate"]}
                        for r in conn.execute(
                            """
                            SELECT duty_head, rate
                            FROM rate_details
                            WHERE inventory_entry_id = ?
                            ORDER BY position ASC
                            """,
                            (inv_id,),
                        ).fetchall()
                    ]

                    inventory_entries.append(
                        {
                            "sourceTag": inv_row["source_tag"],
                            "stockItemName": inv_row["stock_item_name"],
                            "isDeemedPositive": inv_row["is_deemed_positive"],
                            "actualQty": inv_row["actual_qty"],
                            "billedQty": inv_row["billed_qty"],
                            "rate": inv_row["rate"],
                            "amount": inv_row["amount"],
                            "batchAllocations": batches,
                            "accountingAllocations": acct_allocs,
                            "rateDetails": inv_rates,
                        }
                    )

                items.append(
                    {
                        "source": {
                            "importId": imp["id"],
                            "contentHash": imp["content_hash"],
                            "voucherIndex": v_idx,
                        },
                        "attributes": attributes,
                        "date": v_row["date"],
                        "voucherType": v_row["voucher_type"],
                        "voucherNumber": v_row["voucher_number"],
                        "partyLedgerName": v_row["party_ledger_name"],
                        "narration": v_row["narration"],
                        "ledgerEntries": ledger_entries,
                        "inventoryEntries": inventory_entries,
                        "warnings": warnings_by_vidx.get(v_idx, []),
                    }
                )

            return {"items": items, "count": len(items)}
        finally:
            conn.close()
