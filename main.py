# -*- coding: utf-8 -*-
"""
Telegram-бот для канала «Братск любит» (aiogram 3.x)

Возможности:
- Меню: «Предложить пост», «Удалить пост», «Кто написал пост»
- Модерация через inline-кнопки «Одобрить» / «Отклонить» в чате модерации
- Публикация approved-постов в канал, уведомление автора
- Реальное удаление поста из канала по пересылке (нужны права админа канала)
- Защита от спама: лимит 3 поста в сутки (ADMIN_IDS без лимита)
- Команда /stats для админов
- Редактирование отклонённого поста (inline-кнопка «✏️ Переписать пост»)
- «Кто написал пост»: поиск по CHANNEL_ID, затем по CHAT_ID

Переменные окружения:
    BOT_TOKEN   — токен бота
    CHAT_ID     — id чата модерации (число, может быть отрицательным)
    CHANNEL_ID  — id канала (число, обычно отрицательное или @username)
    ADMIN_IDS   — id админов через запятую, например "123456,789012"
"""

import asyncio
import logging
import os
import sqlite3
import sys
from datetime import datetime, date

# --- Безопасное чтение переменных окружения -------------------------------
# Если переменная не задана или задана криво — пишем ПОНЯТНОЕ сообщение в лог
# и выходим со статусом 0. Так хостинг НЕ уходит в бесконечный restart-loop,
# а в логах сразу видно, какую именно переменную нужно дописать в панели.


def _die(msg: str) -> None:
    print("=" * 60, flush=True)
    print("БОТ НЕ ЗАПУЩЕН: " + msg, flush=True)
    print("Проверьте переменные окружения в панели bothost и перезапустите.", flush=True)
    print("=" * 60, flush=True)
    sys.exit(0)


def _env(name: str, default=None):
    value = os.environ.get(name, default)
    if isinstance(value, str):
        value = value.strip().strip('"').strip("'")
    return value


def _env_int(name: str):
    raw = _env(name)
    if not raw:
        _die(f"не задана переменная {name}")
    try:
        return int(raw)
    except ValueError:
        _die(f"{name}='{raw}' — должно быть ЧИСЛО (например -1001234567890), без букв и скобок")


BOT_TOKEN = _env("BOT_TOKEN")
if not BOT_TOKEN or ":" not in BOT_TOKEN:
    _die("BOT_TOKEN пустой или неверный (формат 123456789:AA...)")

CHAT_ID = _env_int("CHAT_ID")

CHANNEL_ID_RAW = _env("CHANNEL_ID")
if not CHANNEL_ID_RAW:
    _die("не задана переменная CHANNEL_ID")
try:
    CHANNEL_ID = int(CHANNEL_ID_RAW)
except ValueError:
    # Допускаем формат @channelname
    if not CHANNEL_ID_RAW.startswith("@"):
        _die(f"CHANNEL_ID='{CHANNEL_ID_RAW}' — должно быть число (например -1001234567890) или @username")
    CHANNEL_ID = CHANNEL_ID_RAW

ADMIN_IDS = []
for x in (_env("ADMIN_IDS", "") or "").split(","):
    x = x.strip()
    if not x:
        continue
    try:
        ADMIN_IDS.append(int(x))
    except ValueError:
        _die(f"ADMIN_IDS содержит не число: '{x}' (формат: 123456,789012)")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)

POSTS_PER_DAY_LIMIT = 3

DB_FILE = "posts.db"

# --- Импорты aiogram ПОСЛЕ проверки переменных ----------------------------
try:
    from aiogram import Bot, Dispatcher, F, Router
    from aiogram.client.default import DefaultBotProperties
    from aiogram.filters import Command, CommandStart, StateFilter
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.state import State, StatesGroup
    from aiogram.types import (
        CallbackQuery,
        InlineKeyboardButton,
        InlineKeyboardMarkup,
        Message,
    )
