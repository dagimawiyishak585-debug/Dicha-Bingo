import asyncio
import json
import os
import random
import sqlite3
from contextlib import asynccontextmanager
from typing import Dict, List, Set

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

DB_NAME = os.getenv("DB_NAME", "dicha_bingo.db")
ADMIN_SECRET = os.getenv("ADMIN_SECRET", "dicha_admin_secret_2026")
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BACKEND_URL = os.getenv("BACKEND_URL", "https://dicha-bingo-1-8xv6.onrender.com").rstrip("/")
MINI_APP_URL = os.getenv("MINI_APP_URL", "https://dagimawiyishak585-debug.github.io/Dicha-Bingo/")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "").lstrip("@")

COMMISSION_RATE = 0.20
DEFAULT_STAKE = float(os.getenv("DEFAULT_STAKE", "10"))
COUNTDOWN_SECONDS = int(os.getenv("COUNTDOWN_SECONDS", "60"))
CALL_INTERVAL_SECONDS = float(os.getenv("CALL_INTERVAL_SECONDS", "2.5"))


def get_db():
    conn = sqlite3.connect(DB_NAME, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def init_db():
    conn = get_db()
    c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            balance REAL DEFAULT 0.0,
            referred_by INTEGER,
            referrals INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS rounds (
            round_id INTEGER PRIMARY KEY AUTOINCREMENT,
            stake REAL,
            status TEXT,
            total_pool REAL DEFAULT 0.0,
            commission_amount REAL DEFAULT 0.0,
            prize_amount REAL DEFAULT 0.0,
            winner_id INTEGER,
            winner_username TEXT,
            winner_cartela INTEGER,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER,
            user_id INTEGER,
            username TEXT,
            cartela_no INTEGER,
            card_json TEXT,
            UNIQUE(round_id, cartela_no)
        );
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            type TEXT,
            amount REAL,
            note TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS payment_requests (
            req_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT,
            kind TEXT,
            amount REAL,
            details TEXT,
            status TEXT DEFAULT 'pending',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.close()


def register_or_update_user(user_id: int, username: str, referred_by: int | None = None) -> dict:
    conn = get_db()
    c = conn.cursor()
    c.execute("BEGIN IMMEDIATE")
    c.execute("SELECT user_id, username, balance, referrals FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if not row:
        ref = referred_by if (referred_by and referred_by != user_id) else None
        c.execute(
            "INSERT INTO users (user_id, username, balance, referred_by, referrals) VALUES (?, ?, 0.0, ?, 0)",
            (user_id, username, ref),
        )
        if ref:
            c.execute("SELECT user_id FROM users WHERE user_id = ?", (ref,))
            if c.fetchone():
                c.execute("UPDATE users SET referrals = referrals + 1, balance = balance + 5.0 WHERE user_id = ?", (ref,))
                c.execute(
                    "INSERT INTO transactions (user_id, type, amount, note) VALUES (?, 'referral', 5.0, ?)",
                    (ref, f"Referral {user_id}"),
                )
    else:
        c.execute("UPDATE users SET username = ? WHERE user_id = ?", (username, user_id))
    c.execute("SELECT user_id, username, balance, referrals FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    c.execute("COMMIT")
    conn.close()
    return dict(row)


def generate_card(seed: int) -> List[List]:
    rng = random.Random(seed)
    ranges = [(1, 15), (16, 30), (31, 45), (46, 60), (61, 75)]
    cols = [rng.sample(range(lo, hi + 1), 5) for lo, hi in ranges]
    return [
        ["FREE" if (r == 2 and c == 2) else cols[c][r] for c in range(5)]
        for r in range(5)
    ]


def check_bingo(card: List[List], called: Set[int]) -> bool:
    marked = lambda v: v == "FREE" or v in called
    for i in range(5):
        if all(marked(card[i][j]) for j in range(5)):
            return True
        if all(marked(card[j][i]) for j in range(5)):
            return True
    return all(marked(card[i][i]) for i in range(5)) or all(marked(card[i][4 - i]) for i in range(5))


class GameManager:
    def __init__(self):
        self.clients: Set[WebSocket] = set()
        self.round_id: int = 0
        self.status: str = "waiting"
        self.countdown: int = COUNTDOWN_SECONDS
        self.called_numbers: List[int] = []
        self.tickets: Dict[int, dict] = {}
        self.winner_info = None

    async def broadcast(self, payload: dict):
        dead = []
        msg = json.dumps(payload)
        for ws in list(self.clients):
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    def create_new_round(self):
        conn = get_db()
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT INTO rounds (stake, status) VALUES (?, 'waiting')", (DEFAULT_STAKE,))
        self.round_id = c.lastrowid
        c.execute("COMMIT")
        conn.close()
        self.status = "waiting"
        self.countdown = COUNTDOWN_SECONDS
        self.called_numbers = []
        self.tickets = {}
        self.winner_info = None

    def get_state(self):
        pool = round(len(self.tickets) * DEFAULT_STAKE, 2)
        return {
            "type": "state",
            "round_id": self.round_id,
            "status": self.status,
            "stake": DEFAULT_STAKE,
            "commission_rate": COMMISSION_RATE,
            "countdown": self.countdown,
            "total_pool": pool,
            "commission": round(pool * COMMISSION_RATE, 2),
            "prize_pool": round(pool * (1 - COMMISSION_RATE), 2),
            "taken_cartelas": list(self.tickets.keys()),
            "called_numbers": self.called_numbers,
            "winner": self.winner_info,
        }

    async def refund_round(self):
        conn = get_db()
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        for t in self.tickets.values():
            c.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (DEFAULT_STAKE, t["user_id"]))
            c.execute(
                "INSERT INTO transactions (user_id, type, amount, note) VALUES (?, 'refund', ?, ?)",
                (t["user_id"], DEFAULT_STAKE, f"Round #{self.round_id} refunded (<2 players)"),
            )
        c.execute("UPDATE rounds SET status = 'refunded' WHERE round_id = ?", (self.round_id,))
        c.execute("COMMIT")
        conn.close()
        await self.broadcast({"type": "refunded", "round_id": self.round_id, "message": "በቂ ተጫዋቾች ስላልነበሩ ገንዘብ ተመልሷል።"})

    async def run_loop(self):
        while True:
            self.create_new_round()
            await self.broadcast(self.get_state())

            while self.countdown > 0:
                await asyncio.sleep(1)
                self.countdown -= 1
                await self.broadcast({
                    "type": "tick",
                    "round_id": self.round_id,
                    "countdown": self.countdown,
                    "taken_cartelas": list(self.tickets.keys()),
                })

            if len(self.tickets) < 2:
                await self.refund_round()
                await asyncio.sleep(4)
                continue

            self.status = "running"
            total_pool = round(len(self.tickets) * DEFAULT_STAKE, 2)
            commission = round(total_pool * COMMISSION_RATE, 2)
            prize = round(total_pool - commission, 2)

            conn = get_db()
            c = conn.cursor()
            c.execute("BEGIN IMMEDIATE")
            c.execute(
                "UPDATE rounds SET status='running', total_pool=?, commission_amount=?, prize_amount=? WHERE round_id=?",
                (total_pool, commission, prize, self.round_id),
            )
            c.execute("COMMIT")
            conn.close()

            await self.broadcast({"type": "started", "total_pool": total_pool, "prize_pool": prize, "commission": commission})

            pool = list(range(1, 76))
            random.shuffle(pool)
            called_set = set()
            winner = None

            for num in pool:
                await asyncio.sleep(CALL_INTERVAL_SECONDS)
                self.called_numbers.append(num)
                called_set.add(num)
                await self.broadcast({"type": "number", "number": num, "called_numbers": self.called_numbers})

                for cartela_no, t in self.tickets.items():
                    if check_bingo(t["card"], called_set):
                        winner = (cartela_no, t)
                        break
                if winner:
                    break

            self.status = "finished"
            if winner:
                cartela_no, t = winner
                conn = get_db()
                c = conn.cursor()
                c.execute("BEGIN IMMEDIATE")
                c.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (prize, t["user_id"]))
                c.execute(
                    "INSERT INTO transactions (user_id, type, amount, note) VALUES (?, 'win', ?, ?)",
                    (t["user_id"], prize, f"Won Round #{self.round_id} Cartela #{cartela_no}"),
                )
                c.execute(
                    "UPDATE rounds SET status='finished', winner_id=?, winner_username=?, winner_cartela=? WHERE round_id=?",
                    (t["user_id"], t["username"], cartela_no, self.round_id),
                )
                c.execute("COMMIT")
                conn.close()

                self.winner_info = {
                    "user_id": t["user_id"],
                    "username": t["username"],
                    "cartela_no": cartela_no,
                    "prize": prize,
                    "commission": commission,
                }
                await self.broadcast({"type": "winner", "winner": self.winner_info})

            await asyncio.sleep(8)


manager = GameManager()
tg_app: Application | None = None


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return
    ref_id = None
    if context.args:
        try:
            ref_id = int(context.args[0])
        except ValueError:
            ref_id = None

    username = user.username or user.first_name or str(user.id)
    profile = register_or_update_user(user.id, username, ref_id)

    buttons = [
        [InlineKeyboardButton("🎮 Play Dicha Bingo", web_app=WebAppInfo(url=MINI_APP_URL))],
    ]
    if SUPPORT_USERNAME:
        buttons.append([InlineKeyboardButton("💬 Support", url=f"https://t.me/{SUPPORT_USERNAME}")])

    text = (
        f"እንኳን ወደ **Dicha-Bingo** በደህና መጡ!\n"
        f"ቀሪ ሂሳብ (Balance): **{profile['balance']:.2f}**\n"
        f"Referrals: **{profile['referrals']}**"
    )
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="Markdown")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global tg_app
    init_db()
    loop_task = asyncio.create_task(manager.run_loop())

    if BOT_TOKEN:
        tg_app = Application.builder().token(BOT_TOKEN).build()
        tg_app.add_handler(CommandHandler("start", cmd_start))
        await tg_app.initialize()
        await tg_app.start()
        webhook_url = f"{BACKEND_URL}/webhook/{BOT_TOKEN}"
        await tg_app.bot.set_webhook(url=webhook_url, drop_pending_updates=True)

    try:
        yield
    finally:
        loop_task.cancel()
        if tg_app:
            await tg_app.stop()
            await tg_app.shutdown()


app = FastAPI(title="Dicha-Bingo API", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])


