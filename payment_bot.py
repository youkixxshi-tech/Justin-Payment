import hashlib
import os
import re
import sqlite3
import threading
import time
from io import BytesIO
from flask import Flask
from PIL import Image, ImageOps
import requests

DEFAULT_BOT_TOKEN = "8917543209:AAFfsdu76fofHv0R3FKaaYPpn2xCBC0eNYU"
BOT_TOKEN = (os.environ.get("BOT_TOKEN") or DEFAULT_BOT_TOKEN).strip()
DB_PATH = (os.environ.get("DB_PATH") or "receipts.db").strip()
OCR_API_KEY = (os.environ.get("OCR_API_KEY") or "helloworld").strip()
PORT = int(os.environ.get("PORT", "10000"))

# ကိုယ့် Wave / KBZPay အကောင့်ရဲ့ နာမည် သို့မဟုတ် ဖုန်းနံပါတ်/ဂဏန်းများ (lowercase ဖြင့် ထည့်ပါ)
# ဥပမာ - ["justin kyle", "09123456789"]
ALLOWED_RECEIVERS: list[str] = []

# True ပြောင်းထားရင် ပြေစာထဲမှာ ကိုယ့် receiver အချက်အလက် မပါရင် Manual စစ်ဆေးရန် ခွဲထုတ်ပါမယ်
STRICT_RECEIVER_CHECK = False

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
OCR_API_URL = "https://api.ocr.space/parse/image"
MYANMAR_DIGITS = str.maketrans("၀၁၂၃၄၅၆၇၈၉", "0123456789")

app = Flask(__name__)


def init_db() -> None:
    global DB_PATH
    try:
        db_dir = os.path.dirname(os.path.abspath(DB_PATH))
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        conn = sqlite3.connect(DB_PATH)
    except Exception:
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
            status TEXT DEFAULT 'verified',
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
        cur.execute("SELECT created_at, status FROM checked_receipts WHERE tx_id = ?", (tx_id,))
        row = cur.fetchone()
        if row:
            conn.close()
            return True, f"Transaction ID (<code>{tx_id}</code>) ကို အရင်က စစ်ပြီးသားဖြစ်ပါတယ်။ ({row[0]} | {row[1]})"

    cur.execute("SELECT created_at, status FROM checked_receipts WHERE img_hash = ?", (img_hash,))
    row = cur.fetchone()
    conn.close()

    if row:
        return True, f"ဒီပြေစာပုံကို အရင်က အသုံးပြုပြီးသားဖြစ်ပါတယ်။ ({row[0]} | {row[1]})"

    return False, None


def save_receipt(
    tx_id: str | None,
    img_hash: str,
    provider: str,
    amount: str,
    status: str,
    chat_id: int,
    user_id: int | None,
    caption: str,
) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT OR IGNORE INTO checked_receipts
        (tx_id, img_hash, provider, amount, status, chat_id, user_id, caption)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (tx_id, img_hash, provider, amount, status, chat_id, user_id, caption),
    )
    conn.commit()
    conn.close()


def compress_image_for_ocr(img_bytes: bytes) -> bytes:
    image = Image.open(BytesIO(img_bytes)).convert("RGB")
    w, h = image.size
    if max(w, h) > 1600:
        scale = 1600 / max(w, h)
        image = image.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
    gray = ImageOps.grayscale(image)

    data = b""
    for quality in (80, 65, 50, 35):
        buf = BytesIO()
        gray.save(buf, format="JPEG", quality=quality, optimize=True)
        data = buf.getvalue()
        if len(data) < 950_000:
            return data
    return data


