"""
Seed the e-wallet schema with coherent data.

Insert order follows the foreign keys:
users -> merchant_profiles -> wallets -> ledger_accounts
      -> transactions -> ledger_journals -> ledger_entries

Everything runs in ONE database transaction: if anything fails, nothing is kept.
Requires psycopg2 >= 2.8 (execute_values with fetch=True).
"""
import os
import random
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg2
from psycopg2.extras import execute_values, register_uuid
from dotenv import load_dotenv
from faker import Faker

load_dotenv()
register_uuid()

dbname = os.getenv("PGDATABASE")
dbpass = os.getenv("PGPASSWORD")

# ---------------- configuration ----------------
NUM_USERS = 200
MERCHANT_RATIO = 0.15
NUM_RANDOM_TX = 1500          # on top of one guaranteed opening cash_in per customer wallet
FAIL_RATE = 0.04              # random business failures (besides insufficient funds)
POST_CASH_JOURNALS = True     # see note at the bottom of the file
SEED = None                   # set to an int for reproducible data

if SEED is not None:
    random.seed(SEED)
    Faker.seed(SEED)

fake_ar = Faker("ar-EG")      # Arabic names / company names
fake_en = Faker("en_US")      # ASCII-safe emails

NOW = datetime.now(timezone.utc)
CURRENCY = "EGP"
MERCHANT_CATEGORIES = ["grocery", "pharmacy", "restaurant", "electronics",
                       "clothing", "telecom", "transport", "utilities"]
FAIL_REASONS = ["risk_check_declined", "wallet_limit_exceeded", "network_timeout"]


def money(x):
    return Decimal(str(round(x, 2))).quantize(Decimal("0.01"))


# ---------------- load existing values (so re-runs never collide) ----------------
conn = psycopg2.connect(dbname=dbname, user="postgres", password=dbpass)
with conn.cursor() as cur:
    cur.execute("SELECT phone_number FROM wallets")
    used_phones = {r[0] for r in cur.fetchall()}
    cur.execute("SELECT email FROM users WHERE email IS NOT NULL")
    used_emails = {r[0] for r in cur.fetchall()}
conn.rollback()


def new_phone():
    # Egyptian mobile in E.164: +20 1X XXXXXXXX  (13 chars, fits VARCHAR(16))
    while True:
        p = "+20" + random.choice(["10", "11", "12", "15"]) + "".join(
            random.choices("0123456789", k=8))
        if p not in used_phones:
            used_phones.add(p)
            return p


def new_email():
    while True:
        e = fake_en.email()
        if e not in used_emails:
            used_emails.add(e)
            return e


# ---------------- 1. users, merchant profiles, wallets (in memory) ----------------
users, wallets = [], []
for _ in range(NUM_USERS):
    utype = "merchant" if random.random() < MERCHANT_RATIO else "customer"
    status = random.choices(["active", "suspended", "closed"], [85, 8, 7])[0]
    created = fake_ar.date_time_between(start_date="-180d", end_date="-2d",
                                        tzinfo=timezone.utc)
    u = {
        "type": utype, "status": status, "created_at": created,
        "name": fake_ar.name(), "email": new_email(),
        "business": fake_ar.company() if utype == "merchant" else None,
    }
    users.append(u)
    u_idx = len(users) - 1

    n_wallets = 1 if random.random() < 0.85 else 2
    for k in range(n_wallets):
        if k == 0:
            w_created = created + timedelta(minutes=random.randint(1, 360))
        else:
            w_created = min(created + timedelta(days=random.randint(1, 30)),
                            NOW - timedelta(days=1))
        # wallet status follows user status
        if status == "closed":
            w_status = "closed"
        elif status == "suspended":
            w_status = "frozen"
        else:
            w_status = "frozen" if random.random() < 0.05 else "active"
        wallets.append({
            "user_idx": u_idx, "kind": utype, "status": w_status,
            "created_at": w_created, "phone": new_phone(),
            "balance": Decimal("0.00"),
        })

# ---------------- 2. simulate transactions chronologically ----------------
active_idx = [i for i, w in enumerate(wallets) if w["status"] == "active"]
txs = []                  # transaction dicts
payments, transfers = [], []   # candidates for refunds / reversals

# one guaranteed opening cash_in per active customer wallet
events = []
for i in active_idx:
    if wallets[i]["kind"] == "customer":
        events.append((wallets[i]["created_at"] + timedelta(minutes=random.randint(2, 30)), i))

# random events: mostly spread over the whole timeline, a few in the last 2 hours
t0 = min(w["created_at"] for w in wallets)
span = (NOW - t0).total_seconds()
for _ in range(NUM_RANDOM_TX):
    if random.random() < 0.02:
        t = NOW - timedelta(seconds=random.randint(5, 7200))
    else:
        t = t0 + timedelta(seconds=random.uniform(0, span))
    events.append((t, None))
