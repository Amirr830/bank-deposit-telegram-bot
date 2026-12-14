
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import FastAPI, Request, HTTPException

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = os.getenv("OWNER_ID", "")
GROUP_ID = os.getenv("GROUP_ID", "")
SERVICE_URL = os.getenv("SERVICE_URL", "").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
DB_PATH = os.getenv("DB_PATH", "bot.db")

app = FastAPI()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed (
            update_id INTEGER PRIMARY KEY
        )
    """)
    return conn


def initialize():
    conn = db()
    row = conn.execute(
        "SELECT value FROM settings WHERE key='started_at'"
    ).fetchone()

    if not row:
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO settings VALUES ('started_at', ?)", (now,)
        )
        conn.commit()
    conn.close()


def active():
    conn = db()
    row = conn.execute(
        "SELECT value FROM settings WHERE key='started_at'"
    ).fetchone()
    conn.close()

    if not row:
        return False

    started = datetime.fromisoformat(row[0])
    return datetime.now(timezone.utc) < started + timedelta(days=7)


def normalize_digits(text):
    table = str.maketrans(
        "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
        "01234567890123456789"
    )
    return text.translate(table)


def extract_amount(text):
    text = normalize_digits(text)

    pattern = (
        r"(?:مبلغ|واریز|واریزی)"
        r"\s*[:：]?\s*"
        r"([\d,٬.]+)"
        r"\s*(ریال|تومان)"
    )

    match = re.search(pattern, text)

    if not match:
        return None

    raw = re.sub(r"[,٬.]", "", match.group(1))
    amount = int(raw)
    unit = match.group(2)

    if unit == "ریال":
        amount = amount // 10

    return amount


def extract_name(text):
    patterns = [
        r"(?:نام واریزکننده|نام پرداخت‌کننده|واریزکننده)"
        r"\s*[:：]\s*([^\n،]+)"
    ]

    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1).strip()

    return "در پیامک ذکر نشده"


async def telegram(method, data):
    if not BOT_TOKEN:
        return None

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"

    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(url, json=data)
        response.raise_for_status()
        result = response.json()

    if not result.get("ok"):
        raise RuntimeError("Telegram API error")

    return result.get("result")


async def send_text(chat_id, text):
    return await telegram("sendMessage", {
        "chat_id": chat_id,
        "text": text
    })


@app.on_event("startup")
async def startup():
    initialize()

    if BOT_TOKEN and SERVICE_URL and WEBHOOK_SECRET:
        await telegram("setWebhook", {
            "url": SERVICE_URL + "/telegram-webhook",
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": ["message"]
        })


@app.get("/")
async def home():
    return {"status": "running", "bot": "Bank Deposit Bot"}


@app.get("/health")
async def health():
    return {"status": "ok", "active": active()}


@app.post("/telegram-webhook")
async def webhook(request: Request):
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")

    update = await request.json()
    update_id = update.get("update_id")

    if update_id is not None:
        conn = db()
        exists = conn.execute(
            "SELECT 1 FROM processed WHERE update_id=?",
            (update_id,)
        ).fetchone()

        if exists:
            conn.close()
            return {"ok": True}

        conn.execute(
            "INSERT INTO processed VALUES (?)", (update_id,)
        )
        conn.commit()
        conn.close()

    message = update.get("message", {})
    if not message:
        return {"ok": True}

    user = message.get("from", {})
    user_id = str(user.get("id", ""))
    chat_id = str(message.get("chat", {}).get("id", ""))

    text = message.get("text") or message.get("caption") or ""

    if text.startswith("/id"):
        await send_text(
            chat_id,
            f"User ID: {user_id}\nChat ID: {chat_id}"
        )
        return {"ok": True}

    if text.startswith("/start"):
        await send_text(
            chat_id,
            "سلام! ربات دریافت گزارش واریزی فعال است.\n"
            "برای گزارش، پیامک واریز را برای من ارسال یا فوروارد کنید."
        )
        return {"ok": True}

    if not OWNER_ID or user_id != OWNER_ID:
        return {"ok": True}

    if not active():
        await send_text(chat_id, "مهلت هفت روزه ربات به پایان رسیده است.")
        return {"ok": True}

    amount = extract_amount(text)

    if amount not in (690000, 323000):
        await send_text(
            chat_id,
            "این پیام شامل یکی از دو مبلغ مجاز نیست "
            "یا مبلغ آن قابل تشخیص نیست."
        )
        return {"ok": True}

    if not GROUP_ID:
        await send_text(chat_id, "گروه هنوز تنظیم نشده است.")
        return {"ok": True}

    name = extract_name(text)

    report = (
        "💰 گزارش واریزی جدید\n\n"
        f"👤 واریزکننده: {name}\n"
        f"💵 مبلغ: {amount:,} تومان\n"
        "📌 منبع: پیامک ارسال‌شده توسط صاحب کارت\n"
        "⚠️ این گزارش تأیید مستقل بانکی نیست."
    )

    await send_text(GROUP_ID, report)
    await send_text(chat_id, "گزارش با موفقیت به گروه ارسال شد.")

    return {"ok": True}
