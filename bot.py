import os
import sqlite3
from datetime import datetime, timezone

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, InputMediaPhoto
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

# 1 point = 1.30 RUB. Minimum payout is 50 RUB; payout amounts increase in 50 RUB steps.
RUB_PER_POINT_KOPECKS = 130
MIN_PAYOUT_KOPECKS = 5000
MIN_PAYOUT_POINTS = (MIN_PAYOUT_KOPECKS + RUB_PER_POINT_KOPECKS - 1) // RUB_PER_POINT_KOPECKS

if not TOKEN or not ADMIN_ID:
    raise RuntimeError("Set BOT_TOKEN and ADMIN_ID environment variables.")

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("PRAGMA foreign_keys = ON")
db.execute("""CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
    points INTEGER NOT NULL DEFAULT 0,
    total_photos INTEGER NOT NULL DEFAULT 0
)""")
# Upgrade existing databases without resetting balances.
user_columns = {row[1] for row in db.execute("PRAGMA table_info(users)").fetchall()}
if "total_photos" not in user_columns:
    db.execute("ALTER TABLE users ADD COLUMN total_photos INTEGER NOT NULL DEFAULT 0")

db.execute("""CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
    photo_ids TEXT NOT NULL, points_awarded INTEGER NOT NULL DEFAULT 0
)""")
# Remember previously received Telegram files to flag repeats.
db.execute("""CREATE TABLE IF NOT EXISTS photo_checks (
    file_unique_id TEXT PRIMARY KEY,
    first_user_id INTEGER NOT NULL,
    first_seen TEXT NOT NULL
)""")
# Backfill counts from submissions already present in the database.
db.execute("""
    UPDATE users SET total_photos = (
        SELECT COALESCE(SUM(length(photo_ids) - length(replace(photo_ids, '|', '')) + 1), 0)
        FROM submissions WHERE submissions.user_id = users.user_id
    ) WHERE total_photos = 0
""")
# New tables are created safely on existing databases; existing balances are preserved.
db.execute("""CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    points INTEGER NOT NULL,
    amount_kopecks INTEGER NOT NULL DEFAULT 0,
    description TEXT NOT NULL,
    created_at TEXT NOT NULL
)""")
db.execute("""CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    points INTEGER NOT NULL,
    amount_kopecks INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    reviewed_at TEXT
)""")
# Backfill the history for previously approved photo submissions (safe to run on every startup).
db.execute("""
    INSERT INTO transactions(user_id, kind, points, amount_kopecks, description, created_at)
    SELECT s.user_id, 'credit', s.points_awarded, s.points_awarded * ?,
           'Одобрена заявка #' || s.id, s.created_at
    FROM submissions s
    WHERE s.status='approved' AND s.points_awarded > 0
      AND NOT EXISTS (
          SELECT 1 FROM transactions t
          WHERE t.user_id=s.user_id
            AND t.description='Одобрена заявка #' || s.id
      )
""", (RUB_PER_POINT_KOPECKS,))
db.commit()

# Photos are held in memory until /done. See README for this limitation.
pending_photos = {}
pending_duplicate_flags = {}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def rubles_from_points(points):
    # Return integer kopecks to avoid floating-point rounding errors.
    return points * RUB_PER_POINT_KOPECKS


def format_rubles(kopecks):
    return f"{kopecks // 100},{kopecks % 100:02d}"


def save_user(user):
    db.execute(
        """INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
        username=excluded.username, first_name=excluded.first_name""",
        (user.id, user.username, user.first_name),
    )
    db.commit()


def get_total_photos(user_id):
    row = db.execute("SELECT total_photos FROM users WHERE user_id=?", (user_id,)).fetchone()
    return row[0] if row else 0


def get_user_points(user_id):
    row = db.execute("SELECT points FROM users WHERE user_id=?", (user_id,)).fetchone()
    return row[0] if row else 0


def get_reserved_points(user_id):
    row = db.execute(
        "SELECT COALESCE(SUM(points), 0) FROM withdrawals WHERE user_id=? AND status='pending'",
        (user_id,),
    ).fetchone()
    return row[0] or 0


def get_available_points(user_id):
    return max(0, get_user_points(user_id) - get_reserved_points(user_id))


