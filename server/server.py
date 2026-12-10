#!/usr/bin/env python3
"""TS Empire order server + Telegram bot.

- POST /api/order   -> saves order in SQLite, sends it to the admin on Telegram
- GET  /api/track   -> order status by order id + phone
- GET  /health      -> ok
Telegram (admin only): menu buttons, 50 orders per page, status buttons on every order

Only the Python standard library is used. Settings come from server/.env:
  BOT_TOKEN=123:abc
  ADMIN_ID=6931386172
  PORT=8080            (optional)
"""
import json, os, re, sqlite3, threading, time, urllib.request, urllib.parse, urllib.error, random, string, html, hashlib, hmac, secrets, base64, sys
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


def set_env(key, value):
    path = os.path.join(HERE, ".env")
    lines = open(path, encoding="utf-8").read().splitlines() if os.path.exists(path) else []
    lines = [l for l in lines if not l.startswith(key + "=")] + [f"{key}={value}"]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    return f"pbkdf2${salt}$" + hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200000).hex()


if len(sys.argv) >= 2 and sys.argv[1] == "--set-admin":
    if len(sys.argv) != 4:
        raise SystemExit("Usage: python3 server.py --set-admin USERNAME 'PASSWORD'")
    set_env("ADMIN_USER", sys.argv[2]); set_env("ADMIN_PASS_HASH", hash_pw(sys.argv[3]))
    print("✔ Admin username and password saved. Now run: pm2 restart ts-orders"); sys.exit(0)
if len(sys.argv) >= 2 and sys.argv[1] == "--set-github":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: python3 server.py --set-github 'github_pat_...'")
    set_env("GH_TOKEN", sys.argv[2])
    print("✔ GitHub token saved. Now run: pm2 restart ts-orders"); sys.exit(0)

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

ADMIN_USER = os.environ.get("ADMIN_USER", "")
ADMIN_PASS_HASH = os.environ.get("ADMIN_PASS_HASH", "")
GH_TOKEN = os.environ.get("GH_TOKEN", "")
GH_REPO = os.environ.get("GH_REPO", "mrwokitoki11-crypto/ts-empire")
GH_BRANCHES = ["main", "gh-pages"]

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
    con.execute("CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, expires REAL)")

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


MENU = {"keyboard": [
    [{"text": "📋 All orders"}, {"text": "🕒 Pending"}],
    [{"text": "✅ Confirmed"}, {"text": "🚚 Shipped"}],
    [{"text": "📦 Delivered"}, {"text": "❌ Cancelled"}],
    [{"text": "📊 Stats"}, {"text": "🔍 Find order"}]],
    "resize_keyboard": True, "is_persistent": True}
MENU_FILTER = {"📋 All orders": "all", "🕒 Pending": "pending", "✅ Confirmed": "confirmed",
               "🚚 Shipped": "shipped", "📦 Delivered": "delivered", "❌ Cancelled": "cancelled"}
PER_PAGE = 50
ICON = {"pending": "🕒", "confirmed": "✅", "shipped": "🚚", "delivered": "📦", "cancelled": "❌"}


def bot_loop():
    offset = 0
    tg("setMyCommands", commands=[
        {"command": "start", "description": "Show the menu buttons"},
        {"command": "orders", "description": "All orders (50 per page)"},
        {"command": "pending", "description": "Orders not yet confirmed"},
        {"command": "stats", "description": "Sales summary"}])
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


def order_list(flt, page):
    with db() as con:
        if flt == "all":
            total = con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            rows = con.execute("SELECT id,status,total,name FROM orders ORDER BY created DESC, rowid DESC LIMIT ? OFFSET ?",
                               (PER_PAGE, page * PER_PAGE)).fetchall()
        else:
            total = con.execute("SELECT COUNT(*) FROM orders WHERE status=?", (flt,)).fetchone()[0]
            rows = con.execute("SELECT id,status,total,name FROM orders WHERE status=? ORDER BY created DESC, rowid DESC LIMIT ? OFFSET ?",
                               (flt, PER_PAGE, page * PER_PAGE)).fetchall()
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    title = "📋 All orders" if flt == "all" else STATUSES.get(flt, flt) + " orders"
    if not rows:
        return f"{title}\n\nNo orders here yet.", None
    text = f"<b>{title}</b>  ({total} total, page {page + 1}/{pages})\nTap an order to open it 👇"
    kb = [[{"text": f"{ICON.get(r['status'], '•')} {r['id']} · {money(r['total'])} · {r['name'][:18]}",
            "callback_data": f"o:{r['id']}"}] for r in rows]
    nav = []
    if page > 0:
        nav.append({"text": "◀ Previous 50", "callback_data": f"l:{flt}:{page - 1}"})
    if page + 1 < pages:
        nav.append({"text": "Next 50 ▶", "callback_data": f"l:{flt}:{page + 1}"})
    if nav:
        kb.append(nav)
    return text, {"inline_keyboard": kb}


