import os
import re
import secrets
from datetime import datetime
from functools import wraps

from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from credit_bill_chat import process_credit_bill_chat
from database import get_connection, init_db
from rag_retriever import InventoryRAGRetriever
from text_invoice_engine import parse_invoice_text

rag_retriever = InventoryRAGRetriever()

app = Flask(__name__)
# Set BIZPILOT_SECRET in production so logins survive a restart
app.secret_key = os.environ.get("BIZPILOT_SECRET") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

init_db(force_seed=False)


# ---------------------------------------------------------------------------
# Shop login
# ---------------------------------------------------------------------------
def current_shop() -> dict | None:
    sid = session.get("shop_id")
    if not sid:
        return None
    conn = get_connection()
    row = conn.execute("SELECT * FROM shops WHERE id = ?", (sid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def shop_header(shop: dict | None) -> dict:
    """Shop details printed on invoices."""
    shop = shop or {}
    return {"name": shop.get("shop_name", "BizPilot Store"), "address": shop.get("address", ""),
            "phone": shop.get("phone", ""), "gstin": shop.get("gstin", ""), "owner": shop.get("owner_name", "")}


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not current_shop():
            return redirect(url_for("welcome", next=request.path))
        return view(*args, **kwargs)
    return wrapper


@app.before_request
def guard_api():
    if request.path.startswith("/api/") and not session.get("shop_id"):
        return jsonify({"error": "Please log in first."}), 401


def _initials(name: str) -> str:
    parts = [p for p in re.split(r"[\s.]+", name or "") if p]
    return ("".join(p[0] for p in parts[-2:]) or "S").upper()


@app.route("/")
def welcome():
    """Landing page: what BizPilot does + shop login / registration."""
    if current_shop():
        return redirect(url_for("home"))
    conn = get_connection()
    shops = [dict(r) for r in conn.execute(
        "SELECT id, shop_name, owner_name, phone, shop_type, address, since_year FROM shops ORDER BY last_login DESC, id"
    ).fetchall()]
    conn.close()
    for sh in shops:
        sh["initials"] = _initials(sh["owner_name"])
        sh["masked_phone"] = sh["phone"][:2] + "••••••" + sh["phone"][-2:] if len(sh["phone"]) >= 6 else sh["phone"]
    return render_template("welcome.html", shops=shops, next=request.args.get("next", ""),
                           error=request.args.get("error", ""), tab=request.args.get("tab", "login"))


@app.route("/login", methods=["POST"])
def login():
    phone = re.sub(r"\D", "", request.form.get("phone", ""))[-10:]
    pin = request.form.get("pin", "").strip()
    nxt = request.form.get("next", "")
    conn = get_connection()
    row = conn.execute("SELECT * FROM shops WHERE phone = ?", (phone,)).fetchone()
    if not row or not check_password_hash(row["pin_hash"], pin):
        conn.close()
        return redirect(url_for("welcome", error="Wrong phone number or PIN. Please try again."))
    conn.execute("UPDATE shops SET last_login = ? WHERE id = ?", (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), row["id"]))
    conn.commit()
    conn.close()
    session.clear()
    session["shop_id"] = row["id"]
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("home"))


