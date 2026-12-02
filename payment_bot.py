import asyncio
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
from urllib.parse import urlparse
from aiohttp import ClientSession, ClientTimeout, web
from PIL import Image, ImageEnhance, ImageOps
import pytesseract
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = (
    os.getenv("BOT_TOKEN", "8917543209:AAFfsdu76fofHv0R3FKaaYPpn2xCBC0eNYU")
    or "8917543209:AAFfsdu76fofHv0R3FKaaYPpn2xCBC0eNYU"
).strip()
PORT = int(os.getenv("PORT", "10000"))
KEEPALIVE_INTERVAL_SECONDS = 300
DEFAULT_KEEPALIVE_URL = ""

STORE_FILE = Path("verified_tids.json")

TEXT_PAIR_RE = re.compile(
    r"([A-Za-z0-9\-_]{5,40})\s+(\d+(?:,\d{3})*(?:\.\d{1,2})?)"
)
TID_RE_LIST = [
    re.compile(
        r"(?:transaction\s*(?:id|no\.?|#)|trans\.?\s*id|tid|reference\s*(?:id|no\.?)|ref\.?\s*(?:no\.?|id)?|voucher\s*(?:no\.?|id)?)\s*[:\-]?\s*([A-Za-z0-9\-_]{6,40})",
        re.IGNORECASE,
    ),
    re.compile(r"\b(\d{10,25})\b"),
]
AMOUNT_RE_LIST = [
    re.compile(
        r"(?:amount|total|paid|transfer\s*amount)\s*[:\-]?\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?)\s*(?:mmk|ks|kyats?)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(\d+(?:,\d{3})*(?:\.\d{1,2})?)\s*(?:mmk|ks|kyats?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:mmk|ks|kyats?)\s*[:\-]?\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
]


def clean_url(raw: str | None) -> str:
  if not raw:
    return ""
  s = raw.strip().strip("[]()\"' \t\r\n")
  parsed = urlparse(s)
  if parsed.scheme in ("http", "https") and parsed.netloc:
    return s.rstrip("/")
  return ""


def get_keepalive_url() -> str:
  for env_key in ("KEEPALIVE_URL", "RENDER_EXTERNAL_URL"):
    val = clean_url(os.getenv(env_key))
    if val:
      return val if val.endswith("/health") else f"{val}/health"
  fb = clean_url(DEFAULT_KEEPALIVE_URL)
  if fb:
    return fb if fb.endswith("/health") else f"{fb}/health"
  return ""


KEEPALIVE_URL = get_keepalive_url()


def load_store() -> dict[str, dict]:
  if not STORE_FILE.exists():
    return {}
  try:
    with STORE_FILE.open("r", encoding="utf-8") as f:
      data = json.load(f)
      return data if isinstance(data, dict) else {}
  except Exception as e:
    logger.warning("Store load failed: %s", e)
    return {}


def save_store(data: dict[str, dict]) -> None:
  try:
    with STORE_FILE.open("w", encoding="utf-8") as f:
      json.dump(data, f, ensure_ascii=False, indent=2)
  except Exception as e:
    logger.error("Store save failed: %s", e)


VERIFIED_RECORDS: dict[str, dict] = load_store()


def detect_provider(text: str) -> str:
  low = text.lower()
  if "wavepay" in low or "wave money" in low or "wave" in low:
    return "WavePay"
  return "KBZPay"


def parse_amount(num_str: str) -> float | None:
  try:
    val = float(num_str.replace(",", "").strip())
    return val if val > 0 else None
  except ValueError:
    return None


def format_ks(amount: float) -> str:
  if amount.is_integer():
    return f"{int(amount):,} Ks"
  return f"{amount:,.2f} Ks"


def extract_user_display(text: str, tid: str | None, fallback: str) -> str:
  phone = re.search(r"\b(09\d{7,10})\b", text)
  if phone:
    return phone.group(1)
  for m in re.finditer(r"\b(\d{7,12})\b", text):
    cand = m.group(1)
    if tid and cand == tid:
      continue
    return cand
  return tid or fallback


def parse_slip_text(
    text: str, fallback_user: str
) -> tuple[str | None, float | None, str]:
  tid: str | None = None
  for pat in TID_RE_LIST:
    m = pat.search(text)
    if m:
      cand = m.group(1).strip().upper()
      if not (cand.isdigit() and len(cand) < 8):
        tid = cand
        break

  amount: float | None = None
  for pat in AMOUNT_RE_LIST:
    m = pat.search(text)
    if m:
      val = parse_amount(m.group(1))
      if val is not None:
        amount = val
        break

  if amount is None:
    for m in re.finditer(r"\b(\d{1,3}(?:,\d{3})+|\d{3,8})\b", text):
      tok = m.group(1)
      if tid and tok.upper() == tid:
        continue
      digits = tok.replace(",", "")
      if digits.startswith("09") and len(digits) >= 9:
        continue
      val = parse_amount(tok)
      if val is not None and val >= 100:
        amount = val
        break

  user_disp = extract_user_display(text, tid, fallback_user)
  return tid, amount, user_disp


def ocr_image(image_bytes: bytes) -> tuple[str, str | None]:
  try:
    img = Image.open(BytesIO(image_bytes))
    img = ImageOps.exif_transpose(img).convert("L")
    w, h = img.size
    if max(w, h) < 1600:
      img = img.resize((w * 2, h * 2), Image.Resampling.LANCZOS)
    img = ImageEnhance.Contrast(img).enhance(1.6)
    out = pytesseract.image_to_string(img, config="--psm 6")
    return out or "", None
  except pytesseract.TesseractNotFoundError:
    return "", "tesseract-ocr not found"
  except Exception as e:
    logger.error("OCR error: %s", e)
    return "", str(e)


async def reply_receipt(
    update: Update,
    key: str,
    amount: float,
    provider: str,
    user_disp: str,
) -> None:
  if not update.message:
    return
  clean_key = key.strip().upper()
  ks_str = format_ks(amount)
  user_line = user_disp.strip() or clean_key

  if clean_key in VERIFIED_RECORDS:
    await update.message.reply_text(
        f"⚠️ Duplicate Receipt\n{provider} | {ks_str}\n👤 {user_line}"
    )
    return

  VERIFIED_RECORDS[clean_key] = {
      "amount": amount,
      "provider": provider,
      "user": user_line,
      "tg_id": update.effective_user.id if update.effective_user else None,
  }
  save_store(VERIFIED_RECORDS)

  await update.message.reply_text(
      f"✅ Receipt Checked\n{provider} | {ks_str}\n👤 {user_line}"
  )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return
  await update.message.reply_text(
      "💳 KBZPay / WavePay Receipt Checker Ready!\n\n"
      "Slip ပုံ ပို့ပေးပါ။\n\n"
      "Commands:\n"
      "/stats — စုစုပေါင်း မှတ်တမ်း\n"
      "/reset_tid <ID> — မှတ်တမ်းဖြုတ်ရန်"
  )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return
  cnt = len(VERIFIED_RECORDS)
  total = sum(float(v.get("amount", 0)) for v in VERIFIED_RECORDS.values())
  await update.message.reply_text(
      f"📊 Total Receipts: {cnt}\n💰 Total Amount: {format_ks(total)}"
  )


async def cmd_reset_tid(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return
  if not context.args:
    await update.message.reply_text("သုံးနည်း: /reset_tid <ID>")
    return
  key = context.args[0].strip().upper()
  if key in VERIFIED_RECORDS:
    VERIFIED_RECORDS.pop(key, None)
    save_store(VERIFIED_RECORDS)
    await update.message.reply_text(f"🗑️ {key} ကို ဖယ်ရှားပြီးပါပြီ။")
  else:
    await update.message.reply_text(f"ℹ️ {key} ကို မတွေ့ပါ။")


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.message.photo:
    return

  tg_user_id = (
      str(update.effective_user.id)
      if (update.effective_user and update.effective_user.id)
      else "Unknown"
  )

  photo = await update.message.photo[-1].get_file()
  buf = BytesIO()
  await photo.download_to_memory(out=buf)
  raw_bytes = buf.getvalue()

  img_hash = hashlib.sha256(raw_bytes).hexdigest()[:16].upper()
  caption = (update.message.caption or "").strip()

  ocr_text, ocr_err = await asyncio.to_thread(ocr_image, raw_bytes)
  combined = f"{caption}\n{ocr_text}".strip()

  provider = detect_provider(combined)
  tid, amount, user_disp = parse_slip_text(combined, tg_user_id)

  if amount is None and caption:
    m_pair = TEXT_PAIR_RE.search(caption)
    if m_pair:
      if not tid:
        tid = m_pair.group(1).strip().upper()
      amount = parse_amount(m_pair.group(2))
    else:
      m_num = re.search(r"\b(\d{1,3}(?:,\d{3})+|\d{3,8})\b", caption)
      if m_num:
        amount = parse_amount(m_num.group(1))

  if amount is None:
    if ocr_err:
      await update.message.reply_text(
          "⚠️ OCR engine (`tesseract-ocr`) မရှိသေးပါ။\n"
          "Render တွင် `Dockerfile` ဖြင့် Deploy လုပ်ပါ သို့မဟုတ် Caption တွင်"
          " ငွေပမာဏ ထည့်ပို့ပါ။"
      )
    else:
      await update.message.reply_text(
          "⚠️ Slip ပုံထဲက ငွေပမာဏကို ရှာမတွေ့ပါ။ ရှင်းလင်းသော ပုံ ပြန်ပို့ပါ။"
      )
    return

  record_key = tid or f"IMG_{img_hash}"
  await reply_receipt(
      update=update,
      key=record_key,
      amount=amount,
      provider=provider,
      user_disp=user_disp,
  )


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.message.text:
    return

  text = update.message.text.strip()
  m = TEXT_PAIR_RE.search(text)
  if not m:
    return

  tid = m.group(1).strip().upper()
  amount = parse_amount(m.group(2))
  if amount is None:
    return

  if tid.isdigit() and len(tid) >= 9 and amount < 100:
    return

  tg_user_id = (
      str(update.effective_user.id)
      if (update.effective_user and update.effective_user.id)
      else tid
  )
  provider = detect_provider(text)
  user_disp = extract_user_display(text, tid, tg_user_id)

  await reply_receipt(
      update=update,
      key=tid,
      amount=amount,
      provider=provider,
      user_disp=user_disp,
  )


async def health_handler(request: web.Request) -> web.Response:
  return web.Response(text="OK")


async def start_web_server():
  app = web.Application()
  for path in ("/", "/health"):
    app.router.add_get(path, health_handler)
  runner = web.AppRunner(app)
  await runner.setup()
  site = web.TCPSite(runner, "0.0.0.0", PORT)
  await site.start()
  logger.info("Web server listening on port %s", PORT)


async def keepalive_loop(url: str, interval: int):
  if not url:
    logger.info("Keep-alive URL not set.")
    return
  await asyncio.sleep(30)
  timeout = ClientTimeout(total=8)
  async with ClientSession(timeout=timeout) as session:
    while True:
      try:
        async with session.get(url) as resp:
          logger.info("Keep-alive ping %s -> HTTP %s", url, resp.status)
      except Exception as e:
        logger.warning("Keep-alive ping failed: %s", e)
      await asyncio.sleep(interval)


async def main():
  token = (
      os.getenv("BOT_TOKEN", BOT_TOKEN) or BOT_TOKEN
  ).strip()
  await start_web_server()

  if not token:
    logger.warning(
        "BOT_TOKEN is empty; web server is running on port %s while waiting"
        " for BOT_TOKEN.",
        PORT,
    )
    asyncio.create_task(keepalive_loop(KEEPALIVE_URL, KEEPALIVE_INTERVAL_SECONDS))
    while True:
      await asyncio.sleep(3600)

  tg_app = ApplicationBuilder().token(token).build()
  tg_app.add_handler(CommandHandler("start", cmd_start))
  tg_app.add_handler(CommandHandler("stats", cmd_stats))
  tg_app.add_handler(CommandHandler("reset_tid", cmd_reset_tid))
  tg_app.add_handler(MessageHandler(filters.PHOTO, on_photo))
  tg_app.add_handler(
      MessageHandler(filters.TEXT & ~filters.COMMAND, on_text)
  )

  await tg_app.initialize()
  await tg_app.start()
  await tg_app.updater.start_polling(drop_pending_updates=True)
  logger.info("Payment bot started.")

  asyncio.create_task(keepalive_loop(KEEPALIVE_URL, KEEPALIVE_INTERVAL_SECONDS))

  while True:
    await asyncio.sleep(3600)


if __name__ == "__main__":
  asyncio.run(main())
