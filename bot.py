import os
import sqlite3
from datetime import datetime, timezone

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
POINTS_PER_PHOTO = int(os.getenv("POINTS_PER_PHOTO", "1"))
REQUIRED_PHOTOS = int(os.getenv("REQUIRED_PHOTOS", "10"))
DB_PATH = os.getenv("DB_PATH", "bot.sqlite3")

if not TOKEN or not ADMIN_ID:
    raise RuntimeError("Set BOT_TOKEN and ADMIN_ID environment variables.")

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
    points INTEGER NOT NULL DEFAULT 0
)""")
db.execute("""CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
    photo_ids TEXT NOT NULL, points_awarded INTEGER NOT NULL DEFAULT 0
)""")
db.commit()

# Photos are held in memory until /done. See README for this limitation.
pending_photos = {}


def save_user(user):
    db.execute(
        """INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
        username=excluded.username, first_name=excluded.first_name""",
        (user.id, user.username, user.first_name),
    )
    db.commit()


def get_user_points(user_id):
    row = db.execute("SELECT points FROM users WHERE user_id=?", (user_id,)).fetchone()
    return row[0] if row else 0


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    await update.message.reply_text(
        f"Привет, {user.first_name}!\n\n"
        f"Задание: напиши одно и то же слово на {REQUIRED_PHOTOS} разных поверхностях "
        "и пришли фотографии сюда.\n\n"
        "Отправляй фотографии по одной или альбомами. Когда закончишь, напиши /done.\n"
        "Для отмены отправки используй /cancel.\n\n"
        "Профиль: /profile\nРейтинг: /top"
    )


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    username = f"@{user.username}" if user.username else "не задан"
    await update.message.reply_text(
        f"Профиль\nUsername: {username}\nTelegram ID: {user.id}\n"
        f"Баллы: {get_user_points(user.id)}"
    )


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    if user.id == ADMIN_ID:
        await update.message.reply_text("Фото администратора не добавляются в заявки.")
        return
    photo_id = update.message.photo[-1].file_id
    items = pending_photos.setdefault(user.id, [])
    if len(items) >= REQUIRED_PHOTOS:
        await update.message.reply_text(
            f"Уже собрано {REQUIRED_PHOTOS} фото. Отправь /done для подачи заявки."
        )
        return
    items.append(photo_id)
    await update.message.reply_text(
        f"Фото принято: {len(items)}/{REQUIRED_PHOTOS}. "
        "Можешь отправить следующее или написать /done."
    )


async def done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    photos = pending_photos.get(user.id, [])
    if len(photos) != REQUIRED_PHOTOS:
        await update.message.reply_text(
            f"Пока собрано {len(photos)} из {REQUIRED_PHOTOS} фото. "
            f"Нужно ровно {REQUIRED_PHOTOS}."
        )
        return

    cursor = db.execute(
        "INSERT INTO submissions(user_id, status, created_at, photo_ids) VALUES(?,?,?,?)",
        (user.id, "pending", datetime.now(timezone.utc).isoformat(), "|".join(photos)),
    )
    submission_id = cursor.lastrowid
    db.commit()

    username = f"@{user.username}" if user.username else "не задан"
    caption = (
        f"Заявка #{submission_id}\nУчастник: {user.first_name}\n"
        f"Username: {username}\nTelegram ID: {user.id}\nФото: {len(photos)}"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Одобрить", callback_data=f"approve:{submission_id}"),
        InlineKeyboardButton("❌ Отклонить", callback_data=f"reject:{submission_id}"),
    ]])
    media = [
        InputMediaPhoto(media=pid, caption=caption if i == 0 else None)
        for i, pid in enumerate(photos)
    ]
    try:
        await context.bot.send_media_group(chat_id=ADMIN_ID, media=media)
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=f"Проверь заявку #{submission_id}.",
            reply_markup=keyboard,
        )
    except TelegramError as error:
        # Keep the participant's photos so they can retry after the admin chat is fixed.
        db.execute("UPDATE submissions SET status='delivery_failed' WHERE id=?", (submission_id,))
        db.commit()
        await update.message.reply_text(
            "Не получилось отправить заявку администратору. "
            "Фотографии сохранены в текущем сеансе. "
            "Попроси администратора открыть бота и нажать /start, "
            "а затем проверь ADMIN_ID в настройках Amvera. После исправления "
            "отправь фотографии ещё раз и напиши /done."
        )
        print(f"Failed to deliver submission #{submission_id} to ADMIN_ID={ADMIN_ID}: {error}")
        return

    pending_photos.pop(user.id, None)
    await update.message.reply_text(
        f"Заявка #{submission_id} отправлена на проверку. "
        "Баллы появятся после решения администратора."
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pending_photos.pop(update.effective_user.id, None)
    await update.message.reply_text("Текущая подборка фотографий отменена.")


async def review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.from_user.id != ADMIN_ID:
        await query.edit_message_text("Эта кнопка доступна только администратору.")
        return

    action, sid_text = query.data.split(":")
    sid = int(sid_text)
    row = db.execute(
        "SELECT user_id, status, photo_ids FROM submissions WHERE id=?", (sid,)
    ).fetchone()
    if not row:
        await query.edit_message_text("Заявка не найдена.")
        return

    user_id, status, photo_ids = row
    if status != "pending":
        await query.edit_message_text(f"Заявка уже обработана: {status}.")
        return

    if action == "approve":
        count = len(photo_ids.split("|"))
        awarded = count * POINTS_PER_PHOTO
        db.execute(
            "UPDATE submissions SET status='approved', points_awarded=? WHERE id=?",
            (awarded, sid),
        )
        db.execute("UPDATE users SET points=points+? WHERE user_id=?", (awarded, user_id))
        db.commit()
        await context.bot.send_message(
            chat_id=user_id,
            text=f"✅ Заявка #{sid} одобрена! Начислено {awarded} баллов. "
                 f"Текущий баланс: {get_user_points(user_id)}.",
        )
        await query.edit_message_text(
            f"✅ Заявка #{sid} одобрена. Начислено {awarded} баллов."
        )
    else:
        db.execute("UPDATE submissions SET status='rejected' WHERE id=?", (sid,))
        db.commit()
        await context.bot.send_message(
            chat_id=user_id,
            text=f"❌ Заявка #{sid} отклонена. Если считаешь, что это ошибка, "
                 "свяжись с администратором.",
        )
        await query.edit_message_text(f"❌ Заявка #{sid} отклонена.")


async def leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.execute(
        "SELECT username, first_name, points FROM users "
        "ORDER BY points DESC, first_name LIMIT 10"
    ).fetchall()
    if not rows:
        await update.message.reply_text("Пока участников нет.")
        return
    lines = ["🏆 Топ участников:"]
    for i, (username, first_name, points) in enumerate(rows, 1):
        label = f"@{username}" if username else first_name
        lines.append(f"{i}. {label} — {points} баллов")
    await update.message.reply_text("\n".join(lines))


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("profile", profile))
    app.add_handler(CommandHandler("done", done))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("top", leaderboard))
    app.add_handler(CallbackQueryHandler(
        review_callback, pattern=r"^(approve|reject):\d+$"
    ))
    app.add_handler(MessageHandler(filters.PHOTO, receive_photo))
    print("Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