@app.route("/register", methods=["POST"])
def register():
    f = request.form
    shop_name, owner = f.get("shop_name", "").strip(), f.get("owner_name", "").strip()
    phone = re.sub(r"\D", "", f.get("phone", ""))[-10:]
    pin = f.get("pin", "").strip()
    if not shop_name or not owner:
        return redirect(url_for("welcome", tab="register", error="Shop name and shopkeeper name are required."))
    if len(phone) != 10:
        return redirect(url_for("welcome", tab="register", error="Enter a 10-digit mobile number."))
    if not re.fullmatch(r"\d{4}", pin) or pin != f.get("pin2", "").strip():
        return redirect(url_for("welcome", tab="register", error="PIN must be exactly 4 digits and both entries must match."))
    conn = get_connection()
    if conn.execute("SELECT 1 FROM shops WHERE phone = ?", (phone,)).fetchone():
        conn.close()
        return redirect(url_for("welcome", tab="register", error="This mobile number is already registered — please log in."))
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        """INSERT INTO shops (shop_name, owner_name, phone, shop_type, address, gstin, since_year, pin_hash, last_login, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (shop_name, owner, phone, f.get("shop_type", "Provision Store").strip(), f.get("address", "").strip(),
         f.get("gstin", "").strip().upper(), f.get("since_year", "").strip(), generate_password_hash(pin), now, now),
    )
    conn.commit()
    session.clear()
    session["shop_id"] = cur.lastrowid
    conn.close()
    return redirect(url_for("home"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("welcome"))


@app.route("/home")
@login_required
def home():
    """After login: shop & shopkeeper profile + choose today's work (credit sales or bulk stock purchase)."""
    shop = current_shop()
    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%Y-%m")
    conn = get_connection()
    pend = conn.execute("SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) t FROM credit_bills WHERE status = 'Credit Pending'").fetchone()
    today_cr = conn.execute("SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) t FROM credit_bills WHERE substr(created_at,1,10) = ?", (today,)).fetchone()
    low = conn.execute("SELECT COUNT(*) c FROM products WHERE stock <= min_stock").fetchone()
    pur = conn.execute("SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) t FROM purchase_bills WHERE substr(bill_date,1,7) = ?", (month,)).fetchone()
    last_bill = conn.execute("SELECT supplier_name, bill_date, total_amount FROM purchase_bills ORDER BY bill_date DESC, id DESC LIMIT 1").fetchone()
    conn.close()
    hour = datetime.now().hour
    greeting = "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"
    stats = {
        "pending_count": pend["c"], "pending_total": pend["t"], "today_count": today_cr["c"], "today_total": today_cr["t"],
        "low_stock": low["c"], "month_purchases": pur["c"], "month_spend": pur["t"],
        "last_bill": dict(last_bill) if last_bill else None,
    }
    return render_template("home.html", shop=shop, initials=_initials(shop["owner_name"]), stats=stats,
                           greeting=greeting, today=datetime.now().strftime("%A, %d %B %Y"))


@app.route("/credit")
@login_required
def credit_sales():
    """Daily credit sales: record what customers took on credit by voice or text."""
    return render_template("credit_sales.html", shop=current_shop())


@app.route("/dashboard")
@login_required
def dashboard():
    """Your existing dashboard (inventory, price history, bills)."""
    return render_template("index.html")