class RegisterUserRequest(BaseModel):
    user_id: int
    username: str
    referred_by: int | None = None


class JoinRequest(BaseModel):
    user_id: int
    username: str
    cartela_no: int


class PaymentRequestIn(BaseModel):
    user_id: int
    username: str
    kind: str
    amount: float
    details: str


class AdminReviewRequest(BaseModel):
    secret: str
    req_id: int
    approve: bool


@app.get("/")
def root():
    return {"ok": True, "service": "Dicha-Bingo", "bot_enabled": bool(BOT_TOKEN), "mini_app": MINI_APP_URL}


@app.post("/webhook/{token}")
async def telegram_webhook(token: str, request: Request):
    if not BOT_TOKEN or token != BOT_TOKEN or tg_app is None:
        raise HTTPException(status_code=403, detail="Invalid bot token")
    data = await request.json()
    update = Update.de_json(data, tg_app.bot)
    await tg_app.process_update(update)
    return {"ok": True}


@app.get("/health")
def health():
    return {"ok": True, "round_id": manager.round_id, "status": manager.status}


@app.get("/api/state")
def api_state():
    return manager.get_state()


@app.post("/api/user/register")
def api_register_user(req: RegisterUserRequest):
    return register_or_update_user(req.user_id, req.username, req.referred_by)


