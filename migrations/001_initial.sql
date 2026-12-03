-- 001_initial.sql: Relational schema for Tally XML ingestion with atomic content-hash idempotency.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS imports (
    id TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL UNIQUE,
    document_type TEXT NOT NULL CHECK (document_type IN ('voucherExport', 'tallyResponse')),
    status TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
    detected_encoding TEXT NOT NULL,
    original_filename TEXT,
    byte_size INTEGER NOT NULL,
    voucher_count INTEGER NOT NULL DEFAULT 0,
    ledger_entry_count INTEGER NOT NULL DEFAULT 0,
    inventory_entry_count INTEGER NOT NULL DEFAULT 0,
    warning_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_uploads (
    import_id TEXT PRIMARY KEY REFERENCES imports(id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL UNIQUE,
    raw_bytes BLOB NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tally_responses (
    import_id TEXT PRIMARY KEY REFERENCES imports(id) ON DELETE CASCADE,
    business_status TEXT NOT NULL CHECK (business_status IN ('succeeded', 'failed')),
    created_count TEXT,
    altered_count TEXT,
    deleted_count TEXT,
    ignored_count TEXT,
    errors_count TEXT,
    line_error TEXT
);

CREATE TABLE IF NOT EXISTS import_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id TEXT NOT NULL REFERENCES imports(id) ON DELETE CASCADE,
    severity TEXT NOT NULL CHECK (severity IN ('warning', 'error')),
    code TEXT NOT NULL,
    message TEXT NOT NULL,
    path TEXT,
    voucher_index INTEGER,
    position INTEGER NOT NULL,
    UNIQUE (import_id, position)
);

CREATE TABLE IF NOT EXISTS unknown_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id TEXT NOT NULL REFERENCES imports(id) ON DELETE CASCADE,
    voucher_index INTEGER,
    node_path TEXT NOT NULL,
    tag_name TEXT NOT NULL,
    position INTEGER NOT NULL,
    UNIQUE (import_id, position)
);

CREATE TABLE IF NOT EXISTS vouchers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id TEXT NOT NULL REFERENCES imports(id) ON DELETE CASCADE,
    voucher_index INTEGER NOT NULL,
    attr_vchtype TEXT,
    attr_action TEXT,
    date TEXT,
    voucher_type TEXT,
    voucher_number TEXT,
    party_ledger_name TEXT,
    narration TEXT,
    UNIQUE (import_id, voucher_index)
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id INTEGER NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    source_tag TEXT NOT NULL CHECK (source_tag IN ('ALLLEDGERENTRIES.LIST', 'LEDGERENTRIES.LIST')),
    ledger_name TEXT,
    is_deemed_positive TEXT,
    amount TEXT,
    UNIQUE (voucher_id, position)
);

CREATE TABLE IF NOT EXISTS bill_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_entry_id INTEGER NOT NULL REFERENCES ledger_entries(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    name TEXT,
    bill_type TEXT,
    amount TEXT,
    UNIQUE (ledger_entry_id, position)
);

CREATE TABLE IF NOT EXISTS bank_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_entry_id INTEGER NOT NULL REFERENCES ledger_entries(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    date TEXT,
    name TEXT,
    transaction_type TEXT,
    amount TEXT,
    UNIQUE (ledger_entry_id, position)
);

CREATE TABLE IF NOT EXISTS inventory_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id INTEGER NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    source_tag TEXT NOT NULL CHECK (source_tag IN ('ALLINVENTORYENTRIES.LIST')),
    stock_item_name TEXT,
    is_deemed_positive TEXT,
    actual_qty TEXT,
    billed_qty TEXT,
    rate TEXT,
    amount TEXT,
    UNIQUE (voucher_id, position)
);

CREATE TABLE IF NOT EXISTS batch_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inventory_entry_id INTEGER NOT NULL REFERENCES inventory_entries(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    godown_name TEXT,
    batch_name TEXT,
    actual_qty TEXT,
    billed_qty TEXT,
    amount TEXT,
    UNIQUE (inventory_entry_id, position)
);

CREATE TABLE IF NOT EXISTS accounting_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inventory_entry_id INTEGER NOT NULL REFERENCES inventory_entries(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    ledger_name TEXT,
    is_deemed_positive TEXT,
    amount TEXT,
    UNIQUE (inventory_entry_id, position)
);

CREATE TABLE IF NOT EXISTS rate_details (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_entry_id INTEGER REFERENCES ledger_entries(id) ON DELETE CASCADE,
    inventory_entry_id INTEGER REFERENCES inventory_entries(id) ON DELETE CASCADE,
    accounting_allocation_id INTEGER REFERENCES accounting_allocations(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    duty_head TEXT,
    rate TEXT,
    CHECK (
        (CASE WHEN ledger_entry_id IS NOT NULL THEN 1 ELSE 0 END) +
        (CASE WHEN inventory_entry_id IS NOT NULL THEN 1 ELSE 0 END) +
        (CASE WHEN accounting_allocation_id IS NOT NULL THEN 1 ELSE 0 END) = 1
    )
);

CREATE INDEX IF NOT EXISTS idx_vouchers_import ON vouchers(import_id, voucher_index);
CREATE INDEX IF NOT EXISTS idx_ledger_entries_voucher ON ledger_entries(voucher_id, position);
CREATE INDEX IF NOT EXISTS idx_bill_alloc_ledger ON bill_allocations(ledger_entry_id, position);
CREATE INDEX IF NOT EXISTS idx_bank_alloc_ledger ON bank_allocations(ledger_entry_id, position);
CREATE INDEX IF NOT EXISTS idx_inventory_entries_voucher ON inventory_entries(voucher_id, position);
CREATE INDEX IF NOT EXISTS idx_batch_alloc_inv ON batch_allocations(inventory_entry_id, position);
CREATE INDEX IF NOT EXISTS idx_acct_alloc_inv ON accounting_allocations(inventory_entry_id, position);
CREATE INDEX IF NOT EXISTS idx_rate_details_ledger ON rate_details(ledger_entry_id, position);
CREATE INDEX IF NOT EXISTS idx_rate_details_inv ON rate_details(inventory_entry_id, position);
CREATE INDEX IF NOT EXISTS idx_rate_details_acct ON rate_details(accounting_allocation_id, position);
CREATE INDEX IF NOT EXISTS idx_import_issues_import ON import_issues(import_id, position);
CREATE INDEX IF NOT EXISTS idx_unknown_nodes_import ON unknown_nodes(import_id, position);
