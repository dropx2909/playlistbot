import asyncio
import json
import logging
import os
import random
from html import escape as esc
from pathlib import Path

from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.WARNING)  # в логах Railway только ошибки
log = logging.getLogger("playlist")

TOKEN = os.getenv("TOKEN")  # токен от @BotFather (переменная окружения)
DB = Path(os.getenv("DB_PATH", "data.json"))
DB.parent.mkdir(parents=True, exist_ok=True)

bot = Bot(TOKEN)
dp = Dispatcher()

# ---------- хранилище: всё в памяти, на диск пишем только при изменениях ----------
DATA = json.loads(DB.read_text("utf-8")) if DB.exists() else {}


def save():
    tmp = DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(DATA, ensure_ascii=False), "utf-8")
    tmp.replace(DB)


def get_user(uid):
    u = DATA.setdefault(str(uid), {})
    u.setdefault("tracks", [])
    u.setdefault("queue", [])
    u.setdefault("history", [])
    return u


def short(text, n=36):
    return text if len(text) <= n else text[: n - 1] + "…"


def fit(lines, limit=3500):
    out, size = [], 0
    for ln in lines:
        size += len(ln) + 1
        if size > limit:
            out.append("…")
            break
        out.append(ln)
    return "\n".join(out)


# ---------- автоочистка ----------
# Удаляются ТОЛЬКО сообщения самого бота. Твои загруженные аудио всегда остаются
# в чате, их можно слушать во встроенном плеере Telegram (он листает весь чат).
play_msgs = {}  # трек, который прислала кнопка (chat_id -> [message_id])
info_msgs = {}  # служебные сообщения: списки, подтверждения
locks = {}


async def wipe(chat_id, *stores):
    ids = []
    for s in stores:
        ids += s.pop(chat_id, [])
    if ids:
        await asyncio.gather(
            *(bot.delete_message(chat_id, i) for i in ids), return_exceptions=True
        )


async def info(chat_id, text, kb=None):
    lock = locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        await wipe(chat_id, info_msgs)
        for _ in range(3):
            try:
                msg = await bot.send_message(
                    chat_id, text, parse_mode="HTML", reply_markup=kb or menu()
                )
                info_msgs[chat_id] = [msg.message_id]
                return
            except TelegramRetryAfter as e:  # Telegram просит подождать
                await asyncio.sleep(e.retry_after + 1)


# ---------- кнопки ----------
def menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="♫  Случайный трек", callback_data="random")
    kb.button(text="«  Назад", callback_data="prev")
    kb.button(text="Дальше  »", callback_data="next")
    kb.button(text="✚  В очередь", callback_data="pick")
    kb.button(text="⇄  Перемешать", callback_data="shuffle")
    kb.button(text="☰  Очередь", callback_data="queue")
    kb.button(text="♪  Плейлист", callback_data="list")
    kb.button(text="✕  Очистить очередь", callback_data="clear")
    kb.adjust(1, 2, 2, 2, 1)
    return kb.as_markup()


# ---------- команды ----------
@dp.message(Command("start"))
async def start(m: types.Message):
    await info(
        m.chat.id,
        "♫  <b>Твой плейлист</b>\n\n"
        "Отправляй мне аудиофайлы: они останутся в этом чате, "
        "и их можно слушать во встроенном плеере Telegram.\n"
        "Кнопки ниже выдают случайный трек и собирают очередь.",
    )


# ---------- выложить все треки в чат ----------
# Нужна, если в «Медиа → Музыка» чата не все твои треки.
# Эти сообщения бот НЕ удаляет: они остаются в чате навсегда.
posting = set()
tasks = set()


def spawn(coro):
    t = asyncio.create_task(coro)
    tasks.add(t)
    t.add_done_callback(tasks.discard)


async def post_all_tracks(chat_id, uid):
    u = get_user(uid)
    sent, failed = 0, []
    try:
        for t in list(u["tracks"]):
            while True:
                try:
                    await bot.send_audio(chat_id, t["id"])
                    sent += 1
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramAPIError as e:
                    log.error("не удалось отправить %s: %s", t["title"], e)
                    failed.append(t["title"])
                    break
            await asyncio.sleep(1.2)  # лимиты Telegram на частоту отправки
        text = f"✓  Выложено треков: <b>{sent}</b>\n"
        if failed:
            text += f"✕  Не удалось: {len(failed)}\n" + fit(
                [f"·  {esc(x)}" for x in failed[:20]], 1500
            ) + "\n"
        text += "Открой любой и слушай: плеер листает весь чат."
    except Exception as e:
        log.exception("выкладка прервалась")
        text = f"✕  Выкладка прервалась: {esc(str(e))}\nВыложено: {sent}"
    finally:
        posting.discard(uid)
    await info(chat_id, text)


@dp.message(Command("all"))
async def cmd_all(m: types.Message):
    uid = m.from_user.id
    n = len(get_user(uid)["tracks"])
    if not n:
        return await info(m.chat.id, "♪  Плейлист пуст")
    if uid in posting:
        return await info(m.chat.id, "⇪  Выкладка уже идёт, подожди немного")
    posting.add(uid)
    minutes = max(1, round(n * 1.2 / 60))
    await info(
        m.chat.id,
        f"⇪  Выкладываю все треки в чат: {n} шт.\nЭто займёт около {minutes} мин.",
    )
    spawn(post_all_tracks(m.chat.id, uid))


# ---------- загрузка треков ----------
pending = {}  # chat_id -> счётчики текущей пачки загрузки