def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def amount_in_words(amount: float) -> str:
    """Indian numbering: 7201.43 -> 'Rupees Seven Thousand Two Hundred One and Forty Three Paise Only'"""
    ones = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve",
            "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen"]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]

    def two(n):
        return ones[n] if n < 20 else (tens[n // 10] + (" " + ones[n % 10] if n % 10 else ""))

    def three(n):
        h, r = divmod(n, 100)
        return ((ones[h] + " Hundred" + (" " if r else "")) if h else "") + (two(r) if r else "")

    rupees = int(round(amount, 2))
    paise = int(round((amount - int(amount)) * 100))
    if paise == 100:
        rupees, paise = rupees + 1, 0
    rupees = int(amount) if paise else rupees
    parts = []
    for div, name in ((10000000, "Crore"), (100000, "Lakh"), (1000, "Thousand")):
        q, rupees = divmod(rupees, div)
        if q:
            parts.append(f"{three(q) if q >= 100 else two(q)} {name}")
    if rupees:
        parts.append(three(rupees))
    words = "Rupees " + (" ".join(parts) if parts else "Zero")
    if paise:
        words += f" and {two(paise)} Paise"
    return words + " Only"


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@app.route("/invoice")
@login_required
def invoice_builder():
    """Bulk stock purchase: voice / text invoice builder."""
    return render_template("voice_invoice.html", shop=shop_header(current_shop()))


@app.route("/invoice/<int:bill_id>")
@login_required
def invoice_print(bill_id):
    """Clean, printable invoice for a saved bill."""
    conn = get_connection()
    bill = conn.execute("SELECT * FROM purchase_bills WHERE id = ?", (bill_id,)).fetchone()
    if not bill:
        conn.close()
        abort(404)
    items = [dict(r) for r in conn.execute(
        """
        SELECT i.*, p.pack_size, p.tamil_name
        FROM purchase_bill_items i LEFT JOIN products p ON p.product_id = i.product_id
        WHERE i.bill_id = ? ORDER BY i.id
        """, (bill_id,)).fetchall()]
    conn.close()
    bill = dict(bill)
    discount = round(bill["subtotal"] + bill["tax_amount"] - bill["total_amount"], 2)
    return render_template(
        "invoice_print.html", shop=shop_header(current_shop()), bill=bill, items=items,
        discount=discount if discount > 0.009 else 0.0,
        words=amount_in_words(bill["total_amount"]),
        printed_on=datetime.now().strftime("%d %b %Y, %I:%M %p"),
    )


# ---------------------------------------------------------------------------
# Dashboard data
# ---------------------------------------------------------------------------
@app.route("/api/overview", methods=["GET"])
def api_overview():
    conn = get_connection()
    bill_stats = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS total_spend FROM purchase_bills"
    ).fetchone()
    prod_stats = conn.execute(
        "SELECT COUNT(*) AS sku_count, COALESCE(SUM(stock), 0) AS total_stock, COALESCE(SUM(total_spent), 0) AS tracked_item_spend FROM products"
    ).fetchone()
    catalog = [dict(r) for r in conn.execute(
        "SELECT product_id, product_name, tamil_name, pack_size, cost_price, stock FROM products ORDER BY product_name"
    ).fetchall()]
    conn.close()
    return jsonify({
        "bills_saved": int(bill_stats["cnt"]),
        "total_bill_spend": round(float(bill_stats["total_spend"]), 2),
        "sku_count": int(prod_stats["sku_count"]),
        "total_stock_units": int(prod_stats["total_stock"]),
        "sample_bills": [],          # image samples removed; kept as empty list so the old dashboard JS doesn't break
        "catalog": catalog,
    })


# ---------------------------------------------------------------------------
# Voice / text -> invoice
# ---------------------------------------------------------------------------
@app.route("/api/invoice/parse", methods=["POST"])
def api_invoice_parse():
    """Spoken transcript or typed note -> clean text + structured invoice draft (nothing is saved yet)."""
    data = request.get_json(silent=True) or {}
    text = str(data.get("text", "")).strip()
    if not text:
        return jsonify({"error": "Say or type the bill details first."}), 400
    return jsonify({"extracted": parse_invoice_text(text)})


# Backwards-compatible alias for the old "re-parse OCR text" call
@app.route("/api/bills/reparse", methods=["POST"])
def api_bills_reparse():
    data = request.get_json(silent=True) or {}
    return jsonify({"extracted": parse_invoice_text(str(data.get("raw_text", "") or data.get("text", "")))})


@app.route("/api/rag/similar", methods=["GET"])
def api_rag_similar():
    q = (request.args.get("q") or "").strip()
    return jsonify({"query": q, "matches": rag_retriever.retrieve_similar_products(q, top_k=5)})


@app.route("/api/bills/confirm", methods=["POST"])
def api_bills_confirm():
    """Owner confirms the draft -> save invoice -> update stock, cost price & purchase history."""
    data = request.get_json(silent=True) or {}
    supplier_name = str(data.get("supplier_name", "")).strip()
    bill_number = str(data.get("bill_number", "")).strip()
    bill_date = str(data.get("bill_date", "")).strip() or datetime.now().strftime("%Y-%m-%d")
    tax_amount = _num(data.get("tax_amount"))
    discount_amount = max(0.0, _num(data.get("discount_amount")))
    source_text = str(data.get("source_text", "") or data.get("raw_ocr_text", ""))
    validation_notes = str(data.get("validation_notes", "Created from voice/text and confirmed by owner"))
    items = data.get("items") or []

    if not supplier_name or not bill_number:
        return jsonify({"error": "Supplier name and invoice number are required before saving."}), 400
    clean_items = []
    for it in items:
        qty, price = _num(it.get("qty")), _num(it.get("unit_price"))
        if qty > 0 and price > 0:
            clean_items.append({**it, "qty": qty, "unit_price": price})
    if not clean_items:
        return jsonify({"error": "Add at least one product with quantity and price."}), 400

    try:
        datetime.strptime(bill_date, "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "Date must be in YYYY-MM-DD format."}), 400

    conn = get_connection()
    cur = conn.cursor()
    dup = cur.execute("SELECT id FROM purchase_bills WHERE bill_number = ? AND supplier_name = ?",
                      (bill_number, supplier_name)).fetchone()
    if dup:
        conn.close()
        return jsonify({"error": f"Invoice {bill_number} from {supplier_name} is already saved.", "bill_id": dup["id"]}), 409

    subtotal = round(sum(i["qty"] * i["unit_price"] for i in clean_items), 2)
    total_amount = round(subtotal - discount_amount + tax_amount, 2)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    cur.execute(
        """
        INSERT INTO purchase_bills (bill_number, supplier_name, bill_date, subtotal, tax_amount, total_amount,
                                    raw_ocr_text, image_url, status, validation_notes, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, '', 'Confirmed & Saved', ?, ?)
        """,
        (bill_number, supplier_name, bill_date, subtotal, tax_amount, total_amount, source_text, validation_notes, now_str),
    )
    bill_id = cur.lastrowid

    updated_skus = []
    for it in clean_items:
        pid = str(it.get("product_id", "")).strip()
        ext_name = str(it.get("extracted_name", "")).strip() or "Custom Item"
        qty, unit_price = it["qty"], it["unit_price"]
        line_total = round(qty * unit_price, 2)

        prod = cur.execute("SELECT * FROM products WHERE product_id = ?", (pid,)).fetchone() if pid else None
        if not prod:
            last = cur.execute("SELECT product_id FROM products WHERE product_id LIKE 'P%' ORDER BY CAST(SUBSTR(product_id, 2) AS INTEGER) DESC LIMIT 1").fetchone()
            next_no = (int(last["product_id"][1:]) + 1) if last and last["product_id"][1:].isdigit() else 1
            pid = f"P{next_no:03d}"
            cur.execute(
                """
                INSERT INTO products (product_id, product_name, tamil_name, brand, category, pack_size, mrp, sell_price,
                                      cost_price, stock, min_stock, total_purchased_qty, total_spent, updated_at)
                VALUES (?, ?, '', 'Local', 'Added via Invoice', '1 unit', ?, ?, ?, 0, 5, 0, 0, ?)
                """,
                (pid, ext_name, round(unit_price * 1.18, 2), round(unit_price * 1.12, 2), unit_price, now_str),
            )
            matched_name = ext_name
        else:
            matched_name = prod["product_name"]

        prev_row = cur.execute(
            "SELECT unit_price FROM price_history WHERE product_id = ? ORDER BY bill_date DESC, id DESC LIMIT 1", (pid,)
        ).fetchone()
        prev_price = float(prev_row["unit_price"]) if prev_row else None
        price_diff = round(unit_price - prev_price, 2) if prev_price is not None else 0.0

        cur.execute(
            """
            INSERT INTO purchase_bill_items (bill_id, product_id, extracted_name, matched_product_name, qty, unit_price,
                                             prev_unit_price, price_diff, line_total, confidence, owner_confirmed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (bill_id, pid, ext_name, matched_name, qty, unit_price, prev_price, price_diff, line_total, _num(it.get("match_confidence"), 1.0)),
        )
        cur.execute(
            """
            INSERT INTO price_history (product_id, product_name, supplier_name, bill_id, bill_number, bill_date, unit_price, qty, line_total)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, matched_name, supplier_name, bill_id, bill_number, bill_date, unit_price, qty, line_total),
        )
        cur.execute(
            """
            UPDATE products SET stock = stock + ?, cost_price = ?, total_purchased_qty = total_purchased_qty + ?,
                                total_spent = total_spent + ?, updated_at = ?
            WHERE product_id = ?
            """,
            (qty, unit_price, qty, line_total, now_str, pid),
        )
        updated_skus.append({"product_id": pid, "product_name": matched_name, "added_qty": qty, "new_cost_price": unit_price})

    conn.commit()
    conn.close()
    return jsonify({
        "bill_id": bill_id,
        "bill_number": bill_number,
        "total_amount": total_amount,
        "updated_skus": updated_skus,
        "invoice_url": f"/invoice/{bill_id}",
        "message": f"Invoice {bill_number} saved and stock updated for {len(updated_skus)} products.",
    })


# ---------------------------------------------------------------------------
# Lists / history
# ---------------------------------------------------------------------------
@app.route("/api/bills", methods=["GET"])
def api_bills_list():
    q = (request.args.get("q") or "").strip().lower()
    conn = get_connection()
    bills = [dict(r) for r in conn.execute("SELECT * FROM purchase_bills ORDER BY bill_date DESC, id DESC").fetchall()]
    items = [dict(r) for r in conn.execute("SELECT * FROM purchase_bill_items ORDER BY id ASC").fetchall()]
    conn.close()
    items_by_bill = {}
    for it in items:
        items_by_bill.setdefault(it["bill_id"], []).append(it)
    out = []
    for b in bills:
        b_items = items_by_bill.get(b["id"], [])
        b["items"], b["item_count"], b["invoice_url"] = b_items, len(b_items), f"/invoice/{b['id']}"
        if q:
            hay = f"{b['bill_number']} {b['supplier_name']} {b['bill_date']} " + " ".join(
                i["matched_product_name"] + " " + i["extracted_name"] for i in b_items)
            if q not in hay.lower():
                continue
        out.append(b)
    return jsonify({"bills": out})


@app.route("/api/prices", methods=["GET"])
def api_price_history():
    q = (request.args.get("q") or "").strip().lower()
    conn = get_connection()
    products = [dict(r) for r in conn.execute(
        """
        SELECT product_id, product_name, tamil_name, category, pack_size, cost_price, stock, total_purchased_qty, total_spent
        FROM products ORDER BY total_spent DESC, product_name ASC
        """).fetchall()]
    history = [dict(r) for r in conn.execute("SELECT * FROM price_history ORDER BY bill_date DESC, id DESC").fetchall()]
    conn.close()
    hist_by_pid = {}
    for h in history:
        hist_by_pid.setdefault(h["product_id"], []).append(h)
    rows = []
    for p in products:
        if q and q not in f"{p['product_id']} {p['product_name']} {p['tamil_name']} {p['category']}".lower():
            continue
        h_list = hist_by_pid.get(p["product_id"], [])
        prices = [x["unit_price"] for x in h_list]
        last_price = prices[0] if prices else p["cost_price"]
        prev_price = prices[1] if len(prices) > 1 else None
        rows.append({
            **p,
            "bill_entries": len(h_list),
            "last_purchase_price": last_price,
            "prev_purchase_price": prev_price,
            "min_price": min(prices) if prices else p["cost_price"],
            "max_price": max(prices) if prices else p["cost_price"],
            "price_change": round(last_price - prev_price, 2) if prev_price is not None else 0.0,
            "timeline": h_list,
        })
    return jsonify({"products": rows})


@app.route("/api/inventory", methods=["GET"])
def api_inventory():
    q = (request.args.get("q") or "").strip().lower()
    conn = get_connection()
    rows = [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY updated_at DESC, product_id ASC").fetchall()]
    conn.close()
    if q:
        rows = [r for r in rows if q in f"{r['product_id']} {r['product_name']} {r['tamil_name']} {r['category']}".lower()]
    return jsonify({"products": rows})


# ---------------------------------------------------------------------------
# Credit-bill chat (unchanged)
# ---------------------------------------------------------------------------
@app.route("/api/n8n-chat", methods=["POST"])
def api_n8n_chat():
    action = request.args.get("action", "")
    data = request.get_json(silent=True) or {}
    if not action:
        action = str(data.get("action", "sendMessage"))
    if action == "loadPreviousSession":
        return jsonify({"data": []})
    chat_input = str(data.get("chatInput", "") or data.get("message", "")).strip()
    return jsonify(process_credit_bill_chat(chat_input))


@app.route("/api/credit-bills", methods=["GET"])
def api_credit_bills():
    conn = get_connection()
    rows = [dict(r) for r in conn.execute("SELECT * FROM credit_bills ORDER BY id DESC").fetchall()]
    conn.close()
    return jsonify({"credit_bills": rows})


@app.route("/api/credit-bills/<int:cb_id>/paid", methods=["POST"])
def api_mark_credit_paid(cb_id):
    conn = get_connection()
    conn.execute("UPDATE credit_bills SET status = 'Paid' WHERE id = ?", (cb_id,))
    conn.commit()
    conn.close()
    return jsonify({"id": cb_id, "status": "Paid"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    app.run(host="127.0.0.1", port=port, debug=False)