def stats_text():
    today = datetime.now(BD).strftime("%Y-%m-%d")
    with db() as con:
        t = con.execute("SELECT COUNT(*), COALESCE(SUM(total),0) FROM orders WHERE created LIKE ? AND status!='cancelled'", (today + "%",)).fetchone()
        a = con.execute("SELECT COUNT(*), COALESCE(SUM(total),0) FROM orders WHERE status!='cancelled'").fetchone()
        by = dict(con.execute("SELECT status, COUNT(*) FROM orders GROUP BY status").fetchall())
        d = con.execute("SELECT COALESCE(SUM(total),0) FROM orders WHERE status='delivered'").fetchone()[0]
    return (f"📊 <b>Today</b>: {t[0]} orders, {money(t[1])}\n"
            f"<b>All time</b>: {a[0]} orders, {money(a[1])}\n"
            f"<b>Delivered money</b>: {money(d)}\n\n"
            + "\n".join(f"{STATUSES[k]}: {by.get(k, 0)}" for k in STATUSES))


def send_order(chat, oid):
    o = get_order(oid)
    if not o:
        tg("sendMessage", chat_id=chat, text=f"Order {html.escape(oid)} not found.", parse_mode="HTML")
        return
    tg("sendMessage", chat_id=chat, text=order_text(o), parse_mode="HTML",
       disable_web_page_preview=True, reply_markup=keyboard(o["id"]))


def handle_update(u):
    if "callback_query" in u:
        q = u["callback_query"]
        if q["from"]["id"] not in ADMIN_IDS:
            tg("answerCallbackQuery", callback_query_id=q["id"], text="Not allowed")
            return
        data = q.get("data") or ""
        chat, mid = q["message"]["chat"]["id"], q["message"]["message_id"]
        parts = data.split(":")
        if len(parts) == 3 and parts[0] == "st" and parts[2] in STATUSES:
            with _db_lock, db() as con:
                con.execute("UPDATE orders SET status=? WHERE id=?", (parts[2], parts[1]))
            o = get_order(parts[1])
            if o:
                tg("editMessageText", chat_id=chat, message_id=mid, text=order_text(o), parse_mode="HTML",
                   disable_web_page_preview=True, reply_markup=keyboard(o["id"]))
            tg("answerCallbackQuery", callback_query_id=q["id"], text=f"{parts[1]}: {STATUSES[parts[2]]}")
        elif len(parts) == 2 and parts[0] == "o":
            tg("answerCallbackQuery", callback_query_id=q["id"])
            send_order(chat, parts[1])
        elif len(parts) == 3 and parts[0] == "l" and parts[2].isdigit():
            text, kb = order_list(parts[1], int(parts[2]))
            tg("editMessageText", chat_id=chat, message_id=mid, text=text, parse_mode="HTML", reply_markup=kb)
            tg("answerCallbackQuery", callback_query_id=q["id"])
        else:
            tg("answerCallbackQuery", callback_query_id=q["id"])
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
    found = re.search(r"\bTS\d{6}\b", text.upper())
    if cmd in ("/start", "/menu"):
        tg("sendMessage", chat_id=chat, parse_mode="HTML", reply_markup=MENU, text=(
            "👑 <b>TS Empire order bot</b>\nNew website orders come here automatically.\n"
            "Use the buttons below 👇"))
    elif text in MENU_FILTER or cmd in ("/orders", "/pending"):
        flt = MENU_FILTER.get(text) or ("pending" if cmd == "/pending" else "all")
        t, kb = order_list(flt, 0)
        tg("sendMessage", chat_id=chat, text=t, parse_mode="HTML", reply_markup=kb or MENU)
    elif text == "📊 Stats" or cmd == "/stats":
        tg("sendMessage", chat_id=chat, text=stats_text(), parse_mode="HTML", reply_markup=MENU)
    elif text == "🔍 Find order":
        tg("sendMessage", chat_id=chat, text="Send the order ID, e.g. <code>TS123456</code>", parse_mode="HTML",
           reply_markup={"force_reply": True, "input_field_placeholder": "TS123456"})
    elif found:
        send_order(chat, found.group(0))
    else:
        tg("sendMessage", chat_id=chat, text="Use the buttons below 👇 or send an order ID like TS123456.", reply_markup=MENU)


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