@app.get("/api/user/{user_id}")
def api_user(user_id: int):
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT user_id, username, balance, referrals FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    return dict(row)


@app.post("/api/join")
async def api_join(req: JoinRequest):
    if manager.status != "waiting":
        raise HTTPException(status_code=400, detail="ጨዋታው ቀድሞ ጀምሯል። የሚቀጥለውን ዙር ይጠብቁ።")
    if not (1 <= req.cartela_no <= 50):
        raise HTTPException(status_code=400, detail="ካርቴላ ከ 1-50 መሆን አለበት።")
    if req.cartela_no in manager.tickets:
        raise HTTPException(status_code=400, detail="ይህ ካርቴላ ተይዟል።")

    conn = get_db()
    c = conn.cursor()
    c.execute("BEGIN IMMEDIATE")
    c.execute("SELECT balance FROM users WHERE user_id = ?", (req.user_id,))
    row = c.fetchone()
    if not row or row["balance"] < DEFAULT_STAKE:
        c.execute("ROLLBACK")
        conn.close()
        raise HTTPException(status_code=400, detail="በቂ ቀሪ ሂሳብ የለዎትም።")

    card = generate_card(manager.round_id * 1000 + req.cartela_no)
    try:
        c.execute(
            "INSERT INTO tickets (round_id, user_id, username, cartela_no, card_json) VALUES (?, ?, ?, ?, ?)",
            (manager.round_id, req.user_id, req.username, req.cartela_no, json.dumps(card)),
        )
    except sqlite3.IntegrityError:
        c.execute("ROLLBACK")
        conn.close()
        raise HTTPException(status_code=400, detail="ይህ ካርቴላ ተይዟል።")

    new_bal = round(row["balance"] - DEFAULT_STAKE, 2)
    c.execute("UPDATE users SET balance = ?, username = ? WHERE user_id = ?", (new_bal, req.username, req.user_id))
    c.execute(
        "INSERT INTO transactions (user_id, type, amount, note) VALUES (?, 'bet', ?, ?)",
        (req.user_id, -DEFAULT_STAKE, f"Round #{manager.round_id} Cartela #{req.cartela_no}"),
    )
    c.execute("COMMIT")
    conn.close()

    manager.tickets[req.cartela_no] = {"user_id": req.user_id, "username": req.username, "card": card}
    await manager.broadcast(manager.get_state())
    return {"ok": True, "cartela_no": req.cartela_no, "card": card, "balance": new_bal}


