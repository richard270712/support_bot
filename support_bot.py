"""
support_bot.py
Бот тех.поддержки для "Продаем все на свете"

Функции:
- Загрузка FAQ из CSV/JSON в БД (при старте)
- Автоответы по FAQ (поиск точных и fuzzy совпадений)
- Обработка голосовых сообщений (конвертация -> распознавание Google Web Speech API)
- Запись запросов в таблицу requests с отделом (программисты / продажи)
- Админ-команды: /requests (список обращений), /addfaq (добавить FAQ), /export (экспорт CSV)

Требования:
- ffmpeg должен быть установлен (для конвертации ogg -> wav через pydub)
- Задайте TELEGRAM_TOKEN в .env или прямо в коде
"""

import os
import csv
import json
import sqlite3
import logging
import asyncio
from datetime import datetime
from io import BytesIO

from dotenv import load_dotenv
from fuzzywuzzy import fuzz
from pydub import AudioSegment
import speech_recognition as sr

from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes,
    filters, ConversationHandler
)

# ----- Конфигурация и логирование -----
load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "REPLACE_WITH_TOKEN")
FAQ_FILE = os.getenv("FAQ_FILE", "faq.csv")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

DB_PATH = "support_bot.db"
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ----- Инициализация БД -----
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS faq (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        question TEXT NOT NULL,
        answer TEXT NOT NULL
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        username TEXT,
        department TEXT,
        message TEXT,
        created_at TEXT
    )
    """)
    conn.commit()
    conn.close()

def faq_exists():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(1) FROM faq")
    c = cur.fetchone()[0]
    conn.close()
    return c > 0

def load_faq_from_file(path=FAQ_FILE):
    if not os.path.exists(path):
        logger.warning("FAQ файл не найден: %s", path)
        return 0
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    inserted = 0
    name_lower = path.lower()
    if name_lower.endswith(".csv"):
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                q = row.get("question") or row.get("q") or row.get("Question")
                a = row.get("answer") or row.get("a") or row.get("Answer")
                if q and a:
                    cur.execute("INSERT INTO faq (question, answer) VALUES (?, ?)", (q.strip(), a.strip()))
                    inserted += 1
    elif name_lower.endswith(".json"):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            for item in data:
                q = item.get("question")
                a = item.get("answer")
                if q and a:
                    cur.execute("INSERT INTO faq (question, answer) VALUES (?, ?)", (q.strip(), a.strip()))
                    inserted += 1
    else:
        logger.warning("Неизвестный формат FAQ: %s", path)
    conn.commit()
    conn.close()
    logger.info("Загружено %d записей FAQ из %s", inserted, path)
    return inserted

# ----- Поиск ответа в FAQ -----
def find_faq_answer(user_message, threshold=70):
    """
    Возвращает (answer, score, question) если найдено, иначе (None, 0, None)
    Uses fuzzy matching with question text.
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, question, answer FROM faq")
    best = (None, 0, None)
    for _id, q, a in cur.fetchall():
        # exact substring
        if q.lower() in user_message.lower():
            conn.close()
            return a, 100, q
        score = fuzz.partial_ratio(user_message.lower(), q.lower())
        if score > best[1]:
            best = (a, score, q)
    conn.close()
    if best[1] >= threshold:
        return best[0], best[1], best[2]
    return None, 0, None

