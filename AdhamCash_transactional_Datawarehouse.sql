-- ============================================================
-- Egyptian e-wallet platform — PostgreSQL starter schema
-- Option B: phone_number is stored directly in wallets.
-- ============================================================

BEGIN;

-- 1. Shared identity table: customers and merchants
CREATE TABLE users (
    user_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_type       TEXT NOT NULL
                    CHECK (user_type IN ('customer', 'merchant')),
    full_name       TEXT NOT NULL,
    email           TEXT,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'suspended', 'closed')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 2. Merchant-specific data
CREATE TABLE merchant_profiles (
    user_id             BIGINT PRIMARY KEY REFERENCES users(user_id),
    legal_business_name TEXT NOT NULL,
    merchant_category   TEXT,
    registration_number TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 3. Wallets: each wallet belongs to a user and has a unique phone number.
-- Store phone numbers in a consistent normalized format (preferably E.164).
CREATE TABLE wallets (
    wallet_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id         BIGINT NOT NULL REFERENCES users(user_id),
    phone_number    VARCHAR(16) NOT NULL UNIQUE,
    balance         NUMERIC(19, 2) NOT NULL DEFAULT 0
                    CHECK (balance >= 0),
    currency_code   CHAR(3) NOT NULL DEFAULT 'EGP',
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'frozen', 'closed')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_wallets_user_id
    ON wallets(user_id);

-- 4. Business transaction record
CREATE TABLE transactions (
    transaction_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    idempotency_key          UUID NOT NULL UNIQUE,
    transaction_type         TEXT NOT NULL
                             CHECK (transaction_type IN (
                                 'wallet_transfer',
                                 'merchant_payment',
                                 'cash_in',
                                 'cash_out',
                                 'refund',
                                 'reversal'
                             )),
    source_wallet_id         BIGINT REFERENCES wallets(wallet_id),
    destination_wallet_id    BIGINT REFERENCES wallets(wallet_id),
    amount                   NUMERIC(19, 2) NOT NULL CHECK (amount > 0),
    currency_code            CHAR(3) NOT NULL DEFAULT 'EGP',
    status                   TEXT NOT NULL DEFAULT 'initiated'
                             CHECK (status IN (
                                 'initiated', 'processing', 'succeeded', 'failed'
                             )),
    failure_reason           TEXT,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at             TIMESTAMPTZ,

    CONSTRAINT ck_different_transfer_wallets
        CHECK (
            source_wallet_id IS NULL
            OR destination_wallet_id IS NULL
            OR source_wallet_id <> destination_wallet_id
        ),
    CONSTRAINT ck_failure_reason_consistency
        CHECK (
            (status = 'failed' AND failure_reason IS NOT NULL)
            OR
            (status <> 'failed' AND failure_reason IS NULL)
        ),
    CONSTRAINT ck_completed_at_consistency
        CHECK (
            (status IN ('succeeded', 'failed') AND completed_at IS NOT NULL)
            OR
            (status IN ('initiated', 'processing') AND completed_at IS NULL)
        )
);

CREATE INDEX idx_transactions_source_created
    ON transactions(source_wallet_id, created_at DESC);

CREATE INDEX idx_transactions_destination_created
    ON transactions(destination_wallet_id, created_at DESC);

CREATE INDEX idx_transactions_status_created
    ON transactions(status, created_at);

-- 5. Ledger accounts: one wallet-liability account per wallet in v1
CREATE TABLE ledger_accounts (
    ledger_account_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    wallet_id         BIGINT NOT NULL UNIQUE REFERENCES wallets(wallet_id),
    account_type      TEXT NOT NULL DEFAULT 'wallet_liability'
                      CHECK (account_type = 'wallet_liability'),
    currency_code     CHAR(3) NOT NULL DEFAULT 'EGP',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 6. One journal per transaction in this starter design
CREATE TABLE ledger_journals (
    journal_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transaction_id   BIGINT NOT NULL UNIQUE REFERENCES transactions(transaction_id),
    currency_code    CHAR(3) NOT NULL DEFAULT 'EGP',
    posted_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 7. Individual debit/credit entries
CREATE TABLE ledger_entries (
    entry_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    journal_id        BIGINT NOT NULL REFERENCES ledger_journals(journal_id),
    ledger_account_id BIGINT NOT NULL REFERENCES ledger_accounts(ledger_account_id),
    entry_side        TEXT NOT NULL CHECK (entry_side IN ('debit', 'credit')),
    amount            NUMERIC(19, 2) NOT NULL CHECK (amount > 0),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_ledger_entries_journal
    ON ledger_entries(journal_id);

CREATE INDEX idx_ledger_entries_account_created
    ON ledger_entries(ledger_account_id, created_at DESC);

-- 8. Enforce permitted transaction status transitions.
CREATE FUNCTION enforce_transaction_status_transition()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.status = OLD.status THEN
        RETURN NEW;
    END IF;

    IF OLD.status = 'initiated'
       AND NEW.status IN ('processing', 'failed') THEN
        RETURN NEW;
    ELSIF OLD.status = 'processing'
       AND NEW.status IN ('succeeded', 'failed') THEN
        RETURN NEW;
    ELSE
        RAISE EXCEPTION 'Invalid transaction status transition: % -> %',
            OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
END;
$$;

CREATE TRIGGER trg_transaction_status_transition
BEFORE UPDATE OF status ON transactions
FOR EACH ROW
EXECUTE FUNCTION enforce_transaction_status_transition();

COMMIT;

-- ============================================================
-- Important implementation notes:
-- 1. A user may have multiple wallets; each wallet phone_number is unique.
-- 2. This version does not store phone verification or phone-number history.
-- 3. A controlled posting procedure/service transaction must ensure each
--    posted journal balances (sum debits = sum credits).
-- 4. Validate transaction/wallet/account/journal currency consistency
--    before posting; ordinary FKs do not enforce cross-table currency equality.
-- 5. Add business-rule enforcement so merchant_profiles only references
--    users with user_type = 'merchant'.
-- 6. The transaction transition trigger enforces status transitions only;
--    it does not implement wallet transfer or ledger posting.
-- 7. This is a starter schema, not a complete production payment system.