async def report_added(chat_id, u):
    await asyncio.sleep(1.5)  # ждём, пока докинутся остальные файлы пачки
    p = pending.pop(chat_id, None)
    if not p:
        return
    lines = []
    if p["added"]:
        lines.append(f"✚  Добавлено: <b>{p['added']}</b>")
        if p["added"] == 1:
            lines[-1] += f"\n{esc(p['last'])}"
    if p["dupes"]:
        lines.append(f"✕  Уже были в плейлисте: {p['dupes']}")
    lines.append(f"Всего треков: {len(u['tracks'])}")
    await info(chat_id, "\n".join(lines))


@dp.message(F.audio)
async def add_track(m: types.Message):
    a = m.audio
    u = get_user(m.from_user.id)
    p = pending.setdefault(
        m.chat.id, {"added": 0, "dupes": 0, "last": "", "task": None}
    )
    if any(t.get("uid") == a.file_unique_id for t in u["tracks"]):
        p["dupes"] += 1
    else:
        title = (
            f"{a.performer} — {a.title}"
            if a.performer and a.title
            else a.title or a.file_name or "Без названия"
        )
        u["tracks"].append({"id": a.file_id, "uid": a.file_unique_id, "title": title})
        save()
        p["added"] += 1
        p["last"] = title
    if p["task"]:
        p["task"].cancel()
    p["task"] = asyncio.create_task(report_added(m.chat.id, u))


# ---------- воспроизведение: один трек за нажатие ----------
async def play(c: types.CallbackQuery, u, idx, record=True):
    chat_id = c.message.chat.id
    await wipe(chat_id, play_msgs, info_msgs)  # убираем прошлую копию от бота
    if record:
        u["history"] = (u["history"] + [idx])[-50:]
        save()
    t = u["tracks"][idx]
    msg = await bot.send_audio(
        chat_id,
        t["id"],
        caption=f"♫  <b>{esc(t['title'])}</b>",
        parse_mode="HTML",
        reply_markup=menu(),
    )
    play_msgs[chat_id] = [msg.message_id]


@dp.callback_query(F.data == "random")
async def random_track(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if not u["tracks"]:
        return await c.answer("Плейлист пуст. Отправь аудио", show_alert=True)
    await c.answer()
    await play(c, u, random.randrange(len(u["tracks"])))


@dp.callback_query(F.data == "next")
async def next_track(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if not u["queue"]:
        return await c.answer("Очередь пуста", show_alert=True)
    await c.answer()
    idx = u["queue"].pop(0)
    await play(c, u, idx)


@dp.callback_query(F.data == "prev")
async def prev_track(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if len(u["history"]) < 2:
        return await c.answer("Предыдущего трека нет", show_alert=True)
    await c.answer()
    u["history"].pop()  # убираем текущий
    await play(c, u, u["history"][-1], record=False)


# ---------- очередь ----------
@dp.callback_query(F.data == "pick")
async def pick(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if not u["tracks"]:
        return await c.answer("Плейлист пуст", show_alert=True)
    await c.answer()
    kb = InlineKeyboardBuilder()
    for i, t in list(enumerate(u["tracks"]))[-40:]:  # последние 40 треков
        kb.button(text=f"{i + 1}  ·  {short(t['title'])}", callback_data=f"add:{i}")
    kb.button(text="‹  Закрыть", callback_data="close")
    kb.adjust(1)
    await info(c.message.chat.id, "✚  Что добавить в очередь?", kb.as_markup())


@dp.callback_query(F.data.startswith("add:"))
async def add_to_queue(c: types.CallbackQuery):
    idx = int(c.data.split(":")[1])
    u = get_user(c.from_user.id)
    if idx >= len(u["tracks"]):
        return await c.answer("Трек не найден", show_alert=True)
    u["queue"].append(idx)
    save()
    await c.answer(f"✚ {short(u['tracks'][idx]['title'], 30)}")


@dp.callback_query(F.data == "close")
async def close(c: types.CallbackQuery):
    info_msgs.pop(c.message.chat.id, None)
    await c.message.delete()
    await c.answer()


@dp.callback_query(F.data == "shuffle")
async def shuffle(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if len(u["queue"]) < 2:
        return await c.answer("В очереди нечего перемешивать", show_alert=True)
    random.shuffle(u["queue"])
    save()
    await c.answer("⇄ Очередь перемешана")


@dp.callback_query(F.data == "queue")
async def show_queue(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    await c.answer()
    if not u["queue"]:
        text = "☰  Очередь пуста"
    else:
        lines = [
            f"{n}.  {esc(u['tracks'][i]['title'])}"
            for n, i in enumerate(u["queue"], 1)
        ]
        text = "☰  <b>Очередь</b>\n\n" + fit(lines)
    await info(c.message.chat.id, text)


@dp.callback_query(F.data == "list")
async def show_list(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    await c.answer()
    if not u["tracks"]:
        text = "♪  Плейлист пуст"
    else:
        lines = [f"{n}.  {esc(t['title'])}" for n, t in enumerate(u["tracks"], 1)]
        text = "♪  <b>Плейлист</b>\n\n" + fit(lines)
    await info(c.message.chat.id, text)


@dp.callback_query(F.data == "clear")
async def clear(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    u["queue"] = []
    save()
    await c.answer("✕ Очередь очищена")


async def main():
    await dp.start_polling(
        bot, polling_timeout=30, allowed_updates=["message", "callback_query"]
    )


if __name__ == "__main__":
    asyncio.run(main())
