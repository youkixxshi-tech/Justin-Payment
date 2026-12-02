import asyncio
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

BOT_TOKEN = os.getenv("BOT_TOKEN", "8917543209:AAFfsdu76fofHv0R3FKaaYPpn2xCBC0eNYU").strip()
PORT = int(os.getenv("PORT", "10000"))
KEEPALIVE_INTERVAL_SECONDS = 300  # 5 minutes
DEFAULT_KEEPALIVE_URL = ""

TID_STORE_FILE = Path("verified_tids.json")

# စာသားတိုက်ရိုက်ပို့ခြင်းအတွက် (ဥပမာ: "TID123456 5000" သို့မဟုတ် "200001234567 15000")
PAYMENT_TEXT_PATTERN = re.compile(
    r"([A-Za-z0-9\-_]{6,40})\s+(\d+(?:,\d{3})*(?:\.\d{1,2})?)"
)

# KPay / WavePay Slip စာသားထဲက TID ရှာရန် patterns
TID_PATTERNS = [
    re.compile(
        r"(?:transaction\s*(?:id|no\.?|#)|trans\.?\s*id|tid|reference\s*(?:id|no\.?)|ref\.?\s*(?:no\.?|id)?)\s*[:\-]?\s*([A-Za-z0-9\-_]{6,40})",
        re.IGNORECASE,
    ),
    # WavePay / KPay ဂဏန်းရှည် TID များ (ဥပမာ 10-25 digits)
    re.compile(r"\b(\d{10,25})\b"),
]

