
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


IRAN_TZ = timezone(timedelta(hours=3, minutes=30))

PERSIAN_DIGITS = str.maketrans(
    "0123456789",
    "۰۱۲۳۴۵۶۷۸۹"
)

PERSIAN_MONTHS = [
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند"
]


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

    conn.execute("""
        CREATE TABLE IF NOT EXISTS pending_names (
            user_id TEXT PRIMARY KEY,
            name TEXT NOT NULL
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
            "INSERT INTO settings VALUES ('started_at', ?)",
            (now,)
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

    return datetime.now(timezone.utc) < (
        started + timedelta(days=7)
    )


def normalize_digits(text):
    table = str.maketrans(
        "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
        "01234567890123456789"
    )

    return text.translate(table)


def persian_digits(text):
    return str(text).translate(PERSIAN_DIGITS)


def format_amount(amount):
    formatted = f"{amount:,}".replace(",", "٬")

    return persian_digits(formatted)


def gregorian_to_jalali(gy, gm, gd):

    g_month_days = [
        31, 28, 31, 30, 31, 30,
        31, 31, 30, 31, 30, 31
    ]

    gy2 = gy - 1600
    gm2 = gm - 1
    gd2 = gd - 1

    g_day_no = (
        365 * gy2
        + (gy2 + 3) // 4
        - (gy2 + 99) // 100
        + (gy2 + 399) // 400
    )

    for i in range(gm2):
        g_day_no += g_month_days[i]

    if gm2 > 1 and (
        gy % 4 == 0
        and (gy % 100 != 0 or gy % 400 == 0)
    ):
        g_day_no += 1

    g_day_no += gd2

    j_day_no = g_day_no - 79

    j_np = j_day_no // 12053

    j_day_no %= 12053

    jy = 979 + 33 * j_np + 4 * (j_day_no // 1461)

    j_day_no %= 1461

    if j_day_no >= 366:
        jy += (j_day_no - 1) // 365
        j_day_no = (j_day_no - 1) % 365

    if j_day_no < 186:
        jm = 1 + j_day_no // 31
        jd = 1 + j_day_no % 31

    else:
        jm = 7 + (j_day_no - 186) // 30
        jd = 1 + (j_day_no - 186) % 30

    return jy, jm, jd


def persian_date():
    now = datetime.now(IRAN_TZ)

    jy, jm, jd = gregorian_to_jalali(
        now.year,
        now.month,
        now.day
    )

    day = persian_digits(jd)
    year = persian_digits(jy)

    month = PERSIAN_MONTHS[jm - 1]

    return f"{day} {month} {year}"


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
        r"\s*[:：]\s*([^\r\n،]+)"
    ]

    for pattern in patterns:
        match = re.search(pattern, text)

        if match:
            name = match.group(1).strip()

            if name:
                return name

    return None


def save_pending_name(user_id, name):
    conn = db()

    conn.execute(
        """
        INSERT OR REPLACE INTO pending_names (user_id, name)
        VALUES (?, ?)
        """,
        (user_id, name)
    )

    conn.commit()
    conn.close()


def get_pending_name(user_id):
    conn = db()

    row = conn.execute(
        "SELECT name FROM pending_names WHERE user_id=?",
        (user_id,)
    ).fetchone()

    conn.close()

    return row[0] if row else None


def clear_pending_name(user_id):
    conn = db()

    conn.execute(
        "DELETE FROM pending_names WHERE user_id=?",
        (user_id,)
    )

    conn.commit()
    conn.close()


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
    return {
        "status": "running",
        "bot": "Bank Deposit Bot"
    }


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "active": active()
    }


@app.post("/telegram-webhook")
async def webhook(request: Request):

    if request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token"
    ) != WEBHOOK_SECRET:
        raise HTTPException(
            status_code=403,
            detail="Forbidden"
        )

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
            "INSERT INTO processed VALUES (?)",
            (update_id,)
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
            "ابتدا نام واریزکننده را برای من ارسال کنید.\n"
            "سپس پیامک واریز را ارسال یا فوروارد کنید."
        )
        return {"ok": True}

    if not OWNER_ID or user_id != OWNER_ID:
        return {"ok": True}

    if not active():
        await send_text(
            chat_id,
            "مهلت هفت روزه ربات به پایان رسیده است."
        )
        return {"ok": True}

    amount = extract_amount(text)

    # اگر پیام مبلغ معتبر نداشته باشد،
    # نام ارسال‌شده توسط صاحب کارت ذخیره می‌شود.

    if amount is None:

        bank_keywords = (
            "مبلغ",
            "واریز",
            "واریزی",
            "تومان",
            "ریال"
        )

        if any(keyword in text for keyword in bank_keywords):
            await send_text(
                chat_id,
                "مبلغ پیام قابل تشخیص نیست. لطفاً پیامک را بررسی کنید."
            )
            return {"ok": True}

        name = text.strip()

        if not name or name.startswith("/"):
            return {"ok": True}

        save_pending_name(user_id, name)

        await send_text(
            chat_id,
            f"نام واریزکننده ذخیره شد: {name}\n\n"
            "حالا پیامک واریز را ارسال یا فوروارد کنید."
        )

        return {"ok": True}

    if amount not in (690000, 323000):
        await send_text(
            chat_id,
            "این پیام شامل یکی از دو مبلغ مجاز نیست "
            "یا مبلغ آن قابل تشخیص نیست."
        )
        return {"ok": True}

    if not GROUP_ID:
        await send_text(
            chat_id,
            "گروه هنوز تنظیم نشده است."
        )
        return {"ok": True}

    # ابتدا نام داخل پیامک بررسی می‌شود.
    # در صورت نبودن، نام ذخیره‌شده استفاده می‌شود.

    name = extract_name(text)

    if not name:
        name = get_pending_name(user_id)

    if not name:
        await send_text(
            chat_id,
            "نام واریزکننده مشخص نیست.\n"
            "ابتدا نام واریزکننده را برای من ارسال کنید، "
            "سپس پیامک را دوباره بفرستید."
        )
        return {"ok": True}

    date = persian_date()

    report = (
        "💰 گزارش واریزی جدید\n\n"
        f"نام واریزکننده : {name}\n"
        f"مبلغ : {format_amount(amount)} تومان\n"
        f"تاریخ : {date}"
    )

    # ابتدا ارسال به گروه انجام می‌شود.
    # فقط بعد از ارسال موفق، نام ذخیره‌شده پاک می‌شود.

    await send_text(GROUP_ID, report)

    clear_pending_name(user_id)

    await send_text(
        chat_id,
        "گزارش با موفقیت به گروه ارسال شد. ✅"
    )

    return {"ok": True}
