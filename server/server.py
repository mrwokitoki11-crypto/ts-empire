#!/usr/bin/env python3
"""TS Empire order server + Telegram bot.

- POST /api/order   -> saves order in SQLite, sends it to the admin on Telegram
- GET  /api/track   -> order status by order id + phone
- GET  /health      -> ok
Telegram (admin only): status buttons on every order, /orders, /order <ID>, /stats

Only the Python standard library is used. Settings come from server/.env:
  BOT_TOKEN=123:abc
  ADMIN_ID=6931386172
  PORT=8080            (optional)
"""
import json, os, re, sqlite3, threading, time, urllib.request, urllib.parse, random, string, html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))


def load_env():
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in re.split(r"[,\s]+", os.environ.get("ADMIN_ID", "")) if x.strip().lstrip("-").isdigit()}
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", os.path.join(HERE, "orders.db"))
SHOP_URL = os.environ.get("SHOP_URL", "https://raw.githubusercontent.com/mrwokitoki11-crypto/ts-empire/main/shop.json")
BD = timezone(timedelta(hours=6))

STATUSES = {
    "pending": "🕒 Pending",
    "confirmed": "✅ Confirmed",
    "shipped": "🚚 Shipped",
    "delivered": "📦 Delivered",
    "cancelled": "❌ Cancelled",
}

if not BOT_TOKEN or not ADMIN_IDS:
    raise SystemExit("BOT_TOKEN and ADMIN_ID must be set in server/.env")

# ---------------------------------------------------------------- database
_db_lock = threading.Lock()


def db():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con


with db() as con:
    con.execute("""CREATE TABLE IF NOT EXISTS orders(
        id TEXT PRIMARY KEY, created TEXT, status TEXT,
        name TEXT, phone TEXT, email TEXT, address TEXT, city TEXT, zip TEXT,
        zone TEXT, payment TEXT, items TEXT, subtotal INTEGER, ship INTEGER, total INTEGER,
        tg_msg INTEGER, ip TEXT)""")

# ---------------------------------------------------------------- shop data (real prices)
_shop = {"t": 0, "data": None}


def shop():
    if _shop["data"] is None or time.time() - _shop["t"] > 60:
        try:
            with urllib.request.urlopen(SHOP_URL + "?t=" + str(int(time.time())), timeout=10) as r:
                _shop["data"] = json.loads(r.read().decode("utf-8"))
                _shop["t"] = time.time()
        except Exception as e:
            print("shop.json fetch failed:", e)
            if _shop["data"] is None:
                raise
    return _shop["data"]


# ---------------------------------------------------------------- telegram
API = f"https://api.telegram.org/bot{BOT_TOKEN}/"


