import asyncio
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlparse
from aiohttp import ClientSession, ClientTimeout, web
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

# @BotFather က ရတဲ့ Bot Token အသစ်ကို ဒီမှာ သို့မဟုတ် Render Environment Variable (BOT_TOKEN) မှာ ထည့်ပါ
BOT_TOKEN = os.getenv("BOT_TOKEN", "8917543209:AAFfsdu76fofHv0R3FKaaYPpn2xCBC0eNYU").strip()
PORT = int(os.getenv("PORT", "10000"))
KEEPALIVE_INTERVAL_SECONDS = 300  # 5 minutes
DEFAULT_KEEPALIVE_URL = ""

TID_STORE_FILE = Path("verified_tids.json")
# ဥပမာ: "TID123456 5000" သို့မဟုတ် "200001234567 15000"
PAYMENT_PATTERN = re.compile(r"([A-Za-z0-9\-_]{6,40})\s+(\d+(?:\.\d{1,2})?)")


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


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return
  await update.message.reply_text(
      "💳 *Wave / KPay TID Checker Ready!*\n\n"
      "Transaction ID နဲ့ ငွေပမာဏကို ဒီလို ပို့ပေးပါ —\n"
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


async def handle_payment_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
  if not update.message or not update.message.text:
    return

  text = update.message.text.strip()
  match = PAYMENT_PATTERN.search(text)
  if not match:
    return

  tid = match.group(1).strip().upper()
  amount_str = match.group(2).strip()
  amount_val = float(amount_str)

  # ငွေပမာဏ မဟုတ်နိုင်တဲ့ ဂဏန်းသက်သက် (ဥပမာ ID နှစ်ခုဆက်နေတာ) ကို ခွဲခြားရန်
  if tid.isdigit() and len(tid) >= 9 and amount_val < 100:
    return

  if tid in VERIFIED_TIDS:
    prev = VERIFIED_TIDS[tid]
    await update.message.reply_text(
        "⚠️ *DUPLICATE TID DETECTED*\n\n"
        f"🧾 *TID:* `{tid}`\n"
        f"💰 *Previous Amount:* *{float(prev.get('amount', 0)):,.0f} MMK*\n"
        "📌 *Status:* *Already Used (Reject)*",
        parse_mode="Markdown",
    )
    return

  # နောင်တွင် Official KPay / WavePay Merchant API ချိတ်မည့်နေရာ (လောလောဆယ် Log & Record သိမ်းထားခြင်း)
  VERIFIED_TIDS[tid] = {
      "amount": amount_val,
      "user_id": update.effective_user.id if update.effective_user else None,
  }
  save_verified_tids(VERIFIED_TIDS)

  await update.message.reply_text(
      "✅ *PAYMENT TID LOGGED*\n\n"
      f"🧾 *TID:* `{tid}`\n"
      f"💰 *AMOUNT:* *{amount_val:,.0f} MMK*\n"
      "📌 *NOTE:* *Manual / API Verification Pending*",
      parse_mode="Markdown",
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
  tg_app.add_handler(
      MessageHandler(filters.TEXT & ~filters.COMMAND, handle_payment_message)
  )

  await tg_app.initialize()
  await tg_app.start()
  await tg_app.updater.start_polling(drop_pending_updates=True)
  logger.info("Payment Telegram Bot polling started.")

  asyncio.create_task(keepalive_loop(KEEPALIVE_URL, KEEPALIVE_INTERVAL_SECONDS))

  while True:
    await asyncio.sleep(3600)


if __name__ == "__main__":
  asyncio.run(main())