@app.post("/api/payments/request")
def api_payment_request(req: PaymentRequestIn):
    if req.kind not in ("deposit", "withdraw") or req.amount <= 0:
        raise HTTPException(status_code=400, detail="Invalid payment request")
    conn = get_db()
    c = conn.cursor()
    c.execute("BEGIN IMMEDIATE")
    if req.kind == "withdraw":
        c.execute("SELECT balance FROM users WHERE user_id = ?", (req.user_id,))
        row = c.fetchone()
        if not row or row["balance"] < req.amount:
            c.execute("ROLLBACK")
            conn.close()
            raise HTTPException(status_code=400, detail="በቂ ቀሪ ሂሳብ የለዎትም።")
        c.execute("UPDATE users SET balance = balance - ? WHERE user_id = ?", (req.amount, req.user_id))
    c.execute(
        "INSERT INTO payment_requests (user_id, username, kind, amount, details, status) VALUES (?, ?, ?, ?, ?, 'pending')",
        (req.user_id, req.username, req.kind, req.amount, req.details),
    )
    req_id = c.lastrowid
    c.execute("COMMIT")
    conn.close()
    return {"ok": True, "req_id": req_id}


@app.get("/api/admin/payments/pending")
def api_pending(secret: str):
    if secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Unauthorized")
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM payment_requests WHERE status = 'pending' ORDER BY req_id ASC LIMIT 20")
    rows = [dict(r) for r in c.fetchall()]
    conn.close()
    return {"items": rows}


@app.post("/api/admin/payments/review")
def api_admin_review(req: AdminReviewRequest):
    if req.secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Unauthorized")
    conn = get_db()
    c = conn.cursor()
    c.execute("BEGIN IMMEDIATE")
    c.execute("SELECT * FROM payment_requests WHERE req_id = ?", (req.req_id,))
    pr = c.fetchone()
    if not pr or pr["status"] != "pending":
        c.execute("ROLLBACK")
        conn.close()
        raise HTTPException(status_code=400, detail="Request not pending")

    new_status = "approved" if req.approve else "rejected"
    if pr["kind"] == "deposit" and req.approve:
        c.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (pr["amount"], pr["user_id"]))
        c.execute("INSERT INTO transactions (user_id, type, amount, note) VALUES (?, 'deposit', ?, ?)", (pr["user_id"], pr["amount"], f"Req #{req.req_id}"))
    elif pr["kind"] == "withdraw" and not req.approve:
        c.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (pr["amount"], pr["user_id"]))
        c.execute("INSERT INTO transactions (user_id, type, amount, note) VALUES (?, 'refund', ?, ?)", (pr["user_id"], pr["amount"], f"Rejected withdraw #{req.req_id}"))

    c.execute("UPDATE payment_requests SET status = ? WHERE req_id = ?", (new_status, req.req_id))
    c.execute("COMMIT")
    conn.close()
    return {"ok": True, "req_id": req.req_id, "status": new_status, "user_id": pr["user_id"], "kind": pr["kind"], "amount": pr["amount"]}


@app.get("/api/admin/revenue")
def api_admin_revenue(secret: str):
    if secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Unauthorized")
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT COUNT(*) as rounds, COALESCE(SUM(total_pool), 0) as total_pool, COALESCE(SUM(commission_amount), 0) as total_commission FROM rounds WHERE status = 'finished'")
    row = dict(c.fetchone())
    conn.close()
    return row


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    manager.clients.add(ws)
    try:
        await ws.send_text(json.dumps(manager.get_state()))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.clients.discard(ws)
