import hashlib
import os
import re
import sqlite3
from io import BytesIO
from flask import Flask, request
import pytesseract
from PIL import Image, ImageOps
import requests

DEFAULT_BOT_TOKEN = "8917543209:AAFfsdu76fofHv0R3FKaaYPpn2xCBC0eNYU"
BOT_TOKEN = (os.environ.get("BOT_TOKEN") or DEFAULT_BOT_TOKEN).strip()
DB_PATH = (os.environ.get("DB_PATH") or "receipts.db").strip()
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

app = Flask(__name__)


def init_db() -> None:
    global DB_PATH
    try:
        db_dir = os.path.dirname(os.path.abspath(DB_PATH))
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        conn = sqlite3.connect(DB_PATH)
    except PermissionError:
        DB_PATH = "receipts.db"
        conn = sqlite3.connect(DB_PATH)

    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS checked_receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_id TEXT UNIQUE,
            img_hash TEXT,
            provider TEXT,
            amount TEXT,
            chat_id INTEGER,
            user_id INTEGER,
            caption TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.commit()
    conn.close()


def is_duplicate(tx_id: str | None, img_hash: str) -> tuple[bool, str | None]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    if tx_id:
        cur.execute("SELECT created_at FROM checked_receipts WHERE tx_id = ?", (tx_id,))
        row = cur.fetchone()
        if row:
            conn.close()
            return True, f"Transaction ID (<code>{tx_id}</code>) ကို အရင်က စစ်ပြီးသားဖြစ်ပါတယ်။ ({row[0]})"

    cur.execute("SELECT created_at FROM checked_receipts WHERE img_hash = ?", (img_hash,))
    row = cur.fetchone()
    conn.close()

    if row:
        return True, f"ဒီပြေစာ
