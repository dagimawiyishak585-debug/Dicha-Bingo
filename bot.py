import os
import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
ADMIN_SECRET = os.environ["ADMIN_SECRET"]
SUPPORT_USERNAME = os.environ["SUPPORT_USERNAME"].lstrip("@")
BACKEND_URL = os.environ["BACKEND_URL"].rstrip("/")
WEB_APP_URL = os.getenv("WEB_APP_URL", "https://dagimawiyishak585-debug.github.io/Dicha-Bingo/").rstrip("/") + "/"


def menu_kb(user_id: int, username: str):
    url = f"{WEB_APP_URL}?uid={user_id}&user={username}&api={BACKEND_URL}"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎮 Dicha Bingo ተጫወት", web_app=WebAppInfo(url=url))],
        [InlineKeyboardButton("📞 እገዛ / Support", url=f"https://t.me/{SUPPORT_USERNAME}")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ref = int(context.args[0]) if (context.args and context.args[0].isdigit()) else None
    username = user.username or user.first_name or "Player"
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.post(f"{BACKEND_URL}/api/user/register", json={"user_id": user.id, "username": username, "referred_by": ref})
        data = r.json()
    bot_user = (await context.bot.get_me()).username
    ref_link = f"https://t.me/{bot_user}?start={user.id}"
    await update.message.reply_text(
        f"🎉 እንኳን ወደ **Dicha Bingo** በደህና መጡ!\n\n"
        f"💰 ቀሪ ሂሳብ: **{data.get('balance', 0):.2f} ብር**\n"
        f"👥 ሪፈራል: **{data.get('referrals', 0)}**\n"
        f"🔗 መጋበዣ ሊንክ: `{ref_link}`\n\n"
        f"ዲፖዚት: `/deposit AMOUNT TX_REF`\n"
        f"ማውጣት: `/withdraw AMOUNT PHONE_OR_ACCT`",
        reply_markup=menu_kb(user.id, username),
        parse_mode="Markdown",
    )


async def balance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.get(f"{BACKEND_URL}/api/user/{user.id}")
    if r.status_code != 200:
        await update.message.reply_text("መጀመሪያ /start ይበሉ።")
        return
    d = r.json()
    await update.message.reply_text(f"💳 ቀሪ ሂሳብ: **{d['balance']:.2f} ብር**", parse_mode="Markdown")


async def deposit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.message.reply_text("አጠቃቀም: `/deposit 100 FT12345`", parse_mode="Markdown")
        return
    amount = float(context.args[0])
    details = " ".join(context.args[1:])
    user = update.effective_user
    username = user.username or user.first_name or "Player"
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.post(f"{BACKEND_URL}/api/payments/request", json={"user_id": user.id, "username": username, "kind": "deposit", "amount": amount, "details": details})
    if r.status_code != 200:
        await update.message.reply_text(f"❌ {r.text}")
        return
    req_id = r.json()["req_id"]
    await update.message.reply_text(f"✅ የዲፖዚት ጥያቄ #{req_id} ተልኳል።")
    await context.bot.send_message(
        ADMIN_ID,
        f"💰 Deposit #{req_id}\nUser: @{username} (`{user.id}`)\nAmount: {amount:.2f} ብር\nRef: `{details}`\n`/approve {req_id}` | `/reject {req_id}`",
        parse_mode="Markdown",
    )


async def withdraw_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.message.reply_text("አጠቃቀም: `/withdraw 100 09XXXXXXXX`", parse_mode="Markdown")
        return
    amount = float(context.args[0])
    details = " ".join(context.args[1:])
    user = update.effective_user
    username = user.username or user.first_name or "Player"
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.post(f"{BACKEND_URL}/api/payments/request", json={"user_id": user.id, "username": username, "kind": "withdraw", "amount": amount, "details": details})
    if r.status_code != 200:
        await update.message.reply_text(f"❌ {r.json().get('detail', r.text)}")
        return
    req_id = r.json()["req_id"]
    await update.message.reply_text(f"⏳ የማውጣት ጥያቄ #{req_id} ተመዝግቧል።")
    await context.bot.send_message(
        ADMIN_ID,
        f"💸 Withdraw #{req_id}\nUser: @{username} (`{user.id}`)\nAmount: {amount:.2f} ብር\nAcct: `{details}`\n`/approve {req_id}` | `/reject {req_id}`",
        parse_mode="Markdown",
    )


async def pending_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.get(f"{BACKEND_URL}/api/admin/payments/pending", params={"secret": ADMIN_SECRET})
    items = r.json().get("items", [])
    if not items:
        await update.message.reply_text("በመጠባበቅ ላይ ያለ ጥያቄ የለም።")
        return
    lines = [f"#{i['req_id']} | {i['kind']} | {i['amount']:.2f} | @{i['username']} | `{i['details']}`" for i in items]
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def review_helper(update: Update, context: ContextTypes.DEFAULT_TYPE, approve: bool):
    if update.effective_user.id != ADMIN_ID or not context.args:
        return
    req_id = int(context.args[0])
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.post(f"{BACKEND_URL}/api/admin/payments/review", json={"secret": ADMIN_SECRET, "req_id": req_id, "approve": approve})
    if r.status_code != 200:
        await update.message.reply_text(f"❌ {r.text}")
        return
    d = r.json()
    await update.message.reply_text(f"✅ Req #{req_id} -> {d['status']}")
    await context.bot.send_message(d["user_id"], f"📣 የክፍያ ጥያቄ #{req_id} ({d['kind']} {d['amount']:.2f} ብር): **{d['status']}**", parse_mode="Markdown")


async def approve_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await review_helper(update, context, True)


async def reject_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await review_helper(update, context, False)


async def revenue_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.get(f"{BACKEND_URL}/api/admin/revenue", params={"secret": ADMIN_SECRET})
    d = r.json()
    await update.message.reply_text(
        f"📊 **20% Commission Report**\nRounds: {d['rounds']}\nTotal Pool: {d['total_pool']:.2f} ብር\nYour Revenue: **{d['total_commission']:.2f} ብር**",
        parse_mode="Markdown",
    )


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("balance", balance_cmd))
    app.add_handler(CommandHandler("deposit", deposit_cmd))
    app.add_handler(CommandHandler("withdraw", withdraw_cmd))
    app.add_handler(CommandHandler("pending", pending_cmd))
    app.add_handler(CommandHandler("approve", approve_cmd))
    app.add_handler(CommandHandler("reject", reject_cmd))
    app.add_handler(CommandHandler("revenue", revenue_cmd))
    app.run_polling()


if __name__ == "__main__":
    main()