# ---------------------------------------------------------------- admin (website admin panel)
def check_login(user, pw):
    if not ADMIN_USER or not ADMIN_PASS_HASH:
        return False
    try:
        _, salt, _h = ADMIN_PASS_HASH.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(user.strip().lower(), ADMIN_USER.lower()) & hmac.compare_digest(hash_pw(pw, salt), ADMIN_PASS_HASH)


def new_session():
    tok = secrets.token_urlsafe(32)
    with _db_lock, db() as con:
        con.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
        con.execute("INSERT INTO sessions VALUES(?,?)", (tok, time.time() + 30 * 86400))
    return tok


def session_ok(tok):
    if not tok:
        return False
    with db() as con:
        r = con.execute("SELECT expires FROM sessions WHERE token=?", (tok,)).fetchone()
    return bool(r and r[0] > time.time())


def gh(method, path, body=None):
    req = urllib.request.Request(f"https://api.github.com/repos/{GH_REPO}/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ts-empire-server",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, {}


_gh_lock = threading.Lock()


def gh_put(path, b64, msg):
    with _gh_lock:
        for br in GH_BRANCHES:
            for attempt in range(3):
                code, cur = gh("GET", f"contents/{path}?ref={br}")
                sha = cur.get("sha") if code == 200 else None
                body = {"message": msg, "content": b64, "branch": br}
                if sha:
                    body["sha"] = sha
                code, res = gh("PUT", f"contents/{path}", body)
                if code in (200, 201):
                    break
                if code not in (409, 422) or attempt == 2:
                    raise RuntimeError(f"GitHub {code}: {res.get('message', '')}")
                time.sleep(1)


def admin_action(path, body):
    if path == "/admin/shop":
        code, f = gh("GET", f"contents/shop.json?ref=main")
        if code != 200:
            return 502, {"error": f"GitHub {code}: {f.get('message', '')}"}
        return 200, {"shop": json.loads(base64.b64decode(f["content"]).decode("utf-8"))}
    if path == "/admin/upload":
        p, b64 = str(body.get("path", "")), str(body.get("b64", ""))
        if not re.fullmatch(r"images/[A-Za-z0-9_-]{1,80}\.jpg", p) or not b64:
            return 400, {"error": "Bad photo"}
        gh_put(p, b64, "Admin: upload photo")
        return 200, {"ok": True, "path": p}
    if path == "/admin/save":
        shop_data = body.get("shop")
        if not isinstance(shop_data, dict) or not isinstance(shop_data.get("products"), list):
            return 400, {"error": "Bad data"}
        gh_put("shop.json", base64.b64encode(json.dumps(shop_data, ensure_ascii=False, indent=1).encode("utf-8")).decode(), "Admin: update products")
        _shop["data"], _shop["t"] = shop_data, time.time()
        return 200, {"ok": True}
    return 404, {"error": "Not found"}


class H(BaseHTTPRequestHandler):
    server_version = "TSEmpire/1.0"

    def cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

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
        if u.path == "/admin/shop":
            return self.admin(u.path, {})
        self.send_json(404, {"error": "Not found"})

    def body(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("too large")
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    def admin(self, path, body):
        tok = (self.headers.get("Authorization") or "").replace("Bearer ", "").strip()
        if not session_ok(tok):
            return self.send_json(401, {"error": "Please log in again."})
        if not GH_TOKEN:
            return self.send_json(500, {"error": "GitHub token is not set on the server (run --set-github)."})
        try:
            code, res = admin_action(path, body)
        except Exception as e:
            print("admin error:", e)
            code, res = 502, {"error": str(e)[:200]}
        self.send_json(code, res)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/admin/login":
            if limited("l" + self.ip(), 8, 900):
                return self.send_json(429, {"error": "Too many tries. Wait 15 minutes."})
            try:
                b = self.body(2000)
            except Exception:
                return self.send_json(400, {"error": "Bad request"})
            if not ADMIN_PASS_HASH:
                return self.send_json(500, {"error": "Admin login is not set on the server (run --set-admin)."})
            if not check_login(str(b.get("user", "")), str(b.get("pass", ""))):
                time.sleep(1)
                return self.send_json(401, {"error": "Wrong username or password."})
            return self.send_json(200, {"token": new_session()})
        if path == "/admin/logout":
            tok = (self.headers.get("Authorization") or "").replace("Bearer ", "").strip()
            with _db_lock, db() as con:
                con.execute("DELETE FROM sessions WHERE token=?", (tok,))
            return self.send_json(200, {"ok": True})
        if path in ("/admin/upload", "/admin/save"):
            try:
                b = self.body(15_000_000)
            except Exception:
                return self.send_json(413, {"error": "Photo too large"})
            return self.admin(path, b)
        if path != "/api/order":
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
