import os
import sqlite3
from datetime import datetime
import pandas as pd
from werkzeug.security import generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "bizpilot.db")
DEFAULT_CSV_PATH = os.path.join(BASE_DIR, "data", "bizpilot_shop_data.csv")


def get_connection():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(force_seed: bool = False):
    conn = get_connection()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id TEXT UNIQUE NOT NULL,
            product_name TEXT NOT NULL,
            tamil_name TEXT DEFAULT '',
            brand TEXT DEFAULT 'Local',
            category TEXT NOT NULL,
            pack_size TEXT DEFAULT '1 unit',
            mrp REAL NOT NULL DEFAULT 0,
            sell_price REAL NOT NULL DEFAULT 0,
            cost_price REAL NOT NULL DEFAULT 0,
            stock REAL NOT NULL DEFAULT 0,
            min_stock REAL NOT NULL DEFAULT 10,
            total_purchased_qty REAL NOT NULL DEFAULT 0,
            total_spent REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS purchase_bills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_number TEXT NOT NULL,
            supplier_name TEXT NOT NULL,
            bill_date TEXT NOT NULL,
            subtotal REAL NOT NULL DEFAULT 0,
            tax_amount REAL NOT NULL DEFAULT 0,
            total_amount REAL NOT NULL DEFAULT 0,
            raw_ocr_text TEXT NOT NULL,
            image_url TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'Confirmed & Saved',
            validation_notes TEXT DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS purchase_bill_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_id INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            extracted_name TEXT NOT NULL,
            matched_product_name TEXT NOT NULL,
            qty REAL NOT NULL,
            unit_price REAL NOT NULL,
            prev_unit_price REAL,
            price_diff REAL DEFAULT 0,
            line_total REAL NOT NULL,
            confidence REAL DEFAULT 1.0,
            owner_confirmed INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY (bill_id) REFERENCES purchase_bills(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            supplier_name TEXT NOT NULL,
            bill_id INTEGER NOT NULL,
            bill_number TEXT NOT NULL,
            bill_date TEXT NOT NULL,
            unit_price REAL NOT NULL,
            qty REAL NOT NULL,
            line_total REAL NOT NULL,
            FOREIGN KEY (bill_id) REFERENCES purchase_bills(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS shops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_name TEXT NOT NULL,
            owner_name TEXT NOT NULL,
            phone TEXT UNIQUE NOT NULL,
            shop_type TEXT DEFAULT 'Provision Store',
            address TEXT DEFAULT '',
            gstin TEXT DEFAULT '',
            since_year TEXT DEFAULT '',
            pin_hash TEXT NOT NULL,
            last_login TEXT DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS credit_bills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_code TEXT NOT NULL,
            customer_name TEXT NOT NULL,
            items_summary TEXT NOT NULL,
            total_amount REAL NOT NULL DEFAULT 0,
            raw_message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Credit Pending',
            created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()

    cb_cols = [r[1] for r in cur.execute("PRAGMA table_info(credit_bills)").fetchall()]
    if "raw_message" not in cb_cols:
        cur.execute("ALTER TABLE credit_bills ADD COLUMN raw_message TEXT NOT NULL DEFAULT ''")
        conn.commit()

    if cur.execute("SELECT COUNT(*) FROM shops").fetchone()[0] == 0:
        # Demo shop so the login screen works out of the box  (phone 9876543210 · PIN 1234)
        cur.execute(
            """
            INSERT INTO shops (shop_name, owner_name, phone, shop_type, address, gstin, since_year, pin_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("Sri Balaji Provision Store", "R. Murugan", "9876543210", "Provision & Grocery Store",
             "12, Bazaar Street, Madurai - 625001", "33ABCDE1234F1Z5", "1998",
             generate_password_hash("1234"), datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()

    count = cur.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    if force_seed or count == 0:
        seed_database(conn)

    conn.close()


def seed_database(conn: sqlite3.Connection):
    cur = conn.cursor()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for tbl in ["price_history", "purchase_bill_items", "purchase_bills", "products"]:
        cur.execute(f"DELETE FROM {tbl}")

    df = pd.read_csv(DEFAULT_CSV_PATH)
    df.columns = [c.strip().lower() for c in df.columns]
    df = df.fillna({"tamil_name": "", "brand": "Local", "pack_size": "1 unit"})

    prod_lookup = {}
    for _, r in df.iterrows():
        pid = str(r["product_id"]).strip()
        pname = str(r["product_name"]).strip()
        cp = float(r["cost_price"])
        prod_lookup[pid] = {"name": pname, "cost": cp}
        cur.execute(
            """
            INSERT INTO products (
                product_id, product_name, tamil_name, brand, category, pack_size,
                mrp, sell_price, cost_price, stock, min_stock,
                total_purchased_qty, total_spent, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
            """,
            (
                pid,
                pname,
                str(r.get("tamil_name", "")).strip(),
                str(r.get("brand", "Local")).strip(),
                str(r["category"]).strip(),
                str(r.get("pack_size", "1 unit")).strip(),
                float(r["mrp"]),
                float(r["sell_price"]),
                cp,
                float(r["stock"]),
                float(r["min_stock"]),
                now_str,
            ),
        )

    # Seed 4 historical purchase bills so previous purchase prices & spend per product are populated immediately
    historical_bills = [
        {
            "bill_number": "INV-KA-1042",
            "supplier_name": "Kaveri Agro & Rice Traders",
            "bill_date": "2026-11-08",
            "tax_amount": 0.0,
            "raw_ocr_text": (
                "Kaveri Agro & Rice Traders\n"
                "Bill No: INV-KA-1042  Date: 2026-11-08\n"
                "IR Boiled Rice 1kg | Qty: 50 | Rate: 35.00 | Amt: 1750.00\n"
                "Idli Rice 1kg | Qty: 40 | Rate: 46.50 | Amt: 1860.00\n"
                "Tata Sampann Toor Dal 1kg | Qty: 30 | Rate: 108.00 | Amt: 3240.00\n"
                "Tax/GST: 0.00\n"
                "Total: 6850.00"
            ),
            "items": [
                ("P001", "IR Boiled Rice 1kg", 50, 35.00),
                ("P002", "Idli Rice 1kg", 40, 46.50),
                ("P010", "Tata Sampann Toor Dal 1kg", 30, 108.00),
            ],
        },
        {
            "bill_number": "INV-SM-2019",
            "supplier_name": "Sri Murugan Wholesale Mart",
            "bill_date": "2026-11-22",
            "tax_amount": 486.00,
            "raw_ocr_text": (
                "Sri Murugan Wholesale Mart\n"
                "Bill No: INV-SM-2019  Date: 2026-11-22\n"
                "Fortune Sunlite Refined Sunflower Oil 1L | Qty: 30 | Rate: 168.00 | Amt: 5040.00\n"
                "Premia Sugar 1kg | Qty: 50 | Rate: 39.00 | Amt: 1950.00\n"
                "Tata Salt 1kg | Qty: 60 | Rate: 22.00 | Amt: 1320.00\n"
                "GST (5%): 486.00\n"
                "Total: 8796.00"
            ),
            "items": [
                ("P019", "Fortune Sunlite Refined Sunflower Oil 1L", 30, 168.00),
                ("P016", "Premia Sugar 1kg", 50, 39.00),
                ("P018", "Tata Salt 1kg", 60, 22.00),
            ],
        },
        {
            "bill_number": "INV-KA-1109",
            "supplier_name": "Kaveri Agro & Rice Traders",
            "bill_date": "2026-12-03",
            "tax_amount": 0.0,
            "raw_ocr_text": (
                "Kaveri Agro & Rice Traders\n"
                "Bill No: INV-KA-1109  Date: 2026-12-03\n"
                "IR Boiled Rice 1kg | Qty: 40 | Rate: 36.00 | Amt: 1440.00\n"
                "Tata Sampann Toor Dal 1kg | Qty: 25 | Rate: 111.50 | Amt: 2787.50\n"
                "Aashirvaad Superior MP Wheat Atta 5kg | Qty: 15 | Rate: 202.75 | Amt: 3041.25\n"
                "Tax/GST: 0.00\n"
                "Total: 7268.75"
            ),
            "items": [
                ("P001", "IR Boiled Rice 1kg", 40, 36.00),
                ("P010", "Tata Sampann Toor Dal 1kg", 25, 111.50),
                ("P004", "Aashirvaad Superior MP Wheat Atta 5kg", 15, 202.75),
            ],
        },
        {
            "bill_number": "INV-CF-3310",
            "supplier_name": "Chennai FMCG Distributors",
            "bill_date": "2026-12-10",
            "tax_amount": 312.50,
            "raw_ocr_text": (
                "Chennai FMCG Distributors\n"
                "Bill No: INV-CF-3310  Date: 2026-12-10\n"
                "Amul Taaza Toned Milk 1L | Qty: 40 | Rate: 57.75 | Amt: 2310.00\n"
                "Everest Turmeric Powder 200gm | Qty: 30 | Rate: 44.75 | Amt: 1342.50\n"
                "Maggi 2-Minute Masala Noodles 70gm | Qty: 80 | Rate: 10.50 | Amt: 840.00\n"
                "Colgate Dental Cream 100gm | Qty: 30 | Rate: 49.25 | Amt: 1477.50\n"
                "GST: 312.50\n"
                "Total: 6282.50"
            ),
            "items": [
                ("P038", "Amul Taaza Toned Milk 1L", 40, 57.75),
                ("P024", "Everest Turmeric Powder 200gm", 30, 44.75),
                ("P041", "Maggi 2-Minute Masala Noodles 70gm", 80, 10.50),
                ("P058", "Colgate Dental Cream Strong Teeth Toothpaste 100gm", 30, 49.25),
            ],
        },
    ]

    for bill in historical_bills:
        subtotal = round(sum(q * p for _, _, q, p in bill["items"]), 2)
        total = round(subtotal + bill["tax_amount"], 2)
        cur.execute(
            """
            INSERT INTO purchase_bills (
                bill_number, supplier_name, bill_date, subtotal, tax_amount, total_amount,
                raw_ocr_text, image_url, status, validation_notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '', 'Confirmed & Saved', 'Verified historical bill archive', ?)
            """,
            (
                bill["bill_number"],
                bill["supplier_name"],
                bill["bill_date"],
                subtotal,
                bill["tax_amount"],
                total,
                bill["raw_ocr_text"],
                bill["bill_date"] + " 10:30:00",
            ),
        )
        bill_id = cur.lastrowid

        for pid, ext_name, qty, unit_price in bill["items"]:
            prev_row = cur.execute(
                "SELECT unit_price FROM price_history WHERE product_id = ? ORDER BY bill_date DESC, id DESC LIMIT 1",
                (pid,),
            ).fetchone()
            prev_price = float(prev_row["unit_price"]) if prev_row else None
            diff = round(unit_price - prev_price, 2) if prev_price is not None else 0.0
            line_total = round(qty * unit_price, 2)
            mname = prod_lookup[pid]["name"]

            cur.execute(
                """
                INSERT INTO purchase_bill_items (
                    bill_id, product_id, extracted_name, matched_product_name,
                    qty, unit_price, prev_unit_price, price_diff, line_total, confidence, owner_confirmed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0.99, 1)
                """,
                (bill_id, pid, ext_name, mname, qty, unit_price, prev_price, diff, line_total),
            )
            cur.execute(
                """
                INSERT INTO price_history (
                    product_id, product_name, supplier_name, bill_id, bill_number, bill_date, unit_price, qty, line_total
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (pid, mname, bill["supplier_name"], bill_id, bill["bill_number"], bill["bill_date"], unit_price, qty, line_total),
            )
            cur.execute(
                """
                UPDATE products
                SET total_purchased_qty = total_purchased_qty + ?,
                    total_spent = total_spent + ?
                WHERE product_id = ?
                """,
                (qty, line_total, pid),
            )

    conn.commit()