# ----- Запись обращения в requests -----
def save_request(user_id, username, department, message):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO requests (user_id, username, department, message, created_at)
        VALUES (?, ?, ?, ?, ?)
    """, (user_id, username, department, message, datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()

# ----- Обработчики бота -----

START, WAIT_DEPARTMENT = range(2)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "Здравствуйте! Я бот тех.поддержки магазина «Продаем все на свете». \n\n"
        "— Напишите ваш вопрос; бот попробует ответить автоматически.\n"
        "— Если бот не найдёт ответ, он предложит направить запрос в отдел.\n\n"
        "Команды для админов: /requests, /export, /addfaq"
    )
    await update.message.reply_text(text)

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_message = update.message.text.strip()
    # Попытка найти ответ в FAQ
    answer, score, matched_q = find_faq_answer(user_message)
    if answer:
        await update.message.reply_text(f"Найден ответ (по совпадению: «{matched_q}», score={score}):\n\n{answer}")
        return

    # Если не найден — сохраняем временно и спрашиваем отдел
    context.user_data["pending_request"] = user_message
    reply_keyboard = [["Отдел программистов", "Отдел продаж"], ["Отмена"]]
    await update.message.reply_text(
        "К сожалению, я не нашёл подходящего ответа. "
        "К какому отделу направить обращение?",
        reply_markup=ReplyKeyboardMarkup(reply_keyboard, one_time_keyboard=True, resize_keyboard=True)
    )

async def handle_department_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    if text == "Отмена":
        context.user_data.pop("pending_request", None)
        await update.message.reply_text("Операция отменена.", reply_markup=ReplyKeyboardRemove())
        return

    if "pending_request" not in context.user_data:
        await update.message.reply_text("Пожалуйста, сначала опишите проблему текстом.")
        return

    message = context.user_data.pop("pending_request")
    department = "programmers" if "программист" in text.lower() else "sales"
    save_request(update.message.from_user.id, update.message.from_user.username, department, message)
    await update.message.reply_text(f"Ваш запрос направлен в {text}. Наши специалисты скоро свяжутся с вами.", reply_markup=ReplyKeyboardRemove())

# ----- Обработка голосового сообщения -----
# Telegram присылает voice (ogg/opus) или audio. Мы скачиваем, конвертим в WAV и распознаём.
async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    file = await update.message.voice.get_file()
    bio = BytesIO()
    await file.download(out=bio)
    bio.seek(0)
    await update.message.reply_text("Получил голосовое сообщение. Обрабатываю...")

    # Конвертация ogg -> wav (pydub использует ffmpeg)
    try:
        def convert_and_recognize(data: bytes):
            audio = AudioSegment.from_file(BytesIO(data), format="ogg")
            wav_io = BytesIO()
            audio.export(wav_io, format="wav")
            wav_io.seek(0)

            recognizer = sr.Recognizer()
            with sr.AudioFile(wav_io) as source:
                audio_data = recognizer.record(source)

            # Используем бесплатный Google Web Speech API (ограничения)
            # При желании заменить на локальный VOSK или Google Cloud Speech
            text = recognizer.recognize_google(audio_data, language="ru-RU")
            return text

        # Запуск в экзекуторе, т.к. это блокирующая работа
        loop = asyncio.get_running_loop()
        recognized_text = await loop.run_in_executor(None, convert_and_recognize, bio.getvalue())
        await update.message.reply_text(f"Распознанный текст:\n\n{recognized_text}")
        # Далее — попытка найти FAQ по распознанному тексту
        answer, score, matched_q = find_faq_answer(recognized_text)
        if answer:
            await update.message.reply_text(f"Автоответ:\n\n{answer}")
        else:
            # Спросим, куда направить
            context.user_data["pending_request"] = recognized_text
            reply_keyboard = [["Отдел программистов", "Отдел продаж"], ["Отмена"]]
            await update.message.reply_text(
                "Я не нашёл подходящего ответа. К какому отделу направить обращение?",
                reply_markup=ReplyKeyboardMarkup(reply_keyboard, one_time_keyboard=True, resize_keyboard=True)
            )
    except sr.UnknownValueError:
        await update.message.reply_text("Не удалось распознать речь в голосовом сообщении.")
    except Exception as e:
        logger.exception("Ошибка при обработке голосового сообщения")
        await update.message.reply_text(f"Ошибка при обработке голосового сообщения: {e}")

# ----- Админ-команды -----
def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        if ADMIN_IDS and user_id not in ADMIN_IDS:
            await update.message.reply_text("Команда доступна только администраторам.")
            return
        return await func(update, context)
    return wrapper

@admin_only
async def cmd_requests(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, user_id, username, department, message, created_at FROM requests ORDER BY id DESC LIMIT 50")
    rows = cur.fetchall()
    conn.close()
    if not rows:
        await update.message.reply_text("Нет обращений.")
        return
    text_lines = []
    for r in rows:
        text_lines.append(f"#{r[0]} [{r[5]}] @{r[2]} ({r[1]}) -> {r[3]}\n{r[4][:200]}")
    text = "\n\n".join(text_lines)
    await update.message.reply_text(text[:4000])  # Telegram limit

@admin_only
async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Экспорт всех обращений в CSV и отправка как файл
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, user_id, username, department, message, created_at FROM requests ORDER BY id")
    rows = cur.fetchall()
    conn.close()
    if not rows:
        await update.message.reply_text("Нет обращений для экспорта.")
        return
    out = BytesIO()
    writer = csv.writer(out)
    writer.writerow(["id", "user_id", "username", "department", "message", "created_at"])
    for r in rows:
        writer.writerow(r)
    out.seek(0)
    await update.message.reply_document(document=out, filename="requests_export.csv")

@admin_only
async def cmd_addfaq_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Отправьте новую запись FAQ в формате: ВОПРОС || ОТВЕТ\n(Например: Как оплатить || Вы можете оплатить картой...)")
    return START

async def cmd_addfaq_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    if "||" not in text:
        await update.message.reply_text("Неверный формат. Используйте: ВОПРОС || ОТВЕТ")
        return START
    q, a = map(str.strip, text.split("||", 1))
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("INSERT INTO faq (question, answer) VALUES (?, ?)", (q, a))
    conn.commit()
    conn.close()
    await update.message.reply_text("FAQ добавлен.")
    return ConversationHandler.END

@admin_only
async def cmd_help_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/requests - показать последние обращения\n"
        "/export - экспорт обращений в CSV\n"
        "/addfaq - добавить запись FAQ (интерактивно)\n"
    )

# ----- Main: запуск приложения -----
def main():
    init_db()
    if not faq_exists():
        # Попытаться загрузить FAQ из файла, если таблица пустая
        load_faq_from_file(FAQ_FILE)

    app = Application.builder().token(TELEGRAM_TOKEN).build()

    # Обычные хендлеры
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))

    # Admin
    app.add_handler(CommandHandler("requests", cmd_requests))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("addfaq", cmd_addfaq_start))
    app.add_handler(CommandHandler("adminhelp", cmd_help_admin))

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("addfaq", cmd_addfaq_start)],
        states={
            START: [MessageHandler(filters.TEXT & ~filters.COMMAND, cmd_addfaq_receive)],
        },
        fallbacks=[]
    )
    app.add_handler(conv_handler)

    # Messages: голос и текст
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    # Выбор отдела (кнопки)
    dept_filter = filters.Regex("Отдел программистов|Отдел продаж|Отмена")
    app.add_handler(MessageHandler(dept_filter & filters.TEXT, handle_department_choice))
    # Текстовые сообщения (всё остальное)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Бот запущен.")
    app.run_polling()

if __name__ == "__main__":
    main()