def tg(method, **params):
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(API + method, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        print("telegram", method, "failed:", e)
        return {"ok": False}


def money(v):
    return "৳" + f"{int(v):,}"


def order_text(o):
    e = html.escape
    items = json.loads(o["items"])
    lines = "\n".join(
        f"• {e(i['name'])} × {i['qty']}  ({e(i.get('size') or 'Free size')}, {e(i.get('color') or '-')})  = {money(i['price'] * i['qty'])}"
        for i in items)
    addr = e(o["address"]) + ", " + e(o["city"]) + (" - " + e(o["zip"]) if o["zip"] else "")
    phone = re.sub(r"\D", "", o["phone"])
    wa = "88" + phone[-11:] if len(phone) >= 11 else phone
    return (f"🛍 <b>New order {e(o['id'])}</b>\n"
            f"Status: <b>{STATUSES.get(o['status'], o['status'])}</b>\n\n"
            f"{lines}\n\n"
            f"Subtotal: {money(o['subtotal'])}\nDelivery ({e(o['zone'])}): {money(o['ship'])}\n"
            f"<b>Total: {money(o['total'])}</b>\nPayment: {e(o['payment'])}\n\n"
            f"👤 {e(o['name'])}\n📞 <code>{e(o['phone'])}</code>  <a href=\"https://wa.me/{wa}\">WhatsApp</a>\n"
            + (f"✉️ {e(o['email'])}\n" if o["email"] else "")
            + f"📍 {addr}\n🕓 {e(o['created'])}")


def keyboard(oid):
    return {"inline_keyboard": [
        [{"text": "✅ Confirm", "callback_data": f"st:{oid}:confirmed"},
         {"text": "🚚 Shipped", "callback_data": f"st:{oid}:shipped"}],
        [{"text": "📦 Delivered", "callback_data": f"st:{oid}:delivered"},
         {"text": "❌ Cancel", "callback_data": f"st:{oid}:cancelled"}]]}


def notify(o):
    for admin in ADMIN_IDS:
        r = tg("sendMessage", chat_id=admin, text=order_text(o), parse_mode="HTML",
               disable_web_page_preview=True, reply_markup=keyboard(o["id"]))
        if r.get("ok"):
            with _db_lock, db() as con:
                con.execute("UPDATE orders SET tg_msg=? WHERE id=?", (r["result"]["message_id"], o["id"]))


def get_order(oid):
    with db() as con:
        row = con.execute("SELECT * FROM orders WHERE id=?", (oid.upper(),)).fetchone()
    return dict(row) if row else None


def bot_loop():
    offset = 0
    tg("setMyCommands", commands=[
        {"command": "orders", "description": "Last 10 orders"},
        {"command": "pending", "description": "Orders not yet confirmed"},
        {"command": "order", "description": "Show one order: /order TS123456"},
        {"command": "stats", "description": "Today and total sales"}])
    print("Telegram bot running")
    while True:
        r = tg("getUpdates", offset=offset, timeout=30, allowed_updates=["message", "callback_query"])
        if not r.get("ok"):
            time.sleep(5)
            continue
        for u in r["result"]:
            offset = u["update_id"] + 1
            try:
                handle_update(u)
            except Exception as e:
                print("update error:", e)


def handle_update(u):
    if "callback_query" in u:
        q = u["callback_query"]
        uid = q["from"]["id"]
        if uid not in ADMIN_IDS:
            tg("answerCallbackQuery", callback_query_id=q["id"], text="Not allowed")
            return
        parts = (q.get("data") or "").split(":")
        if len(parts) == 3 and parts[0] == "st" and parts[2] in STATUSES:
            with _db_lock, db() as con:
                con.execute("UPDATE orders SET status=? WHERE id=?", (parts[2], parts[1]))
            o = get_order(parts[1])
            if o:
                tg("editMessageText", chat_id=q["message"]["chat"]["id"], message_id=q["message"]["message_id"],
                   text=order_text(o), parse_mode="HTML", disable_web_page_preview=True, reply_markup=keyboard(o["id"]))
            tg("answerCallbackQuery", callback_query_id=q["id"], text=f"{parts[1]}: {STATUSES[parts[2]]}")
        return
    m = u.get("message") or {}
    chat = m.get("chat", {}).get("id")
    text = (m.get("text") or "").strip()
    if not chat or not text:
        return
    if m.get("from", {}).get("id") not in ADMIN_IDS:
        tg("sendMessage", chat_id=chat, text="👑 TS Empire\nShop online: https://tsempirebd.com")
        return
    cmd = text.split()[0].split("@")[0].lower()
    if cmd == "/start":
        tg("sendMessage", chat_id=chat, parse_mode="HTML", text=(
            "👑 <b>TS Empire order bot</b>\nNew website orders come here automatically.\n\n"
            "/orders - last 10 orders\n/pending - not yet confirmed\n/order TS123456 - one order\n/stats - sales"))
    elif cmd in ("/orders", "/pending"):
        with db() as con:
            if cmd == "/pending":
                rows = con.execute("SELECT * FROM orders WHERE status='pending' ORDER BY created DESC LIMIT 20").fetchall()
            else:
                rows = con.execute("SELECT * FROM orders ORDER BY created DESC LIMIT 10").fetchall()
        if not rows:
            tg("sendMessage", chat_id=chat, text="No orders yet.")
            return
        lines = [f"<code>{r['id']}</code>  {STATUSES.get(r['status'], r['status'])}  {money(r['total'])}  {html.escape(r['name'])}" for r in rows]
        tg("sendMessage", chat_id=chat, parse_mode="HTML", text="\n".join(lines) + "\n\nOpen one: /order ID")
    elif cmd == "/order":
        parts = text.split()
        o = get_order(parts[1]) if len(parts) > 1 else None
        if not o:
            tg("sendMessage", chat_id=chat, text="Order not found. Use: /order TS123456")
            return
        tg("sendMessage", chat_id=chat, text=order_text(o), parse_mode="HTML",
           disable_web_page_preview=True, reply_markup=keyboard(o["id"]))
    elif cmd == "/stats":
        today = datetime.now(BD).strftime("%Y-%m-%d")
        with db() as con:
            t = con.execute("SELECT COUNT(*), COALESCE(SUM(total),0) FROM orders WHERE created LIKE ? AND status!='cancelled'", (today + "%",)).fetchone()
            a = con.execute("SELECT COUNT(*), COALESCE(SUM(total),0) FROM orders WHERE status!='cancelled'").fetchone()
            d = con.execute("SELECT COUNT(*), COALESCE(SUM(total),0) FROM orders WHERE status='delivered'").fetchone()
        tg("sendMessage", chat_id=chat, parse_mode="HTML", text=(
            f"📊 <b>Today</b>: {t[0]} orders, {money(t[1])}\n"
            f"<b>All time</b>: {a[0]} orders, {money(a[1])}\n"
            f"<b>Delivered</b>: {d[0]} orders, {money(d[1])}"))


# ---------------------------------------------------------------- http api
_hits = {}


def limited(ip, limit=6, window=600):
    now = time.time()
    h = [t for t in _hits.get(ip, []) if now - t < window]
    if len(h) >= limit:
        _hits[ip] = h
        return True
    h.append(now)
    _hits[ip] = h
    return False


def clean(v, n=300):
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def new_id():
    while True:
        oid = "TS" + "".join(random.choices(string.digits, k=6))
        if not get_order(oid):
            return oid


def create_order(body, ip):
    d = shop()
    products = {p["id"]: p for p in d.get("products", [])}
    s = d.get("settings", {})
    name, phone = clean(body.get("name"), 80), clean(body.get("phone"), 20)
    address, city = clean(body.get("address")), clean(body.get("city"), 60)
    if not (name and address and city):
        return 400, {"error": "Please fill in your name, address and city."}
    digits = re.sub(r"\D", "", phone)
    if not re.fullmatch(r"(88)?01[3-9]\d{8}", digits):
        return 400, {"error": "Please enter a valid Bangladeshi phone number."}
    items = []
    for it in (body.get("items") or [])[:30]:
        p = products.get(str(it.get("id")))
        qty = int(it.get("qty") or 0)
        if not p or qty < 1 or qty > 20:
            continue
        if p.get("stock") is False:
            return 400, {"error": f"{p['n']} is out of stock."}
        items.append({"id": p["id"], "name": p["n"], "price": int(p["p"]), "qty": qty,
                      "size": clean(it.get("size"), 20), "color": clean(it.get("color"), 30)})
    if not items:
        return 400, {"error": "Your cart is empty."}
    outside = body.get("zone") == "outside"
    ship = int(s.get("ship_out", 130) if outside else s.get("ship_in", 70))
    subtotal = sum(i["price"] * i["qty"] for i in items)
    o = {"id": new_id(), "created": datetime.now(BD).strftime("%Y-%m-%d %H:%M"), "status": "pending",
         "name": name, "phone": phone, "email": clean(body.get("email"), 100), "address": address, "city": city,
         "zip": clean(body.get("zip"), 10), "zone": "Outside Dhaka" if outside else "Inside Dhaka",
         "payment": clean(body.get("payment"), 30) or "Cash on Delivery", "items": json.dumps(items, ensure_ascii=False),
         "subtotal": subtotal, "ship": ship, "total": subtotal + ship, "tg_msg": None, "ip": ip}
    with _db_lock, db() as con:
        con.execute(f"INSERT INTO orders({','.join(o)}) VALUES({','.join('?' * len(o))})", list(o.values()))
    threading.Thread(target=notify, args=(o,), daemon=True).start()
    return 200, {"ok": True, "id": o["id"], "subtotal": subtotal, "ship": ship, "total": o["total"], "items": items}


class H(BaseHTTPRequestHandler):
    server_version = "TSEmpire/1.0"

    def cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def send_json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def ip(self):
        return (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/health":
            return self.send_json(200, {"ok": True})
        if u.path == "/api/track":
            q = urllib.parse.parse_qs(u.query)
            oid = (q.get("id") or [""])[0].strip().upper()
            phone = re.sub(r"\D", "", (q.get("phone") or [""])[0])
            if limited("t" + self.ip(), 30, 600):
                return self.send_json(429, {"error": "Too many requests, try again later."})
            o = get_order(oid) if oid else None
            if not o or len(phone) < 4 or not re.sub(r"\D", "", o["phone"]).endswith(phone[-4:]):
                return self.send_json(404, {"error": "Order not found. Check the order ID and phone number."})
            return self.send_json(200, {"id": o["id"], "status": o["status"], "label": STATUSES.get(o["status"], o["status"]),
                                        "created": o["created"], "total": o["total"]})
        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/api/order":
            return self.send_json(404, {"error": "Not found"})
        if limited(self.ip()):
            return self.send_json(429, {"error": "Too many orders from this device. Please try again later or contact us on WhatsApp."})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 50000:
                return self.send_json(413, {"error": "Too large"})
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            code, res = create_order(body, self.ip())
        except Exception as e:
            print("order error:", e)
            code, res = 500, {"error": "Server error. Please order on WhatsApp."}
        self.send_json(code, res)

    def log_message(self, fmt, *args):
        print(self.ip(), fmt % args)


if __name__ == "__main__":
    threading.Thread(target=bot_loop, daemon=True).start()
    print(f"Order API on 127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
