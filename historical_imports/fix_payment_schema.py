from pathlib import Path
from django.conf import settings
from django.db import connection

table = "web_paymentreceipt"
temp = "web_paymentreceipt_clean"

db_path = Path(settings.DATABASES["default"]["NAME"])
backup = db_path.with_name(db_path.stem + "_before_payment_schema_fix" + db_path.suffix)

if not backup.exists():
    raise RuntimeError(f"Safety backup not found: {backup}")

connection.ensure_connection()
db = connection.connection

if db.in_transaction:
    raise RuntimeError("Database already has an active transaction. Stop.")

db.execute("PRAGMA foreign_keys=OFF")

try:
    db.execute("BEGIN IMMEDIATE")

    existing = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (temp,)
    ).fetchone()

    if existing:
        raise RuntimeError("Temporary table already exists. Stop.")

    before = db.execute(
        f'SELECT COUNT(*) FROM "{table}"'
    ).fetchone()[0]

    if before != 98:
        raise RuntimeError(f"Expected 98 receipts, found {before}. Stop.")

    db.execute("""
        CREATE TABLE web_paymentreceipt_clean (
            id integer NOT NULL PRIMARY KEY AUTOINCREMENT,
            amount decimal NOT NULL,
            payment_reference varchar(100) NOT NULL,
            collected_at datetime NOT NULL,
            notes text NOT NULL,
            collected_by_id bigint NULL
                REFERENCES web_user(id) DEFERRABLE INITIALLY DEFERRED,
            release_id bigint NULL
                REFERENCES web_packrelease(id) DEFERRABLE INITIALLY DEFERRED,
            payment_method varchar(20) NOT NULL,
            bulk_sale_id bigint NULL
                REFERENCES web_coffeebatchsale(id) DEFERRABLE INITIALLY DEFERRED
        )
    """)

    db.execute("""
        INSERT INTO web_paymentreceipt_clean (
            id, amount, payment_reference, collected_at, notes,
            collected_by_id, release_id, payment_method, bulk_sale_id
        )
        SELECT
            id, amount, payment_reference, collected_at, notes,
            collected_by_id, release_id, payment_method, bulk_sale_id
        FROM web_paymentreceipt
    """)

    copied = db.execute(
        "SELECT COUNT(*) FROM web_paymentreceipt_clean"
    ).fetchone()[0]

    if copied != before:
        raise RuntimeError(f"Copy mismatch: {before} original, {copied} copied.")

    db.execute("DROP TABLE web_paymentreceipt")
    db.execute(
        "ALTER TABLE web_paymentreceipt_clean RENAME TO web_paymentreceipt"
    )

    db.execute("""
        CREATE INDEX web_paymentreceipt_collected_by_id_7b61b2d7
        ON web_paymentreceipt (collected_by_id)
    """)
    db.execute("""
        CREATE INDEX web_paymentreceipt_release_id_2da0cf43
        ON web_paymentreceipt (release_id)
    """)
    db.execute("""
        CREATE INDEX web_paymentreceipt_bulk_sale_id_65aefbef
        ON web_paymentreceipt (bulk_sale_id)
    """)

    violations = (
        db.execute("PRAGMA foreign_key_check('web_paymentreceipt')").fetchall()
        + db.execute(
            "PRAGMA foreign_key_check('web_wholesaleinvoicepaymentallocation')"
        ).fetchall()
    )

    if violations:
        raise RuntimeError(f"Foreign key violations detected: {violations}")

    after = db.execute(
        "SELECT COUNT(*) FROM web_paymentreceipt"
    ).fetchone()[0]

    columns = [
        row[1]
        for row in db.execute(
            "PRAGMA table_info('web_paymentreceipt')"
        ).fetchall()
    ]

    if after != before or "payment_type" in columns:
        raise RuntimeError("Final verification failed.")

    db.commit()
    db.execute("PRAGMA foreign_keys=ON")

    print("PAYMENT RECEIPT TABLE REPAIRED")
    print("Receipts before:", before)
    print("Receipts after:", after)
    print("Columns:", columns)
    print("Foreign key checks: passed")

except Exception:
    db.rollback()
    db.execute("PRAGMA foreign_keys=ON")
    raise
