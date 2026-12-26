
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import FastAPI, Request, HTTPException


# =========================
# تنظیمات
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = os.getenv("OWNER_ID", "")
GROUP_ID = os.getenv("GROUP_ID", "")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
SERVICE_URL = os.getenv("SERVICE_URL", "")
DB_PATH = os.getenv("DB_PATH", "bot.db")

IRAN_TZ = timezone(timedelta(hours=3, minutes=30))

app = FastAPI()


# =========================
# دیتابیس
# =========================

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
    conn.commit()
    return conn


def initialize():
    conn = db()

    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'started_at'"
    ).fetchone()

    if not row:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            ("started_at", datetime.now(IRAN_TZ).isoformat())
        )

    conn.commit()
    conn.close()


def active():
    conn = db()

    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'started_at'"
    ).fetchone()

    conn.close()

    if not row:
        return False

    started_at = datetime.fromisoformat(row[0])
    now = datetime.now(IRAN_TZ)

    return now <= started_at + timedelta(days=7)


# =========================
# تبدیل تاریخ میلادی به شمسی
# =========================

PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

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


def persian_digits(value):
    return str(value).translate(PERSIAN_DIGITS)


def gregorian_to_jalali(gy, gm, gd):
    g_d_m = [
        0, 31, 59, 90, 120, 151,
        181, 212, 243, 273, 304, 334
    ]

    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621

    gy2 = gy + 1 if gm > 2 else gy

    days = (
        365 * gy
        + (gy2 + 3) // 4
        - (gy2 + 99) // 100
        + (gy2 + 399) // 400
        - 80
        + gd
        + g_d_m[gm - 1]
    )

    jy += 33 * (days // 12053)
    days %= 12053

    jy += 4 * (days // 1461)
    days %= 1461

    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365

    if days < 186:
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30

    return jy, jm, jd


def persian_date():
    now = datetime.now(IRAN_TZ)

    jy, jm, jd = gregorian_to_jalali(
        now.year,
        now.month,
        now.day
    )

    month_name = PERSIAN_MONTHS[jm - 1]

    return (
        f"{persian_digits(jd)} "
        f"{month_name} "
        f"{persian_digits(jy)}"
    )


# =========================
# ابزارهای تلگرام
# =========================

async def telegram(method, data=None):
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN تنظیم نشده است.")

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(url, json=data or {})
        response.raise_for_status()

        result = response.json()

        if not result.get("ok"):
            raise Exception(result.get("description", "Telegram API error"))

        return result


async def send_text(chat_id, text):
    return await telegram("sendMessage", {
        "chat_id": chat_id,
        "text": text
    })


# =========================
# استخراج نام واریزکننده
# =========================

def extract_name(text):
    name = text.strip()

    # حذف عبارت «نام واریزکننده :» از ابتدای پیام
    name = re.sub(
        r"^\s*نام\s*واریزکننده\s*[:：\-]?\s*",
        "",
        name,
        flags=re.IGNORECASE
    )

    return name.strip()


# =========================
# ثبت وب‌هوک
# =========================

@app.on_event("startup")
async def startup():
    initialize()

    if BOT_TOKEN and SERVICE_URL:
        await telegram("setWebhook", {
            "url": f"{SERVICE_URL.rstrip('/')}/telegram-webhook",
            "secret_token": WEBHOOK_SECRET
        })


# =========================
# مسیرهای اصلی
# =========================

# پشتیبانی از GET و HEAD برای مانیتورینگ UptimeRobot
@app.api_route("/", methods=["GET", "HEAD"])
async def home():
    return {"status": "running"}


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):

    if WEBHOOK_SECRET:
        secret = request.headers.get(
            "X-Telegram-Bot-Api-Secret-Token"
        )

        if secret != WEBHOOK_SECRET:
            raise HTTPException(
                status_code=403,
                detail="Invalid webhook secret"
            )

    update = await request.json()

    update_id = update.get("update_id")

    if update_id is not None:
        conn = db()

        try:
            conn.execute(
                "INSERT INTO processed (update_id) VALUES (?)",
                (update_id,)
            )
            conn.commit()

        except sqlite3.IntegrityError:
            conn.close()
            return {"ok": True}

        conn.close()

    message = update.get("message")

    if not message:
        return {"ok": True}

    chat = message.get("chat", {})
    user = message.get("from", {})

    chat_id = chat.get("id")
    user_id = user.get("id")

    text = message.get("text", "").strip()

    if not text:
        return {"ok": True}

    # فقط مالک ربات اجازه ارسال گزارش دارد
    if str(user_id) != str(OWNER_ID):
        return {"ok": True}

    # دستور شروع
    if text == "/start":
        await send_text(
            chat_id,
            "سلام! 👋\n\n"
            "برای ثبت گزارش، نام واریزکننده را ارسال کنید.\n\n"
            "مثال:\n"
            "نام واریزکننده : تست"
        )
        return {"ok": True}

    # نمایش شناسه کاربر
    if text == "/id":
        await send_text(
            chat_id,
            f"شناسه شما:\n{user_id}"
        )
        return {"ok": True}

    # بررسی اعتبار هفت‌روزه
    if not active():
        await send_text(
            chat_id,
            "مهلت استفاده از ربات به پایان رسیده است."
        )
        return {"ok": True}

    # استخراج نام
    name = extract_name(text)

    if not name:
        await send_text(
            chat_id,
            "لطفاً نام واریزکننده را وارد کنید."
        )
        return {"ok": True}

    if not GROUP_ID:
        await send_text(
            chat_id,
            "شناسه گروه تنظیم نشده است."
        )
        return {"ok": True}

    # ساخت گزارش
    report = (
        f"نام واریزکننده : {name}\n"
        f"تاریخ : {persian_date()}"
    )

    # ارسال گزارش به گروه
    await send_text(GROUP_ID, report)

    # پیام تأیید به مالک
    await send_text(
        chat_id,
        "گزارش با موفقیت به گروه ارسال شد. ✅"
    )

    return {"ok": True}
