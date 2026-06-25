# -*- coding: utf-8 -*-
"""
Telegram-бот «Чек-листы» (версия на PostgreSQL).

Каждый пользователь создаёт собственные чек-листы, добавляет/удаляет задачи,
отмечает выполненные галочкой (они скрываются), настраивает напоминания.
Каждый день в 00:00 (МСК) все галочки сбрасываются.

Библиотека:   python-telegram-bot v21+  +  psycopg2
Хранилище:    PostgreSQL (адрес берётся из переменной окружения DATABASE_URL)

Нужны две переменные окружения:
    BOT_TOKEN     — токен от @BotFather
    DATABASE_URL  — строка подключения к PostgreSQL, например:
                    postgresql://user:pass@host:5432/dbname
"""

import os
import logging
import threading
from datetime import time
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, HTTPServer

import psycopg2
import psycopg2.extras

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ----------------------------------------------------------------------------
# Настройки
# ----------------------------------------------------------------------------
TOKEN = os.environ.get("BOT_TOKEN", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
TZ = ZoneInfo("Europe/Moscow")           # часовой пояс для сброса и напоминаний

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ----------------------------------------------------------------------------
# Подключение к PostgreSQL с авто-переподключением
# ----------------------------------------------------------------------------
_conn = None


def get_conn():
    """Вернуть открытое соединение, при необходимости переоткрыть его."""
    global _conn
    if _conn is None or _conn.closed:
        _conn = psycopg2.connect(
            DATABASE_URL,
            cursor_factory=psycopg2.extras.RealDictCursor,
        )
        _conn.autocommit = True
    return _conn


def q(sql, params=(), one=False, all=False):
    """
    Выполнить запрос. Если соединение «отвалилось» (бесплатные облачные БД
    закрывают простаивающие коннекты) — один раз переподключаемся и повторяем.
    """
    last_err = None
    for _ in range(2):
        try:
            cur = get_conn().cursor()
            cur.execute(sql, params)
            if one:
                return cur.fetchone()
            if all:
                return cur.fetchall()
            return None
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            last_err = e
            global _conn
            try:
                if _conn:
                    _conn.close()
            except Exception:
                pass
            _conn = None
    raise last_err


def init_db():
    q(
        """
        CREATE TABLE IF NOT EXISTS checklists (
            id      SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            name    TEXT   NOT NULL
        );
        """
    )
    q(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id           SERIAL PRIMARY KEY,
            checklist_id INTEGER NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
            text         TEXT    NOT NULL,
            done         BOOLEAN NOT NULL DEFAULT FALSE
        );
        """
    )
    q(
        """
        CREATE TABLE IF NOT EXISTS reminders (
            checklist_id INTEGER PRIMARY KEY REFERENCES checklists(id) ON DELETE CASCADE,
            hour         INTEGER NOT NULL,
            minute       INTEGER NOT NULL
        );
        """
    )


# --- helpers -----------------------------------------------------------------
def get_checklists(user_id):
    return q("SELECT * FROM checklists WHERE user_id=%s ORDER BY id", (user_id,), all=True)


def get_checklist(cl_id):
    return q("SELECT * FROM checklists WHERE id=%s", (cl_id,), one=True)


def get_tasks(cl_id, only_undone=False):
    sql = "SELECT * FROM tasks WHERE checklist_id=%s"
    if only_undone:
        sql += " AND done=FALSE"
    sql += " ORDER BY id"
    return q(sql, (cl_id,), all=True)


def get_reminder(cl_id):
    return q("SELECT * FROM reminders WHERE checklist_id=%s", (cl_id,), one=True)


# ----------------------------------------------------------------------------
# Рендеринг экранов (текст + клавиатура)
# ----------------------------------------------------------------------------
def render_main(user_id):
    cls = get_checklists(user_id)
    text = "📋 *Твои чек-листы*\n\nВыбери чек-лист или создай новый."
    if not cls:
        text = "📋 *Твои чек-листы*\n\nУ тебя пока нет чек-листов. Создай первый!"
    rows = [[InlineKeyboardButton(c["name"], callback_data=f"cl:{c['id']}")] for c in cls]
    rows.append([InlineKeyboardButton("➕ Создать чек-лист", callback_data="new")])
    return text, InlineKeyboardMarkup(rows)


def render_checklist(cl_id):
    cl = get_checklist(cl_id)
    tasks = get_tasks(cl_id, only_undone=True)
    rem = get_reminder(cl_id)
    rem_txt = f"\n⏰ Напоминание: {rem['hour']:02d}:{rem['minute']:02d}" if rem else ""
    if tasks:
        text = f"*{cl['name']}*{rem_txt}\n\nНажми на задачу, чтобы отметить выполненной:"
        rows = [
            [InlineKeyboardButton(f"⬜ {t['text']}", callback_data=f"tog:{t['id']}")]
            for t in tasks
        ]
    else:
        all_tasks = get_tasks(cl_id)
        if all_tasks:
            text = f"*{cl['name']}*{rem_txt}\n\n✅ Все задачи выполнены! Сбросятся в 00:00."
        else:
            text = f"*{cl['name']}*{rem_txt}\n\nЗадач пока нет. Добавь первую."
        rows = []
    rows.append([InlineKeyboardButton("➕ Добавить задачу", callback_data=f"add:{cl_id}")])
    rows.append([InlineKeyboardButton("⚙️ Управление", callback_data=f"mng:{cl_id}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="home")])
    return text, InlineKeyboardMarkup(rows)


def render_manage(cl_id):
    cl = get_checklist(cl_id)
    tasks = get_tasks(cl_id)
    rem = get_reminder(cl_id)
    text = f"⚙️ *Управление: {cl['name']}*\n\nНажми на задачу, чтобы удалить её:"
    rows = [
        [InlineKeyboardButton(f"🗑 {t['text']}", callback_data=f"del:{t['id']}")]
        for t in tasks
    ]
    if rem:
        rows.append([InlineKeyboardButton(
            f"⏰ Напоминание: {rem['hour']:02d}:{rem['minute']:02d} (изменить)",
            callback_data=f"rem:{cl_id}")])
        rows.append([InlineKeyboardButton("🔕 Убрать напоминание", callback_data=f"remoff:{cl_id}")])
    else:
        rows.append([InlineKeyboardButton("⏰ Поставить напоминание", callback_data=f"rem:{cl_id}")])
    rows.append([InlineKeyboardButton("❌ Удалить весь чек-лист", callback_data=f"delcl:{cl_id}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"cl:{cl_id}")])
    return text, InlineKeyboardMarkup(rows)


# ----------------------------------------------------------------------------
# Напоминания (JobQueue)
# ----------------------------------------------------------------------------
def schedule_reminder(job_queue, cl_id, hour, minute):
    """Создать/пересоздать ежедневное напоминание для чек-листа."""
    name = f"rem_{cl_id}"
    for job in job_queue.get_jobs_by_name(name):
        job.schedule_removal()
    job_queue.run_daily(
        reminder_job,
        time=time(hour=hour, minute=minute, tzinfo=TZ),
        name=name,
        data=cl_id,
    )


def unschedule_reminder(job_queue, cl_id):
    for job in job_queue.get_jobs_by_name(f"rem_{cl_id}"):
        job.schedule_removal()


async def reminder_job(context: ContextTypes.DEFAULT_TYPE):
    cl_id = context.job.data
    cl = get_checklist(cl_id)
    if not cl:
        return
    undone = get_tasks(cl_id, only_undone=True)
    if not undone:
        return  # всё выполнено — не беспокоим
    lines = "\n".join(f"• {t['text']}" for t in undone)
    await context.bot.send_message(
        chat_id=cl["user_id"],
        text=f"⏰ *Напоминание по чек-листу «{cl['name']}»*\n\nОсталось выполнить:\n{lines}",
        parse_mode="Markdown",
    )


async def daily_reset(context: ContextTypes.DEFAULT_TYPE):
    """Сброс всех галочек в 00:00 МСК."""
    q("UPDATE tasks SET done=FALSE")
    log.info("Ежедневный сброс галочек выполнен.")


# ----------------------------------------------------------------------------
# Хендлеры
# ----------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("await", None)
    text, kb = render_main(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb, parse_mode="Markdown")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    uid = query.from_user.id
    context.user_data.pop("await", None)

    if data == "home":
        text, kb = render_main(uid)

    elif data == "new":
        context.user_data["await"] = ("new",)
        await query.edit_message_text("✏️ Введи название нового чек-листа:")
        return

    elif data.startswith("cl:"):
        text, kb = render_checklist(int(data[3:]))

    elif data.startswith("tog:"):
        tid = int(data[4:])
        row = q("SELECT checklist_id, done FROM tasks WHERE id=%s", (tid,), one=True)
        if row:
            q("UPDATE tasks SET done=%s WHERE id=%s", (not row["done"], tid))
            text, kb = render_checklist(row["checklist_id"])
        else:
            text, kb = render_main(uid)

    elif data.startswith("add:"):
        cl_id = int(data[4:])
        context.user_data["await"] = ("add", cl_id)
        await query.edit_message_text("✏️ Введи текст задачи (можно несколько строк — каждая станет отдельной задачей):")
        return

    elif data.startswith("mng:"):
        text, kb = render_manage(int(data[4:]))

    elif data.startswith("del:"):
        tid = int(data[4:])
        row = q("SELECT checklist_id FROM tasks WHERE id=%s", (tid,), one=True)
        q("DELETE FROM tasks WHERE id=%s", (tid,))
        text, kb = render_manage(row["checklist_id"]) if row else render_main(uid)

    elif data.startswith("rem:"):
        cl_id = int(data[4:])
        context.user_data["await"] = ("rem", cl_id)
        await query.edit_message_text("⏰ Введи время напоминания в формате ЧЧ:ММ (например 10:00):")
        return

    elif data.startswith("remoff:"):
        cl_id = int(data[7:])
        q("DELETE FROM reminders WHERE checklist_id=%s", (cl_id,))
        unschedule_reminder(context.job_queue, cl_id)
        text, kb = render_manage(cl_id)

    elif data.startswith("delcl:"):
        cl_id = int(data[6:])
        q("DELETE FROM checklists WHERE id=%s", (cl_id,))  # tasks/reminders удалятся каскадом
        unschedule_reminder(context.job_queue, cl_id)
        text, kb = render_main(uid)

    else:
        text, kb = render_main(uid)

    await query.edit_message_text(text, reply_markup=kb, parse_mode="Markdown")


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("await")
    if not state:
        text, kb = render_main(update.effective_user.id)
        await update.message.reply_text(text, reply_markup=kb, parse_mode="Markdown")
        return

    uid = update.effective_user.id
    msg = update.message.text.strip()

    if state[0] == "new":
        row = q(
            "INSERT INTO checklists (user_id, name) VALUES (%s, %s) RETURNING id",
            (uid, msg), one=True,
        )
        context.user_data.pop("await", None)
        text, kb = render_checklist(row["id"])
        await update.message.reply_text(f"✅ Чек-лист «{msg}» создан.")
        await update.message.reply_text(text, reply_markup=kb, parse_mode="Markdown")

    elif state[0] == "add":
        cl_id = state[1]
        added = 0
        for line in msg.split("\n"):
            line = line.strip()
            if line:
                q("INSERT INTO tasks (checklist_id, text) VALUES (%s, %s)", (cl_id, line))
                added += 1
        context.user_data.pop("await", None)
        text, kb = render_checklist(cl_id)
        await update.message.reply_text(f"✅ Добавлено задач: {added}")
        await update.message.reply_text(text, reply_markup=kb, parse_mode="Markdown")

    elif state[0] == "rem":
        cl_id = state[1]
        try:
            hh, mm = msg.split(":")
            hour, minute = int(hh), int(mm)
            assert 0 <= hour <= 23 and 0 <= minute <= 59
        except Exception:
            await update.message.reply_text("❌ Неверный формат. Введи время как 10:00")
            return
        q(
            "INSERT INTO reminders (checklist_id, hour, minute) VALUES (%s, %s, %s) "
            "ON CONFLICT (checklist_id) DO UPDATE SET hour=EXCLUDED.hour, minute=EXCLUDED.minute",
            (cl_id, hour, minute),
        )
        schedule_reminder(context.job_queue, cl_id, hour, minute)
        context.user_data.pop("await", None)
        text, kb = render_manage(cl_id)
        await update.message.reply_text(f"✅ Напоминание установлено на {hour:02d}:{minute:02d} (МСК)")
        await update.message.reply_text(text, reply_markup=kb, parse_mode="Markdown")


# ----------------------------------------------------------------------------
# Мини веб-сервер для keep-alive (нужен на Render и подобных хостингах).
# Render запускает только «веб-сервисы», которым нужно слушать порт PORT, и
# усыпляет их при простое. Этот сервер отвечает «ok» на пинги, а внешний
# «будильник» (UptimeRobot / cron-job.org) дёргает его каждые ~10 минут,
# чтобы бот не засыпал и напоминания/сброс срабатывали вовремя.
# Локально и на VPS переменной PORT нет — сервер не запускается.
# ----------------------------------------------------------------------------
def start_health_server():
    port = int(os.environ.get("PORT", "0"))
    if not port:
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass  # не засорять логи

    srv = HTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("Health-сервер слушает порт %s (keep-alive для Render).", port)


# ----------------------------------------------------------------------------
# Запуск
# ----------------------------------------------------------------------------
async def post_init(app: Application):
    app.job_queue.run_daily(daily_reset, time=time(hour=0, minute=0, tzinfo=TZ), name="daily_reset")
    for r in q("SELECT * FROM reminders", all=True):
        schedule_reminder(app.job_queue, r["checklist_id"], r["hour"], r["minute"])
    log.info("Напоминания и ежедневный сброс запланированы.")


def main():
    if not TOKEN:
        raise SystemExit("Не задан BOT_TOKEN (переменная окружения).")
    if not DATABASE_URL:
        raise SystemExit("Не задан DATABASE_URL (переменная окружения).")
    start_health_server()
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Бот запущен.")
    app.run_polling()


if __name__ == "__main__":
    main()
