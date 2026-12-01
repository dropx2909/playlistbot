import asyncio
import json
import os
import random
from pathlib import Path

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder

TOKEN = os.getenv("TOKEN")  # токен от @BotFather (переменная окружения)
DB = Path(os.getenv("DB_PATH", "data.json"))
DB.parent.mkdir(parents=True, exist_ok=True)

bot = Bot(TOKEN)
dp = Dispatcher()


# ---------- хранилище ----------
def load():
    return json.loads(DB.read_text("utf-8")) if DB.exists() else {}


def save(data):
    DB.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def get_user(uid):
    data = load()
    user = data.setdefault(str(uid), {})
    user.setdefault("tracks", [])
    user.setdefault("queue", [])
    user.setdefault("history", [])
    return data, user


def short(text, n=36):
    return text if len(text) <= n else text[: n - 1] + "…"


# ---------- кнопки (строгие чёрные символы вместо цветных эмодзи) ----------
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
    await m.answer(
        "♫  <b>Твой плейлист</b>\n\n"
        "Отправь мне аудиофайлы, и я их сохраню.\n"
        "Управление кнопками ниже.",
        parse_mode="HTML",
        reply_markup=menu(),
    )


@dp.message(F.audio)
async def add_track(m: types.Message):
    a = m.audio
    title = (
        f"{a.performer} — {a.title}"
        if a.performer and a.title
        else a.title or a.file_name or "Без названия"
    )
    data, user = get_user(m.from_user.id)
    user["tracks"].append({"id": a.file_id, "title": title})
    save(data)
    await m.answer(
        f"✚  Добавлено: <b>{title}</b>\nВсего треков: {len(user['tracks'])}",
        parse_mode="HTML",
        reply_markup=menu(),
    )


# ---------- воспроизведение ----------
async def play(c: types.CallbackQuery, data, user, idx, record=True):
    if record:
        user["history"].append(idx)
        user["history"] = user["history"][-50:]
    save(data)
    t = user["tracks"][idx]
    await c.message.answer_audio(
        t["id"],
        caption=f"♫  <b>{t['title']}</b>",
        parse_mode="HTML",
        reply_markup=menu(),
    )


@dp.callback_query(F.data == "random")
async def random_track(c: types.CallbackQuery):
    data, user = get_user(c.from_user.id)
    if not user["tracks"]:
        return await c.answer("Плейлист пуст. Отправь аудио", show_alert=True)
    await play(c, data, user, random.randrange(len(user["tracks"])))
    await c.answer()


@dp.callback_query(F.data == "next")
async def next_track(c: types.CallbackQuery):
    data, user = get_user(c.from_user.id)
    if not user["queue"]:
        return await c.answer("Очередь пуста", show_alert=True)
    idx = user["queue"].pop(0)
    await play(c, data, user, idx)
    await c.answer()


@dp.callback_query(F.data == "prev")
async def prev_track(c: types.CallbackQuery):
    data, user = get_user(c.from_user.id)
    if len(user["history"]) < 2:
        return await c.answer("Предыдущего трека нет", show_alert=True)
    user["history"].pop()  # убираем текущий
    idx = user["history"][-1]
    await play(c, data, user, idx, record=False)
    await c.answer()


# ---------- очередь ----------
@dp.callback_query(F.data == "pick")
async def pick(c: types.CallbackQuery):
    _, user = get_user(c.from_user.id)
    if not user["tracks"]:
        return await c.answer("Плейлист пуст", show_alert=True)
    kb = InlineKeyboardBuilder()
    for i, t in enumerate(user["tracks"]):
        kb.button(text=f"{i + 1}  ·  {short(t['title'])}", callback_data=f"add:{i}")
    kb.button(text="‹  Закрыть", callback_data="close")
    kb.adjust(1)
    await c.message.answer("✚  Что добавить в очередь?", reply_markup=kb.as_markup())
    await c.answer()


@dp.callback_query(F.data.startswith("add:"))
async def add_to_queue(c: types.CallbackQuery):
    idx = int(c.data.split(":")[1])
    data, user = get_user(c.from_user.id)
    user["queue"].append(idx)
    save(data)
    await c.answer(f"✚ {short(user['tracks'][idx]['title'], 30)}")


@dp.callback_query(F.data == "close")
async def close(c: types.CallbackQuery):
    await c.message.delete()
    await c.answer()


@dp.callback_query(F.data == "shuffle")
async def shuffle(c: types.CallbackQuery):
    data, user = get_user(c.from_user.id)
    if len(user["queue"]) < 2:
        return await c.answer("В очереди нечего перемешивать", show_alert=True)
    random.shuffle(user["queue"])
    save(data)
    await c.answer("⇄ Очередь перемешана")


@dp.callback_query(F.data == "queue")
async def show_queue(c: types.CallbackQuery):
    _, user = get_user(c.from_user.id)
    if not user["queue"]:
        text = "☰  Очередь пуста"
    else:
        lines = [f"{n}.  {user['tracks'][i]['title']}" for n, i in enumerate(user["queue"], 1)]
        text = "☰  <b>Очередь</b>\n\n" + "\n".join(lines)
    await c.message.answer(text, parse_mode="HTML", reply_markup=menu())
    await c.answer()


@dp.callback_query(F.data == "list")
async def show_list(c: types.CallbackQuery):
    _, user = get_user(c.from_user.id)
    if not user["tracks"]:
        text = "♪  Плейлист пуст"
    else:
        lines = [f"{n}.  {t['title']}" for n, t in enumerate(user["tracks"], 1)]
        text = "♪  <b>Плейлист</b>\n\n" + "\n".join(lines)
    await c.message.answer(text, parse_mode="HTML", reply_markup=menu())
    await c.answer()


@dp.callback_query(F.data == "clear")
async def clear(c: types.CallbackQuery):
    data, user = get_user(c.from_user.id)
    user["queue"] = []
    save(data)
    await c.answer("✕ Очередь очищена")


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
