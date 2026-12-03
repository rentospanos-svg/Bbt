import asyncio
import hashlib
import html
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import (JOIN_TRANSITION, ChatMemberUpdatedFilter, Command,
                             CommandObject, CommandStart)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, ChatJoinRequest, ChatMemberUpdated,
                           ChatPermissions, Message)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ============================ НАСТРОЙКИ ============================
# Токен: вставьте его вместо текста в кавычках справа ИЛИ задайте переменную окружения BOT_TOKEN
TOKEN = os.getenv("BOT_TOKEN") or "ВСТАВЬТЕ_ТОКЕН_СЮДА"
TZ = ZoneInfo("Europe/Moscow")           # часовой пояс для "день/неделя/месяц"
WARN_LIMIT = 3                           # сколько варнов до автобана
WARN_BAN = timedelta(days=7)             # срок автобана за лимит варнов
MAX_QUESTIONS = 10                       # максимум вопросов в анкете
MAX_ANSWER = 250                         # максимум символов в одном ответе
RANK_NAMES = {1: "участник", 2: "админ", 3: "старший админ", 4: "владелец"}
CLEANUP_EXEMPT_RANK = 2                  # ранг >= этого не проверяется при .очистке
# ===================================================================

# --- премиум и администрирование ---
ADMIN_ID = int(os.getenv("ADMIN_ID", "7841944434"))   # главный администратор бота (получает заявки на покупку)
TRIAL_DAYS = 7                                         # пробный период (один раз для каждого чата)
PAID_DAYS = 30                                         # платная подписка
PRICE_TEXT = "1,5$ / 150₽"
REMIND_BEFORE = timedelta(days=1)                      # за сколько до окончания напоминать владельцу
PREMIUM_NEEDED = "💎 Эта функция доступна с премиумом. Тарифы и статус: .подписка"
PRICE_ETERNAL = "400₽"                                 # вечная подписка
ETERNAL_UNTIL = "9999-12-31T23:59:59+00:00"            # «вечный» премиум
INACTIVE_GIVE_RANK = 2                                 # с какого ранга можно выдавать пропуск чистки (.неактив @user)
SUMMON_CD = 300                                        # КД .призыв (секунд, на чат)
PAIR_CD = 3600                                         # КД парных РП-команд (секунд, на пару и команду)
DUEL_MUTE = timedelta(minutes=5)                       # мут проигравшему в дуэли
RP_18 = True                                           # False — отключить РП-команды 18+

logging.basicConfig(level=logging.INFO)