events.sort(key=lambda e: e[0])

TYPES = ["wallet_transfer", "merchant_payment", "cash_in", "cash_out", "refund", "reversal"]
WEIGHTS = [35, 35, 10, 10, 5, 5]


def capped(src, lo, hi):
    """Random amount; usually capped to the payer's balance so most txs succeed."""
    amt = money(random.uniform(lo, hi))
    if src is not None and random.random() < 0.9:
        bal = wallets[src]["balance"]
        if bal >= Decimal("1"):
            amt = min(amt, bal)
    return amt


def record(tx_type, src, dst, amount, t):
    status, reason = "succeeded", None
    if src is not None and wallets[src]["balance"] < amount:
        status, reason = "failed", "insufficient_funds"
    elif random.random() < FAIL_RATE:
        status, reason = "failed", random.choice(FAIL_REASONS)
    elif t > NOW - timedelta(hours=2):
        status = random.choice(["initiated", "processing", "succeeded"])

    completed = None
    if status in ("succeeded", "failed"):
        completed = min(t + timedelta(seconds=random.randint(1, 20)), NOW)

    tx = {
        "key": uuid.uuid4(), "type": tx_type, "src": src, "dst": dst,
        "amount": amount, "status": status, "reason": reason,
        "created_at": t, "completed_at": completed,
    }
    txs.append(tx)

    if status == "succeeded":          # only succeeded txs move money
        if src is not None:
            wallets[src]["balance"] -= amount
        if dst is not None:
            wallets[dst]["balance"] += amount
        if tx_type == "merchant_payment":
            tx["refunded"] = False
            payments.append(tx)
        elif tx_type == "wallet_transfer":
            tx["reversed"] = False
            transfers.append(tx)


for t, forced in events:
    live = [i for i in active_idx
            if wallets[i]["created_at"] + timedelta(minutes=1) <= t]
    cust = [i for i in live if wallets[i]["kind"] == "customer"]
    merch = [i for i in live if wallets[i]["kind"] == "merchant"]
    if not live:
        continue

    if forced is not None:
        record("cash_in", None, forced, money(random.uniform(200, 5000)), t)
        continue

    tx_type = random.choices(TYPES, WEIGHTS)[0]

    if tx_type == "cash_in":
        dst = random.choice(cust or live)
        record("cash_in", None, dst, money(random.uniform(100, 5000)), t)

    elif tx_type == "cash_out":
        src = random.choice(live)
        record("cash_out", src, None, capped(src, 50, 3000), t)

    elif tx_type == "wallet_transfer" and len(cust) >= 2:
        src, dst = random.sample(cust, 2)
        record("wallet_transfer", src, dst, capped(src, 20, 1500), t)

    elif tx_type == "merchant_payment" and cust and merch:
        src, dst = random.choice(cust), random.choice(merch)
        record("merchant_payment", src, dst, capped(src, 10, 2000), t)

    elif tx_type == "refund":
        cands = [p for p in payments
                 if not p["refunded"] and p["completed_at"] < t
                 and wallets[p["dst"]]["balance"] >= p["amount"]]
        if cands:
            p = random.choice(cands)
            p["refunded"] = True
            amt = p["amount"] if random.random() < 0.7 else money(float(p["amount"]) * random.uniform(0.3, 0.9))
            record("refund", p["dst"], p["src"], amt, t)

    elif tx_type == "reversal":
        cands = [x for x in transfers
                 if not x["reversed"] and x["completed_at"] < t
                 and wallets[x["dst"]]["balance"] >= x["amount"]]
        if cands:
            x = random.choice(cands)
            x["reversed"] = True
            record("reversal", x["dst"], x["src"], x["amount"], t)

