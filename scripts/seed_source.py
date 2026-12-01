"""
Fills the legacy source database with realistic fake data.

    python scripts/seed_source.py --customers 5000
"""
from __future__ import annotations

import argparse
import os
import random
from datetime import date, datetime, timedelta
from decimal import Decimal

from faker import Faker
from sqlalchemy import create_engine, text

STATES = ["NY", "NJ", "PA", "CT", "MA", "VA", "MD", "DE"]
ACCT_TYPES = ["CHK", "SAV", "MMA", "CD"]
TXN_TYPES = [
    ("POS", 0.55), ("ATM", 0.12), ("ACH_DR", 0.12), ("ACH_CR", 0.08), ("XFER", 0.08), ("FEE", 0.03), ("INT", 0.02),
]
CHANNELS = ["BRANCH", "ATM", "ONLINE", "MOBILE", "CARD"]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default=os.getenv(
        "SOURCE_DB_URL", "postgresql+psycopg2://legacy:legacy@localhost:5434/legacy_crm"))
    p.add_argument("--customers", type=int, default=5000)
    p.add_argument("--seed", type=int, default=20240101)
    args = p.parse_args()

    fake = Faker("en_US")
    Faker.seed(args.seed)
    rng = random.Random(args.seed)
    engine = create_engine(args.url)

    branches, customers, accounts, txns, employees = [], [], [], [], []

    for b in range(1, 26):
        branches.append({
            "branch_id": 100 + b, "branch_nm": f"{fake.city()} Branch", "city": fake.city(),
            "state_cd": rng.choice(STATES), "opened_dt": fake.date_between(date(1985, 1, 1), date(2015, 12, 31)),
        })

    emp_id = 50000
    for b in branches:
        mgr = None
        for i in range(rng.randint(4, 9)):
            emp_id += 1
            employees.append({
                "emp_id": emp_id, "branch_id": b["branch_id"], "full_nm": fake.name(), "ssn": fake.ssn(),
                "email": fake.unique.company_email(),
                "salary_amt": Decimal(rng.randrange(42000, 165000, 500)),
                "hire_dt": fake.date_between(b["opened_dt"], date(2024, 6, 30)),
                "mgr_emp_id": mgr,
            })
            if i == 0:
                mgr = emp_id  # first employee is the branch manager

    acct_id, txn_id = 7_000_000_000, 900_000_000_000
    for c in range(1, args.customers + 1):
        created = fake.date_time_between(datetime(2005, 1, 1), datetime(2024, 6, 30))
        customers.append({
            "cust_id": 1_000_000 + c,
            "first_nm": fake.first_name(), "last_nm": fake.last_name(),
            "ssn": fake.ssn() if rng.random() > 0.02 else None,
            "dob": fake.date_of_birth(minimum_age=18, maximum_age=90) if rng.random() > 0.01 else None,
            "email": fake.unique.email() if rng.random() > 0.08 else None,
            "phone": fake.numerify("###-###-####") if rng.random() > 0.05 else None,
            "addr_line1": fake.street_address(), "city": fake.city(), "state_cd": rng.choice(STATES),
            "zip_cd": fake.zipcode(), "branch_id": rng.choice(branches)["branch_id"],
            "active_flg": "Y" if rng.random() > 0.1 else "N",
            "created_dt": created,
            "last_upd_dt": created + timedelta(days=rng.randint(0, 900)) if rng.random() > 0.3 else None,
        })
        for _ in range(rng.choices([1, 2, 3], weights=[0.55, 0.35, 0.10])[0]):
            acct_id += 1
            opened = fake.date_between(created.date(), date(2024, 6, 30))
            closed = fake.date_between(opened, date(2024, 9, 30)) if rng.random() < 0.07 else None
            accounts.append({
                "acct_id": acct_id, "cust_id": 1_000_000 + c, "acct_type": rng.choice(ACCT_TYPES),
                "acct_no": fake.unique.numerify("40##########"), "open_dt": opened, "close_dt": closed,
                "balance_amt": Decimal(str(round(rng.lognormvariate(8, 1.3), 2))),
                "status_cd": "C" if closed else rng.choice(["A"] * 12 + ["D"]),
            })
            for _ in range(rng.randint(0, 12)):
                txn_id += 1
                ttype = rng.choices([t for t, _ in TXN_TYPES], weights=[w for _, w in TXN_TYPES])[0]
                amt = Decimal(str(round(rng.lognormvariate(3.6, 1.1), 2)))
                txns.append({
                    "txn_id": txn_id, "acct_id": acct_id,
                    "txn_ts": fake.date_time_between(datetime.combine(opened, datetime.min.time()),
                                                     datetime(2024, 9, 30)),
                    "txn_type": ttype,
                    "amount": -amt if ttype in ("POS", "ATM", "ACH_DR", "FEE") else amt,
                    "channel": rng.choice(CHANNELS),
                    "merchant_nm": fake.company() if ttype == "POS" else None,
                    "memo_txt": fake.sentence(nb_words=5) if rng.random() < 0.2 else None,
                })

    with engine.begin() as conn:
        conn.execute(text("truncate crm.transactions, crm.accounts, crm.customers, crm.employees, crm.branches"))
        for table, rows in [("branches", branches), ("employees", employees), ("customers", customers),
                            ("accounts", accounts), ("transactions", txns)]:
            if rows:
                cols = list(rows[0])
                stmt = text(f"insert into crm.{table} ({', '.join(cols)}) values ({', '.join(':' + c for c in cols)})")
                for i in range(0, len(rows), 5000):
                    conn.execute(stmt, rows[i:i + 5000])
            print(f"{table:13s} {len(rows):>8,d}")


if __name__ == "__main__":
    main()