DB_PATH = os.getenv("DB_PATH", "bot.db")   # на хостинге укажите путь на постоянном диске
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(chat_id INTEGER, user_id INTEGER, username TEXT, name TEXT, first_seen TEXT, first_seen_at TEXT, last_active TEXT, role TEXT, PRIMARY KEY(chat_id,user_id));
CREATE TABLE IF NOT EXISTS ranks(chat_id INTEGER, user_id INTEGER, rank INTEGER, PRIMARY KEY(chat_id,user_id));
CREATE TABLE IF NOT EXISTS warns(chat_id INTEGER, user_id INTEGER, cnt INTEGER, PRIMARY KEY(chat_id,user_id));
CREATE TABLE IF NOT EXISTS msgs(chat_id INTEGER, user_id INTEGER, day TEXT, cnt INTEGER, PRIMARY KEY(chat_id,user_id,day));
CREATE TABLE IF NOT EXISTS cleanup(chat_id INTEGER PRIMARY KEY, norm INTEGER, action TEXT, warns INTEGER);
CREATE TABLE IF NOT EXISTS forms(id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER, intro TEXT, questions TEXT, link TEXT);
CREATE TABLE IF NOT EXISTS apps(id INTEGER PRIMARY KEY AUTOINCREMENT, form_id INTEGER, user_id INTEGER, username TEXT, name TEXT, answers TEXT, status TEXT, chat_id INTEGER);
CREATE TABLE IF NOT EXISTS chat_forms(chat_id INTEGER PRIMARY KEY, form_id INTEGER);
CREATE TABLE IF NOT EXISTS premium(chat_id INTEGER PRIMARY KEY, until TEXT, owner_id INTEGER, owner_name TEXT, title TEXT, remind_sent TEXT);
CREATE TABLE IF NOT EXISTS prem_keys(hash TEXT PRIMARY KEY, days INTEGER, created_by INTEGER, created_at TEXT, used_by INTEGER, used_chat INTEGER, used_at TEXT);
CREATE TABLE IF NOT EXISTS trials(chat_id INTEGER PRIMARY KEY, used_at TEXT);
CREATE TABLE IF NOT EXISTS bot_admins(user_id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS inactive(chat_id INTEGER, user_id INTEGER, passes INTEGER, PRIMARY KEY(chat_id,user_id));
CREATE TABLE IF NOT EXISTS marriages(chat_id INTEGER, user1_id INTEGER, user2_id INTEGER, PRIMARY KEY(chat_id,user1_id));
CREATE TABLE IF NOT EXISTS achievements(chat_id INTEGER, user_id INTEGER, achievement_id TEXT, date TEXT, PRIMARY KEY(chat_id,user_id,achievement_id));
CREATE TABLE IF NOT EXISTS stats(chat_id INTEGER, user_id INTEGER, mutes INTEGER DEFAULT 0, duel_wins INTEGER DEFAULT 0, PRIMARY KEY(chat_id,user_id));
CREATE TABLE IF NOT EXISTS cooldowns(key TEXT PRIMARY KEY, ts REAL);
CREATE TABLE IF NOT EXISTS app_messages(app_id INTEGER, admin_id INTEGER, chat_id INTEGER, message_id INTEGER);
CREATE TABLE IF NOT EXISTS mutes_chat(chat_id INTEGER PRIMARY KEY, until TEXT, by_id INTEGER, by_name TEXT);
CREATE TABLE IF NOT EXISTS chat_settings(chat_id INTEGER PRIMARY KEY, antilinks INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS allowed_domains(chat_id INTEGER, domain TEXT, PRIMARY KEY(chat_id,domain));
CREATE TABLE IF NOT EXISTS antiflood(chat_id INTEGER PRIMARY KEY, enabled INTEGER DEFAULT 0, threshold INTEGER DEFAULT 5, "window" INTEGER DEFAULT 5);
CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, reporter_id INTEGER, target_id INTEGER, message_text TEXT, reason TEXT, created_at TEXT, status TEXT DEFAULT 'new');
CREATE TABLE IF NOT EXISTS article_daily(chat_id INTEGER, user_id INTEGER, day TEXT, article TEXT, PRIMARY KEY(chat_id,user_id));
""")

# миграции для базы, созданной прошлой версией бота
for _tbl, _col, _typ in (("users", "first_seen_at", "TEXT"), ("users", "last_active", "TEXT"),
                         ("users", "role", "TEXT"), ("apps", "chat_id", "INTEGER")):
    try:
        db.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_col} {_typ}")
    except sqlite3.OperationalError:
        pass
db.execute("UPDATE users SET first_seen_at=first_seen WHERE first_seen_at IS NULL")
db.commit()

STORAGE = MemoryStorage()   # общее хранилище состояний (нужно для автоприёма заявок)


def q(sql, *a):
    return db.execute(sql, a).fetchall()


def run(sql, *a):
    cur = db.execute(sql, a)
    db.commit()
    return cur


def esc(s):
    return html.escape(str(s))


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{esc(name)}</a>'


def now():
    return datetime.now(timezone.utc)


def today():
    return datetime.now(TZ).date()


# ============================ ВСПОМОГАТЕЛЬНОЕ ============================
UNITS = {"с": 1, "s": 1, "м": 60, "m": 60, "мин": 60, "min": 60, "ч": 3600, "h": 3600,
         "д": 86400, "d": 86400, "н": 604800, "w": 604800, "нед": 604800, "мес": 2592000}


def parse_dur(s):
    """-> (ok, timedelta | None). None = навсегда."""
    s = s.lower()
    if s in {"навсегда", "forever", "inf", "0", "-"}:
        return True, None
    mt = re.fullmatch(r"(\d+)(мес|мин|min|нед|с|s|м|m|ч|h|д|d|н|w)", s)
    if not mt:
        return False, None
    return True, max(timedelta(seconds=int(mt[1]) * UNITS[mt[2]]), timedelta(seconds=31))


def fmt_td(td):
    if td is None:
        return "навсегда"
    s = int(td.total_seconds())
    parts = []
    for n, u in ((86400, "д"), (3600, "ч"), (60, "м"), (1, "с")):
        if s >= n:
            parts.append(f"{s // n}{u}")
            s %= n
    return " ".join(parts)


def touch(chat_id, u, active=False, joined=False):
    ts = datetime.now(TZ).isoformat(timespec="seconds")
    run("""INSERT INTO users(chat_id,user_id,username,name,first_seen,first_seen_at,last_active)
           VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(chat_id,user_id) DO UPDATE SET username=excluded.username, name=excluded.name,
             last_active=COALESCE(excluded.last_active, users.last_active)""",
        chat_id, u.id, u.username or "", u.full_name, today().isoformat(), ts, ts if active else None)
    if joined:
        run("UPDATE users SET first_seen=?, first_seen_at=? WHERE chat_id=? AND user_id=?",
            today().isoformat(), ts, chat_id, u.id)


def iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def prem_until(chat_id):
    r = q("SELECT until FROM premium WHERE chat_id=?", chat_id)
    if r and r[0]["until"] > iso(now()):
        return datetime.fromisoformat(r[0]["until"])
    return None


def is_premium(chat_id):
    return prem_until(chat_id) is not None


def is_admin(uid):
    return uid == ADMIN_ID or bool(q("SELECT 1 FROM bot_admins WHERE user_id=?", uid))


def owner_has_premium(uid):
    return is_admin(uid) or bool(q("SELECT 1 FROM premium WHERE owner_id=? AND until>?", uid, iso(now())))


def fmt_until(dt):
    if dt.year >= 9999:
        return "навсегда"
    return dt.astimezone(TZ).strftime("%d.%m.%Y %H:%M")


def grant(chat_id, days, owner_id, owner_name, title):
    cur = prem_until(chat_id)
    if days == 0 or (cur and cur.year >= 9999):   # 0 = вечный премиум
        until = datetime.fromisoformat(ETERNAL_UNTIL)
    else:
        until = (cur or now()) + timedelta(days=days)
    run("""INSERT INTO premium(chat_id,until,owner_id,owner_name,title,remind_sent) VALUES(?,?,?,?,?,NULL)
           ON CONFLICT(chat_id) DO UPDATE SET until=excluded.until, owner_id=excluded.owner_id,
             owner_name=excluded.owner_name, title=excluded.title, remind_sent=NULL""",
        chat_id, iso(until), owner_id, owner_name, title or str(chat_id))
    return until


def app_chats(app):
    """Чаты, к которым относится анкета: chat_id заявки или все чаты, куда привязана анкета (.заявки)."""
    if app["chat_id"]:
        return [app["chat_id"]]
    return [r["chat_id"] for r in q("SELECT chat_id FROM chat_forms WHERE form_id=?", app["form_id"])]


def app_recipients(app, form):
    """Кому отправлять анкету: владелец анкеты и все с рангом 3+ (таблица ranks) в чатах анкеты."""
    ids = [form["owner_id"]]
    for cid in app_chats(app):
        for r in q("SELECT user_id FROM ranks WHERE chat_id=? AND rank>=3", cid):
            if r["user_id"] not in ids:
                ids.append(r["user_id"])
    return ids


async def can_decide(bot, app, form, uid):
    """Решать может владелец анкеты или ранг 3+ в чате анкеты (владелец чата тоже считается)."""
    if uid == form["owner_id"]:
        return True
    for cid in app_chats(app):
        if await rank_of(bot, cid, uid) >= 3:
            return True
    return False


def key_hash(key):
    k = re.sub(r"[\s-]", "", key).upper()
    if len(k) == 15 and k.startswith("PRM"):
        k = k[3:]
    return hashlib.sha256(k.encode()).hexdigest()


def new_key(days, admin_id):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(12))
    run("INSERT INTO prem_keys(hash,days,created_by,created_at) VALUES(?,?,?,?)",
        key_hash(raw), days, admin_id, iso(now()))
    return f"PRM-{raw[:4]}-{raw[4:8]}-{raw[8:]}"


FAILS = {}   # (вид, user_id) -> [число неверных попыток, время первой]


def locked(k):
    c = FAILS.get(k)
    if not c:
        return False
    if time.time() - c[1] > 900:
        FAILS.pop(k, None)
        return False
    return c[0] >= 5


def fail(k):
    FAILS.setdefault(k, [0, time.time()])[0] += 1


def reset_admin_token():
    t = "ADM-" + secrets.token_urlsafe(18)
    run("INSERT INTO settings(key,value) VALUES('admin_token',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", t)
    return t


def admin_token():
    r = q("SELECT value FROM settings WHERE key='admin_token'")
    return r[0]["value"] if r else reset_admin_token()


ACH = {
    "talker": "🗣 Болтун",            # 1000 сообщений
    "toxic": "☠️ Токсик",             # 3 мута
    "duelist": "⚔️ Дуэлянт",          # 10 побед в дуэлях
    "married": "💍 Женатик",          # брак
    "active_day": "🔥 Активист",       # 100 сообщений за один день
    "owl": "🌙 Сова",                  # сообщение ночью (00:00–05:00)
    "veteran": "🎖 Ветеран",           # месяц в чате
    "first_blood": "🥊 Первая кровь",  # первая победа в дуэли
    "chosen": "🎭 Избранный",          # админ назначил роль
    "divorced": "💔 Разведённый",      # развод
    "lucky": "🍀 Счастливчик",         # пропуск (.неактив) спас от очистки
    "patron": "💎 Меценат",            # активировал премиум для чата
    "collector": "🌟 Коллекционер",    # 5 достижений
}
ACH_BY_STAT = {"mutes": [("toxic", 3)], "duel_wins": [("first_blood", 1), ("duelist", 10)]}


async def give_ach(bot, chat_id, uid, name, ach_id):
    cur = run("INSERT OR IGNORE INTO achievements(chat_id,user_id,achievement_id,date) VALUES(?,?,?,?)",
              chat_id, uid, ach_id, today().isoformat())
    if not cur.rowcount:
        return
    await safe(bot.send_message(chat_id, f"🏆 {mention(uid, name)} получает достижение «{ACH[ach_id]}»!"))
    if ach_id != "collector":
        n = q("SELECT COUNT(*) c FROM achievements WHERE chat_id=? AND user_id=?", chat_id, uid)[0]["c"]
        if n >= 5:
            await give_ach(bot, chat_id, uid, name, "collector")


def local_hour():
    return datetime.now(TZ).hour


async def check_activity(bot, chat_id, u):
    """Достижения за активность: проверяются после каждого обычного сообщения (дёшево: один запрос + по необходимости)."""
    have = {r["achievement_id"] for r in
            q("SELECT achievement_id FROM achievements WHERE chat_id=? AND user_id=?", chat_id, u.id)}
    if "owl" not in have and local_hour() < 5:
        await give_ach(bot, chat_id, u.id, u.full_name, "owl")
    if "talker" not in have:
        total = q("SELECT COALESCE(SUM(cnt),0) c FROM msgs WHERE chat_id=? AND user_id=?", chat_id, u.id)[0]["c"]
        if total >= 1000:
            await give_ach(bot, chat_id, u.id, u.full_name, "talker")
    if "active_day" not in have:
        r = q("SELECT cnt FROM msgs WHERE chat_id=? AND user_id=? AND day=?", chat_id, u.id, today().isoformat())
        if r and r[0]["cnt"] >= 100:
            await give_ach(bot, chat_id, u.id, u.full_name, "active_day")
    if "veteran" not in have:
        r = q("SELECT first_seen_at FROM users WHERE chat_id=? AND user_id=?", chat_id, u.id)
        if r and r[0]["first_seen_at"]:
            try:
                since = datetime.fromisoformat(r[0]["first_seen_at"]).date()
            except ValueError:
                since = today()
            if (today() - since).days >= 30:
                await give_ach(bot, chat_id, u.id, u.full_name, "veteran")


def add_stat(chat_id, uid, col):
    assert col in ACH_BY_STAT
    run(f"INSERT INTO stats(chat_id,user_id,{col}) VALUES(?,?,1) "
        f"ON CONFLICT(chat_id,user_id) DO UPDATE SET {col}={col}+1", chat_id, uid)
    return q(f"SELECT {col} c FROM stats WHERE chat_id=? AND user_id=?", chat_id, uid)[0]["c"]


async def bump(bot, chat_id, uid, name, col):
    """+1 к статистике (муты / победы в дуэлях) и выдача достижения при достижении порога."""
    n = add_stat(chat_id, uid, col)
    for ach_id, need in ACH_BY_STAT[col]:
        if n >= need:
            await give_ach(bot, chat_id, uid, name, ach_id)


def ach_block(chat_id, uid):
    rows = q("SELECT achievement_id FROM achievements WHERE chat_id=? AND user_id=? ORDER BY date, achievement_id",
             chat_id, uid)
    names = [ACH[r["achievement_id"]] for r in rows if r["achievement_id"] in ACH]
    return "\n" + "\n".join(f"• {n}" for n in names) if names else " пока нет"


def cd_left(key, seconds):
    r = q("SELECT ts FROM cooldowns WHERE key=?", key)
    return max(0, int(r[0]["ts"] + seconds - time.time())) if r else 0


def cd_set(key):
    run("INSERT INTO cooldowns(key,ts) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET ts=excluded.ts", key, time.time())


def fmt_left(sec):
    mnt, sc = divmod(sec, 60)
    return f"{mnt} мин {sc} с" if mnt else f"{sc} с"


def spouse(chat_id, uid):
    r = q("SELECT user1_id,user2_id FROM marriages WHERE chat_id=? AND (user1_id=? OR user2_id=?)",
          chat_id, uid, uid)
    if not r:
        return None
    return r[0]["user2_id"] if r[0]["user1_id"] == uid else r[0]["user1_id"]


def user_name(chat_id, uid):
    r = q("SELECT name FROM users WHERE chat_id=? AND user_id=?", chat_id, uid)
    return r[0]["name"] if r and r[0]["name"] else str(uid)


def fmt_dt(s):
    if not s:
        return "—"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return s
    return d.strftime("%d.%m.%Y %H:%M") if "T" in s else d.strftime("%d.%m.%Y")


def msg_count(chat_id, uid, days):
    since = (today() - timedelta(days=days - 1)).isoformat()
    return q("SELECT COALESCE(SUM(cnt),0) c FROM msgs WHERE chat_id=? AND user_id=? AND day>=?",
             chat_id, uid, since)[0]["c"]


async def safe(coro):
    try:
        await coro
        return True
    except TelegramAPIError:
        return False


def add_msg(chat_id, uid):
    run("""INSERT INTO msgs(chat_id,user_id,day,cnt) VALUES(?,?,?,1)
           ON CONFLICT(chat_id,user_id,day) DO UPDATE SET cnt=cnt+1""",
        chat_id, uid, today().isoformat())


def db_rank(chat_id, uid):
    r = q("SELECT rank FROM ranks WHERE chat_id=? AND user_id=?", chat_id, uid)
    return r[0]["rank"] if r else 1


async def rank_of(bot, chat_id, uid):
    try:
        mem = await bot.get_chat_member(chat_id, uid)
        if mem.status == "creator":
            return 4
    except TelegramAPIError:
        pass
    return db_rank(chat_id, uid)


def resolve(m, args):
    """Ищем цель: @username / id / reply. -> ((id, name) | None, остаток аргументов)"""
    if args and args[0].startswith("@"):
        r = q("SELECT user_id,name FROM users WHERE chat_id=? AND lower(username)=?",
              m.chat.id, args[0][1:].lower())
        return ((r[0]["user_id"], r[0]["name"]) if r else None), args[1:]
    if args and args[0].isdigit() and len(args[0]) >= 6:
        r = q("SELECT user_id,name FROM users WHERE chat_id=? AND user_id=?", m.chat.id, int(args[0]))
        return ((r[0]["user_id"], r[0]["name"]) if r else (int(args[0]), args[0])), args[1:]
    rp = m.reply_to_message
    if rp and rp.from_user and not rp.from_user.is_bot:
        touch(m.chat.id, rp.from_user)
        return (rp.from_user.id, rp.from_user.full_name), args
    return None, args


async def prepare(m, bot, args, need, strict=True):
    my = await rank_of(bot, m.chat.id, m.from_user.id)
    if my < need:
        await m.reply(f"Нужен ранг {need}+ (у вас {my}).")
        return None
    t, rest = resolve(m, args)
    if not t:
        await m.reply("Не нашёл пользователя. Укажите @username (он должен был писать в чате) "
                      "или ответьте командой на его сообщение.")
        return None
    tid, tname = t
    if tid == bot.id or tid == m.from_user.id:
        await m.reply("Это действие к этому пользователю неприменимо.")
        return None
    if strict and await rank_of(bot, m.chat.id, tid) >= my:
        await m.reply("У цели ранг не ниже вашего.")
        return None
    return my, tid, tname, rest


async def default_perms(bot, chat_id):
    chat = await bot.get_chat(chat_id)
    if chat.permissions:
        return chat.permissions
    return ChatPermissions(
        can_send_messages=True, can_send_audios=True, can_send_documents=True,
        can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
        can_add_web_page_previews=True, can_invite_users=True)


def get_warns(chat_id, uid):
    r = q("SELECT cnt FROM warns WHERE chat_id=? AND user_id=?", chat_id, uid)
    return r[0]["cnt"] if r else 0


def set_warns(chat_id, uid, n):
    run("""INSERT INTO warns(chat_id,user_id,cnt) VALUES(?,?,?)
           ON CONFLICT(chat_id,user_id) DO UPDATE SET cnt=excluded.cnt""", chat_id, uid, max(n, 0))


async def apply_warn(bot, chat_id, uid, n=1):
    cnt = get_warns(chat_id, uid) + n
    if cnt >= WARN_LIMIT:
        await bot.ban_chat_member(chat_id, uid, until_date=now() + WARN_BAN)
        set_warns(chat_id, uid, 0)
        return f"{WARN_LIMIT}/{WARN_LIMIT} варнов — бан на {fmt_td(WARN_BAN)}"
    set_warns(chat_id, uid, cnt)
    return f"варны: {cnt}/{WARN_LIMIT}"


# ============================ КОМАНДЫ МОДЕРАЦИИ ============================
async def cmd_ban(m, bot, args):
    c = await prepare(m, bot, args, 2)
    if not c:
        return
    _, tid, tname, rest = c
    if not rest:
        return await m.reply("Формат: .бан @username срок причина")
    ok, td = parse_dur(rest[0])
    if not ok:
        return await m.reply("Срок: 30м, 2ч, 7д, 2н, 1мес или «навсегда».")
    reason = " ".join(rest[1:]) or "не указана"
    try:
        await bot.ban_chat_member(m.chat.id, tid, until_date=(now() + td) if td else None)
    except TelegramAPIError as e:
        return await m.reply(f"Не вышло: {esc(e.message)}")
    await m.reply(f"🔨 {mention(tid, tname)} забанен ({fmt_td(td)}).\nПричина: {esc(reason)}")


async def cmd_unban(m, bot, args):
    c = await prepare(m, bot, args, 2, strict=False)
    if not c:
        return
    _, tid, tname, _ = c
    try:
        await bot.unban_chat_member(m.chat.id, tid, only_if_banned=True)
    except TelegramAPIError as e:
        return await m.reply(f"Не вышло: {esc(e.message)}")
    await m.reply(f"✅ {mention(tid, tname)} разбанен.")


async def cmd_mute(m, bot, args):
    c = await prepare(m, bot, args, 2)
    if not c:
        return
    _, tid, tname, rest = c
    if not rest:
        return await m.reply("Формат: .мут @username срок причина")
    ok, td = parse_dur(rest[0])
    if not ok:
        return await m.reply("Срок: 30м, 2ч, 7д, 2н, 1мес или «навсегда».")
    reason = " ".join(rest[1:]) or "не указана"
    try:
        await bot.restrict_chat_member(m.chat.id, tid, permissions=ChatPermissions(can_send_messages=False),
                                       until_date=(now() + td) if td else None)
    except TelegramAPIError as e:
        return await m.reply(f"Не вышло: {esc(e.message)}")
    await m.reply(f"🔇 {mention(tid, tname)} в муте ({fmt_td(td)}).\nПричина: {esc(reason)}")
    await bump(bot, m.chat.id, tid, tname, "mutes")


async def cmd_unmute(m, bot, args):
    c = await prepare(m, bot, args, 2, strict=False)
    if not c:
        return
    _, tid, tname, _ = c
    try:
        await bot.restrict_chat_member(m.chat.id, tid, permissions=await default_perms(bot, m.chat.id))
    except TelegramAPIError as e:
        return await m.reply(f"Не вышло: {esc(e.message)}")
    await m.reply(f"🔊 {mention(tid, tname)} размучен.")


async def cmd_warn(m, bot, args):
    c = await prepare(m, bot, args, 2)
    if not c:
        return
    _, tid, tname, rest = c
    reason = " ".join(rest) or "не указана"
    try:
        info = await apply_warn(bot, m.chat.id, tid, 1)
    except TelegramAPIError as e:
        return await m.reply(f"Не вышло: {esc(e.message)}")
    await m.reply(f"⚠️ {mention(tid, tname)} получил варн ({info}).\nПричина: {esc(reason)}")


async def cmd_unwarn(m, bot, args):
    c = await prepare(m, bot, args, 2, strict=False)
    if not c:
        return
    _, tid, tname, _ = c
    set_warns(m.chat.id, tid, get_warns(m.chat.id, tid) - 1)
    await m.reply(f"✅ Варн снят с {mention(tid, tname)} ({get_warns(m.chat.id, tid)}/{WARN_LIMIT}).")


async def cmd_rank(m, bot, args):
    my = await rank_of(bot, m.chat.id, m.from_user.id)
    if not args and not m.reply_to_message:
        return await m.reply(f"Ваш ранг: {my} ({RANK_NAMES[my]}).")
    t, rest = resolve(m, args)
    if not t:
        return await m.reply("Не нашёл пользователя.")
    tid, tname = t
    cur = await rank_of(bot, m.chat.id, tid)
    if not rest:
        return await m.reply(f"Ранг {mention(tid, tname)}: {cur} ({RANK_NAMES[cur]}).")
    if not rest[0].isdigit() or not 1 <= int(rest[0]) <= 3:
        return await m.reply("Формат: .ранг @username 1-3")
    new = int(rest[0])
    if my < 3:
        return await m.reply("Менять ранги может ранг 3+.")
    if cur >= my or new >= my:
        return await m.reply("Можно менять и назначать только ранги ниже своего.")
    run("""INSERT INTO ranks(chat_id,user_id,rank) VALUES(?,?,?)
           ON CONFLICT(chat_id,user_id) DO UPDATE SET rank=excluded.rank""", m.chat.id, tid, new)
    RANK_CACHE.pop((m.chat.id, tid), None)
    await m.reply(f"👑 {mention(tid, tname)} теперь: {new} ({RANK_NAMES[new]}).")


async def cmd_top(m, bot, args):
    args = [a.strip("(),") for a in args if a.strip("(),")]
    period = args[0].lower() if args else "день"
    days = {"день": 1, "неделя": 7, "месяц": 30}.get(period)
    if not days:
        return await m.reply("Формат: .топ день / неделя / месяц (число)")
    n = min(int(args[1]), 50) if len(args) > 1 and args[1].isdigit() else 10
    since = (today() - timedelta(days=days - 1)).isoformat()
    rows = q("""SELECT m.user_id, SUM(m.cnt) s, u.name FROM msgs m
                LEFT JOIN users u ON u.chat_id=m.chat_id AND u.user_id=m.user_id
                WHERE m.chat_id=? AND m.day>=? GROUP BY m.user_id ORDER BY s DESC LIMIT ?""",
             m.chat.id, since, n)
    if not rows:
        return await m.reply("Пока нет данных.")
    lines = [f"{i}. {mention(r['user_id'], r['name'] or r['user_id'])} — {r['s']}"
             for i, r in enumerate(rows, 1)]
    await m.reply(f"🏆 <b>Топ за {period}</b>\n" + "\n".join(lines))


async def cmd_setcleanup(m, bot, args):
    if await rank_of(bot, m.chat.id, m.from_user.id) < 4:
        return await m.reply("Только владелец (ранг 4).")
    if not is_premium(m.chat.id):
        return await m.reply(PREMIUM_NEEDED)
    tokens = [t for t in re.split(r"[,\s]+", " ".join(args).lower()) if t]
    if not tokens or not tokens[0].isdigit():
        return await m.reply("Формат: .настройкаочистки число, бан/варн, x2варн")
    norm, action, warns = int(tokens[0]), "warn", 1
    for t in tokens[1:]:
        if t == "бан":
            action = "ban"
        elif re.fullmatch(r"[xх]?2\s*варн\w*|[xх]2", t):   # х2варн -> 2 варна
            action, warns = "warn", 2
        elif t.startswith("варн"):                          # варн -> 1 варн
            action = "warn"
    run("""INSERT INTO cleanup(chat_id,norm,action,warns) VALUES(?,?,?,?)
           ON CONFLICT(chat_id) DO UPDATE SET norm=excluded.norm, action=excluded.action, warns=excluded.warns""",
        m.chat.id, norm, action, warns)
    what = "бан" if action == "ban" else f"{warns} варн(а)"
    await m.reply(f"⚙️ Норма: {norm} сообщ. за неделю. Наказание: {what}.")


async def scan_inactive(bot, chat_id, norm):
    """Проверка последних 7 дней -> (проверено, пропущено как новички, [(id, имя, сообщений)] с числом ниже нормы)."""
    since = (today() - timedelta(days=6)).isoformat()
    checked, new, low = 0, 0, []
    for u in q("SELECT user_id,name,first_seen FROM users WHERE chat_id=?", chat_id):
        uid = u["user_id"]
        if uid == bot.id:
            continue
        try:
            mem = await bot.get_chat_member(chat_id, uid)
        except TelegramAPIError:
            continue
        if mem.status in {"left", "kicked"} or (mem.status == "restricted" and not mem.is_member):
            continue
        rk = 4 if mem.status == "creator" else db_rank(chat_id, uid)
        if rk >= CLEANUP_EXEMPT_RANK:
            continue
        if u["first_seen"] > since:        # в базе меньше недели — данных недостаточно
            new += 1
            continue
        checked += 1
        cnt = q("SELECT COALESCE(SUM(cnt),0) c FROM msgs WHERE chat_id=? AND user_id=? AND day>=?",
                chat_id, uid, since)[0]["c"]
        if cnt < norm:
            low.append((uid, u["name"], cnt))
        await asyncio.sleep(0.05)
    return checked, new, low


async def cmd_cleanup(m, bot, args):
    if await rank_of(bot, m.chat.id, m.from_user.id) < 3:
        return await m.reply("Нужен ранг 3+.")
    if not is_premium(m.chat.id):
        return await m.reply(PREMIUM_NEEDED)
    s = q("SELECT * FROM cleanup WHERE chat_id=?", m.chat.id)
    if not s:
        return await m.reply("Сначала задайте норму: .настройкаочистки число, бан/варн, x2варн")
    s = s[0]
    await m.reply("Проверяю…")
    checked, skipped, low = await scan_inactive(bot, m.chat.id, s["norm"])
    punished, spared, lucky = [], [], []
    for uid, name, cnt in low:
        row = q("SELECT passes FROM inactive WHERE chat_id=? AND user_id=?", m.chat.id, uid)
        if row and row[0]["passes"] > 0:   # есть пропуск (.неактив): не наказываем и тратим один
            run("UPDATE inactive SET passes=passes-1 WHERE chat_id=? AND user_id=?", m.chat.id, uid)
            spared.append(f"{mention(uid, name)} — {cnt}/{s['norm']}")
            lucky.append((uid, name))
            continue
        try:
            if s["action"] == "ban":
                await bot.ban_chat_member(m.chat.id, uid)
                info = "бан"
            else:
                info = await apply_warn(bot, m.chat.id, uid, s["warns"])
            punished.append(f"{mention(uid, name)} — {cnt}/{s['norm']} ({info})")
        except TelegramAPIError:
            pass
    text = f"🧹 Проверено: {checked}, наказано: {len(punished)}."
    if skipped:
        text += f"\nПропущено (в базе меньше недели): {skipped}."
    if punished:
        text += "\n" + "\n".join(punished)
    if spared:
        text += "\n\n🛡 Прошли по неактиву (пропуск потрачен):\n" + "\n".join(spared)
    await m.answer(text)
    for uid, name in lucky:
        await give_ach(bot, m.chat.id, uid, name, "lucky")


async def cmd_inactive(m, bot, args):
    """.неактив @user — выдать пропуск чистки; .неактив — список пропусков и тех, кто ниже нормы."""
    my = await rank_of(bot, m.chat.id, m.from_user.id)
    if my < 2:
        return await m.reply("Нужен ранг 2+.")
    if not is_premium(m.chat.id):
        return await m.reply(PREMIUM_NEEDED)
    if args or m.reply_to_message:
        if my < INACTIVE_GIVE_RANK:
            return await m.reply(f"Выдавать неактив может ранг {INACTIVE_GIVE_RANK}+.")
        c = await prepare(m, bot, args, INACTIVE_GIVE_RANK, strict=False)
        if not c:
            return
        _, tid, tname, _ = c
        run("""INSERT INTO inactive(chat_id,user_id,passes) VALUES(?,?,1)
               ON CONFLICT(chat_id,user_id) DO UPDATE SET passes=passes+1""", m.chat.id, tid)
        n = q("SELECT passes FROM inactive WHERE chat_id=? AND user_id=?", m.chat.id, tid)[0]["passes"]
        return await m.reply(f"🛡 {mention(tid, tname)} получил пропуск чистки (всего пропусков: {n}).")
    parts = []
    held = q("""SELECT i.user_id, i.passes, u.name FROM inactive i
                LEFT JOIN users u ON u.chat_id=i.chat_id AND u.user_id=i.user_id
                WHERE i.chat_id=? AND i.passes>0 ORDER BY i.passes DESC""", m.chat.id)
    if held:
        lines = [f"{i}. {mention(r['user_id'], r['name'] or r['user_id'])} — пропусков: {r['passes']}"
                 for i, r in enumerate(held[:40], 1)]
        parts.append(f"🛡 <b>С пропуском чистки: {len(held)}</b>\n" + "\n".join(lines))
    s = q("SELECT * FROM cleanup WHERE chat_id=?", m.chat.id)
    if s:
        norm = s[0]["norm"]
        await m.reply("Проверяю…")
        checked, skipped, low = await scan_inactive(bot, m.chat.id, norm)
        have = {r["user_id"] for r in held}
        if low:
            low.sort(key=lambda x: x[2])
            lines = [f"{i}. {mention(uid, name)} — {cnt}/{norm}{' 🛡' if uid in have else ''}"
                     for i, (uid, name, cnt) in enumerate(low[:40], 1)]
            parts.append(f"😴 <b>Ниже нормы: {len(low)}</b> (норма {norm} за неделю)\n" + "\n".join(lines))
        else:
            parts.append(f"✅ Ниже нормы никого (норма {norm}, проверено {checked}).")
        if skipped:
            parts.append(f"Не проверены (в базе меньше недели): {skipped}.")
    elif not held:
        return await m.reply("Пока пусто. Норму можно задать: .настройкаочистки число бан|варн|х2варн")
    await m.answer("\n\n".join(parts))


async def cmd_profile(m, bot, args):
    if not args and not m.reply_to_message:
        tid = m.from_user.id
    else:
        t, _ = resolve(m, args)
        if not t:
            return await m.reply("Не нашёл пользователя. Укажите @username или ответьте на его сообщение.")
        tid = t[0]
    r = q("SELECT * FROM users WHERE chat_id=? AND user_id=?", m.chat.id, tid)
    if not r:
        return await m.reply("Об этом пользователе пока нет данных.")
    r = r[0]
    nick = f"@{esc(r['username'])}" if r["username"] else "нет"
    role = esc(r["role"]) if r["role"] else "не назначена"
    last = fmt_dt(r["last_active"]) if r["last_active"] else "нет данных"
    rk = await rank_of(bot, m.chat.id, tid)
    await m.reply(
        f"👤 <b>Профиль</b> {mention(tid, r['name'] or tid)}\n"
        f"Ник: {nick}\n"
        f"Ранг: {rk} ({RANK_NAMES[rk]})\n"
        f"Роль: {role}\n"
        f"Сообщений: за день — {msg_count(m.chat.id, tid, 1)}, за неделю — {msg_count(m.chat.id, tid, 7)}, "
        f"за месяц — {msg_count(m.chat.id, tid, 30)}\n"
        f"Последняя активность: {last}\n"
        f"В чате с: {fmt_dt(r['first_seen_at'])}\n"
        f"🏆 Достижения:{ach_block(m.chat.id, tid)}")


async def cmd_role(m, bot, args):
    my = await rank_of(bot, m.chat.id, m.from_user.id)
    if my < 3:
        return await m.reply("Нужен ранг 3+.")
    t, rest = resolve(m, args)
    text = " ".join(rest).strip()
    if not t or not text:
        return await m.reply("Формат: .роль @username текст (или ответом на сообщение).\n"
                             "Снять роль: .роль @username -")
    tid, tname = t
    if tid != m.from_user.id and await rank_of(bot, m.chat.id, tid) >= my:
        return await m.reply("У цели ранг не ниже вашего.")
    if len(text) > 64:
        return await m.reply("Роль не длиннее 64 символов.")
    new = None if text in {"-", "снять"} else text
    cur = run("UPDATE users SET role=? WHERE chat_id=? AND user_id=?", new, m.chat.id, tid)
    if not cur.rowcount:
        return await m.reply("Об этом пользователе пока нет данных.")
    if new:
        await m.reply(f"🎭 {mention(tid, tname)} — роль: {esc(new)}")
        if tid != m.from_user.id:
            await give_ach(bot, m.chat.id, tid, tname, "chosen")
    else:
        await m.reply(f"🎭 Роль {mention(tid, tname)} снята.")


async def cmd_requests(m, bot, args):
    """Автоприём заявок на вступление через анкету."""
    if await rank_of(bot, m.chat.id, m.from_user.id) < 4:
        return await m.reply("Только владелец (ранг 4).")
    cur = q("SELECT form_id FROM chat_forms WHERE chat_id=?", m.chat.id)
    if not args:
        return await m.reply(f"Автоприём включён: анкета #{cur[0]['form_id']}." if cur else
                             "Автоприём выключен. Включить: .заявки номер_анкеты")
    if args[0].lower() in {"выкл", "off"}:
        run("DELETE FROM chat_forms WHERE chat_id=?", m.chat.id)
        return await m.reply("Автоприём выключен.")
    if not is_premium(m.chat.id):
        return await m.reply(PREMIUM_NEEDED)
    if not args[0].isdigit() or not q("SELECT 1 FROM forms WHERE id=? AND owner_id=?",
                                      int(args[0]), m.from_user.id):
        return await m.reply("Анкета не найдена или она не ваша. Номера — командой /forms в личке с ботом.")
    run("""INSERT INTO chat_forms(chat_id,form_id) VALUES(?,?)
           ON CONFLICT(chat_id) DO UPDATE SET form_id=excluded.form_id""", m.chat.id, int(args[0]))
    warn = ""
    try:
        me = await bot.get_chat_member(m.chat.id, bot.id)
        if me.status != "administrator" or not getattr(me, "can_invite_users", False):
            warn = "\n⚠️ Дайте боту права админа «Добавление участников», иначе он не сможет принимать заявки."
    except TelegramAPIError:
        pass
    await m.reply(f"✅ Автоприём включён (анкета #{args[0]}). Заявки на вступление будут одобряться "
                  f"автоматически у тех, чью анкету принял её владелец.{warn}")


RP_ACTIONS = {   # команда: (глагол, эмодзи, 18+)
    "обнять": ("обнял(а)", "🫂", False),
    "поцеловать": ("поцеловал(а)", "💋", False),
    "укусить": ("укусил(а)", "🦷", False),
    "ударить": ("ударил(а)", "👊", False),
    "сжечь": ("сжёг(ла)", "🔥", False),
    "лизнуть": ("лизнул(а)", "👅", False),
    "трахнуть": ("трахнул(а)", "🍆", True),
    "отлизать": ("отлизал(а)", "🍑", True),
    "отсосать": ("отсосал(а)", "💦", True),
}


def make_rp(verb, emoji):
    async def handler(m, bot, args):
        t, _ = resolve(m, args)
        if not t:
            return await m.reply("Укажите @username или ответьте на сообщение человека.")
        tid, tname = t
        if tid == m.from_user.id or tid == bot.id:
            return await m.reply("Выберите другого человека.")
        await m.answer(f"<b>{esc(m.from_user.full_name)}</b> {verb} <b>{esc(tname)}</b> {emoji}")
    return handler


RP_HANDLERS = {name: make_rp(v, e) for name, (v, e, adult) in RP_ACTIONS.items() if RP_18 or not adult}

PAIR_ACTIONS = {   # команда: (эмодзи, шаблон)
    "флирт": ("💕", "{a} флиртует с {b}"),
    "свидание": ("🍷", "{a} и {b} сходили на свидание"),
    "обнимашки": ("🫂", "{a} и {b} устроили обнимашки"),
    "поцелуй": ("💋", "{a} целует {b}"),
}


def make_pair(name, emoji, tpl):
    async def handler(m, bot, args):
        uid = m.from_user.id
        sp = spouse(m.chat.id, uid)
        if not sp:
            return await m.reply("Эта команда только для супругов. Предложение: .брак @username")
        lo, hi = sorted((uid, sp))
        key = f"pair:{m.chat.id}:{lo}:{hi}:{name}"
        left = cd_left(key, PAIR_CD)
        if left:
            return await m.reply(f"⏳ Эту команду можно повторить через {fmt_left(left)}.")
        cd_set(key)
        text = tpl.format(a=f"<b>{esc(m.from_user.full_name)}</b>", b=f"<b>{esc(user_name(m.chat.id, sp))}</b>")
        await m.answer(f"{emoji} {text}")
    return handler


PAIR_HANDLERS = {n: make_pair(n, e, t) for n, (e, t) in PAIR_ACTIONS.items()}

SUMMON_EMOJI_ID = "5368324170671202286"


async def cmd_summon(m, bot, args):
    if await rank_of(bot, m.chat.id, m.from_user.id) < 2:
        return await m.reply("Нужен ранг 2+.")
    left = cd_left(f"summon:{m.chat.id}", SUMMON_CD)
    if left:
        return await m.reply(f"⏳ Призыв будет доступен через {fmt_left(left)}.")
    ids = [r["user_id"] for r in q("SELECT user_id FROM users WHERE chat_id=? ORDER BY last_active DESC", m.chat.id)
           if r["user_id"] != bot.id]
    if not ids:
        return await m.reply("Пока некого звать: бот ещё никого не видел.")
    cd_set(f"summon:{m.chat.id}")
    note = esc(" ".join(args))
    for i in range(0, len(ids), 45):   # лимит Telegram: до 100 «сущностей» в одном сообщении
        chunk = ids[i:i + 45]
        head = note + "\n" if note and i == 0 else ""
        fancy = "".join(f'<tg-emoji emoji-id="{SUMMON_EMOJI_ID}"><a href="tg://user?id={u}">🔔</a></tg-emoji>'
                        for u in chunk)
        if not await safe(m.answer(head + fancy)):   # запасной вариант: обычные упоминания
            await safe(m.answer(head + "".join(f'<a href="tg://user?id={u}">🔔</a>' for u in chunk)))
        if i + 45 < len(ids):
            await asyncio.sleep(1.2)


async def cmd_marry(m, bot, args):
    t, _ = resolve(m, args)
    if not t:
        return await m.reply("Формат: .брак @username (или ответом на сообщение).")
    tid, tname = t
    uid = m.from_user.id
    if tid == uid or tid == bot.id:
        return await m.reply("Выберите другого человека.")
    if spouse(m.chat.id, uid):
        return await m.reply("Вы уже в браке. Сначала .развод")
    if spouse(m.chat.id, tid):
        return await m.reply("Этот человек уже в браке.")
    kb = InlineKeyboardBuilder()
    kb.button(text="💍 Согласиться", callback_data=f"mar:ok:{uid}:{tid}")
    kb.button(text="❌ Отказаться", callback_data=f"mar:no:{uid}:{tid}")
    kb.adjust(2)
    await m.answer(f"💍 {mention(uid, m.from_user.full_name)} делает предложение {mention(tid, tname)}!\n"
                   f"Ответить может только {esc(tname)}.", reply_markup=kb.as_markup())


async def cmd_divorce(m, bot, args):
    uid = m.from_user.id
    sp = spouse(m.chat.id, uid)
    if not sp:
        return await m.reply("Вы не в браке.")
    run("DELETE FROM marriages WHERE chat_id=? AND (user1_id=? OR user2_id=?)", m.chat.id, uid, uid)
    await m.answer(f"💔 {mention(uid, m.from_user.full_name)} и {mention(sp, user_name(m.chat.id, sp))} развелись.")
    await give_ach(bot, m.chat.id, uid, m.from_user.full_name, "divorced")
    await give_ach(bot, m.chat.id, sp, user_name(m.chat.id, sp), "divorced")


async def cmd_duel(m, bot, args):
    t, _ = resolve(m, args)
    if not t:
        return await m.reply("Формат: .дуэль @username (или ответом на сообщение соперника).")
    tid, tname = t
    uid = m.from_user.id
    if tid == uid or tid == bot.id:
        return await m.reply("Выберите другого соперника.")
    win, lose = random.sample([(uid, m.from_user.full_name), (tid, tname)], 2)   # 50/50
    text = (f"⚔️ <b>Дуэль!</b> {mention(*win)} одолел {mention(*lose)}! "
            "Проигравший получает мут на 5 минут. 🤐")
    muted = await safe(bot.restrict_chat_member(m.chat.id, lose[0], permissions=ChatPermissions(can_send_messages=False),
                                                until_date=now() + DUEL_MUTE))
    if not muted:
        text += "\n(мут не применился: у бота нет прав или проигравший — админ)"
    await m.answer(text)
    await bump(bot, m.chat.id, win[0], win[1], "duel_wins")
    if muted:
        await bump(bot, m.chat.id, lose[0], lose[1], "mutes")


# ----- тихий режим, антиссылки, антифлуд -----
RANK_CACHE = {}    # (chat_id, user_id) -> (ранг, время): не дёргаем Telegram на каждое сообщение
FLOOD = {}         # (chat_id, user_id) -> deque времён последних сообщений
FLOOD_MUTE = timedelta(minutes=10)
BOT_USERNAME = ""
BG = set()         # ссылки на фоновые задачи, чтобы их не собрал сборщик мусора
LINK_RE = re.compile(r"(?i)(?:https?://|www\.|t\.me/|telegram\.me/|telegram\.dog/)[^\s<>\"]+")
DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$")


async def cached_rank(bot, chat_id, uid):
    hit = RANK_CACHE.get((chat_id, uid))
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    rk = await rank_of(bot, chat_id, uid)
    RANK_CACHE[(chat_id, uid)] = (rk, time.time())
    return rk


async def bot_username(bot):
    global BOT_USERNAME
    if not BOT_USERNAME:
        me = await bot.get_me()
        BOT_USERNAME = me.username or ""
    return BOT_USERNAME


async def _del_later(bot, chat_id, msg_id, sec):
    await asyncio.sleep(sec)
    await safe(bot.delete_message(chat_id, msg_id))


async def notify_tmp(bot, chat_id, text, sec):
    """Сообщение в чат, которое само удалится через sec секунд."""
    try:
        msg = await bot.send_message(chat_id, text)
    except TelegramAPIError:
        return
    task = asyncio.create_task(_del_later(bot, chat_id, msg.message_id, sec))
    BG.add(task)
    task.add_done_callback(BG.discard)


def skip_sender(m, u):
    # NOTE: посты каналов, анонимные админы и служебный аккаунт Telegram (777000) фильтрами не трогаем
    return bool(getattr(m, "sender_chat", None)) or u.id == 777000


async def silent_filter(m, bot, u):
    """Тихий режим: удаляем всё от участников с рангом < 2. True — сообщение обработано."""
    r = q("SELECT until FROM mutes_chat WHERE chat_id=?", m.chat.id)
    if not r or skip_sender(m, u):
        return False
    if r[0]["until"] and r[0]["until"] <= iso(now()):
        return False   # срок вышел, режим снимет mute_loop
    if await cached_rank(bot, m.chat.id, u.id) >= 2:
        return False   # админы пишут свободно (и могут выключить .молчанка выкл)
    await safe(bot.delete_message(m.chat.id, m.message_id))
    return True


def ent_text(text, ent):
    """Фрагмент текста по entity (смещения Telegram считаются в UTF-16)."""
    raw = text.encode("utf-16-le")
    return raw[ent.offset * 2:(ent.offset + ent.length) * 2].decode("utf-16-le")


def link_domain(s):
    s = re.sub(r"(?i)^(?:https?://)?(?:www\.)?", "", s.strip())
    return re.split(r"[/?#:\s]", s, 1)[0].lower().strip(".,)")


def extract_links(m):
    """-> (ссылки, упоминания @name) из текста/подписи и entities."""
    text = m.text or getattr(m, "caption", None) or ""
    urls = list(LINK_RE.findall(text))
    names = []
    for ent in (getattr(m, "entities", None) or []) + (getattr(m, "caption_entities", None) or []):
        if ent.type == "text_link" and getattr(ent, "url", None):
            urls.append(ent.url)
        elif ent.type == "url":
            urls.append(ent_text(text, ent))
        elif ent.type == "mention":
            names.append(ent_text(text, ent).lstrip("@"))
    return urls, names


def link_allowed(url, me, allowed):
    dom = link_domain(url)
    if dom in ("t.me", "telegram.me", "telegram.dog") and me:   # ссылка на самого бота
        path = re.sub(r"(?i)^(?:https?://)?(?:www\.)?[^/]+/?", "", url.strip())
        if re.split(r"[/?#]", path, 1)[0].lstrip("@").lower() == me.lower():
            return True
    return any(dom == d or dom.endswith("." + d) for d in allowed)


async def link_filter(m, bot, u):
    """Антиссылки: удаляем ссылки от участников с рангом < 2. True — сообщение удалено."""
    r = q("SELECT antilinks FROM chat_settings WHERE chat_id=?", m.chat.id)
    if not r or not r[0]["antilinks"] or skip_sender(m, u):
        return False
    urls, names = extract_links(m)
    if not urls and not names:
        return False
    if await cached_rank(bot, m.chat.id, u.id) >= 2:
        return False
    me = await bot_username(bot)
    allowed = [x["domain"] for x in q("SELECT domain FROM allowed_domains WHERE chat_id=?", m.chat.id)]
    bad = [x for x in urls if not link_allowed(x, me, allowed)]
    # NOTE: @name считаем ссылкой, только если это не бот и не известный участник чата (обычные упоминания людей не трогаем)
    bad += [n for n in names if n.lower() != me.lower()
            and not q("SELECT 1 FROM users WHERE chat_id=? AND lower(username)=?", m.chat.id, n.lower())]
    if not bad:
        return False
    await safe(bot.delete_message(m.chat.id, m.message_id))
    await notify_tmp(bot, m.chat.id, f"🚫 {mention(u.id, u.full_name)}, ссылки в этом чате запрещены.", 5)
    return True


async def flood_filter(m, bot, u):
    """Антифлуд: порог сообщений за окно секунд -> мут на 10 минут. True — мут выдан."""
    r = q('SELECT threshold, "window" w FROM antiflood WHERE chat_id=? AND enabled=1', m.chat.id)
    if not r or skip_sender(m, u):
        return False
    thr, win = r[0]["threshold"], r[0]["w"]
    t = time.time()
    dq = FLOOD.setdefault((m.chat.id, u.id), deque())
    dq.append(t)
    while dq and t - dq[0] > win:
        dq.popleft()
    if len(dq) < thr:
        return False
    dq.clear()
    if await cached_rank(bot, m.chat.id, u.id) >= 2:
        return False   # админов не трогаем
    ok = await safe(bot.restrict_chat_member(m.chat.id, u.id, permissions=ChatPermissions(can_send_messages=False),
                                             until_date=now() + FLOOD_MUTE))
    if not ok:
        return False
    await notify_tmp(bot, m.chat.id, f"🌊 {mention(u.id, u.full_name)} замучен на 10 минут за флуд.", 10)
    await bump(bot, m.chat.id, u.id, u.full_name, "mutes")   # NOTE: мут за флуд идёт в счётчик «Токсика»
    return True


async def cmd_molchanka(m, bot, args):
    # NOTE: и включать, и выключать может ранг 3+ (админы 2+ в тихом режиме не удаляются, но менять режим не могут)
    if await rank_of(bot, m.chat.id, m.from_user.id) < 3:
        return await m.reply("Нужен ранг 3+.")
    arg = args[0].lower() if args else ""
    who = mention(m.from_user.id, m.from_user.full_name)
    if arg in ("выкл", "off"):
        if not q("SELECT 1 FROM mutes_chat WHERE chat_id=?", m.chat.id):
            return await m.reply("Тихий режим и так выключен.")
        run("DELETE FROM mutes_chat WHERE chat_id=?", m.chat.id)
        return await m.answer(f"🔊 {who} выключил(а) тихий режим.")
    td = None
    if arg:
        ok, td = parse_dur(arg)
        if not ok:
            return await m.reply("Формат: .молчанка [срок] или .молчанка выкл. Срок: 30м, 1ч, 2д.")
    until = iso(now() + td) if td else None
    run("INSERT OR REPLACE INTO mutes_chat(chat_id,until,by_id,by_name) VALUES(?,?,?,?)",
        m.chat.id, until, m.from_user.id, m.from_user.full_name)
    term = f"на {fmt_td(td)}" if td else "бессрочно"
    await m.answer(f"🤫 {who} включил(а) тихий режим {term}. Сообщения участников удаляются, пишут только админы.\n"
                   "Выключить: <code>.молчанка выкл</code>")


async def cmd_antilinks(m, bot, args):
    sub = args[0].lower() if args else ""
    if not sub:
        r = q("SELECT antilinks FROM chat_settings WHERE chat_id=?", m.chat.id)
        on = bool(r and r[0]["antilinks"])
        doms = [x["domain"] for x in q("SELECT domain FROM allowed_domains WHERE chat_id=? ORDER BY domain", m.chat.id)]
        return await m.reply(f"🔗 Антиссылки: {'включены ✅' if on else 'выключены ❌'}\n"
                             f"Разрешённые домены: {esc(', '.join(doms)) if doms else 'нет'}")
    if await rank_of(bot, m.chat.id, m.from_user.id) < 3:
        return await m.reply("Нужен ранг 3+.")
    if sub in ("вкл", "выкл", "on", "off"):
        on = int(sub in ("вкл", "on"))
        run("""INSERT INTO chat_settings(chat_id,antilinks) VALUES(?,?)
               ON CONFLICT(chat_id) DO UPDATE SET antilinks=excluded.antilinks""", m.chat.id, on)
        return await m.reply("🔗 Антиссылки включены: ссылки от участников будут удаляться." if on
                             else "🔗 Антиссылки выключены.")
    if sub in ("разрешить", "запретить") and len(args) > 1:
        dom = link_domain(args[1])
        if not DOMAIN_RE.match(dom):
            return await m.reply("Укажите домен, например: .антиссылки разрешить example.com")
        if sub == "разрешить":
            run("INSERT OR IGNORE INTO allowed_domains(chat_id,domain) VALUES(?,?)", m.chat.id, dom)
            return await m.reply(f"✅ Домен {esc(dom)} разрешён.")
        run("DELETE FROM allowed_domains WHERE chat_id=? AND domain=?", m.chat.id, dom)
        return await m.reply(f"🚫 Домен {esc(dom)} больше не разрешён.")
    await m.reply("Формат: .антиссылки вкл|выкл | разрешить домен | запретить домен")


async def cmd_antiflood(m, bot, args):
    r = q('SELECT enabled, threshold, "window" w FROM antiflood WHERE chat_id=?', m.chat.id)
    cfg = dict(r[0]) if r else {"enabled": 0, "threshold": 5, "w": 5}
    sub = args[0].lower() if args else ""
    if not sub:
        return await m.reply(f"🌊 Антифлуд: {'включён ✅' if cfg['enabled'] else 'выключен ❌'}\n"
                             f"Порог: {cfg['threshold']} сообщений за {cfg['w']} с → мут на 10 минут.")
    if await rank_of(bot, m.chat.id, m.from_user.id) < 3:
        return await m.reply("Нужен ранг 3+.")
    if sub in ("вкл", "on"):
        cfg["enabled"] = 1
    elif sub in ("выкл", "off"):
        cfg["enabled"] = 0
    elif sub == "порог":
        nums = [int(x) for x in args[1:] if x.isdigit()]
        if not nums or len(nums) > 2 or not 2 <= nums[0] <= 30 or (len(nums) == 2 and not 2 <= nums[1] <= 60):
            return await m.reply("Формат: .антифлуд порог N сек — N сообщений (2–30) за сек секунд (2–60), "
                                 "например .антифлуд порог 5 10")
        cfg["threshold"] = nums[0]
        if len(nums) == 2:
            cfg["w"] = nums[1]
    else:
        return await m.reply("Формат: .антифлуд вкл|выкл | порог N сек")
    run('INSERT INTO antiflood(chat_id,enabled,threshold,"window") VALUES(?,?,?,?) '
        'ON CONFLICT(chat_id) DO UPDATE SET enabled=excluded.enabled, threshold=excluded.threshold, '
        '"window"=excluded."window"', m.chat.id, cfg["enabled"], cfg["threshold"], cfg["w"])
    await m.reply(f"🌊 Антифлуд {'включён' if cfg['enabled'] else 'выключен'}: "
                  f"{cfg['threshold']} сообщений за {cfg['w']} с → мут на 10 минут.")


async def mute_loop(bot):
    """Раз в минуту: снимает истёкший тихий режим и чистит кэши в памяти."""
    while True:
        try:
            for r in q("SELECT chat_id FROM mutes_chat WHERE until IS NOT NULL AND until<=?", iso(now())):
                run("DELETE FROM mutes_chat WHERE chat_id=?", r["chat_id"])
                await safe(bot.send_message(r["chat_id"], "🔊 Тихий режим закончился."))
            t = time.time()
            for k in [k for k, d in FLOOD.items() if not d or t - d[-1] > 120]:
                FLOOD.pop(k, None)
            for k in [k for k, v in RANK_CACHE.items() if t - v[1] > 300]:
                RANK_CACHE.pop(k, None)
        except Exception:
            logging.exception("mute_loop")
        await asyncio.sleep(60)


# ----- репорты -----
async def report_admins(bot, chat_id):
    """Кому слать репорты: ранг 2+ в чате, админы бота и создатель чата."""
    ids = {r["user_id"] for r in q("SELECT user_id FROM ranks WHERE chat_id=? AND rank>=2", chat_id)}
    ids |= {r["user_id"] for r in q("SELECT user_id FROM bot_admins")}
    ids.add(ADMIN_ID)   # NOTE: главный админ бота получает репорты из всех чатов
    try:
        for mem in await bot.get_chat_administrators(chat_id):
            if mem.status == "creator":
                ids.add(mem.user.id)
    except TelegramAPIError:
        pass
    return ids


async def cmd_report(m, bot, args):
    rp = m.reply_to_message
    if not rp or not rp.from_user:
        return await m.reply("Ответьте командой .репорт [причина] на сообщение нарушителя.")
    t = rp.from_user
    if t.id == m.from_user.id:
        return await m.reply("Нельзя пожаловаться на себя.")
    if t.is_bot or t.id == bot.id:
        return await m.reply("На бота жаловаться нельзя.")
    if await rank_of(bot, m.chat.id, t.id) >= 2:
        return await m.reply("Нельзя репортить админов.")
    key = f"report:{m.chat.id}:{m.from_user.id}:{t.id}"
    left = cd_left(key, 300)
    if left:
        return await m.reply(f"⏳ Вы уже жаловались на этого человека. Повторить можно через {fmt_left(left)}.")
    touch(m.chat.id, t)
    reason = " ".join(args).strip()
    msg_text = (rp.text or getattr(rp, "caption", None) or "[сообщение без текста]")[:500]
    rid = run("INSERT INTO reports(chat_id,reporter_id,target_id,message_text,reason,created_at,status) "
              "VALUES(?,?,?,?,?,?,'new')", m.chat.id, m.from_user.id, t.id, msg_text, reason, iso(now())).lastrowid
    cd_set(key)
    kb = InlineKeyboardBuilder()
    kb.button(text="🔇 Мут 1ч", callback_data=f"rep:mute:{rid}")
    kb.button(text="🔨 Бан", callback_data=f"rep:ban:{rid}")
    kb.button(text="✅ Игнор", callback_data=f"rep:ign:{rid}")
    kb.adjust(3)
    text = (f"🚨 <b>Репорт #{rid}</b>\nЧат: {esc(m.chat.title or m.chat.id)}\n"
            f"Кто: {mention(m.from_user.id, m.from_user.full_name)}\n"
            f"На кого: {mention(t.id, t.full_name)}\n"
            f"Сообщение: {esc(msg_text)}\nПричина: {esc(reason) if reason else 'не указана'}")
    sent = 0
    for aid in await report_admins(bot, m.chat.id):
        if aid == t.id:
            continue
        if await safe(bot.send_message(aid, text, reply_markup=kb.as_markup())):   # ЛС закрыта — молча пропускаем
            sent += 1
    await notify_tmp(bot, m.chat.id, "📩 Репорт отправлен админам" if sent
                     else "Не удалось доставить репорт: админы не запускали бота.", 5)


# ----- статья дня и тримс -----
ARTICLES = {   # номер -> (название, шуточное описание)
    "158": ("Кража", "украл последний кусок пиццы"),
    "159": ("Мошенничество", "выдал «сейчас отвечу» за рабочее обещание"),
    "163": ("Вымогательство", "требовал стикеры под угрозой «ну пожалуйста»"),
    "165": ("Причинение имущественного ущерба путем обмана или злоупотребления доверием", "обещал не спойлерить"),
    "167": ("Умышленные уничтожение или повреждение имущества", "сломал чат одним мемом"),
    "168": ("Уничтожение или повреждение имущества по неосторожности", "случайно удалил общий мем"),
    "128.1": ("Клевета", "утверждал, что кофе не напиток богов"),
    "137": ("Нарушение неприкосновенности частной жизни", "подсмотрел чужой статус «в сети»"),
    "138": ("Нарушение тайны переписки, телефонных переговоров, почтовых, телеграфных или иных сообщений",
            "читал переписку через плечо"),
    "213": ("Хулиганство", "спамил стикерами в три часа ночи"),
    "214": ("Вандализм", "нарисовал усы на аватарке админа"),
    "272": ("Неправомерный доступ к компьютерной информации", "угадал пароль от Wi-Fi у соседа"),
    "273": ("Создание, использование и распространение вредоносных компьютерных программ",
            "поставил игрушку на рабочий компьютер"),
    "285": ("Злоупотребление должностными полномочиями", "самовольно назначил себя главным по мемам"),
    "293": ("Халатность", "забыл ответить в чате и выключить утюг"),
    "306": ("Заведомо ложный донос", "наябедничал, что «это не я, это кот»"),
    "330": ("Самоуправство", "сам решил, что сегодня пятница"),
}
PUNISHMENTS = (   # шуточные меры: реального эффекта не имеют
    "штраф 100 монет", "пожизненный мут (на целых 5 минут тишины в голове)", "обязательные работы в чате: 3 мема",
    "публичные извинения в стихах", "10 круговых сообщений подряд", "изгнание на 1 час (мысленное)",
    "условный срок: не флудить до вечера", "конфискация стикерпака", "общественные работы: поздороваться со всеми",
    "домашний арест: сидеть в чате без выходов", "лишение права ставить реакции до завтра",
    "исправительные работы: рассказать анекдот", "запрет на 😎 до утра", "штраф: чай для админов",
)


async def cmd_my_article(m, bot, args):
    # NOTE: команда из двух слов — в COMMANDS стоит алиас «моя», второе слово проверяем здесь
    if not args or args[0].lower() != "статья":
        return await m.reply("Формат: .моя статья")
    cid, uid, day = m.chat.id, m.from_user.id, today().isoformat()
    row = q("SELECT article FROM article_daily WHERE chat_id=? AND user_id=? AND day=?", cid, uid, day)
    num = pun = None
    if row and "|" in row[0]["article"]:
        num, pun = row[0]["article"].split("|", 1)
    fresh = num not in ARTICLES
    if fresh:   # новый приговор: стабильный случайный выбор на день
        rnd = random.Random(f"{cid}:{uid}:{day}")
        num, pun = rnd.choice(sorted(ARTICLES)), rnd.choice(PUNISHMENTS)
        run("INSERT OR REPLACE INTO article_daily(chat_id,user_id,day,article) VALUES(?,?,?,?)",
            cid, uid, day, f"{num}|{pun}")
    title, desc = ARTICLES[num]
    tail = ("<i>Статья дня. Следующая — завтра.</i>" if fresh
            else "<i>Статья дня уже выпала сегодня, следующая — завтра.</i>")
    await m.reply(f"⚖️ {mention(uid, m.from_user.full_name)} приговаривается к статье {num} УК РФ — "
                  f"«{title}» ({desc}). Мера наказания: {pun}.\n{tail}")


async def cmd_trims(m, bot, args):
    usage = "Формат: .тримс кто текст или .тримс @user текст"
    if not args:
        return await m.reply(usage)
    if args[0].lower() == "кто":
        text = " ".join(args[1:]).strip()
        if not text:
            return await m.reply(usage)
        pool = q("SELECT user_id,name FROM users WHERE chat_id=? AND user_id!=?", m.chat.id, bot.id)
        if not pool:
            return await m.reply("Пока некого звать: бот ещё никого не видел.")
        pick = random.choice(pool)
        uid, name = pick["user_id"], pick["name"]
    elif args[0].startswith("@"):
        t, rest = resolve(m, args)
        if not t:
            return await m.reply("Не нашёл такого пользователя.")
        uid, name = t
        text = " ".join(rest).strip()
        if not text:
            return await m.reply(usage)
    else:
        return await m.reply(usage)
    left = cd_left(f"trims:{m.chat.id}", 60)
    if left:
        return await m.reply(f"⏳ Следующий тримс через {fmt_left(left)}.")
    cd_set(f"trims:{m.chat.id}")
    await m.answer(f'<a href="tg://user?id={uid}">{esc(name)}</a> {esc(text)}')


HELP_TEXT = """📖 <b>Команды бота</b>
Ваш ранг: <b>{rank}</b> ({name})

👤 <b>Ранг 1+ — все участники</b>
<code>.помощь</code> — этот список
<code>.профиль @user</code> — профиль участника
<code>.топ день|неделя|месяц число</code> — топ по сообщениям
<code>.ранг @user</code> — узнать ранг
<code>.подписка</code> — премиум: статус и тарифы
<code>.репорт причина</code> — пожаловаться (ответом на сообщение)
<code>.моя статья</code> — шуточная статья дня
<code>.тримс кто текст</code> — позвать случайного (или <code>@user</code>)

🛡 <b>Ранг 2+ — админы</b>
<code>.бан @user срок причина</code> — бан
<code>.разбан @user</code> — снять бан
<code>.мут @user срок причина</code> — мут
<code>.размут @user</code> — снять мут
<code>.варн @user причина</code> — варн (3 варна = бан на 7 дней)
<code>.анварн @user</code> — снять варн
💎 <code>.неактив</code> — список неактива и пропусков
💎 <code>.неактив @user</code> — выдать пропуск одной очистки
<code>.призыв</code> — позвать всех (раз в 5 минут)

⭐ <b>Ранг 3+ — старшие админы</b>
<code>.ранг @user 1-3</code> — назначить ранг
<code>.роль @user текст</code> — роль в профиле
<code>.молчанка срок|выкл</code> — тихий режим: пишут только админы
<code>.антиссылки вкл|выкл|разрешить|запретить</code> — удаление ссылок
<code>.антифлуд вкл|выкл|порог N сек</code> — защита от флуда
💎 <code>.очистка</code> — наказать за малую активность

👑 <b>Ранг 4 — владелец</b>
<code>.ключ КЛЮЧ</code> — активировать премиум
💎 <code>.настройкаочистки число бан|варн|х2варн</code> — недельная норма
💎 <code>.заявки номер|выкл</code> — автоприём заявок

🎭 <b>РП (ранг 1+)</b>
{rp} — с <code>@user</code> или ответом на сообщение

💍 <b>Браки</b>
<code>.брак @user</code> — предложение (нужно согласие)
<code>.развод</code> — развестись
<code>.флирт</code> <code>.свидание</code> <code>.обнимашки</code> <code>.поцелуй</code> — для пар, раз в час

⚔️ <b>Дуэли</b>
<code>.дуэль @user</code> — 50/50, проигравший в муте на 5 минут

🏆 <b>Достижения</b> (видны в <code>.профиль</code>)
🗣 Болтун — 1000 сообщений · 🔥 Активист — 100 за день
🌙 Сова — написать ночью · 🎖 Ветеран — месяц в чате
☠️ Токсик — 3 мута · 🥊 Первая кровь — победа в дуэли
⚔️ Дуэлянт — 10 побед · 💍 Женатик — брак
💔 Разведённый — развод · 🎭 Избранный — получить роль
🍀 Счастливчик — пропуск спас от очистки
💎 Меценат — активировать премиум · 🌟 Коллекционер — 5 достижений

⏱ Срок: <code>30м</code> <code>2ч</code> <code>7д</code> <code>2н</code> <code>1мес</code> <code>навсегда</code>
💎 — функции премиума. Вместо @user можно ответить на сообщение."""


async def cmd_help(m, bot, args):
    my = await rank_of(bot, m.chat.id, m.from_user.id)
    rp = " ".join(f"<code>.{k}</code>" for k in RP_HANDLERS)
    await m.reply(HELP_TEXT.format(rank=my, name=RANK_NAMES[my], rp=rp))


def sub_text(chat_id):
    u = prem_until(chat_id)
    status = ("♾️ вечный" if u.year >= 9999 else f"✅ активен до <b>{fmt_until(u)}</b>") if u else "❌ не активен"
    return (f"💎 <b>Премиум</b>\nСтатус чата: {status}\n\n"
            "Открывает: анкеты и автоприём заявок, недельную норму и очистку.\n\n"
            f"<b>Тарифы</b>\n• {TRIAL_DAYS} дней — пробная (один раз для чата)\n"
            f"• {PAID_DAYS} дней — {PRICE_TEXT}\n"
            f"• ♾️ Навсегда — {PRICE_ETERNAL}\n\n"
            "Для покупки нажмите кнопку, администратор свяжется с вами. "
            "Есть ключ? Владелец чата вводит <code>.ключ КЛЮЧ</code>.")


async def cmd_sub(m, bot, args):
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🎁 {TRIAL_DAYS} дней — пробная", callback_data=f"sub:trial:{m.chat.id}")
    kb.button(text=f"💳 {PAID_DAYS} дней — {PRICE_TEXT}", callback_data=f"sub:buy:{m.chat.id}")
    kb.button(text=f"♾️ Навсегда — {PRICE_ETERNAL}", callback_data=f"sub:eternal:{m.chat.id}")
    kb.adjust(1)
    await m.reply(sub_text(m.chat.id), reply_markup=kb.as_markup())


async def cmd_key(m, bot, args):
    await safe(m.delete())   # ключ не должен висеть в чате
    uid = m.from_user.id
    if await rank_of(bot, m.chat.id, uid) < 4:
        return await m.answer("Активировать премиум может только владелец чата (ранг 4).")
    if not args:
        return await m.answer("Формат: .ключ КЛЮЧ")
    if locked(("key", uid)):
        return await m.answer("Слишком много неверных попыток. Попробуйте позже.")
    h = key_hash(" ".join(args))
    row = q("SELECT days FROM prem_keys WHERE hash=? AND used_by IS NULL", h)
    if not row:
        fail(("key", uid))
        return await m.answer("Ключ неверный или уже использован.")
    days = row[0]["days"]
    until = grant(m.chat.id, days, uid, m.from_user.full_name, m.chat.title)
    run("UPDATE prem_keys SET used_by=?, used_chat=?, used_at=? WHERE hash=?", uid, m.chat.id, iso(now()), h)
    if days == 0:
        await m.answer("💎 Вечный премиум активирован ♾️")
    else:
        await m.answer(f"💎 Премиум активирован на {days} дн.\nДействует до {fmt_until(until)}.")
    await give_ach(bot, m.chat.id, uid, m.from_user.full_name, "patron")


async def notify_admin(bot, text, kb=None):
    return await safe(bot.send_message(ADMIN_ID, text, reply_markup=kb))


async def reminder_loop(bot):
    """Раз в 10 минут: за сутки до окончания премиума пишет владельцу (или в чат, если ЛС закрыты)."""
    while True:
        try:
            rows = q("SELECT * FROM premium WHERE until>? AND until<=? AND COALESCE(remind_sent,'')!=until",
                     iso(now()), iso(now() + REMIND_BEFORE))
            for r in rows:
                text = (f"⏰ Премиум чата «{esc(r['title'])}» истекает {fmt_until(datetime.fromisoformat(r['until']))}.\n"
                        "Чтобы продлить, напишите в чате <code>.подписка</code>. "
                        "После окончания анкеты, автоприём и очистка отключатся.")
                if not await safe(bot.send_message(r["owner_id"], text)):
                    await safe(bot.send_message(r["chat_id"], text))
                run("UPDATE premium SET remind_sent=until WHERE chat_id=?", r["chat_id"])
        except Exception:
            logging.exception("reminder_loop")
        await asyncio.sleep(600)


COMMANDS = {
    "помощь": cmd_help, "подписка": cmd_sub, "ключ": cmd_key, "неактив": cmd_inactive,
    "призыв": cmd_summon, "брак": cmd_marry, "развод": cmd_divorce, "дуэль": cmd_duel,
    "молчанка": cmd_molchanka, "антиссылки": cmd_antilinks, "антифлуд": cmd_antiflood,
    "репорт": cmd_report, "моя": cmd_my_article, "тримс": cmd_trims,
    **RP_HANDLERS, **PAIR_HANDLERS,
    "профиль": cmd_profile, "роль": cmd_role, "заявки": cmd_requests,
    "бан": cmd_ban, "разбан": cmd_unban, "мут": cmd_mute, "размут": cmd_unmute,
    "варн": cmd_warn, "анварн": cmd_unwarn, "ранг": cmd_rank, "топ": cmd_top,
    "настройкаочистки": cmd_setcleanup, "очистка": cmd_cleanup,
}

# ============================ ГРУППОВОЙ РОУТЕР ============================
group = Router()
group.message.filter(F.chat.type.in_({"group", "supergroup"}))


@group.message(F.new_chat_members)
async def on_join(m: Message):
    for u in m.new_chat_members:
        if not u.is_bot:
            touch(m.chat.id, u, joined=True)


@group.chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION))
async def on_member_join(ev: ChatMemberUpdated):
    u = ev.new_chat_member.user
    if not u.is_bot:
        touch(ev.chat.id, u, joined=True)


@group.chat_join_request()
async def on_join_request(req: ChatJoinRequest, bot: Bot):
    """Заявка на вступление: одобряем автоматически, если анкета человека уже принята."""
    r = q("SELECT form_id FROM chat_forms WHERE chat_id=?", req.chat.id)
    if not r:
        return   # автоприём не включён — заявку решают админы вручную
    if not is_premium(req.chat.id):
        return   # премиум закончился — автоприём отключён
    fid = r[0]["form_id"]
    statuses = {x["status"] for x in q("SELECT status FROM apps WHERE form_id=? AND user_id=?",
                                       fid, req.from_user.id)}
    if "accepted" in statuses:
        if await safe(bot.approve_chat_join_request(req.chat.id, req.from_user.id)):
            await safe(bot.send_message(req.user_chat_id,
                                        f"✅ Вы приняты в «{esc(req.chat.title)}». Добро пожаловать!"))
        return
    # анкета не принята: заявку не трогаем (её решают админы), человеку подсказываем что делать
    if "pending" in statuses:
        text = "Ваша анкета на рассмотрении. Заявка на вступление будет одобрена после её принятия."
    else:
        me = await bot.get_me()
        text = (f"Чтобы вступить в «{esc(req.chat.title)}», сначала заполните анкету:\n"
                f"https://t.me/{me.username}?start=apply_{fid}")
    await safe(bot.send_message(req.user_chat_id, text))


@group.callback_query(F.data.startswith("mar:"))
async def mar_cb(c: CallbackQuery, bot: Bot):
    _, act, a, b = c.data.split(":")
    a, b = int(a), int(b)
    if c.from_user.id != b:
        return await c.answer("Это предложение не для вас.", show_alert=True)
    chat_id = c.message.chat.id
    name_a, name_b = user_name(chat_id, a), c.from_user.full_name
    if act == "no":
        await c.message.edit_text(f"💔 {mention(b, name_b)} отказал(а) {mention(a, name_a)}.")
        return await c.answer()
    if spouse(chat_id, a) or spouse(chat_id, b):
        await c.message.edit_text("Предложение больше не актуально: кто-то из пары уже в браке.")
        return await c.answer()
    run("INSERT INTO marriages(chat_id,user1_id,user2_id) VALUES(?,?,?)", chat_id, a, b)
    await c.message.edit_text(f"💒 {mention(a, name_a)} и {mention(b, name_b)} теперь в браке! 💍")
    await c.answer()
    await give_ach(bot, chat_id, a, name_a, "married")
    await give_ach(bot, chat_id, b, name_b, "married")


BUY_LAST = {}   # user_id -> время последней заявки на покупку


@group.callback_query(F.data.startswith("sub:"))
async def sub_cb(c: CallbackQuery, bot: Bot):
    _, plan, cid = c.data.split(":")
    cid = int(cid)
    u = c.from_user
    title = c.message.chat.title if c.message else str(cid)
    if plan == "trial":
        if await rank_of(bot, cid, u.id) < 4:
            return await c.answer("Пробный период включает владелец чата.", show_alert=True)
        if q("SELECT 1 FROM trials WHERE chat_id=?", cid):
            return await c.answer("Пробный период для этого чата уже использован.", show_alert=True)
        if is_premium(cid):
            return await c.answer("Премиум уже активен.", show_alert=True)
        until = grant(cid, TRIAL_DAYS, u.id, u.full_name, title)
        run("INSERT INTO trials(chat_id,used_at) VALUES(?,?)", cid, iso(now()))
        await c.answer("Пробный период включён!", show_alert=True)
        await c.message.answer(f"🎁 Пробный период на {TRIAL_DAYS} дней включён. Действует до {fmt_until(until)}.")
        return
    if time.time() - BUY_LAST.get(u.id, 0) < 600:
        return await c.answer("Заявка уже отправлена, администратор скоро свяжется с вами.", show_alert=True)
    eternal = plan == "eternal"
    kb = InlineKeyboardBuilder()
    kb.button(text="🔑 Создать ключ навсегда" if eternal else f"🔑 Создать ключ на {PAID_DAYS} дн.",
              callback_data="adm:key:0" if eternal else f"adm:key:{PAID_DAYS}")
    nick = f"@{esc(u.username)}" if u.username else "нет ника"
    if eternal:
        text = (f"♾️ Хотят купить вечный премиум. Чат: {esc(title)} (id: <code>{cid}</code>). "
                f"Пользователь: {mention(u.id, u.full_name)} ({nick}).\nid пользователя: <code>{u.id}</code>")
    else:
        text = (f"🛒 <b>Хотят купить подписку</b>\nТариф: {PAID_DAYS} дней ({PRICE_TEXT})\n"
                f"Пользователь: {mention(u.id, u.full_name)} ({nick}, id <code>{u.id}</code>)\n"
                f"Чат: {esc(title)} (<code>{cid}</code>)")
    sent = await notify_admin(bot, text, kb.as_markup())
    if sent:
        BUY_LAST[u.id] = time.time()
        await c.answer("✅ Заявка отправлена администратору. С вами свяжутся.", show_alert=True)
    else:
        await c.answer("Не удалось связаться с администратором. Попробуйте позже.", show_alert=True)


@group.message()
async def on_message(m: Message, bot: Bot):
    u = m.from_user
    if not u or u.is_bot:
        return
    touch(m.chat.id, u, active=True)
    # фильтры идут ДО команд; каждый возвращает True, если сообщение удалено/нарушитель замучен
    if await silent_filter(m, bot, u) or await link_filter(m, bot, u) or await flood_filter(m, bot, u):
        return
    text = m.text or ""
    if text.startswith("."):
        parts = text.split()
        handler = COMMANDS.get(parts[0][1:].lower())
        if handler:
            return await handler(m, bot, parts[1:])
    add_msg(m.chat.id, u.id)
    await check_activity(bot, m.chat.id, u)


# ============================ ПРИЁМ ЗАЯВОК (ЛС) ============================
priv = Router()
priv.message.filter(F.chat.type == "private")

HELP_PRIV = ("Я бот-модератор.\n\n"
             "<b>Приём заявок:</b>\n"
             "/newform — создать анкету\n"
             "/forms — мои анкеты и ссылки\n"
             "/delform номер — удалить анкету\n"
             "/cancel — отмена\n\n"
             "Модерация чата работает в группе: добавьте меня админом.")


class NewForm(StatesGroup):
    intro = State()
    questions = State()
    link = State()


class Apply(StatesGroup):
    answering = State()


@priv.message(CommandStart())
async def start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    arg = command.args or ""
    if arg.startswith("apply_") and arg[6:].isdigit():
        f = q("SELECT * FROM forms WHERE id=?", int(arg[6:]))
        if not f:
            return await m.answer("Анкета не найдена.")
        f = f[0]
        if not owner_has_premium(f["owner_id"]):
            return await m.answer("Приём заявок временно недоступен.")
        qs = json.loads(f["questions"])
        await state.set_state(Apply.answering)
        await state.update_data(form_id=f["id"], answers=[])
        return await m.answer(f"{esc(f['intro'])}\n\nОтветьте на {len(qs)} вопр. Отмена — /cancel.\n\n"
                              f"<b>1/{len(qs)}.</b> {esc(qs[0])}")
    await m.answer(HELP_PRIV)


@priv.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.")


@priv.message(Command("help"))
async def help_(m: Message):
    await m.answer(HELP_PRIV)


@priv.callback_query(F.data.startswith("rep:"))
async def report_cb(c: CallbackQuery, bot: Bot):
    _, act, rid = c.data.split(":")
    r = q("SELECT * FROM reports WHERE id=?", int(rid))
    if not r:
        return await c.answer("Репорт не найден.", show_alert=True)
    r = r[0]
    if c.from_user.id not in await report_admins(bot, r["chat_id"]):
        return await c.answer("Нет доступа.", show_alert=True)
    if r["status"] != "new":
        return await c.answer("Уже обработан.", show_alert=True)
    status = {"mute": "muted", "ban": "banned", "ign": "ignored"}.get(act)
    if not status:
        return await c.answer()
    if act != "ign" and await rank_of(bot, r["chat_id"], r["target_id"]) >= 2:
        return await c.answer("Нарушитель теперь админ — применить нельзя.", show_alert=True)
    if not run("UPDATE reports SET status=? WHERE id=? AND status='new'", status, r["id"]).rowcount:
        return await c.answer("Уже обработан.", show_alert=True)   # другой админ успел раньше
    if act == "mute":
        ok = await safe(bot.restrict_chat_member(r["chat_id"], r["target_id"],
                                                 permissions=ChatPermissions(can_send_messages=False),
                                                 until_date=now() + timedelta(hours=1)))
    elif act == "ban":
        ok = await safe(bot.ban_chat_member(r["chat_id"], r["target_id"]))
    else:
        ok = True
    if not ok:   # не вышло (нет прав у бота) — возвращаем репорт в работу
        run("UPDATE reports SET status='new' WHERE id=?", r["id"])
        return await c.answer("Не удалось применить: у бота нет прав.", show_alert=True)
    who = f"@{c.from_user.username}" if c.from_user.username else c.from_user.full_name
    label = {"mute": "🔇 Мут 1ч", "ban": "🔨 Бан", "ign": "✅ Игнор"}[act]
    await safe(c.message.edit_text(c.message.html_text + f"\n\n{label} — {esc(who)}", reply_markup=None))
    told = {"mute": "к нарушителю применён мут на 1 час", "ban": "нарушитель забанен",
            "ign": "администрация не нашла нарушения"}[act]
    await safe(bot.send_message(r["reporter_id"], f"📩 Ваш репорт #{r['id']} рассмотрен: {told}."))
    if act == "mute":
        await bump(bot, r["chat_id"], r["target_id"], user_name(r["chat_id"], r["target_id"]), "mutes")
    await c.answer("Готово")


def admin_menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="🔑 Выдать токен премиума", callback_data="adm:menu")
    kb.button(text="📋 Чаты с премиумом", callback_data="adm:list")
    kb.adjust(1)
    return kb.as_markup()


def premium_list_text():
    rows = q("SELECT * FROM premium WHERE until>? ORDER BY until", iso(now()))
    if not rows:
        return "📋 Чатов с активным премиумом пока нет."
    out = [f"📋 <b>Чаты с премиумом: {len(rows)}</b>"]
    for i, r in enumerate(rows[:25], 1):
        end = datetime.fromisoformat(r["until"])
        out.append(f"{i}. <b>{esc(r['title'])}</b> (<code>{r['chat_id']}</code>)\n"
                   f"   {'♾️ навсегда' if end.year >= 9999 else 'до ' + fmt_until(end) + ' · осталось ' + str((end - now()).days) + ' дн.'} · "
                   f"владелец: {mention(r['owner_id'], r['owner_name'] or r['owner_id'])}")
    if len(rows) > 25:
        out.append(f"…и ещё {len(rows) - 25}")
    expired = q("SELECT COUNT(*) c FROM premium WHERE until<=?", iso(now()))[0]["c"]
    if expired:
        out.append(f"\nИстёкших подписок: {expired}")
    return "\n".join(out)


@priv.message(Command("admin"))
async def admin_cmd(m: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await state.clear()
    uid = m.from_user.id
    arg = (command.args or "").strip()
    if arg and not is_admin(uid):
        if locked(("adm", uid)):
            return await m.answer("Слишком много попыток. Попробуйте позже.")
        if secrets.compare_digest(arg.encode(), admin_token().encode()):
            run("INSERT OR REPLACE INTO bot_admins(user_id,name) VALUES(?,?)", uid, m.from_user.full_name)
            await notify_admin(bot, f"👤 Новый администратор бота: {mention(uid, m.from_user.full_name)} "
                                    f"(id <code>{uid}</code>)")
            return await m.answer("✅ Вы администратор бота. Панель: /admin")
        fail(("adm", uid))
        return await m.answer("Неверный токен.")
    if not is_admin(uid):
        return await m.answer("Нет доступа.")
    await m.answer("🛠 <b>Панель администратора</b>", reply_markup=admin_menu_kb())


@priv.message(Command("admintoken"))
async def admintoken_cmd(m: Message, command: CommandObject):
    if m.from_user.id != ADMIN_ID:
        return await m.answer("Нет доступа.")
    new = (command.args or "").strip().lower() == "new"
    t = reset_admin_token() if new else admin_token()
    await m.answer(f"🔐 <b>Токен администратора</b>{' (старый отключён)' if new else ''}:\n<code>{t}</code>\n\n"
                   "Новый админ вводит в личке с ботом: <code>/admin токен</code>.\n"
                   "Сменить токен: <code>/admintoken new</code>.")


@priv.message(Command("premiums"))
async def premiums_cmd(m: Message):
    if not is_admin(m.from_user.id):
        return await m.answer("Нет доступа.")
    await m.answer(premium_list_text())


@priv.callback_query(F.data.startswith("adm:"))
async def admin_cb(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа.", show_alert=True)
    parts = c.data.split(":")
    act = parts[1]
    if act == "menu":
        kb = InlineKeyboardBuilder()
        kb.button(text=f"{TRIAL_DAYS} дней (пробная)", callback_data=f"adm:key:{TRIAL_DAYS}")
        kb.button(text=f"{PAID_DAYS} дней ({PRICE_TEXT})", callback_data=f"adm:key:{PAID_DAYS}")
        kb.button(text=f"♾️ Навсегда ({PRICE_ETERNAL})", callback_data="adm:key:0")
        kb.button(text="⬅️ Назад", callback_data="adm:back")
        kb.adjust(1)
        await c.message.edit_text("Выберите срок премиума:", reply_markup=kb.as_markup())
    elif act == "back":
        await c.message.edit_text("🛠 <b>Панель администратора</b>", reply_markup=admin_menu_kb())
    elif act == "key":
        days = int(parts[2])
        if days not in (0, TRIAL_DAYS, PAID_DAYS):
            return await c.answer("Неверный срок.", show_alert=True)
        key = new_key(days, c.from_user.id)
        term = "навсегда" if days == 0 else f"на {days} дн."
        await c.message.answer(f"🔑 <b>Токен премиума {term}</b>\n<code>{key}</code>\n\n"
                               f"Покупатель (владелец чата) вводит в чате: <code>.ключ {key}</code>\n"
                               "Ключ одноразовый.")
    elif act == "list":
        await c.message.answer(premium_list_text())
    await c.answer()


@priv.message(Command("newform"))
async def newform(m: Message, state: FSMContext):
    if not owner_has_premium(m.from_user.id):
        return await m.answer("💎 Анкеты доступны с премиумом. Напишите в своём чате .подписка, затем введите ключ командой .ключ.")
    await state.set_state(NewForm.intro)
    await m.answer("Пришлите основную информацию: название, условия, что нужно знать. "
                   "Это увидит человек перед началом анкеты.")


@priv.message(NewForm.intro, F.text)
async def nf_intro(m: Message, state: FSMContext):
    await state.update_data(intro=m.text)
    await state.set_state(NewForm.questions)
    await m.answer(f"Теперь вопросы анкеты — каждый с новой строки (до {MAX_QUESTIONS}).")


@priv.message(NewForm.questions, F.text)
async def nf_questions(m: Message, state: FSMContext):
    qs = [x.strip() for x in m.text.splitlines() if x.strip()]
    if not qs or len(qs) > MAX_QUESTIONS:
        return await m.answer(f"Нужно от 1 до {MAX_QUESTIONS} вопросов, каждый с новой строки.")
    await state.update_data(questions=qs)
    await state.set_state(NewForm.link)
    await m.answer("Пришлите ссылку на чат (закрытую, с заявками на вступление) — бот отправит её "
                   "человеку после принятия анкеты, а его заявку на вход одобрит сам.\n"
                   "Если ссылка не нужна — отправьте «-».")


@priv.message(NewForm.link, F.text)
async def nf_link(m: Message, state: FSMContext, bot: Bot):
    link = m.text.strip()
    if link == "-":
        link = ""
    elif not link.startswith("http"):
        return await m.answer("Это не похоже на ссылку (должна начинаться с https://) или «-».")
    d = await state.get_data()
    await state.clear()
    cur = run("INSERT INTO forms(owner_id,intro,questions,link) VALUES(?,?,?,?)",
              m.from_user.id, d["intro"], json.dumps(d["questions"], ensure_ascii=False), link)
    me = await bot.get_me()
    await m.answer(f"✅ Анкета #{cur.lastrowid} создана.\nСсылка для кандидатов (разместите в чате/канале):\n"
                   f"https://t.me/{me.username}?start=apply_{cur.lastrowid}\n\n"
                   f"Автоприём заявок на вступление: в чате (владелец) напишите <code>.заявки {cur.lastrowid}</code>")


@priv.message(Command("forms"))
async def forms(m: Message, bot: Bot):
    rows = q("SELECT * FROM forms WHERE owner_id=?", m.from_user.id)
    if not rows:
        return await m.answer("Анкет нет. Создать: /newform")
    me = await bot.get_me()
    await m.answer("\n\n".join(
        f"#{r['id']} — {esc(r['intro'][:40])}\nhttps://t.me/{me.username}?start=apply_{r['id']}" for r in rows))


@priv.message(Command("delform"))
async def delform(m: Message, command: CommandObject):
    if not (command.args or "").isdigit():
        return await m.answer("Формат: /delform номер")
    cur = run("DELETE FROM forms WHERE id=? AND owner_id=?", int(command.args), m.from_user.id)
    await m.answer("Удалено." if cur.rowcount else "Анкета не найдена.")


@priv.message(Apply.answering, F.text)
async def answer(m: Message, state: FSMContext, bot: Bot):
    if len(m.text) > MAX_ANSWER:
        return await m.answer(f"Слишком длинно — до {MAX_ANSWER} символов. Сократите.")
    d = await state.get_data()
    f = q("SELECT * FROM forms WHERE id=?", d["form_id"])
    if not f:
        await state.clear()
        return await m.answer("Анкета больше недоступна.")
    f = f[0]
    qs = json.loads(f["questions"])
    answers = d["answers"] + [m.text]
    if len(answers) < len(qs):
        await state.update_data(answers=answers)
        return await m.answer(f"<b>{len(answers) + 1}/{len(qs)}.</b> {esc(qs[len(answers)])}")
    await state.clear()
    u = m.from_user
    join_chat = d.get("chat_id")
    cur = run("INSERT INTO apps(form_id,user_id,username,name,answers,status,chat_id) VALUES(?,?,?,?,?,'pending',?)",
              f["id"], u.id, u.username or "", u.full_name, json.dumps(answers, ensure_ascii=False), join_chat)
    aid = cur.lastrowid
    src = "\nИсточник: заявка на вступление в чат" if join_chat else ""
    body = "\n\n".join(f"<b>{esc(a)}</b>\n{esc(b)}" for a, b in zip(qs, answers))
    uname = f" (@{esc(u.username)})" if u.username else ""
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Принять", callback_data=f"app:ok:{aid}")
    kb.button(text="❌ Отклонить", callback_data=f"app:no:{aid}")
    kb.adjust(2)
    text = (f"📩 <b>Новая анкета #{aid}</b>\n"
            f"От: {mention(u.id, u.full_name)}{uname}{src}\n\n{body}")
    app = q("SELECT * FROM apps WHERE id=?", aid)[0]
    sent = 0
    for admin_id in app_recipients(app, f):   # владелец анкеты + ранг 3+ в чате
        try:
            msg = await bot.send_message(admin_id, text, reply_markup=kb.as_markup())
        except TelegramAPIError:
            continue   # человек не запускал бота или заблокировал его
        run("INSERT INTO app_messages(app_id,admin_id,chat_id,message_id) VALUES(?,?,?,?)",
            aid, admin_id, msg.chat.id, msg.message_id)
        sent += 1
    if not sent:
        run("DELETE FROM apps WHERE id=?", aid)   # некому показать — не оставляем «висящую» заявку
        return await m.answer("Не удалось отправить анкету администраторам. Попробуйте позже.")
    await m.answer("Анкета отправлена. Ожидайте решения.")


@priv.message(Apply.answering)
async def answer_nontext(m: Message):
    await m.answer("Отправьте ответ текстом.")


@priv.callback_query(F.data.startswith("app:"))
async def decide(c: CallbackQuery, bot: Bot):
    _, act, aid = c.data.split(":")
    a = q("SELECT * FROM apps WHERE id=?", int(aid))
    if not a:
        return await c.answer("Заявка не найдена.", show_alert=True)
    a = a[0]
    f = q("SELECT * FROM forms WHERE id=?", a["form_id"])
    if not f or not await can_decide(bot, a, f[0], c.from_user.id):
        return await c.answer("Нет доступа: решать могут владелец анкеты и ранг 3+.", show_alert=True)
    if a["status"] != "pending":
        return await c.answer("Уже обработана.", show_alert=True)
    ok = act == "ok"
    # атомарно занимаем заявку: если другой админ успел раньше, rowcount будет 0
    if not run("UPDATE apps SET status=? WHERE id=? AND status='pending'",
               "accepted" if ok else "rejected", a["id"]).rowcount:
        return await c.answer("Уже обработана.", show_alert=True)
    note = ""
    uid, link = a["user_id"], f[0]["link"]
    chats = [x["chat_id"] for x in q("SELECT chat_id FROM chat_forms WHERE form_id=?", a["form_id"])
             if is_premium(x["chat_id"])]
    if ok:
        added = False
        for cid in chats:   # если заявка на вход уже подана — одобряем сразу
            added = await safe(bot.approve_chat_join_request(cid, uid)) or added
        text = "🎉 Ваша анкета принята!"
        if added:
            text += " Заявка на вступление одобрена — вы добавлены в чат."
        elif chats:
            text += " Перейдите по ссылке и подайте заявку на вступление — бот одобрит её автоматически."
        if link:
            text += f"\nСсылка на чат:\n{link}"
    else:
        for cid in chats:
            await safe(bot.decline_chat_join_request(cid, uid))
        text = "К сожалению, ваша анкета отклонена."
    if not await safe(bot.send_message(uid, text)):
        note += "\n(не удалось написать кандидату)"
    await safe(c.message.edit_text(
        c.message.html_text + ("\n\n✅ <b>Принято</b>" if ok else "\n\n❌ <b>Отклонено</b>") + note,
        reply_markup=None))
    # у остальных админов убираем кнопки и пишем, кто и что решил
    who = f"@{c.from_user.username}" if c.from_user.username else c.from_user.full_name
    summary = f"Анкета #{a['id']} обработана админом {esc(who)} ({'Принято' if ok else 'Отклонено'})"
    for r in q("SELECT * FROM app_messages WHERE app_id=?", a["id"]):
        if r["chat_id"] == c.message.chat.id and r["message_id"] == c.message.message_id:
            continue   # своё сообщение уже обновлено выше
        await safe(bot.edit_message_text(summary, chat_id=r["chat_id"], message_id=r["message_id"],
                                         reply_markup=None))
    run("DELETE FROM app_messages WHERE app_id=?", a["id"])
    await c.answer("Готово")


# ============================ ЗАПУСК ============================
async def main():
    if not TOKEN or TOKEN.startswith("ВСТАВЬТЕ"):
        raise SystemExit("Вставьте токен в bot.py (строка TOKEN = ...) или задайте переменную BOT_TOKEN")
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=STORAGE)
    dp.include_routers(priv, group)
    reminders = asyncio.create_task(reminder_loop(bot))   # напоминания об окончании премиума
    silence = asyncio.create_task(mute_loop(bot))   # снятие тихого режима, чистка кэшей
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