# KPay / WavePay Slip စာသားထဲက Amount ရှာရန် patterns (MMK / Ks / Kyats / THB စသည်)
AMOUNT_PATTERNS = [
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


def clean_url(raw_url: str | None) -> str:
  if not raw_url:
    return ""
  text = raw_url.strip().strip("[]()\"' \t\r\n")
  parsed = urlparse(text)
  if parsed.scheme in ("http", "https") and parsed.netloc:
    return text.rstrip("/")
  return ""


def resolve_keepalive_url() -> str:
  explicit = clean_url(os.getenv("KEEPALIVE_URL"))
  if explicit:
    return explicit if explicit.endswith("/health") else f"{explicit}/health"
  render_url = clean_url(os.getenv("RENDER_EXTERNAL_URL"))
  if render_url:
    return render_url if render_url.endswith("/health") else f"{render_url}/health"
  fallback = clean_url(DEFAULT_KEEPALIVE_URL)
  if fallback:
    return fallback if fallback.endswith("/health") else f"{fallback}/health"
  return ""


KEEPALIVE_URL = resolve_keepalive_url()


def load_verified_tids() -> dict[str, dict]:
  if not TID_STORE_FILE.exists():
    return {}
  try:
    with TID_STORE_FILE.open("r", encoding="utf-8") as f:
      data = json.load(f)
      return data if isinstance(data, dict) else {}
  except Exception as e:
    logger.warning("Failed to load verified_tids.json: %s", e)
    return {}


def save_verified_tids(records: dict[str, dict]) -> None:
  try:
    with TID_STORE_FILE.open("w", encoding="utf-8") as f:
      json.dump(records, f, ensure_ascii=False, indent=2)
  except Exception as e:
    logger.error("Failed to save verified_tids.json: %s", e)


VERIFIED_TIDS: dict[str, dict] = load_verified_tids()


def detect_wallet_provider(raw_text: str) -> str:
  lowered = raw_text.lower()
  if "kbzpay" in lowered or "kbz" in lowered or "kpay" in lowered:
    return "KPay (KBZPay)"
  if "wavepay" in lowered or "wave money" in lowered or "wave" in lowered:
    return "WavePay"
  return "KPay / WavePay"


def parse_amount(raw_num: str) -> float | None:
  try:
    val = float(raw_num.replace(",", "").strip())
    return val if val > 0 else None
  except ValueError:
    return None


def extract_tid_and_amount_from_slip_text(
    text: str,
) -> tuple[str | None, float | None]:
  found_tid: str | None = None
  for pattern in TID_PATTERNS:
    m = pattern.search(text)
    if m:
      candidate = m.group(1).strip().upper()
      # ငွေပမာဏသေးသေးများကို TID အဖြစ် မမှားစေရန်
      if not (candidate.isdigit() and len(candidate) < 8):
        found_tid = candidate
        break

  found_amount: float | None = None
  for pattern in AMOUNT_PATTERNS:
    m = pattern.search(text)
    if m:
      amt = parse_amount(m.group(1))
      if amt is not None:
        found_amount = amt
        break

  # Amount tag မပါဘဲ ငွေပမာဏဖြစ်နိုင်တဲ့ ဂဏန်းသက်သက် (ဥပမာ 5,000 သို့မဟုတ် 15000) ရှာခြင်း
  if found_amount is None:
    for m in re.finditer(r"\b(\d{1,3}(?:,\d{3})+|\d{3,8})\b", text):
      token = m.group(1)
      if found_tid and token.upper() == found_tid:
        continue
      # ဖုန်းနံပါတ်ပုံစံ 09... ကို ကျော်ခြင်း
      digits_only = token.replace(",", "")
      if digits_only.startswith("09") and len(digits_only) >= 9:
        continue
      amt = parse_amount(token)
      if amt is not None and amt >= 100:
        found_amount = amt
        break

  return found_tid, found_amount


def run_ocr_on_image_bytes(image_bytes: bytes) -> tuple[str, str | None]:
  try:
    image = Image.open(BytesIO(image_bytes))
    image = ImageOps.exif_transpose(image).convert("L")
    # OCR ပိုပီပြင်စေရန် အရွယ်အစား အနည်းငယ်ချဲ့ပြီး contrast မြှင့်ခြင်း
    w, h = image.size
    if max(w, h) < 1600:
      image = image.resize((w * 2, h * 2), Image.Resampling.LANCZOS)
    image = ImageEnhance.Contrast(image).enhance(1.6)
    extracted_text = pytesseract.image_to_string(image, config="--psm 6")
    return extracted_text or "", None
  except pytesseract.TesseractNotFoundError:
    return (
        "",
        "Tesseract OCR binary မတွေ့ပါ (Server တွင် tesseract-ocr ထည့်ရန် လိုအပ်ပါသည်)။",
    )
  except Exception as e:
    logger.error("OCR error: %s", e)
    return "", f"ပုံဖတ်ရာတွင် အမှားဖြစ်သွားပါသည် ({e})။"


async def verify_and_record_payment(
    update: Update,
    tid: str,
    amount_val: float,
    provider: str = "KPay / WavePay",
    source_label: str = "Text",
) -> None:
  if not update.message:
    return

  tid = tid.strip().upper()
  if tid in VERIFIED_TIDS:
    prev = VERIFIED_TIDS[tid]
    await update.message.reply_text(
        "⚠️ *DUPLICATE TID DETECTED*\n\n"
        f"🏦 *Provider:* *{provider}*\n"
        f"🧾 *TID:* `{tid}`\n"
        f"💰 *Previous Amount:* *{float(prev.get('amount', 0)):,.0f} MMK*\n"
        "📌 *Status:* *Already Used (Reject)*",
        parse_mode="Markdown",
    )
    return

  VERIFIED_TIDS[tid] = {
      "amount": amount_val,
      "provider": provider,
      "source": source_label,
      "user_id": update.effective_user.id if update.effective_user else None,
  }
  save_verified_tids(VERIFIED_TIDS)

  await update.message.reply_text(
      "✅ *PAYMENT SLIP / TID LOGGED*\n\n"
      f"🏦 *Provider:* *{provider}*\n"
      f"🧾 *TID:* `{tid}`\n"
      f"💰 *AMOUNT:* *{amount_val:,.0f} MMK*\n"
      f"📥 *Input:* *{source_label}*\n"
      "📌 *NOTE:* *Manual / Merchant API Check Pending*",
      parse_mode="Markdown",
  )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return
  await update.message.reply_text(
      "💳 *KPay / WavePay Slip & TID Checker Ready!*\n\n"
      "• *ငွေလွှဲ Slip ပုံ* တိုက်ရိုက်ပို့နိုင်ပါသည်\n"
      "• သို့မဟုတ် *TID နဲ့ ငွေပမာဏ* ကို ဒီလို ပို့ပေးပါ —\n"
      "*TID987654321 5000*\n\n"
      "Commands:\n"
      "• `/stats` — စစ်ပြီးသား TID အရေအတွက် ကြည့်ရန်\n"
      "• `/reset_tid <TID>` — TID တစ်ခုကို ပြန်ဖြုတ်ရန်",
      parse_mode="Markdown",
  )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return
  total_count = len(VERIFIED_TIDS)
  total_amount = sum(
      float(item.get("amount", 0)) for item in VERIFIED_TIDS.values()
  )
  await update.message.reply_text(
      "📊 *Payment Check Stats*\n\n"
      f"• Verified TIDs: *{total_count}*\n"
      f"• Total Amount Logged: *{total_amount:,.0f} MMK*",
      parse_mode="Markdown",
  )


async def reset_tid_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return
  if not context.args:
    await update.message.reply_text(
        "သုံးနည်း: `/reset_tid TID123456`", parse_mode="Markdown"
    )
    return
  tid_key = context.args[0].strip().upper()
  if tid_key in VERIFIED_TIDS:
    VERIFIED_TIDS.pop(tid_key, None)
    save_verified_tids(VERIFIED_TIDS)
    await update.message.reply_text(
        f"🗑️ *{tid_key}* ကို မှတ်တမ်းထဲက ဖယ်ရှားပြီးပါပြီ။",
        parse_mode="Markdown",
    )
  else:
    await update.message.reply_text(
        f"ℹ️ *{tid_key}* ကို မှတ်တမ်းထဲမှာ မတွေ့ပါ။", parse_mode="Markdown"
    )


async def handle_photo_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
  if not update.message or not update.message.photo:
    return

  status_msg = await update.message.reply_text(
      "🖼️ *KPay / WavePay Slip ပုံကို စစ်ဆေးနေပါသည်...*",
      parse_mode="Markdown",
  )

  photo_file = await update.message.photo[-1].get_file()
  buf = BytesIO()
  await photo_file.download_to_memory(out=buf)
  image_bytes = buf.getvalue()

  ocr_text, ocr_err = await asyncio.to_thread(
      run_ocr_on_image_bytes, image_bytes
  )

  if ocr_err:
    await status_msg.edit_text(
        "⚠️ *ပုံထဲက စာသားကို တိုက်ရိုက်ဖတ်မရသေးပါ*\n\n"
        f"📌 *Reason:* `{ocr_err}`\n"
        "💡 *TID နဲ့ ငွေပမာဏ* ကို စာသားနဲ့ ဒီလို ပို့ပေးပါ —\n"
        "*TID12345678 5000*",
        parse_mode="Markdown",
    )
    return

  caption = update.message.caption or ""
  combined_text = f"{caption}\n{ocr_text}".strip()
  provider = detect_wallet_provider(combined_text)
  tid, amount_val = extract_tid_and_amount_from_slip_text(combined_text)

  if not tid or amount_val is None:
    await status_msg.edit_text(
        "⚠️ *Slip ပုံထဲက TID သို့မဟုတ် Amount ကို အပြည့်အစုံ ရှာမတွေ့ပါ*\n\n"
        f"🏦 *Detected Provider:* *{provider}*\n"
        f"🧾 *Found TID:* `{tid or 'Not Found'}`\n"
        f"💰 *Found Amount:* *{f'{amount_val:,.0f} MMK' if amount_val else 'Not Found'}*\n\n"
        "💡 *TID နဲ့ Amount* ကို စာသားနဲ့ တွဲပို့ကြည့်ပါ (ဥပမာ: `TID12345678 5000`)",
        parse_mode="Markdown",
    )
    return

  await status_msg.delete()
  await verify_and_record_payment(
      update=update,
      tid=tid,
      amount_val=amount_val,
      provider=provider,
      source_label="Slip Photo (OCR)",
  )


async def handle_payment_text_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
  if not update.message or not update.message.text:
    return

  text = update.message.text.strip()
  match = PAYMENT_TEXT_PATTERN.search(text)
  if not match:
    return

  tid = match.group(1).strip().upper()
  amount_val = parse_amount(match.group(2))
  if amount_val is None:
    return

  if tid.isdigit() and len(tid) >= 9 and amount_val < 100:
    return

  provider = detect_wallet_provider(text)
  await verify_and_record_payment(
      update=update,
      tid=tid,
      amount_val=amount_val,
      provider=provider,
      source_label="Text Message",
  )


async def health_handler(request: web.Request) -> web.Response:
  return web.Response(text="OK")


async def run_web_server():
  app = web.Application()
  for path in ("/", "/health"):
    app.router.add_get(path, health_handler)
  runner = web.AppRunner(app)
  await runner.setup()
  site = web.TCPSite(runner, "0.0.0.0", PORT)
  await site.start()
  logger.info("Payment bot web server listening on port %s", PORT)


async def keepalive_loop(url: str, interval_seconds: int):
  if not url:
    logger.info(
        "Keep-alive URL not set; relying on external monitor (e.g."
        " UptimeRobot)."
    )
    return
  logger.info(
      "Keep-alive task started for %s every %ss", url, interval_seconds
  )
  await asyncio.sleep(30)
  timeout = ClientTimeout(total=8)
  async with ClientSession(timeout=timeout) as session:
    while True:
      try:
        async with session.get(url) as resp:
          logger.info("Keep-alive ping %s -> HTTP %s", url, resp.status)
      except Exception as e:
        logger.warning("Keep-alive ping failed for %s: %s", url, e)
      await asyncio.sleep(interval_seconds)


async def main():
  if not BOT_TOKEN or BOT_TOKEN == "YOUR_NEW_PAYMENT_BOT_TOKEN":
    raise RuntimeError(
        "BOT_TOKEN is missing! Set BOT_TOKEN env var or edit BOT_TOKEN in"
        " payment_bot.py."
    )

  await run_web_server()

  tg_app = ApplicationBuilder().token(BOT_TOKEN).build()
  tg_app.add_handler(CommandHandler("start", start_command))
  tg_app.add_handler(CommandHandler("stats", stats_command))
  tg_app.add_handler(CommandHandler("reset_tid", reset_tid_command))
  tg_app.add_handler(MessageHandler(filters.PHOTO, handle_photo_message))
  tg_app.add_handler(
      MessageHandler(
          filters.TEXT & ~filters.COMMAND, handle_payment_text_message
      )
  )

  await tg_app.initialize()
  await tg_app.start()
  await tg_app.updater.start_polling(drop_pending_updates=True)
  logger.info("Payment Telegram Bot (Text + Photo OCR) polling started.")

  asyncio.create_task(keepalive_loop(KEEPALIVE_URL, KEEPALIVE_INTERVAL_SECONDS))

  while True:
    await asyncio.sleep(3600)


if __name__ == "__main__":
  asyncio.run(main())
