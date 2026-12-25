-- Mini exchange ledger: append-only double-entry book.
-- Invariants enforced here, not in application hope:
--   * entry rows can never be updated or deleted (triggers).
--   * one idempotency key => at most one journal (UNIQUE index).
--   * entry.seq is globally increasing and unique (replay order).

CREATE TABLE IF NOT EXISTS account (
  id        TEXT PRIMARY KEY,
  user_id   TEXT,
  currency  TEXT NOT NULL,
  type      TEXT NOT NULL CHECK (type IN ('user','fee','hot_wallet','cold_wallet','insurance')),
  created_at TEXT NOT NULL,
  UNIQUE (user_id, currency, type)
);

CREATE TABLE IF NOT EXISTS journal (
  id         TEXT PRIMARY KEY,
  biz_type   TEXT NOT NULL,
  biz_id     TEXT NOT NULL,
  idem_key   TEXT NOT NULL,
  status     TEXT NOT NULL DEFAULT 'sealed',
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS journal_idem ON journal (idem_key);

CREATE TABLE IF NOT EXISTS entry (
  id         TEXT PRIMARY KEY,
  journal_id TEXT NOT NULL REFERENCES journal(id),
  account_id TEXT NOT NULL REFERENCES account(id),
  direction  TEXT NOT NULL CHECK (direction IN ('D','C')),
  amount     INTEGER NOT NULL CHECK (amount > 0),
  currency   TEXT NOT NULL,
  seq        INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS entry_seq ON entry (seq);
CREATE INDEX IF NOT EXISTS entry_account ON entry (account_id);
CREATE INDEX IF NOT EXISTS entry_journal ON entry (journal_id);

CREATE TRIGGER IF NOT EXISTS entry_no_update BEFORE UPDATE ON entry
BEGIN SELECT RAISE(ABORT, 'entry is append-only: post a reversal instead'); END;

CREATE TRIGGER IF NOT EXISTS entry_no_delete BEFORE DELETE ON entry
BEGIN SELECT RAISE(ABORT, 'entry is append-only: post a reversal instead'); END;

CREATE TRIGGER IF NOT EXISTS journal_no_delete BEFORE DELETE ON journal
BEGIN SELECT RAISE(ABORT, 'journal is append-only: post a reversal instead'); END;

CREATE TABLE IF NOT EXISTS hold (
  id         TEXT PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES account(id),
  amount     INTEGER NOT NULL CHECK (amount > 0),
  currency   TEXT NOT NULL,
  biz_id     TEXT NOT NULL,
  state      TEXT NOT NULL CHECK (state IN ('held','released','captured')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS hold_account ON hold (account_id, state);

CREATE TABLE IF NOT EXISTS balance_view (
  account_id TEXT PRIMARY KEY REFERENCES account(id),
  net        INTEGER NOT NULL,
  frozen     INTEGER NOT NULL,
  available  INTEGER NOT NULL,
  version    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS "order" (
  id        TEXT PRIMARY KEY,
  user_id   TEXT NOT NULL,
  symbol    TEXT NOT NULL,
  side      TEXT NOT NULL CHECK (side IN ('buy','sell')),
  price     INTEGER NOT NULL,
  qty       INTEGER NOT NULL,
  filled    INTEGER NOT NULL DEFAULT 0,
  state     TEXT NOT NULL CHECK (state IN ('open','partial','filled','cancelled')),
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trade (
  id          TEXT PRIMARY KEY,
  symbol      TEXT NOT NULL,
  buy_order   TEXT NOT NULL,
  sell_order  TEXT NOT NULL,
  buyer_id    TEXT NOT NULL,
  seller_id   TEXT NOT NULL,
  price       INTEGER NOT NULL,
  qty         INTEGER NOT NULL,
  fee_atomic  INTEGER NOT NULL,
  journal_id  TEXT,
  ts          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chain_tx (
  id             TEXT PRIMARY KEY,
  tx_hash        TEXT NOT NULL,
  direction      TEXT NOT NULL CHECK (direction IN ('deposit','withdrawal')),
  user_id        TEXT,
  from_addr      TEXT NOT NULL,
  to_addr        TEXT NOT NULL,
  currency       TEXT NOT NULL,
  amount         INTEGER NOT NULL,
  confirmations  INTEGER NOT NULL DEFAULT 0,
  status         TEXT NOT NULL CHECK (status IN ('pending','confirmed','failed','reorged')),
  block_height   INTEGER,
  reorged        INTEGER NOT NULL DEFAULT 0,
  credited_journal_id TEXT,
  ref_id         TEXT,
  block_hash     TEXT,
  provider       TEXT
);
-- what each provider said the chain looked like, kept forever: a same-height
-- reorg is only visible by comparing this against what the provider says now
CREATE TABLE IF NOT EXISTS block_seen (
  height     INTEGER NOT NULL,
  block_hash TEXT NOT NULL,
  provider   TEXT NOT NULL,
  seen_at    TEXT NOT NULL,
  PRIMARY KEY (height, block_hash, provider)
);
CREATE INDEX IF NOT EXISTS chain_tx_hash ON chain_tx (tx_hash);

CREATE TABLE IF NOT EXISTS withdrawal (
  id         TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL,
  currency   TEXT NOT NULL,
  amount     INTEGER NOT NULL,
  addr       TEXT NOT NULL,
  state      TEXT NOT NULL,
  tx_hash    TEXT,
  retries    INTEGER NOT NULL DEFAULT 0,
  idem_key   TEXT NOT NULL,
  created_at TEXT NOT NULL,
  history    TEXT NOT NULL DEFAULT '[]'
);
CREATE UNIQUE INDEX IF NOT EXISTS withdrawal_idem ON withdrawal (idem_key);

CREATE TABLE IF NOT EXISTS config_version (
  id             TEXT PRIMARY KEY,
  name           TEXT NOT NULL,
  version        INTEGER NOT NULL,
  value          TEXT NOT NULL,
  effective_from TEXT NOT NULL,
  UNIQUE (name, version)
);

CREATE TABLE IF NOT EXISTS diff_ticket (
  id            TEXT PRIMARY KEY,
  level         INTEGER NOT NULL,
  kind          TEXT NOT NULL,
  internal_ref  TEXT,
  external_ref  TEXT,
  amount_delta  INTEGER NOT NULL DEFAULT 0,
  currency      TEXT,
  state         TEXT NOT NULL CHECK (state IN ('open','approved','ignored','auto_resolved')),
  root_cause    TEXT,
  fix_journal_id TEXT,
  reviewer      TEXT,
  detail        TEXT,
  opened_at     TEXT NOT NULL,
  closed_at     TEXT
);

CREATE TABLE IF NOT EXISTS recon_run (
  id            TEXT PRIMARY KEY,
  level         INTEGER NOT NULL,
  as_of         TEXT NOT NULL,
  watermark_seq INTEGER NOT NULL,
  result_hash   TEXT NOT NULL,
  counts        TEXT NOT NULL,
  created_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS recon_run_key ON recon_run (level, as_of, watermark_seq);

CREATE TABLE IF NOT EXISTS audit_log (
  seq            INTEGER PRIMARY KEY AUTOINCREMENT,
  actor          TEXT NOT NULL,
  action         TEXT NOT NULL,
  target         TEXT NOT NULL,
  payload_digest TEXT NOT NULL,
  prev_hash      TEXT NOT NULL,
  hash           TEXT NOT NULL,
  ts             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_checkpoint (
  id             TEXT PRIMARY KEY,
  investigation_id TEXT NOT NULL,
  step_no        INTEGER NOT NULL,
  state          TEXT NOT NULL,
  version        INTEGER NOT NULL,
  created_at     TEXT NOT NULL
);