def extract_ocr_text(img_bytes: bytes) -> str:
    jpeg_bytes = compress_image_for_ocr(img_bytes)
    files = {"file": ("receipt.jpg", jpeg_bytes, "image/jpeg")}
    data = {
        "apikey": OCR_API_KEY,
        "language": "eng",
        "isOverlayRequired": False,
        "OCREngine": 2,
    }
    resp = requests.post(OCR_API_URL, files=files, data=data, timeout=30)
    resp.raise_for_status()
    result = resp.json()

    if result.get("IsErroredOnProcessing"):
        err_msg = result.get("ErrorMessage") or ["OCR processing failed"]
        raise RuntimeError(", ".join(err_msg) if isinstance(err_msg, list) else str(err_msg))

    parsed_results = result.get("ParsedResults") or []
    if not parsed_results:
        return ""
    return parsed_results[0].get("ParsedText") or ""


def normalize_text(text: str) -> str:
    return text.translate(MYANMAR_DIGITS)


def check_receiver_match(norm_text: str) -> bool:
    if not STRICT_RECEIVER_CHECK or not ALLOWED_RECEIVERS:
        return True
    low = norm_text.lower()
    compact_text = re.sub(r"\s+", " ", low)
    for item in ALLOWED_RECEIVERS:
        target = normalize_text(item).strip().lower()
        if target and target in compact_text:
            return True
    return False