# ---------------- 3. write everything, in FK order, in one transaction ----------------
try:
    with conn:
        with conn.cursor() as cur:
            # users  (map back to ids by email, which we guaranteed unique)
            res = execute_values(
                cur,
                "INSERT INTO users (user_type, full_name, email, status, created_at) "
                "VALUES %s RETURNING user_id, email",
                [(u["type"], u["name"], u["email"], u["status"], u["created_at"]) for u in users],
                fetch=True,
            )
            by_email = {email: uid for uid, email in res}
            for u in users:
                u["id"] = by_email[u["email"]]

            # merchant_profiles (merchants only -> satisfies implementation note 5)
            execute_values(
                cur,
                "INSERT INTO merchant_profiles "
                "(user_id, legal_business_name, merchant_category, registration_number, created_at) "
                "VALUES %s",
                [(u["id"], u["business"], random.choice(MERCHANT_CATEGORIES),
                  str(random.randint(10**7, 10**8 - 1)), u["created_at"])
                 for u in users if u["type"] == "merchant"],
            )

            # wallets, inserted with their FINAL simulated balance
            res = execute_values(
                cur,
                "INSERT INTO wallets (user_id, phone_number, balance, currency_code, status, created_at) "
                "VALUES %s RETURNING wallet_id, phone_number",
                [(users[w["user_idx"]]["id"], w["phone"], w["balance"], CURRENCY,
                  w["status"], w["created_at"]) for w in wallets],
                fetch=True,
            )
            by_phone = {phone: wid for wid, phone in res}
            for w in wallets:
                w["id"] = by_phone[w["phone"]]

            # ledger accounts: exactly one per wallet (UNIQUE wallet_id)
            res = execute_values(
                cur,
                "INSERT INTO ledger_accounts (wallet_id, account_type, currency_code, created_at) "
                "VALUES %s RETURNING ledger_account_id, wallet_id",
                [(w["id"], "wallet_liability", CURRENCY, w["created_at"]) for w in wallets],
                fetch=True,
            )
            acct_by_wallet = {wid: aid for aid, wid in res}

            # transactions (map back by idempotency key)
            res = execute_values(
                cur,
                "INSERT INTO transactions (idempotency_key, transaction_type, source_wallet_id, "
                "destination_wallet_id, amount, currency_code, status, failure_reason, "
                "created_at, completed_at) VALUES %s RETURNING transaction_id, idempotency_key",
                [(t["key"], t["type"],
                  wallets[t["src"]]["id"] if t["src"] is not None else None,
                  wallets[t["dst"]]["id"] if t["dst"] is not None else None,
                  t["amount"], CURRENCY, t["status"], t["reason"],
                  t["created_at"], t["completed_at"]) for t in txs],
                fetch=True,
            )
            tx_by_key = {key: tid for tid, key in res}

            # one journal per SUCCEEDED transaction (transaction_id is UNIQUE there)
            posted = [t for t in txs if t["status"] == "succeeded"
                      and (POST_CASH_JOURNALS or (t["src"] is not None and t["dst"] is not None))]
            res = execute_values(
                cur,
                "INSERT INTO ledger_journals (transaction_id, currency_code, posted_at) "
                "VALUES %s RETURNING journal_id, transaction_id",
                [(tx_by_key[t["key"]], CURRENCY, t["completed_at"]) for t in posted],
                fetch=True,
            )
            journal_by_tx = {tid: jid for jid, tid in res}

            # entries: wallet_liability accounts -> debit = money leaves, credit = money arrives
            entries = []
            for t in posted:
                jid = journal_by_tx[tx_by_key[t["key"]]]
                if t["src"] is not None:
                    entries.append((jid, acct_by_wallet[wallets[t["src"]]["id"]],
                                    "debit", t["amount"], t["completed_at"]))
                if t["dst"] is not None:
                    entries.append((jid, acct_by_wallet[wallets[t["dst"]]["id"]],
                                    "credit", t["amount"], t["completed_at"]))
            execute_values(
                cur,
                "INSERT INTO ledger_entries (journal_id, ledger_account_id, entry_side, amount, created_at) "
                "VALUES %s",
                entries,
            )

            # sanity check: every new wallet's balance must equal its ledger net (credits - debits)
            if POST_CASH_JOURNALS:
                cur.execute(
                    """
                    SELECT w.wallet_id FROM wallets w
                    JOIN ledger_accounts la ON la.wallet_id = w.wallet_id
                    WHERE w.wallet_id = ANY(%s)
                      AND w.balance <> COALESCE((
                            SELECT SUM(CASE e.entry_side WHEN 'credit' THEN e.amount ELSE -e.amount END)
                            FROM ledger_entries e WHERE e.ledger_account_id = la.ledger_account_id), 0)
                    """,
                    ([w["id"] for w in wallets],),
                )
                bad = cur.fetchall()
                if bad:
                    raise RuntimeError(f"Ledger/balance mismatch on wallets: {bad[:5]}")
finally:
    conn.close()

by_status = {}
for t in txs:
    by_status[t["status"]] = by_status.get(t["status"], 0) + 1
print(f"finished: {len(users)} users, {len(wallets)} wallets, {len(txs)} transactions {by_status}")

# ----------------------------------------------------------------------------
# NOTE on cash_in / cash_out journals: the schema only has wallet_liability
# accounts, so these two types have no counter-party account. With
# POST_CASH_JOURNALS = True they get a ONE-sided entry (so wallet balance ==
# ledger net, and the check above passes) but those journals are not balanced.
# With False they are skipped (all posted journals balance, but balances no
# longer reconcile to the ledger). The clean fix is a 'cash_clearing' account.
# ----------------------------------------------------------------------------