MAIN_MENU = ReplyKeyboardMarkup(
    [["💰 Кошелёк", "💸 Вывести"], ["📜 История", "👤 Профиль"],
     ["🏆 Топ", "✅ Готово"], ["❌ Отмена"]],
    resize_keyboard=True,
    is_persistent=True,
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    await update.message.reply_text(
        f"Привет, {user.first_name}!\n\n"
        f"Задание: напиши одно и то же слово на {REQUIRED_PHOTOS} разных поверхностях "
        "и пришли фотографии сюда.\n\n"
        "Отправляй фотографии по одной или альбомами. Когда закончишь, напиши /done.\n"
        "Для отмены отправки используй /cancel.\n\n"
        "Профиль: /profile\nКошелёк: /wallet\nИстория: /history\n"
        "Запрос выплаты: /withdraw\nРейтинг: /top",
        reply_markup=MAIN_MENU,
    )


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    username = f"@{user.username}" if user.username else "не задан"
    points = get_user_points(user.id)
    available = get_available_points(user.id)
    await update.message.reply_text(
        f"Профиль\nUsername: {username}\nTelegram ID: {user.id}\n"
        f"Баллы: {points}\nВсего отправлено фотографий: {get_total_photos(user.id)}\nДоступно для вывода: {available} баллов "
        f"({format_rubles(rubles_from_points(available))} ₽)"
    )


async def wallet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    total = get_user_points(user.id)
    reserved = get_reserved_points(user.id)
    available = get_available_points(user.id)
    await update.message.reply_text(
        "💰 ТВОЙ КОШЕЛЁК\n\n"
        f"Всего баллов: {total}\n"
        f"В ожидании выплаты: {reserved} баллов\n"
        f"Доступно: {available} баллов\n\n"
        f"Сумма доступного баланса: {format_rubles(rubles_from_points(available))} ₽\n"
        "Курс: 1 балл = 1,30 ₽\n"
        f"Минимальная заявка: 50 ₽ ({MIN_PAYOUT_POINTS} баллов); суммы кратны 50 ₽.\n\n"
        "Чтобы запросить выплату всего доступного баланса, напиши /withdraw."
    )


async def history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    events = []
    tx_rows = db.execute(
        "SELECT kind, points, amount_kopecks, description, created_at "
        "FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT 10",
        (user.id,),
    ).fetchall()
    for kind, points, amount, description, created in tx_rows:
        sign = "+" if points > 0 else ""
        events.append((created, f"{'➕' if points > 0 else '➖'} {description}: "
                                f"{sign}{points} баллов ({format_rubles(abs(amount))} ₽)"))
    withdrawal_rows = db.execute(
        "SELECT id, points, amount_kopecks, status, created_at "
        "FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 10",
        (user.id,),
    ).fetchall()
    status_names = {
        "pending": "ожидает решения",
        "approved": "одобрена",
        "rejected": "отклонена",
    }
    for wid, points, amount, status, created in withdrawal_rows:
        events.append((created, f"💸 Заявка на выплату #{wid}: {points} баллов / "
                                f"{format_rubles(amount)} ₽ — {status_names.get(status, status)}"))
    events.sort(key=lambda item: item[0], reverse=True)
    if not events:
        await update.message.reply_text("История пока пустая.")
        return
    lines = ["📜 ПОСЛЕДНИЕ ОПЕРАЦИИ"]
    lines.extend(text for _, text in events[:15])
    await update.message.reply_text("\n".join(lines))


async def withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    available = get_available_points(user.id)
    max_rubles = (rubles_from_points(available) // 5000) * 50
    if max_rubles < 50:
        needed = max(0, (5000 + RUB_PER_POINT_KOPECKS - 1) // RUB_PER_POINT_KOPECKS - available)
        await update.message.reply_text(
            "Минимальная сумма вывода — 50 ₽.\n"
            f"У тебя доступно {available} баллов ({format_rubles(rubles_from_points(available))} ₽).\n"
            f"Нужно ещё минимум {needed} баллов."
        )
        return

    options = list(range(50, min(max_rubles, 2500) + 1, 50))
    if max_rubles > 2500:
        options.append(max_rubles)
    rows = []
    for i in range(0, len(options), 2):
        row = [InlineKeyboardButton(f"{amount} ₽", callback_data=f"payout_request:{amount}")
               for amount in options[i:i + 2]]
        rows.append(row)
    rows.append([InlineKeyboardButton("Отмена", callback_data="payout_cancel")])
    await update.message.reply_text(
        "Выбери сумму вывода. Доступные суммы увеличиваются шагом 50 ₽:\n"
        f"Максимум сейчас: {max_rubles} ₽.\n"
        "Баллы будут списаны только после подтверждения выплаты администратором.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def payout_request_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = query.from_user
    save_user(user)
    if query.data == "payout_cancel":
        await query.edit_message_text("Вывод отменён.")
        return
    try:
        amount_rubles = int(query.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await query.edit_message_text("Некорректная сумма вывода.")
        return
    if amount_rubles < 50 or amount_rubles % 50 != 0:
        await query.edit_message_text("Сумма должна быть кратна 50 ₽ и не меньше 50 ₽.")
        return
    amount_kopecks = amount_rubles * 100
    points = (amount_kopecks + RUB_PER_POINT_KOPECKS - 1) // RUB_PER_POINT_KOPECKS
    available = get_available_points(user.id)
    if points > available:
        await query.edit_message_text("Недостаточно доступных баллов для этой суммы. Открой /withdraw и выбери сумму заново.")
        return
    cursor = db.execute(
        "INSERT INTO withdrawals(user_id, points, amount_kopecks, status, created_at) VALUES(?,?,?,'pending',?)",
        (user.id, points, amount_kopecks, now_iso()),
    )
    withdrawal_id = cursor.lastrowid
    db.commit()
    username = f"@{user.username}" if user.username else "не задан"
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Отметить выплаченной", callback_data=f"payout_approve:{withdrawal_id}"),
        InlineKeyboardButton("❌ Отклонить", callback_data=f"payout_reject:{withdrawal_id}"),
    ]])
    try:
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(f"💸 Заявка на выплату #{withdrawal_id}\n"
                  f"Участник: {user.first_name}\nUsername: {username}\n"
                  f"Telegram ID: {user.id}\nСумма: {format_rubles(amount_kopecks)} ₽\n"
                  f"Списать баллов: {points}\n\nПосле фактической выплаты нажми соответствующую кнопку."),
            reply_markup=keyboard,
        )
    except TelegramError as error:
        db.execute("UPDATE withdrawals SET status='rejected', reviewed_at=? WHERE id=?", (now_iso(), withdrawal_id))
        db.commit()
        await query.edit_message_text("Не удалось отправить заявку администратору. Баллы снова доступны. Попробуй позже.")
        print(f"Failed to deliver withdrawal #{withdrawal_id} to ADMIN_ID={ADMIN_ID}: {error}")
        return
    await query.edit_message_text(
        f"✅ Заявка #{withdrawal_id} отправлена администратору на выплату {amount_rubles} ₽. "
        f"Зарезервировано {points} баллов до решения администратора."
    )

async def menu_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actions = {
        "💰 Кошелёк": wallet,
        "💸 Вывести": withdraw,
        "📜 История": history,
        "👤 Профиль": profile,
        "🏆 Топ": leaderboard,
        "✅ Готово": done,
        "❌ Отмена": cancel,
    }
    action = actions.get(update.message.text)
    if action:
        await action(update, context)


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    if user.id == ADMIN_ID:
        await update.message.reply_text("Фото администратора не добавляются в заявки.")
        return
    photo = update.message.photo[-1]
    items = pending_photos.setdefault(user.id, [])
    if len(items) >= REQUIRED_PHOTOS:
        await update.message.reply_text(
            f"Уже собрано {REQUIRED_PHOTOS} фото. Отправь /done для подачи заявки."
        )
        return

    # Telegram file_unique_id detects the same uploaded file if it is sent again.
    cursor = db.execute(
        "INSERT OR IGNORE INTO photo_checks(file_unique_id, first_user_id, first_seen) VALUES(?,?,?)",
        (photo.file_unique_id, user.id, now_iso()),
    )
    is_duplicate = cursor.rowcount == 0
    db.execute("UPDATE users SET total_photos=total_photos+1 WHERE user_id=?", (user.id,))
    db.commit()

    items.append(photo.file_id)
    pending_duplicate_flags.setdefault(user.id, []).append(is_duplicate)
    duplicate_note = "\n⚠️ Этот файл уже отправляли раньше." if is_duplicate else ""
    await update.message.reply_text(
        f"Фото принято: {len(items)}/{REQUIRED_PHOTOS}.\n"
        f"Всего за всё время: {get_total_photos(user.id)} фотографий."
        f"{duplicate_note}\n"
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
        (user.id, "pending", now_iso(), "|".join(photos)),
    )
    submission_id = cursor.lastrowid
    db.commit()

    username = f"@{user.username}" if user.username else "не задан"
    duplicate_count = sum(pending_duplicate_flags.get(user.id, []))
    is_suspicious = duplicate_count > 0
    duplicate_warning = (
        f"\\n⚠️ Причина: {duplicate_count} фото уже встречались ранее (совпадает Telegram file ID)."
        if is_suspicious else "\\nПовторы по Telegram file ID не обнаружены."
    )
    review_label = "🚩 ПОДОЗРИТЕЛЬНАЯ ЗАЯВКА\\n" if is_suspicious else "🟢 Явных повторов не найдено\\n"
    caption = (
        f"{review_label}Заявка #{submission_id}\\nУчастник: {user.first_name}\\n"
        f"Username: {username}\\nTelegram ID: {user.id}\\n"
        f"Фото в заявке: {len(photos)}\\n"
        f"Всего фото за всё время: {get_total_photos(user.id)}"
        f"{duplicate_warning}\\n"
        "Проверка автоматическая и не доказывает нарушение — решение остаётся за администратором."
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
    pending_duplicate_flags.pop(user.id, None)
    await update.message.reply_text(
        f"Заявка #{submission_id} отправлена на проверку. "
        "Баллы появятся после решения администратора."
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    pending_photos.pop(user_id, None)
    pending_duplicate_flags.pop(user_id, None)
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
        db.execute(
            "INSERT INTO transactions(user_id, kind, points, amount_kopecks, description, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (user_id, "credit", awarded, rubles_from_points(awarded),
             f"Одобрена заявка #{sid}", now_iso()),
        )
        db.commit()
        await context.bot.send_message(
            chat_id=user_id,
            text=f"✅ Заявка #{sid} одобрена! Начислено {awarded} баллов.\n"
                 f"Текущий баланс: {get_user_points(user_id)} баллов "
                 f"({format_rubles(rubles_from_points(get_user_points(user_id)))} ₽).\n"
                 "Посмотреть кошелёк: /wallet",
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


async def payout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.from_user.id != ADMIN_ID:
        await query.edit_message_text("Эта кнопка доступна только администратору.")
        return

    action, wid_text = query.data.split(":")
    wid = int(wid_text)
    row = db.execute(
        "SELECT user_id, points, amount_kopecks, status FROM withdrawals WHERE id=?",
        (wid,),
    ).fetchone()
    if not row:
        await query.edit_message_text("Заявка на выплату не найдена.")
        return

    user_id, points, amount, status = row
    if status != "pending":
        await query.edit_message_text(f"Заявка уже обработана: {status}.")
        return

    if action == "payout_approve":
        current_points = get_user_points(user_id)
        if current_points < points:
            await query.edit_message_text(
                "Недостаточно баллов для завершения выплаты. Проверь баланс вручную."
            )
            return
        db.execute("UPDATE users SET points=points-? WHERE user_id=?", (points, user_id))
        db.execute(
            "UPDATE withdrawals SET status='approved', reviewed_at=? WHERE id=?",
            (now_iso(), wid),
        )
        db.execute(
            "INSERT INTO transactions(user_id, kind, points, amount_kopecks, description, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (user_id, "debit", -points, -amount, f"Выплата #{wid} отмечена администратором", now_iso()),
        )
        db.commit()
        await context.bot.send_message(
            chat_id=user_id,
            text=f"✅ Заявка на выплату #{wid} отмечена как выплаченная.\n"
                 f"Сумма: {format_rubles(amount)} ₽.\n"
                 f"Списано: {points} баллов.\n"
                 f"Остаток: {get_user_points(user_id)} баллов.\n"
                 "Если деньги ещё не переведены, свяжись с администратором.",
        )
        await query.edit_message_text(
            f"✅ Выплата #{wid} отмечена как выплаченная: {format_rubles(amount)} ₽."
        )
    else:
        db.execute(
            "UPDATE withdrawals SET status='rejected', reviewed_at=? WHERE id=?",
            (now_iso(), wid),
        )
        db.commit()
        await context.bot.send_message(
            chat_id=user_id,
            text=f"❌ Заявка на выплату #{wid} отклонена. "
                 f"{points} баллов снова доступны на балансе.",
        )
        await query.edit_message_text(f"❌ Заявка на выплату #{wid} отклонена.")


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
    app.add_handler(CommandHandler("wallet", wallet))
    app.add_handler(CommandHandler("history", history))
    app.add_handler(CommandHandler("withdraw", withdraw))
    app.add_handler(CommandHandler("done", done))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("top", leaderboard))
    app.add_handler(MessageHandler(
        filters.TEXT & filters.Regex(r"^(💰 Кошелёк|💸 Вывести|📜 История|👤 Профиль|🏆 Топ|✅ Готово|❌ Отмена)$"),
        menu_button,
    ))
    app.add_handler(CallbackQueryHandler(
        review_callback, pattern=r"^(approve|reject):\d+$"
    ))
    app.add_handler(CallbackQueryHandler(
        payout_request_callback, pattern=r"^(payout_request:\d+|payout_cancel)$"
    ))
    app.add_handler(CallbackQueryHandler(
        payout_callback, pattern=r"^(payout_approve|payout_reject):\d+$"
    ))
    app.add_handler(MessageHandler(filters.PHOTO, receive_photo))
    print("Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
