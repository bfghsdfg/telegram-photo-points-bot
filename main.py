import logging
import os
import sqlite3
from datetime import datetime, timezone

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}
DB_PATH = os.getenv("DB_PATH", "contest.db")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


def connect():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                first_name TEXT,
                file_id TEXT NOT NULL,
                file_unique_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_submissions_status
            ON submissions(status)
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_submissions_user
            ON submissions(user_id)
        """)


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def display_user(row) -> str:
    name = row["first_name"] or "Участник"
    username = f' (@{row["username"]})' if row["username"] else ""
    return f"{name}{username} · ID {row['user_id']}"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! Это фотоконкурс. 📸\n\n"
        "Отправляй фотографии разных поверхностей с нужным словом. "
        "Каждую фотографию отправляй отдельным сообщением.\n"
        "После проверки администратором одобренное фото принесёт 1 балл.\n\n"
        "Команды:\n"
        "/profile — твой профиль и баллы\n"
        "/rating — таблица лидеров"
    )


async def submit_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    user = update.effective_user

    if not message or not message.photo or not user:
        return

    photo = message.photo[-1]
    try:
        with connect() as db:
            cursor = db.execute(
                """INSERT INTO submissions
                   (user_id, username, first_name, file_id, file_unique_id,
                    status, created_at)
                   VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    user.id,
                    user.username,
                    user.first_name,
                    photo.file_id,
                    photo.file_unique_id,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            submission_id = cursor.lastrowid
    except sqlite3.IntegrityError:
        await message.reply_text("Эта фотография уже отправлялась.")
        return

    await message.reply_text(
        f"Фото №{submission_id} принято и ожидает проверки. "
        "После одобрения ты получишь 1 балл."
    )

    caption = (
        f"📸 Новая фотография №{submission_id}\n"
        f"Участник: {user.full_name}\n"
        f"Telegram ID: {user.id}\n"
        f"Username: @{user.username if user.username else 'не указан'}\n\n"
        f"Проверить: /approve {submission_id}\n"
        f"Отклонить: /reject {submission_id}"
    )
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_photo(
                chat_id=admin_id,
                photo=photo.file_id,
                caption=caption,
            )
        except Exception:
            logger.exception("Не удалось отправить фото администратору %s", admin_id)


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    with connect() as db:
        approved = db.execute(
            "SELECT COUNT(*) AS count FROM submissions WHERE user_id=? AND status='approved'",
            (user.id,),
        ).fetchone()["count"]
        pending = db.execute(
            "SELECT COUNT(*) AS count FROM submissions WHERE user_id=? AND status='pending'",
            (user.id,),
        ).fetchone()["count"]
        rejected = db.execute(
            "SELECT COUNT(*) AS count FROM submissions WHERE user_id=? AND status='rejected'",
            (user.id,),
        ).fetchone()["count"]

    await update.message.reply_text(
        f"👤 Профиль: {user.full_name}\n"
        f"🆔 Telegram ID: {user.id}\n"
        f"🏆 Баллы: {approved}\n"
        f"⏳ На проверке: {pending}\n"
        f"❌ Отклонено: {rejected}"
    )


async def rating(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with connect() as db:
        rows = db.execute("""
            SELECT user_id, username, first_name, COUNT(*) AS points
            FROM submissions
            WHERE status='approved'
            GROUP BY user_id, username, first_name
            ORDER BY points DESC, first_name COLLATE NOCASE
            LIMIT 10
        """).fetchall()

    if not rows:
        await update.message.reply_text("Пока нет участников с одобренными фотографиями.")
        return

    lines = ["🏆 Рейтинг участников:"]
    for index, row in enumerate(rows, start=1):
        name = row["first_name"] or "Участник"
        username = f' (@{row["username"]})' if row["username"] else ""
        lines.append(f"{index}. {name}{username} — {row['points']} балл.")
    await update.message.reply_text("\n".join(lines))


async def pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Эта команда доступна только администратору.")
        return

    with connect() as db:
        rows = db.execute("""
            SELECT id, user_id, username, first_name, created_at
            FROM submissions
            WHERE status='pending'
            ORDER BY id ASC
            LIMIT 30
        """).fetchall()

    if not rows:
        await update.message.reply_text("Нет фотографий, ожидающих проверки.")
        return

    lines = ["⏳ Фотографии на проверке:"]
    for row in rows:
        lines.append(
            f'№{row["id"]} — {display_user(row)}\n'
            f'/approve {row["id"]} или /reject {row["id"]}'
        )
    await update.message.reply_text("\n\n".join(lines))


async def review_submission(update: Update, context: ContextTypes.DEFAULT_TYPE, status: str):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Эта команда доступна только администратору.")
        return

    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.message.reply_text("Укажи номер фотографии. Например: /approve 12")
        return

    submission_id = int(context.args[0])
    with connect() as db:
        row = db.execute(
            "SELECT * FROM submissions WHERE id=?",
            (submission_id,),
        ).fetchone()

        if row is None:
            await update.message.reply_text("Фотография с таким номером не найдена.")
            return
        if row["status"] != "pending":
            await update.message.reply_text("Эта фотография уже была проверена.")
            return

        db.execute(
            """UPDATE submissions
               SET status=?, reviewed_at=?
               WHERE id=? AND status='pending'""",
            (status, datetime.now(timezone.utc).isoformat(), submission_id),
        )

    if status == "approved":
        await update.message.reply_text(f"✅ Фото №{submission_id} одобрено. Начислен 1 балл.")
        notice = f"✅ Твоя фотография №{submission_id} одобрена! Тебе начислен 1 балл."
    else:
        await update.message.reply_text(f"❌ Фото №{submission_id} отклонено.")
        notice = f"Фотография №{submission_id} не прошла проверку."
    try:
        await context.bot.send_message(chat_id=row["user_id"], text=notice)
    except Exception:
        logger.exception("Не удалось уведомить пользователя %s", row["user_id"])


async def approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await review_submission(update, context, "approved")


async def reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await review_submission(update, context, "rejected")


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN.")
    if not ADMIN_IDS:
        logger.warning("ADMIN_IDS не задан: команды администратора будут недоступны.")

    init_db()
    application = Application.builder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("profile", profile))
    application.add_handler(CommandHandler("rating", rating))
    application.add_handler(CommandHandler("pending", pending))
    application.add_handler(CommandHandler("approve", approve))
    application.add_handler(CommandHandler("reject", reject))
    application.add_handler(MessageHandler(filters.PHOTO, submit_photo))

    logger.info("Бот запущен.")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
