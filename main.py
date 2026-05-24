import os
import uuid
import asyncio
from datetime import datetime, timedelta
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
import uvicorn
from deep_translator import GoogleTranslator
import aiosqlite
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
from aiogram.client.default import DefaultBotProperties

# ==========================================
# Environment Variables লোড করা
# ==========================================
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "")

# Render RENDER_EXTERNAL_URL প্রোভাইড করে, নাহলে BASE_URL অথবা localhost ব্যবহার হবে
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", os.getenv("BASE_URL", "http://localhost:8000"))

# অ্যাপ্লিকেশনের অন্যান্য সেটিংস
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", 50))
DB_FILE = os.getenv("DB_FILE", "translation_service.db")

# ==========================================
# Database Setup
# ==========================================
async def init_db():
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute('''
            CREATE TABLE IF NOT EXISTS users (
                chat_id INTEGER PRIMARY KEY,
                api_key TEXT UNIQUE
            )
        ''')
        await db.execute('''
            CREATE TABLE IF NOT EXISTS api_keys (
                api_key TEXT PRIMARY KEY,
                usage_date TEXT,
                usage_count INTEGER,
                unlimited_until TIMESTAMP
            )
        ''')
        await db.commit()

# ==========================================
# Telegram Bot Setup
# ==========================================
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode='Markdown'))
dp = Dispatcher()

class AdminStates(StatesGroup):
    waiting_for_api_key = State()
    waiting_for_days = State()

def get_menu_keyboard(chat_id: int) -> ReplyKeyboardMarkup:
    kb = [[KeyboardButton(text="Project Settings")]]
    if str(chat_id) == ADMIN_CHAT_ID:
        kb.append([KeyboardButton(text="Admin")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    chat_id = message.from_user.id
    
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute("SELECT api_key FROM users WHERE chat_id = ?", (chat_id,))
        row = await cursor.fetchone()
        
        if row:
            api_key = row[0]
        else:
            api_key = "sk_" + uuid.uuid4().hex
            await db.execute("INSERT INTO users (chat_id, api_key) VALUES (?, ?)", (chat_id, api_key))
            await db.execute(
                "INSERT INTO api_keys (api_key, usage_date, usage_count) VALUES (?, ?, ?)",
                (api_key, datetime.utcnow().date().isoformat(), 0)
            )
            await db.commit()

    await message.answer(
        "Welcome to the Translation Service Bot! 🌍\n\n"
        "Your account is ready. Use the menu below to navigate.",
        reply_markup=get_menu_keyboard(chat_id)
    )

@dp.message(F.text == "Project Settings")
async def project_settings(message: types.Message):
    chat_id = message.from_user.id
    
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute("SELECT api_key FROM users WHERE chat_id = ?", (chat_id,))
        row = await cursor.fetchone()
        
    if not row:
        await message.answer("Please click /start to initialize your account first.")
        return
        
    api_key = row[0]
    instructions = (
        f"⚙️ *Project Settings*\n\n"
        f"**Base URL:** `{BASE_URL}`\n"
        f"**Your API Key:** `{api_key}`\n"
        f"**Daily Limit:** `{DAILY_LIMIT} requests/day`\n\n"
        f"🤖 *Custom AI Instructions (Copy below):*\n"
        f"```text\n"
        f"You are an AI assistant. To translate text, make a GET request to:\n"
        f"{BASE_URL}/api/translate/<text>/<target_lang>?api_key={api_key}\n"
        f"Do not provide extra text, explanations, or markdown wrappers. Just use the pure JSON result returned by the API.\n"
        f"```"
    )
    await message.answer(instructions)

@dp.message(F.text == "Admin")
async def admin_btn(message: types.Message, state: FSMContext):
    if str(message.from_user.id) != ADMIN_CHAT_ID:
        return
    await message.answer("Enter the **API Key** you wish to upgrade (or type /cancel):")
    await state.set_state(AdminStates.waiting_for_api_key)

@dp.message(Command("cancel"))
async def cancel_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Action cancelled.", reply_markup=get_menu_keyboard(message.from_user.id))

@dp.message(AdminStates.waiting_for_api_key)
async def admin_api_key(message: types.Message, state: FSMContext):
    api_key = message.text.strip()
    
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute("SELECT * FROM api_keys WHERE api_key = ?", (api_key,))
        row = await cursor.fetchone()
        
    if not row:
        await message.answer("❌ API key not found in database. Try again or type /cancel.")
        return
        
    await state.update_data(api_key=api_key)
    await message.answer("Enter the **number of days** to grant unlimited translation usage:")
    await state.set_state(AdminStates.waiting_for_days)

@dp.message(AdminStates.waiting_for_days)
async def admin_days(message: types.Message, state: FSMContext):
    try:
        days = int(message.text.strip())
    except ValueError:
        await message.answer("❌ Please enter a valid whole number (e.g., 30).")
        return
        
    data = await state.get_data()
    api_key = data['api_key']
    unlimited_until = (datetime.utcnow() + timedelta(days=days)).isoformat()
    
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("UPDATE api_keys SET unlimited_until = ? WHERE api_key = ?", (unlimited_until, api_key))
        await db.commit()
        
    await message.answer(f"✅ Success! The API key `{api_key}` is now **unlimited** for the next **{days} days**.")
    await state.clear()


# ==========================================
# FastAPI Backend Setup
# ==========================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize DB
    await init_db()
    # Webhook ক্লিয়ার করে Bot Polling শুরু করা
    await bot.delete_webhook(drop_pending_updates=True)
    bot_task = asyncio.create_task(dp.start_polling(bot))
    yield
    # অ্যাপ বন্ধ হলে Bot Polling বন্ধ করা
    bot_task.cancel()

app = FastAPI(lifespan=lifespan)

@app.get("/api/translate/{text}/{target_lang}")
async def translate_endpoint(text: str, target_lang: str, api_key: str = Query(None)):
    if not api_key:
        raise HTTPException(status_code=401, detail="API Key is required")

    today_str = datetime.utcnow().date().isoformat()

    # API Key Validation & Rate Limiting
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute("SELECT usage_date, usage_count, unlimited_until FROM api_keys WHERE api_key = ?", (api_key,))
        row = await cursor.fetchone()

        if not row:
            raise HTTPException(status_code=401, detail="Invalid API Key")

        usage_date, usage_count, unlimited_until = row
        is_unlimited = False

        if unlimited_until:
            unlimited_date = datetime.fromisoformat(unlimited_until)
            if datetime.utcnow() <= unlimited_date:
                is_unlimited = True

        if not is_unlimited:
            if usage_date != today_str:
                usage_date = today_str
                usage_count = 0

            # Environment variable থেকে নেওয়া লিমিট চেক করা হচ্ছে
            if usage_count >= DAILY_LIMIT:
                raise HTTPException(status_code=429, detail=f"Daily limit of {DAILY_LIMIT} translations reached.")

            # Increment usage
            usage_count += 1
            await db.execute(
                "UPDATE api_keys SET usage_date = ?, usage_count = ? WHERE api_key = ?", 
                (usage_date, usage_count, api_key)
            )
            await db.commit()

    # Translation Execution
    try:
        translator = GoogleTranslator(source='auto', target=target_lang)
        translated_text = await asyncio.to_thread(translator.translate, text)
        return {"result": translated_text}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Translation error: {str(e)}")


if __name__ == "__main__":
    # Render বা Environment থেকে PORT নিচ্ছে, ডিফল্ট 8000
    port = int(os.getenv("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
