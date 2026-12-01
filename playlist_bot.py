import asyncio
import json
import os
import random
from html import escape as esc
from pathlib import Path

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import InputMediaAudio
from aiogram.utils.keyboard import InlineKeyboardBuilder

TOKEN = os.getenv("TOKEN")  # токен от @BotFather (переменная окружения)
DB = Path(os.getenv("DB_PATH", "data.json"))
DB.parent.mkdir(parents=True, exist_ok=True)
GROUP = 10  # сколько треков отправлять пачкой (максимум Telegram)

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


# ---------- автоочистка чата ----------
play_msgs = {}  # сообщения с треками (chat_id -> [message_id])
info_msgs = {}  # служебные сообщения: списки, подтверждения


async def wipe(chat_id, *stores):
    ids = []
    for s in stores:
        ids += s.pop(chat_id, [])
    if ids:
        await asyncio.gather(
            *(bot.delete_message(chat_id, i) for i in ids), return_exceptions=True
        )


locks = {}


async def info(chat_id, text, kb=None):
    lock = locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        await wipe(chat_id, info_msgs)
        msg = await bot.send_message(
            chat_id, text, parse_mode="HTML", reply_markup=kb or menu()
        )
        info_msgs[chat_id] = [msg.message_id]


# ---------- кнопки ----------
def menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="♫  Случайный трек", callback_data="random")
    kb.button(text="«  Назад", callback_data="prev")
    kb.button(text="Дальше  »", callback_data="next")
    kb.button(text="▶  Играть очередь", callback_data="playq")
    kb.button(text="⇉  Микс из 10", callback_data="mix")
    kb.button(text="✚  В очередь", callback_data="pick")
    kb.button(text="⇄  Перемешать", callback_data="shuffle")
    kb.button(text="☰  Очередь", callback_data="queue")
    kb.button(text="♪  Плейлист", callback_data="list")
    kb.button(text="✕  Очистить очередь", callback_data="clear")
    kb.adjust(1, 2, 2, 2, 2, 1)
    return kb.as_markup()


# ---------- команды ----------
@dp.message(Command("start"))
async def start(m: types.Message):
    await info(
        m.chat.id,
        "♫  <b>Твой плейлист</b>\n\n"
        "Отправь мне аудиофайлы, и я их сохраню.\n"
        "Управление кнопками ниже.",
    )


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


# ---------- воспроизведение ----------
async def play(c: types.CallbackQuery, u, idxs, record=True):
    chat_id = c.message.chat.id
    await wipe(chat_id, play_msgs, info_msgs)
    if record:
        u["history"] = (u["history"] + idxs)[-50:]
        save()
    tracks = [u["tracks"][i] for i in idxs]
    if len(tracks) == 1:
        t = tracks[0]
        msg = await bot.send_audio(
            chat_id,
            t["id"],
            caption=f"♫  <b>{esc(t['title'])}</b>",
            parse_mode="HTML",
            reply_markup=menu(),
        )
        play_msgs[chat_id] = [msg.message_id]
    else:
        msgs = await bot.send_media_group(
            chat_id, [InputMediaAudio(media=t["id"]) for t in tracks]
        )
        lines = [f"{n}.  {esc(t['title'])}" for n, t in enumerate(tracks, 1)]
        note = await bot.send_message(
            chat_id,
            "♫  <b>Играет подборка</b>\n\n" + fit(lines),
            parse_mode="HTML",
            reply_markup=menu(),
        )
        play_msgs[chat_id] = [m.message_id for m in msgs] + [note.message_id]


@dp.callback_query(F.data == "random")
async def random_track(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if not u["tracks"]:
        return await c.answer("Плейлист пуст. Отправь аудио", show_alert=True)
    await c.answer()
    await play(c, u, [random.randrange(len(u["tracks"]))])


@dp.callback_query(F.data == "next")
async def next_track(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if not u["queue"]:
        return await c.answer("Очередь пуста", show_alert=True)
    await c.answer()
    idx = u["queue"].pop(0)
    await play(c, u, [idx])


@dp.callback_query(F.data == "prev")
async def prev_track(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if len(u["history"]) < 2:
        return await c.answer("Предыдущего трека нет", show_alert=True)
    await c.answer()
    u["history"].pop()  # убираем текущий
    await play(c, u, [u["history"][-1]], record=False)


@dp.callback_query(F.data == "playq")
async def play_queue(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if not u["queue"]:
        return await c.answer("Очередь пуста", show_alert=True)
    await c.answer()
    idxs, u["queue"] = u["queue"][:GROUP], u["queue"][GROUP:]
    await play(c, u, idxs)


@dp.callback_query(F.data == "mix")
async def mix(c: types.CallbackQuery):
    u = get_user(c.from_user.id)
    if not u["tracks"]:
        return await c.answer("Плейлист пуст", show_alert=True)
    await c.answer()
    idxs = random.sample(range(len(u["tracks"])), min(GROUP, len(u["tracks"])))
    await play(c, u, idxs)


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
    # polling_timeout=30: реже запросы к Telegram, меньше нагрузки
    # allowed_updates: не получаем лишние типы событий
    await dp.start_polling(
        bot, polling_timeout=30, allowed_updates=["message", "callback_query"]
    )


if __name__ == "__main__":
    asyncio.run(main())