def parse_receipt(raw_text: str) -> dict:
    norm = normalize_text(raw_text)
    low = norm.lower()

    if "kbzpay" in low or "kbz" in low or "transfer to" in low:
        provider = "KBZPay"
    elif "wave" in low or "wavemoney" in low or "receipt by wave" in low or "ကျပ်" in norm:
        provider = "Wave"
    else:
        provider = "Unknown"

    digits_only_space = re.sub(r"[^0-9\s]", " ", norm)
    tx_candidates = re.findall(r"\b(\d{10,25})\b", digits_only_space)
    tx_id = None
    for cand in tx_candidates:
        if not (len(cand) == 10 and cand.startswith("09")):
            tx_id = cand
            break

    text_for_amount = low
    if tx_id:
        text_for_amount = text_for_amount.replace(tx_id, " ")

    text_for_amount = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", text_for_amount)
    text_for_amount = re.sub(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", " ", text_for_amount)

    tagged_matches = re.findall(
        r"[-+]?\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?|[0-9]{3,8}(?:\.[0-9]{1,2})?)\s*(?:ks|mmk|ကျပ်)",
        text_for_amount,
    )

    fallback_matches = []
    if not tagged_matches:
        fallback_matches = re.findall(
            r"[-+]?\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?)",
            text_for_amount,
        )

    candidates = tagged_matches if tagged_matches else fallback_matches
    amount = "N/A"
    if candidates:
        def score_val(s: str) -> float:
            cleaned = s.strip().replace(",", "")
            try:
                val = float(cleaned)
            except ValueError:
                return -1.0
            if len(cleaned.split(".")[0]) == 10 and cleaned.startswith("09"):
                return -1.0
            return val + (1_000_000 if "," in s else 0)

        valid = [c.strip() for c in candidates if score_val(c) >= 0]
        if valid:
            best = max(valid, key=score_val)
            if best.endswith(".00"):
                best = best[:-3]
            amount = best

    receiver_ok = check_receiver_match(norm)

    return {
        "provider": provider,
        "amount": amount,
        "tx_id": tx_id,
        "receiver_ok": receiver_ok,
    }


def send_reply(chat_id: int, text: str, reply_to_message_id: int | None = None) -> None:
    if not BOT_TOKEN:
        print("Missing BOT_TOKEN")
        return
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id
    try:
        requests.post(f"{TELEGRAM_API}/sendMessage", json=payload, timeout=15)
    except Exception as e:
        print("Send message error:", e)


def handle_message(msg: dict) -> None:
    photos = msg.get("photo")
    if not photos:
        return

    chat_id = msg["chat"]["id"]
    msg_id = msg["message_id"]
    user = msg.get("from", {})
    user_id = user.get("id")
    sender = user.get("first_name") or user.get("username") or "User"
    caption = (msg.get("caption") or "").strip()

    try:
        file_id = photos[-1]["file_id"]
        file_info = requests.get(
            f"{TELEGRAM_API}/getFile", params={"file_id": file_id}, timeout=15
        ).json()
        if not file_info.get("ok"):
            send_reply(chat_id, "⚠️ ပုံဖိုင်ကို ရယူ၍ မရပါ။", reply_to_message_id=msg_id)
            return

        file_path = file_info["result"]["file_path"]
        img_bytes = requests.get(
            f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}", timeout=20
        ).content

        img_hash = hashlib.sha256(img_bytes).hexdigest()
        ocr_text = extract_ocr_text(img_bytes)
        print("OCR TEXT:", repr(ocr_text))

        parsed = parse_receipt(ocr_text)
        tx_id = parsed["tx_id"]
        provider = parsed["provider"]
        amount = parsed["amount"]
        receiver_ok = parsed["receiver_ok"]

        dup, dup_reason = is_duplicate(tx_id, img_hash)
        if dup:
            lines = [f"<b>{sender}</b>"]
            if caption:
                lines.append(f"<code>{caption}</code>")
            lines.append("❌ <b>Duplicate Receipt!</b>")
            lines.append(dup_reason or "ပြေစာ ထပ်နေပါသည်။")
            send_reply(chat_id, "\n".join(lines), reply_to_message_id=msg_id)
            return

        needs_manual = (amount == "N/A") or (not tx_id) or (not receiver_ok)
        status = "manual_review" if needs_manual else "verified"

        if amount != "N/A" or tx_id:
            save_receipt(tx_id, img_hash, provider, amount, status, chat_id, user_id, caption)

        lines = [f"<b>{sender}</b>"]
        if caption:
            lines.append(f"<code>{caption}</code>")

        if needs_manual:
            lines.append("⚠️ <b>Manual စစ်ဆေးရန် လိုအပ်ပါသည်</b>")
            lines.append(f"{provider} | <b>{amount} Ks</b>")
            lines.append(f"TxID: <code>{tx_id or 'N/A'}</code>")
            if not receiver_ok:
                lines.append("• လက်ခံသူ အချက်အလက် မကိုက်ညီပါ (ပြေစာအတု ဖြစ်နိုင်သည်)")
            lines.append("• Admin မှ အကောင့်ထဲ ငွေဝင်/မဝင် တိုက်စစ်ပေးပါ။")
        else:
            lines.append("✅ <b>Receipt Checked</b>")
            lines.append(f"{provider} | <b>{amount} Ks</b>")
            lines.append(f"TxID: <code>{tx_id}</code>")
            lines.append("ℹ️ <i>ပြေစာအတု/အစစ် အတည်ပြုရန် TxID ကို Account ထဲ တိုက်စစ်ပါ။</i>")

        send_reply(chat_id, "\n".join(lines), reply_to_message_id=msg_id)

    except Exception as e:
        print("Message processing error:", e)
        send_reply(chat_id, "⚠️ Receipt စစ်နေစဉ် Error တက်သွားပါတယ်။", reply_to_message_id=msg_id)


def poll_updates() -> None:
    if not BOT_TOKEN:
        print("Missing BOT_TOKEN")
        return

    try:
        requests.get(f"{TELEGRAM_API}/deleteWebhook", timeout=15)
    except Exception as e:
        print("deleteWebhook error:", e)

    offset = 0
    while True:
        try:
            resp = requests.get(
                f"{TELEGRAM_API}/getUpdates",
                params={"offset": offset, "timeout": 25},
                timeout=35,
            )
            data = resp.json()
            if data.get("ok"):
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    msg = upd.get("message") or upd.get("edited_message")
                    if msg:
                        handle_message(msg)
            else:
                print("getUpdates not ok:", data)
                time.sleep(3)
        except Exception as e:
            print("Polling error:", e)
            time.sleep(3)


@app.get("/")
def health():
    return "Payment bot is running.", 200


@app.get("/health")
def health_alias():
    return "OK", 200


init_db()
threading.Thread(target=poll_updates, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