except ImportError as e:
    _die(f"не установлен aiogram ({e}). Проверьте requirements.txt: aiogram>=3.4.0")

# ----------------------------------------------------------------------------
# База данных
# ----------------------------------------------------------------------------


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            text TEXT,
            photo_file_id TEXT,
            status TEXT NOT NULL DEFAULT 'pending',   -- pending / approved / rejected
            created_at TEXT NOT NULL,
            mod_chat_id INTEGER,                      -- чат модерации (куда отправлен пост)
            mod_message_id INTEGER,                   -- id сообщения в чате модерации
            channel_chat_id INTEGER,                  -- канал/чат, куда опубликован пост
            channel_message_id INTEGER                -- id сообщения в канале
        )
        """
    )
    # Старые БД могли не иметь этих колонок — добавляем при необходимости
    existing = {row[1] for row in cur.execute("PRAGMA table_info(posts)").fetchall()}
    for col, typ in (
        ("mod_chat_id", "INTEGER"),
        ("mod_message_id", "INTEGER"),
        ("channel_chat_id", "INTEGER"),
        ("channel_message_id", "INTEGER"),
    ):
        if col not in existing:
            cur.execute(f"ALTER TABLE posts ADD COLUMN {col} {typ}")
    conn.commit()
    conn.close()


def db_add_post(user_id: int, text, photo_file_id) -> int:
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO posts (user_id, text, photo_file_id, status, created_at) "
        "VALUES (?, ?, ?, 'pending', ?)",
        (user_id, text, photo_file_id, datetime.now().isoformat()),
    )
    post_id = cur.lastrowid
    conn.commit()
    conn.close()
    return post_id


def db_update_mod_message(post_id: int, chat_id, message_id: int) -> None:
    conn = get_db()
    conn.execute(
        "UPDATE posts SET mod_chat_id = ?, mod_message_id = ? WHERE id = ?",
        (chat_id, message_id, post_id),
    )
    conn.commit()
    conn.close()


def db_set_channel_message(post_id: int, chat_id, message_id: int) -> None:
    conn = get_db()
    conn.execute(
        "UPDATE posts SET channel_chat_id = ?, channel_message_id = ? WHERE id = ?",
        (chat_id, message_id, post_id),
    )
    conn.commit()
    conn.close()


def db_get_post(post_id: int):
    conn = get_db()
    row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
    conn.close()
    return row


def db_set_status(post_id: int, status: str) -> None:
    conn = get_db()
    conn.execute("UPDATE posts SET status = ? WHERE id = ?", (status, post_id))
    conn.commit()
    conn.close()


def db_delete_post(post_id: int) -> None:
    conn = get_db()
    conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
    conn.commit()
    conn.close()


def db_find_by_message(chat_id, message_id: int):
    """Ищем пост по чату модерации (mod_chat_id / mod_message_id)."""
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM posts WHERE mod_chat_id = ? AND mod_message_id = ?",
        (chat_id, message_id),
    ).fetchone()
    conn.close()
    return row


def db_find_by_channel_message(message_id: int, chat_id=None):
    """Ищем пост по каналу: сначала по (channel_chat_id, channel_message_id),
    затем только по channel_message_id (актуально, если CHANNEL_ID задан как @username)."""
    conn = get_db()
    row = None
    if chat_id is not None:
        row = conn.execute(
            "SELECT * FROM posts WHERE channel_chat_id = ? AND channel_message_id = ?",
            (chat_id, message_id),
        ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM posts WHERE channel_message_id = ?",
            (message_id,),
        ).fetchone()
    conn.close()
    return row


def _forward_info(message: Message):
    """Возвращает (chat_id, message_id) исходного пересланного сообщения.

    Работает и со старым стилем (forward_from_chat / forward_from_message_id),
    и с новым aiogram 3.x (forward_origin: ForwardOriginChannel / ForwardOriginChat).
    """
    # Старый стиль (aiogram < 3.7 / обычные пересылки)
    msg_id = getattr(message, "forward_from_message_id", None)
    chat = getattr(message, "forward_from_chat", None)
    if msg_id and chat is not None:
        return getattr(chat, "id", None), msg_id

    # Новый стиль aiogram 3.x — forward_origin
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        oid = getattr(origin, "message_id", None)
        ochat = getattr(origin, "chat", None) or getattr(origin, "author", None)
        if oid:
            return getattr(ochat, "id", None) if ochat is not None else None, oid

    return None, None


def find_forwarded_post(message: Message):
    """Поиск поста по пересланному сообщению.

    Логика: сначала ищем в БД по (CHANNEL_ID, message_id),
    если не нашли — по (CHAT_ID, message_id) (чату модерации).
    Возвращает строку posts или None.
    """
    src_chat_id, orig_msg_id = _forward_info(message)
    if not orig_msg_id:
        return None
    post = db_find_by_channel_message(orig_msg_id, _as_int(CHANNEL_ID))
    if post is None and src_chat_id is not None:
        post = db_find_by_channel_message(orig_msg_id, _as_int(src_chat_id))
    if post is None:
        post = db_find_by_message(_as_int(CHAT_ID), orig_msg_id)
    return post


def db_count_today(user_id: int) -> int:
    """Сколько постов пользователь отправил сегодня (сброс по календарному дню)."""
    conn = get_db()
    today = date.today().isoformat()
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM posts WHERE user_id = ? AND created_at LIKE ?",
        (user_id, f"{today}%"),
    ).fetchone()
    conn.close()
    return row["c"] if row else 0


def db_stats() -> dict:
    conn = get_db()
    cur = conn.cursor()
    approved = cur.execute("SELECT COUNT(*) AS c FROM posts WHERE status='approved'").fetchone()["c"]
    rejected = cur.execute("SELECT COUNT(*) AS c FROM posts WHERE status='rejected'").fetchone()["c"]
    pending = cur.execute("SELECT COUNT(*) AS c FROM posts WHERE status='pending'").fetchone()["c"]
    today = date.today().isoformat()
    today_total = cur.execute(
        "SELECT COUNT(*) AS c FROM posts WHERE created_at LIKE ?", (f"{today}%",)
    ).fetchone()["c"]
    conn.close()
    return {
        "approved": approved,
        "rejected": rejected,
        "pending": pending,
        "today": today_total,
    }


# ----------------------------------------------------------------------------
# FSM-состояния
# ----------------------------------------------------------------------------


class PostStates(StatesGroup):
    waiting_for_content = State()   # ожидание текста/фото нового поста
    waiting_for_delete = State()    # ожидание пересланного поста для удаления
    waiting_for_author = State()    # ожидание пересланного поста для «кто написал»
    rewriting = State()             # переписывание отклонённого поста


# ----------------------------------------------------------------------------
# Клавиатуры
# ----------------------------------------------------------------------------


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📝 Предложить пост", callback_data="menu:new_post")],
            [InlineKeyboardButton(text="🗑 Удалить пост", callback_data="menu:delete_post")],
            [InlineKeyboardButton(text="🕵️ Кто написал пост", callback_data="menu:who_wrote")],
        ]
    )


def back_home_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🏠 Вернуться в начало", callback_data="menu:home")]
        ]
    )


def moderation_kb(post_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Одобрить", callback_data=f"mod:approve:{post_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"mod:reject:{post_id}"),
            ]
        ]
    )


def rewrite_kb(post_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Переписать пост", callback_data=f"rewrite:start:{post_id}")],
            [InlineKeyboardButton(text="🏠 Вернуться в начало", callback_data="menu:home")],
        ]
    )


# ----------------------------------------------------------------------------
# Хелперы
# ----------------------------------------------------------------------------

router = Router()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


async def send_to_moderation(bot: Bot, post_id: int, text, photo_file_id):
    """Отправляет пост в чат модерации с кнопками и сохраняет mod_message_id."""
    caption = f"Новый пост #{post_id}"
    if text:
        caption += f"\n\n{text}"
    try:
        if photo_file_id:
            sent = await bot.send_photo(
                chat_id=CHAT_ID,
                photo=photo_file_id,
                caption=caption,
                reply_markup=moderation_kb(post_id),
            )
        elif text:
            sent = await bot.send_message(
                chat_id=CHAT_ID,
                text=caption,
                reply_markup=moderation_kb(post_id),
            )
        else:
            sent = await bot.send_message(
                chat_id=CHAT_ID,
                text=caption + "\n(пустой пост)",
                reply_markup=moderation_kb(post_id),
            )
        db_update_mod_message(post_id, _as_int(CHAT_ID), sent.message_id)
        return sent
    except Exception as e:
        logging.error(f"Ошибка отправки в модерацию: {e}")
        return None


async def publish_to_channel(bot: Bot, post):
    """Публикует пост в канал, возвращает опубликованное сообщение или None."""
    text = post["text"] or ""
    photo = post["photo_file_id"]
    try:
        if photo:
            sent = await bot.send_photo(
                chat_id=CHANNEL_ID,
                photo=photo,
                caption=text if text else None,
            )
        else:
            sent = await bot.send_message(chat_id=CHANNEL_ID, text=text)
        db_set_channel_message(post["id"], sent.chat.id, sent.message_id)
        return sent
    except Exception as e:
        logging.error(f"Ошибка публикации в канал: {e}")
        return None


# ----------------------------------------------------------------------------
# Команды и меню
# ----------------------------------------------------------------------------


@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "👋 Привет! Это бот канала «Братск любит».\n\nВыбери действие:",
        reply_markup=main_menu_kb(),
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Эта команда доступна только администраторам.")
        return
    s = db_stats()
    await message.answer(
        "📊 Статистика:\n"
        f"✅ Одобрено: {s['approved']}\n"
        f"❌ Отклонено: {s['rejected']}\n"
        f"⏳ В ожидании: {s['pending']}\n"
        f"📝 Всего за сегодня: {s['today']}",
        reply_markup=back_home_kb(),
    )


@router.callback_query(F.data == "menu:home")
async def cb_home(callback: CallbackQuery):
    await callback.message.edit_text(
        "👋 Привет! Это бот канала «Братск любит».\n\nВыбери действие:",
        reply_markup=main_menu_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "menu:new_post")
async def cb_new_post(callback: CallbackQuery, state: FSMContext):
    # Проверка лимита
    if not is_admin(callback.from_user.id):
        used = db_count_today(callback.from_user.id)
        if used >= POSTS_PER_DAY_LIMIT:
            await callback.answer(
                f"⚠️ Вы достигли лимита постов на сегодня ({POSTS_PER_DAY_LIMIT}). Попробуйте завтра",
                show_alert=True,
            )
            await callback.message.reply(
                f"⚠️ Вы достигли лимита постов на сегодня ({POSTS_PER_DAY_LIMIT}). Попробуйте завтра",
                reply_markup=back_home_kb(),
            )
            return
    await state.set_state(PostStates.waiting_for_content)
    await state.update_data(rewriting_post_id=None)
    await callback.message.edit_text(
        "📝 Отправьте текст или фото для поста.\n"
        "Для отмены нажмите /start."
    )
    await callback.answer()


@router.callback_query(F.data == "menu:delete_post")
async def cb_delete_post(callback: CallbackQuery, state: FSMContext):
    await state.set_state(PostStates.waiting_for_delete)
    await callback.message.edit_text(
        "🗑 Перешлите сообщение с постом из канала, которое хотите удалить.",
        reply_markup=back_home_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "menu:who_wrote")
async def cb_who_wrote(callback: CallbackQuery, state: FSMContext):
    await state.set_state(PostStates.waiting_for_author)
    await callback.message.edit_text(
        "🕵️ Перешлите пост из канала — я расскажу, кто его написал.",
        reply_markup=back_home_kb(),
    )
    await callback.answer()


# ----------------------------------------------------------------------------
# Приём контента (новый пост)
# ----------------------------------------------------------------------------


async def handle_new_post_content(message: Message, state: FSMContext) -> bool:
    """Возвращает True, если сообщение было обработано как контент поста."""
    if state.state != PostStates.waiting_for_content:
        return False

    user_id = message.from_user.id

    # Лимит проверяем ещё раз на момент отправки
    if not is_admin(user_id):
        used = db_count_today(user_id)
        if used >= POSTS_PER_DAY_LIMIT:
            await state.clear()
            await message.answer(
                f"⚠️ Вы достигли лимита постов на сегодня ({POSTS_PER_DAY_LIMIT}). Попробуйте завтра",
                reply_markup=back_home_kb(),
            )
            return True

    text = None
    photo_file_id = None

    if message.photo:
        photo_file_id = message.photo[-1].file_id
        text = message.caption
    elif message.text:
        text = message.text
    else:
        await message.answer(
            "🤔 Можно отправить только текст или фото.",
            reply_markup=back_home_kb(),
        )
        return True

    post_id = db_add_post(user_id, text, photo_file_id)
    await state.clear()

    await send_to_moderation(message.bot, post_id, text, photo_file_id)
    await message.answer(
        f"✅ Ваш пост #{post_id} отправлен на модерацию. Ожидайте!",
        reply_markup=back_home_kb(),
    )
    return True


# ----------------------------------------------------------------------------
# Удаление поста (пересланное сообщение)
# ----------------------------------------------------------------------------


async def handle_delete_request(message: Message, state: FSMContext) -> bool:
    if state.state != PostStates.waiting_for_delete:
        return False
    await state.clear()

    post = find_forwarded_post(message)

    if post is None:
        await message.answer(
            "Не удалось найти этот пост в базе",
            reply_markup=back_home_kb(),
        )
        return True

    if post["status"] != "approved":
        await message.answer(
            "Не удалось найти этот пост в базе (пост ещё не опубликован).",
            reply_markup=back_home_kb(),
        )
        return True

    # Удаляем из канала
    deleted_ok = True
    ch_chat_id = post["channel_chat_id"] or _as_int(CHANNEL_ID)
    ch_msg_id = post["channel_message_id"]
    if ch_msg_id:
        try:
            await message.bot.delete_message(chat_id=ch_chat_id, message_id=ch_msg_id)
        except Exception as e:
            logging.error(f"Не удалось удалить сообщение из канала: {e}")
            deleted_ok = False

    # Удаляем сообщение из чата модерации (если оно там осталось)
    if post["mod_message_id"]:
        try:
            await message.bot.delete_message(
                chat_id=post["mod_chat_id"] or CHAT_ID,
                message_id=post["mod_message_id"],
            )
        except Exception:
            pass

    author_id = post["user_id"]
    removed_post_id = post["id"]
    db_delete_post(removed_post_id)

    # Пишем автору в личку
    try:
        await message.bot.send_message(
            author_id,
            f"❌ Ваш пост #{removed_post_id} удалён модератором",
        )
    except Exception as e:
        logging.error(f"Не удалось уведомить автора об удалении: {e}")
    if deleted_ok:
        await message.answer(
            f"🗑 Пост #{removed_post_id} удалён из канала и из базы.",
            reply_markup=back_home_kb(),
        )
    else:
        await message.answer(
            f"⚠️ Запись поста #{removed_post_id} удалена из базы, но сообщение из канала "
            "удалить не удалось (проверьте, что бот — админ канала с правом удаления).",
            reply_markup=back_home_kb(),
        )
    return True


# ----------------------------------------------------------------------------
# «Кто написал пост»
# ----------------------------------------------------------------------------


async def handle_who_wrote(message: Message, state: FSMContext) -> bool:
    if state.state != PostStates.waiting_for_author:
        return False
    await state.clear()

    post = find_forwarded_post(message)

    if post is None:
        await message.answer(
            "❌ Не удалось найти автора этого поста в базе.",
            reply_markup=back_home_kb(),
        )
        return True

    author_id = post["user_id"]
    fwd = message.forward_from
    if fwd:
        name = " ".join(filter(None, [fwd.first_name, fwd.last_name])) or fwd.username or "Неизвестный"
        info = f"👤 Автор поста #{post['id']}: {name}\nID: <code>{author_id}</code>"
    else:
        info = (
            f"👤 Автор поста #{post['id']} — ID: <code>{author_id}</code>\n"
            "(имя скрыто настройками приватности)"
        )
    await message.answer(info, reply_markup=back_home_kb())
    return True


# ----------------------------------------------------------------------------
# Переписывание отклонённого поста
# ----------------------------------------------------------------------------


async def handle_rewriting(message: Message, state: FSMContext) -> bool:
    if state.state != PostStates.rewriting:
        return False

    data = await state.get_data()
    post_id = data.get("rewriting_post_id")
    post = db_get_post(post_id) if post_id else None

    if post is None:
        await state.clear()
        await message.answer(
            "❌ Не удалось найти пост для редактирования.",
            reply_markup=back_home_kb(),
        )
        return True

    new_text = message.text or message.caption
    if not new_text:
        await message.answer(
            "🤔 Отправьте новый вариант поста текстом.",
        )
        return True

    conn = get_db()
    conn.execute(
        "UPDATE posts SET text = ?, status = 'pending', created_at = ? WHERE id = ?",
        (new_text, datetime.now().isoformat(), post_id),
    )
    if message.photo:
        conn.execute(
            "UPDATE posts SET photo_file_id = ? WHERE id = ?",
            (message.photo[-1].file_id, post_id),
        )
    conn.commit()
    conn.close()
    await state.clear()

    updated = db_get_post(post_id)
    await send_to_moderation(message.bot, post_id, updated["text"], updated["photo_file_id"])
    await message.answer(
        f"✅ Обновлённый пост #{post_id} снова отправлен на модерацию.",
        reply_markup=back_home_kb(),
    )
    return True


# ----------------------------------------------------------------------------
# Общий обработчик сообщений в FSM-состояниях + fallback
# ----------------------------------------------------------------------------


@router.message(
    StateFilter(
        PostStates.waiting_for_content,
        PostStates.waiting_for_delete,
        PostStates.waiting_for_author,
        PostStates.rewriting,
    )
)
async def handle_any_message(message: Message, state: FSMContext):
    if await handle_delete_request(message, state):
        return
    if await handle_who_wrote(message, state):
        return
    if await handle_rewriting(message, state):
        return
    if await handle_new_post_content(message, state):
        return


@router.message()
async def fallback_message(message: Message):
    await message.answer(
        "🤖 Я не понимаю это сообщение.\nВыбери действие в меню:",
        reply_markup=main_menu_kb(),
    )


# ----------------------------------------------------------------------------
# Модерация: одобрить / отклонить
# ----------------------------------------------------------------------------


@router.callback_query(F.data.startswith("mod:approve:"))
async def cb_approve(callback: CallbackQuery):
    post_id = int(callback.data.split(":")[2])
    post = db_get_post(post_id)
    if post is None:
        await callback.answer("Пост не найден в базе", show_alert=True)
        return
    if post["status"] != "pending":
        await callback.answer(f"Пост уже обработан (статус: {post['status']})", show_alert=True)
        return

    db_set_status(post_id, "approved")
    sent = await publish_to_channel(callback.bot, post)
    if sent is None:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
            await callback.message.answer(
                f"⚠️ Пост #{post_id} одобрен, но публикация в канал не удалась."
            )
        except Exception:
            pass
        await callback.answer("Опубликовано с ошибкой", show_alert=True)
        return

    # Убираем кнопки из сообщения в чате модерации
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    try:
        await callback.bot.send_message(post["user_id"], "✅ Ваш пост опубликован!")
    except Exception as e:
        logging.error(f"Не удалось уведомить автора: {e}")

    await callback.answer("Пост одобрен и опубликован ✅")


@router.callback_query(F.data.startswith("mod:reject:"))
async def cb_reject(callback: CallbackQuery):
    post_id = int(callback.data.split(":")[2])
    post = db_get_post(post_id)
    if post is None:
        await callback.answer("Пост не найден в базе", show_alert=True)
        return
    if post["status"] != "pending":
        await callback.answer(f"Пост уже обработан (статус: {post['status']})", show_alert=True)
        return

    db_set_status(post_id, "rejected")

    # Удаляем сообщение с постом из чата модерации
    try:
        await callback.message.delete()
    except Exception:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    # Пишем автору с кнопкой «Переписать пост»
    try:
        await callback.bot.send_message(
            post["user_id"],
            "Пост отклонён, попробуйте переписать",
            reply_markup=rewrite_kb(post_id),
        )
    except Exception as e:
        logging.error(f"Не удалось уведомить автора об отклонении: {e}")

    await callback.answer("Пост отклонён ❌")


# ----------------------------------------------------------------------------
# Кнопка «✏️ Переписать пост»
# ----------------------------------------------------------------------------


@router.callback_query(F.data.startswith("rewrite:start:"))
async def cb_rewrite_start(callback: CallbackQuery, state: FSMContext):
    post_id = int(callback.data.split(":")[2])
    post = db_get_post(post_id)
    if post is None:
        await callback.answer("Пост не найден в базе", show_alert=True)
        return
    if post["user_id"] != callback.from_user.id and not is_admin(callback.from_user.id):
        await callback.answer("Это не ваш пост", show_alert=True)
        return
    if post["status"] != "rejected":
        await callback.answer("Переписать можно только отклонённый пост", show_alert=True)
        return

    await state.set_state(PostStates.rewriting)
    await state.update_data(rewriting_post_id=post_id)

    old_text = post["text"] or "(без текста)"
    prompt = (
        f"✏️ Вот ваш старый текст поста #{post_id}:\n\n{old_text}\n\n"
        "Отправьте новый текст поста:"
    )
    if post["photo_file_id"]:
        try:
            await callback.bot.send_photo(
                callback.from_user.id,
                photo=post["photo_file_id"],
                caption=prompt,
            )
        except Exception:
            await callback.message.answer(prompt)
    else:
        await callback.message.answer(prompt)
    await callback.answer()


# ----------------------------------------------------------------------------
# Запуск
# ----------------------------------------------------------------------------


async def main():
    init_db()
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=None),
    )
    dp = Dispatcher()
    dp.include_router(router)

    # Пробрасываем CHAT_ID / CHANNEL_ID в обработчики, чтобы не зависеть от глобалов
    logging.info("Запускаю бота... BOT_TOKEN ок, CHAT_ID=%s, CHANNEL_ID=%s, ADMIN_IDS=%s",
                 CHAT_ID, CHANNEL_ID, ADMIN_IDS or "(пусто)")
    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception as e:
        logging.warning("delete_webhook не сработал (не страшно): %s", e)

    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Бот остановлен")
    except Exception as e:
        # Любая фатальная ошибка — пишем в лог и выходим со статусом 0,
        # чтобы хостинг не крутил контейнер в restart-loop без логов.
        import traceback
        print("=" * 60, flush=True)
        print("БОТ УПАЛ С ОШИБКОЙ:", flush=True)
        traceback.print_exc()
        print("=" * 60, flush=True)
        sys.exit(0)
