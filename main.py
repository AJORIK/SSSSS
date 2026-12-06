import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import random
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Message, WebAppInfo)
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import delete, func, inspect, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from db import (Base, Banner, Click, CodeClaim, StreamCode, Contest, ContestEntry, KickAuth, Order, Project, Promo, Session, Setting, ShopItem, Task, Tx, User, UserTask, engine)
from seed import seed

log = logging.getLogger("app")
logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = (os.getenv("WEBAPP_URL") or (f"https://{os.environ['RAILWAY_PUBLIC_DOMAIN']}" if os.getenv("RAILWAY_PUBLIC_DOMAIN") else "")).rstrip("/")
ADMIN_NAMES = {x.strip().lstrip("@").lower() for x in os.getenv("ADMIN_USERNAMES", "luckybarber,suerde").split(",") if x.strip()}
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
LINK_DELAY = 8  # секунд между открытием ссылки и проверкой (защита от накрутки)
KICK_ID = os.getenv("KICK_CLIENT_ID", "")
KICK_SECRET = os.getenv("KICK_CLIENT_SECRET", "")
KICK_REDIRECT = os.getenv("KICK_REDIRECT_URI") or (f"{WEBAPP_URL}/auth/kick/callback" if WEBAPP_URL else "")
KICK_CHANNEL = os.getenv("KICK_CHANNEL_URL", "https://kick.com/fartbarber")
KICK_UA = os.getenv("KICK_USER_AGENT") or "Mozilla/5.0 (compatible; FartovyFarmBot/1.0)"
VERSION = "2026-12-06-v5 (ежедневные и стрим-задания, топ партнёры)"
KICK_SLUG = KICK_CHANNEL.rstrip("/").split("/")[-1]
COOP_LINK = os.getenv("COOP_LINK", "https://t.me/luckybarber")
DAY_OFFSET = int(os.getenv("DAY_OFFSET_HOURS", "3"))  # ежедневные задания обновляются в 00:00 по этому смещению от UTC (3 = Москва)
DEFAULTS = {"ref_reward": "50", "ref_daily_cap": "20", "ref_need_kick": "0", "require_kick": "0",
            "lb_prizes": "1 место — 300$\n2 место — 150$\n3 место — 50$", "coop_link": COOP_LINK,
            "watch_need_kick": "0", "live_mode": "auto", "gate_kick": "1", "gate_tg": "1",
            "gate_chats": ",".join("@" + x.strip().lstrip("@") for x in (os.getenv("CHANNEL_USERNAME", ""), os.getenv("CHAT_USERNAME", "")) if x.strip())}

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
BOT_USERNAME = ""


# ---------- helpers ----------
def is_admin(u: User) -> bool:
    return bool(u.is_admin) or u.id in ADMIN_IDS


def display(u: User) -> str:
    return f"@{u.username}" if u.username else (u.first_name or str(u.id))


async def get_setting(s, key, default):
    r = await s.get(Setting, key)
    return r.value if r else default


async def set_setting(s, key, value):
    r = await s.get(Setting, key)
    if r:
        r.value = value
    else:
        s.add(Setting(key=key, value=value))


async def touch_user(s, tid, username, first_name) -> User:
    u = await s.get(User, tid)
    if not u:
        u = User(id=tid, balance=0, ref_paid=False, is_admin=False, captcha_ok=True, banned=False)
        s.add(u)
    u.username, u.first_name = username, first_name
    if username and username.lower() in ADMIN_NAMES:
        u.is_admin = True  # username проверен подписью Telegram; дальше права держатся на ID
    await s.commit()
    return u


async def notify(chat_id, text_):
    try:
        await bot.send_message(chat_id, text_)
    except Exception as e:  # пользователь мог заблокировать бота
        log.warning("notify %s failed: %s", chat_id, e)


async def admin_ids(s):
    return set(ADMIN_IDS) | set((await s.execute(select(User.id).where(User.is_admin.is_(True)))).scalars())


async def notify_admins(s, text_):
    for i in await admin_ids(s):
        await notify(i, text_)


async def pay(s, uid, amount, reason):
    u = await s.get(User, uid, with_for_update=True)
    u.balance += amount
    s.add(Tx(user_id=uid, amount=amount, reason=reason[:300]))


async def finish_task(s, user: User, task: Task, ut: UserTask):
    """Начисляет награду; рефереру платим один раз — после первого выполненного задания друга."""
    notes = []
    ut.status = "done"
    await pay(s, user.id, task.reward, f"Задание: {task.title}")
    notes += await try_pay_ref(s, user)
    return notes


async def cfg(s, key):
    return await get_setting(s, key, DEFAULTS[key])


async def try_pay_ref(s, user: User):
    """Платит рефереру, когда друг прошёл капчу, выполнил первое задание (и подключил Kick, если включено)."""
    if not user.referrer_id or user.ref_paid or not user.captcha_ok or user.banned:
        return []
    done = (await s.execute(select(func.count()).select_from(UserTask).where(UserTask.user_id == user.id, UserTask.status == "done"))).scalar()
    if not done:
        return []
    if await cfg(s, "ref_need_kick") == "1" and not user.kick_id:
        return []
    ref = await s.get(User, user.referrer_id)
    if not ref or ref.banned or ref.referrer_id == user.id:
        return []
    if not (await gate_status(s, user))["ok"]:
        return []
    cap = int(await cfg(s, "ref_daily_cap") or 0)
    if cap > 0:
        paid_today = (await s.execute(select(func.count()).select_from(User).where(
            User.referrer_id == ref.id, User.ref_paid.is_(True), User.ref_paid_at >= datetime.utcnow() - timedelta(days=1)))).scalar()
        if paid_today >= cap:
            return []
    reward = int(await cfg(s, "ref_reward"))
    user.ref_paid, user.ref_paid_at = True, datetime.utcnow()
    if reward > 0:
        await pay(s, ref.id, reward, f"Приглашён друг: {display(user)}")
        return [(ref.id, f"🎉 Ваш друг {display(user)} прошёл проверку и выполнил задание. Вам +{reward} монет!")]
    return []


async def is_member(chat_id: str, uid: int) -> bool:
    try:
        cid = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
        m = await bot.get_chat_member(cid, uid)
        return m.status in ("member", "administrator", "creator")
    except Exception as e:
        log.warning("get_chat_member failed: %s", e)
        return False


def verify_init_data(init_data: str) -> dict:
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    recv = pairs.pop("hash", None)
    if not recv:
        raise HTTPException(401, "Нет подписи Telegram")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, recv):
        raise HTTPException(401, "Неверная подпись")
    if time.time() - int(pairs.get("auth_date", "0")) > 86400:
        raise HTTPException(401, "Сессия устарела, откройте приложение заново")
    return json.loads(pairs["user"])


async def get_session():
    async with Session() as s:
        yield s


async def current_user(authorization: str = Header(""), s: AsyncSession = Depends(get_session)) -> User:
    if not authorization.startswith("tma "):
        raise HTTPException(401, "Откройте приложение через Telegram")
    d = verify_init_data(authorization[4:])
    user = await touch_user(s, d["id"], d.get("username"), d.get("first_name"))
    if user.banned:
        raise HTTPException(403, "Аккаунт заблокирован")
    return user


async def admin_user(user: User = Depends(current_user)) -> User:
    if not is_admin(user):
        raise HTTPException(403, "Нет доступа")
    return user


async def migrate(conn):
    """Добавляет новые колонки в уже существующую базу (create_all их не добавляет)."""
    cols = {c["name"] for c in await conn.run_sync(lambda c: inspect(c).get_columns("users"))}
    if "kick_id" not in cols:
        await conn.execute(text("ALTER TABLE users ADD COLUMN kick_id BIGINT"))
        await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_users_kick_id ON users (kick_id)"))
    if "kick_name" not in cols:
        await conn.execute(text("ALTER TABLE users ADD COLUMN kick_name VARCHAR(100)"))
    if "captcha_ok" not in cols:
        await conn.execute(text("ALTER TABLE users ADD COLUMN captcha_ok BOOLEAN DEFAULT TRUE"))
    if "banned" not in cols:
        await conn.execute(text("ALTER TABLE users ADD COLUMN banned BOOLEAN DEFAULT FALSE"))
    if "ref_paid_at" not in cols:
        await conn.execute(text("ALTER TABLE users ADD COLUMN ref_paid_at TIMESTAMP"))
    scols = {c["name"] for c in await conn.run_sync(lambda c: inspect(c).get_columns("shop_items"))}
    if "alert" not in scols:
        await conn.execute(text("ALTER TABLE shop_items ADD COLUMN alert BOOLEAN DEFAULT FALSE"))
    if "instruction" not in scols:
        await conn.execute(text("ALTER TABLE shop_items ADD COLUMN instruction TEXT DEFAULT ''"))
    for table, adds in (("tasks", {"period": "VARCHAR(10) DEFAULT 'once'", "ends_at": "TIMESTAMP"}),
                        ("user_tasks", {"day": "VARCHAR(10)"}),
                        ("projects", {"is_top": "BOOLEAN DEFAULT FALSE", "support": "VARCHAR(200) DEFAULT ''"})):
        have = {c["name"] for c in await conn.run_sync(lambda c, t=table: inspect(c).get_columns(t))}
        for col, ddl in adds.items():
            if col not in have:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))


async def ensure_kick_task(s):
    if not (await s.execute(select(func.count()).select_from(Task).where(Task.kind == "kick"))).scalar():
        s.add(Task(ico="🟢", title="Войти через Kick", reward=100, kind="kick", sort=0,
                   descr="Подключите аккаунт Kick: это защита от мультиаккаунтов и доступ к бонусам со стримов."))
        await s.commit()


async def ensure_overlay_key(s):
    if not await get_setting(s, "overlay_key", ""):
        await set_setting(s, "overlay_key", secrets.token_urlsafe(16))
        await s.commit()


async def make_kick_url(s, tg_id: int) -> str:
    if not (KICK_ID and KICK_SECRET and KICK_REDIRECT):
        raise HTTPException(503, "Вход через Kick не настроен")
    await s.execute(delete(KickAuth).where(KickAuth.created < datetime.utcnow() - timedelta(minutes=15)))
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    s.add(KickAuth(state=state, tg_id=tg_id, verifier=verifier))
    await s.commit()
    q = urlencode({"client_id": KICK_ID, "response_type": "code", "redirect_uri": KICK_REDIRECT, "scope": "user:read",
                   "code_challenge": challenge, "code_challenge_method": "S256", "state": state})
    return f"https://id.kick.com/oauth/authorize?{q}"


def result_page(title: str, text_: str, ok: bool = True) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        "<body style='font-family:system-ui;background:#0b0614;color:#fff;display:grid;place-items:center;min-height:100vh;margin:0;text-align:center;padding:20px'>"
        f"<div><div style='font-size:56px'>{'✅' if ok else '⚠️'}</div><h2>{html.escape(title)}</h2><p style='color:#b9a8dc'>{html.escape(text_)}</p></div>")


# ---------- serializers ----------
def j_project(p):
    return {"id": p.id, "ico": p.ico, "name": p.name, "cat": p.cat, "desc": p.descr, "url": p.url, "top": bool(p.is_top), "support": p.support or "",
            "promos": [{"c": x.code, "d": x.descr, "e": x.expires} for x in p.promos]}


def j_task(t, status=None, admin=False):
    d = {"id": t.id, "ico": t.ico, "t": t.title, "d": t.descr, "r": t.reward, "u": t.url, "kind": t.kind, "status": status, "period": t.period or "once",
         "left": (max(0, int((t.ends_at - datetime.utcnow()).total_seconds())) if t.ends_at else 0)}
    if admin:
        d["chat_id"] = t.chat_id
    return d


def j_shop(i, admin=False):
    d = {"id": i.id, "ico": i.ico, "n": i.name, "d": i.descr, "p": i.price, "s": i.stock, "alert": bool(i.alert)}
    if admin:
        d["instruction"] = i.instruction
    return d


async def all_projects(s):
    return (await s.execute(select(Project).options(selectinload(Project.promos)).order_by(Project.sort, Project.id))).scalars().all()


# ---------- app ----------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global BOT_USERNAME
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
        await migrate(c)
    async with Session() as s:
        await seed(s)
        await ensure_kick_task(s)
        await ensure_overlay_key(s)
        await ensure_default_tasks(s)
    BOT_USERNAME = (await bot.get_me()).username
    await bot.delete_webhook(drop_pending_updates=True)
    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=WEBAPP_URL)))
        except Exception as e:
            log.warning("menu button: %s", e)
    try:
        await bot.set_my_commands([BotCommand(command="start", description="Открыть приложение"),
                                   BotCommand(command="stream", description="Смотреть стрим на Kick"),
                                   BotCommand(command="kick", description="Привязать аккаунт Kick"),
                                   BotCommand(command="code", description="Ввести кодовое слово со стрима"),
                                   BotCommand(command="coop", description="Сотрудничество")])
    except Exception as e:
        log.warning("set_my_commands: %s", e)
    poll = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    worker = asyncio.create_task(contest_worker())
    livew = asyncio.create_task(live_worker())
    yield
    poll.cancel()
    worker.cancel()
    livew.cancel()
    await bot.session.close()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def index():
    return FileResponse(Path(__file__).parent / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/health")
async def health():
    return {"ok": True, "version": VERSION}


@app.get("/api/bootstrap")
async def bootstrap(user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    uts = {ut.task_id: ut for ut in (await s.execute(select(UserTask).where(UserTask.user_id == user.id))).scalars()}
    tasks = (await s.execute(select(Task).order_by(Task.sort, Task.id))).scalars().all()
    shop = (await s.execute(select(ShopItem).order_by(ShopItem.id))).scalars().all()
    hist = (await s.execute(select(Tx).where(Tx.user_id == user.id).order_by(Tx.id.desc()).limit(20))).scalars().all()
    invited = (await s.execute(select(func.count()).select_from(User).where(User.referrer_id == user.id))).scalar()
    contests = await contests_for(s, user)
    live = await live_state(s)
    code = await code_for(s, user)
    gate = await gate_status(s, user)
    news = await news_for(s, user, contests, live, code, gate)
    stats = await public_stats(s)
    return {
        "user": {"id": user.id, "balance": user.balance, "invited": invited,
                 "ref_link": f"https://t.me/{BOT_USERNAME}?start=ref_{user.id}", "kick": user.kick_name},
        "admin": is_admin(user),
        "kick_channel": KICK_CHANNEL,
        "require_kick": await get_setting(s, "require_kick", "0") == "1",
        "ref_reward": int(await get_setting(s, "ref_reward", "50")),
        "projects": [j_project(p) for p in await all_projects(s)],
        "tasks": [j_task(t, task_status(t, uts.get(t.id))) for t in tasks if task_visible(t, live)],
        "shop": [j_shop(i) for i in shop],
        "history": [{"a": h.amount, "w": h.reason, "d": h.created.strftime("%d.%m.%Y")} for h in hist],
        "contests": contests,
        "captcha_ok": bool(user.captcha_ok),
        "version": VERSION,
        "live": live,
        "code": code,
        "top": await leaderboard(s, user.id),
        "coop": (await cfg(s, "coop_link")).strip(),
        "ref_need_kick": await cfg(s, "ref_need_kick") == "1",
        "gate": gate,
        "news": news,
        "stats": stats,
        "daily_reset": secs_to_reset(),
    }


@app.post("/api/projects/{pid}/click")
async def project_click(pid: int, user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    if not await s.get(Project, pid):
        raise HTTPException(404, "Проект не найден")
    s.add(Click(user_id=user.id, project_id=pid))
    await s.commit()
    return {"ok": True}


@app.post("/api/tasks/{tid}/start")
async def task_start(tid: int, user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    task = await s.get(Task, tid)
    if not task:
        raise HTTPException(404, "Задание не найдено")
    if not task_visible(task, await live_state(s)):
        raise HTTPException(400, "Задание сейчас недоступно")
    if task.kind in ("link", "manual", "bonus"):
        await require_gate(s, user)
    periodic = (task.period or "once") in ("daily", "stream")
    today = day_key() if periodic else None
    ut = (await s.execute(select(UserTask).where(UserTask.user_id == user.id, UserTask.task_id == tid))).scalar_one_or_none()
    if not ut:
        s.add(UserTask(user_id=user.id, task_id=tid, status="started", started_at=datetime.utcnow(), day=today))
    elif periodic and ut.day != today:
        ut.status, ut.started_at, ut.day = "started", datetime.utcnow(), today  # новый день — задание доступно снова
    await s.commit()
    return {"ok": True}


@app.post("/api/tasks/{tid}/complete")
async def task_complete(tid: int, user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    task = await s.get(Task, tid)
    if not task:
        raise HTTPException(404, "Задание не найдено")
    if not task_visible(task, await live_state(s)):
        raise HTTPException(400, "Задание сейчас недоступно")
    if task.kind in ("link", "manual", "bonus"):
        await require_gate(s, user)
    periodic = (task.period or "once") in ("daily", "stream")
    today = day_key() if periodic else None
    ut = (await s.execute(select(UserTask).where(UserTask.user_id == user.id, UserTask.task_id == tid).with_for_update())).scalar_one_or_none()
    if task.kind in ("kick", "bonus"):  # без «открытия»: засчитываются сразу
        if not ut:
            ut = UserTask(user_id=user.id, task_id=tid, status="started", day=today)
            s.add(ut)
            await s.flush()
        elif periodic and ut.day != today:
            ut.status, ut.started_at, ut.day = "started", datetime.utcnow(), today
    if not ut or (periodic and ut.day != today):
        raise HTTPException(400, "Сначала откройте задание")
    if ut.status == "done":
        raise HTTPException(400, "Уже выполнено" + (" сегодня" if periodic else ""))
    if ut.status == "pending":
        raise HTTPException(400, "Заявка уже на проверке")
    if task.kind == "sub":
        if not task.chat_id:
            raise HTTPException(400, "Проверка подписки не настроена")
        if not await is_member(task.chat_id, user.id):
            raise HTTPException(400, "Подписка не найдена — подпишитесь и нажмите ещё раз")
    elif task.kind == "kick":
        if not user.kick_id:
            raise HTTPException(400, "Сначала подключите Kick в профиле")
    elif task.kind == "bonus":
        pass
    elif task.kind == "link":
        wait = LINK_DELAY - (datetime.utcnow() - ut.started_at).total_seconds()
        if wait > 0:
            raise HTTPException(400, f"Подождите ещё {int(wait) + 1} сек")
    else:  # manual
        ut.status = "pending"
        await s.commit()
        await notify_admins(s, f"📝 Новая заявка: {display(user)} — «{task.title}». Подтвердите в админ-панели.")
        return {"message": "Заявка отправлена на проверку"}
    notes = await finish_task(s, user, task, ut)
    await s.commit()
    for n in notes:
        await notify(*n)
    return {"message": f"+{task.reward} монет"}


@app.post("/api/shop/{iid}/buy")
async def shop_buy(iid: int, user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    await require_gate(s, user)
    item = await s.get(ShopItem, iid, with_for_update=True)
    if not item:
        raise HTTPException(404, "Товар не найден")
    u = await s.get(User, user.id, with_for_update=True)
    if await get_setting(s, "require_kick", "0") == "1" and not u.kick_id:
        raise HTTPException(400, "Для покупок подключите Kick в профиле")
    if item.stock < 1:
        raise HTTPException(400, "Товар закончился")
    if u.balance < item.price:
        raise HTTPException(400, "Недостаточно монет")
    u.balance -= item.price
    item.stock -= 1
    o = Order(user_id=u.id, item_id=item.id, item_name=item.name, price=item.price)
    s.add(o)
    s.add(Tx(user_id=u.id, amount=-item.price, reason=f"Покупка: {item.name}"))
    await s.commit()
    await notify_admins(s, f"🛍 Новый заказ #{o.id}: {item.name} ({item.price} монет) от {display(u)} (id {u.id})")
    if item.alert:
        overlay_push({"type": "order", "order": order_json(o, u, item)})
        await notify(u.id, f"📺 Ваша покупка «{item.name}» появится в эфире! Смотрите на Kick: {KICK_CHANNEL}")
        return {"message": "Заказ оформлен! Покупка появится на стриме — следите за эфиром."}
    return {"message": "Заказ оформлен! Мы свяжемся с вами в Telegram."}


# ---------- overlay for OBS ----------
OVERLAY_CLIENTS: set = set()


def overlay_push(event: dict):
    for q in list(OVERLAY_CLIENTS):
        q.put_nowait(event)


def order_json(o, u, i):
    return {"id": o.id, "user": u.kick_name or display(u), "item": o.item_name, "ico": i.ico, "instruction": i.instruction}


async def pending_orders():
    async with Session() as s:
        rows = (await s.execute(select(Order, User, ShopItem).join(User, User.id == Order.user_id)
                                .join(ShopItem, ShopItem.id == Order.item_id)
                                .where(Order.status == "new", ShopItem.alert.is_(True)).order_by(Order.id).limit(30))).all()
    return [order_json(o, u, i) for o, u, i in rows]


@app.get("/overlay")
async def overlay_page():
    return FileResponse(Path(__file__).parent / "overlay.html", headers={"Cache-Control": "no-store"})


@app.get("/overlay/events")
async def overlay_events(key: str = ""):
    async with Session() as s:
        if not key or key != await get_setting(s, "overlay_key", ""):
            raise HTTPException(403, "bad key")
    q: asyncio.Queue = asyncio.Queue()
    OVERLAY_CLIENTS.add(q)

    async def gen():
        try:
            yield "retry: 3000\n\n"
            yield f"data: {json.dumps({'type': 'queue', 'orders': await pending_orders(), 'contests': await overlay_contests(), 'codes': await overlay_codes()}, ensure_ascii=False)}\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), 20)
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            OVERLAY_CLIENTS.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------- contests ----------
def left_sec(c) -> int:
    return max(0, int((c.ends_at - datetime.utcnow()).total_seconds()))


def pname(u: User) -> str:
    return u.kick_name or display(u)


async def _counts(s, ids):
    if not ids:
        return {}
    return dict((await s.execute(select(ContestEntry.contest_id, func.count())
                                 .where(ContestEntry.contest_id.in_(ids)).group_by(ContestEntry.contest_id))).all())


async def contests_for(s, user: User):
    cs = (await s.execute(select(Contest).order_by(Contest.status.asc(), Contest.id.desc()).limit(15))).scalars().all()
    ids = [c.id for c in cs]
    if not ids:
        return []
    counts = await _counts(s, ids)
    joined = set((await s.execute(select(ContestEntry.contest_id).where(ContestEntry.user_id == user.id, ContestEntry.contest_id.in_(ids)))).scalars())
    wins = (await s.execute(select(ContestEntry.contest_id, User).join(User, User.id == ContestEntry.user_id)
                            .where(ContestEntry.won.is_(True), ContestEntry.contest_id.in_(ids)))).all()
    names, mine = {}, set()
    for cid, u in wins:
        names.setdefault(cid, []).append(pname(u))
        if u.id == user.id:
            mine.add(cid)
    return [{"id": c.id, "ico": c.ico, "title": c.title, "d": c.descr, "prize": c.prize, "coins": c.coins, "win": c.winners,
             "status": c.status, "left": left_sec(c) if c.status == "active" else 0, "count": counts.get(c.id, 0),
             "joined": c.id in joined, "won": c.id in mine, "winners": names.get(c.id, []),
             "need_kick": c.need_kick, "need_sub": bool(c.chat_id)} for c in cs]


async def admin_contests(s):
    cs = (await s.execute(select(Contest).order_by(Contest.id.desc()).limit(30))).scalars().all()
    counts = await _counts(s, [c.id for c in cs])
    return [{"id": c.id, "ico": c.ico, "title": c.title, "descr": c.descr, "prize": c.prize, "coins": c.coins, "winners": c.winners,
             "status": c.status, "left": left_sec(c) if c.status == "active" else 0, "count": counts.get(c.id, 0),
             "need_kick": c.need_kick, "chat_id": c.chat_id} for c in cs]


def overlay_contest_json(c, n):
    return {"id": c.id, "title": c.title, "prize": c.prize, "coins": c.coins, "win": c.winners, "left": left_sec(c), "count": n}


async def overlay_contests():
    async with Session() as s:
        cs = (await s.execute(select(Contest).where(Contest.status == "active", Contest.ends_at > datetime.utcnow()))).scalars().all()
        counts = await _counts(s, [c.id for c in cs])
    return [overlay_contest_json(c, counts.get(c.id, 0)) for c in cs]


async def draw_contest(cid: int):
    """Завершает конкурс и случайно выбирает победителей. Возвращает имена победителей или None."""
    async with Session() as s:
        c = await s.get(Contest, cid, with_for_update=True)
        if not c or c.status != "active":
            return None
        entries = (await s.execute(select(ContestEntry).where(ContestEntry.contest_id == cid))).scalars().all()
        picked = random.SystemRandom().sample(entries, min(c.winners, len(entries))) if entries else []
        users = []
        for e in picked:
            e.won = True
            u = await s.get(User, e.user_id)
            users.append(u)
            if c.coins > 0:
                await pay(s, u.id, c.coins, f"Конкурс: {c.title}")
        c.status = "ended"
        await s.commit()
        admins, title, prize, coins, total = await admin_ids(s), c.title, c.prize, c.coins, len(entries)
    names = [pname(u) for u in users]
    for u in users:
        await notify(u.id, f"🎉 Вы победили в конкурсе «{title}»! Приз: {prize}" + (f" + {coins} монет (уже на балансе)" if coins else "") + ". Администратор свяжется с вами в Telegram.")
    if users:
        lines = "\n".join(f"• {pname(u)} — id {u.id}" + (f", @{u.username}" if u.username else "") for u in users)
        report = f"🏁 Конкурс «{title}» завершён. Участников: {total}.\nПобедители ({prize} каждому" + (f", + {coins} монет начислены" if coins else "") + f"):\n{lines}\n\nСвяжитесь с победителями и выдайте призы."
    else:
        report = f"🏁 Конкурс «{title}» завершён, но участников не было."
    for a in admins:
        await notify(a, report)
    overlay_push({"type": "contest_off", "id": cid})
    overlay_push({"type": "winners", "title": title, "prize": prize, "coins": coins, "names": names})
    return names


async def contest_worker():
    """Раз в 15 секунд завершает конкурсы, у которых вышло время."""
    while True:
        try:
            async with Session() as s:
                ids = (await s.execute(select(Contest.id).where(Contest.status == "active", Contest.ends_at <= datetime.utcnow()))).scalars().all()
            for i in ids:
                await draw_contest(i)
        except Exception as e:
            log.warning("contest_worker: %s", e)
        await asyncio.sleep(15)


async def broadcast_contest(cid: int):
    async with Session() as s:
        c = await s.get(Contest, cid)
        ids = (await s.execute(select(User.id))).scalars().all()
    if not c:
        return
    rows = []
    if WEBAPP_URL:
        rows.append([InlineKeyboardButton(text="🎁 Участвовать", web_app=WebAppInfo(url=WEBAPP_URL))])
    rows.append([InlineKeyboardButton(text="📺 Смотреть стрим на Kick", url=KICK_CHANNEL)])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    text_ = (f"🎁 Конкурс: {c.title}\n🏆 Призы: {c.winners} × {c.prize}" + (f" + {c.coins} монет" if c.coins else "")
             + f"\n⏳ Итоги через {max(1, left_sec(c) // 60)} мин.\nУчаствуйте в приложении: «Задания» → «Конкурсы».")
    for i in ids:
        try:
            await bot.send_message(i, text_, reply_markup=kb)
        except Exception:
            pass
        await asyncio.sleep(0.06)


@app.post("/api/contests/{cid}/join")
async def contest_join(cid: int, user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    c = await s.get(Contest, cid)
    if not c or c.status != "active" or c.ends_at <= datetime.utcnow():
        raise HTTPException(400, "Конкурс уже завершён")
    await require_gate(s, user)
    if c.need_kick and not user.kick_id:
        raise HTTPException(400, "Для участия подключите Kick в профиле")
    if c.chat_id and not await is_member(c.chat_id, user.id):
        raise HTTPException(400, "Подпишитесь на канал/чат конкурса и нажмите ещё раз")
    if (await s.execute(select(ContestEntry.id).where(ContestEntry.contest_id == cid, ContestEntry.user_id == user.id))).first():
        raise HTTPException(400, "Вы уже участвуете")
    s.add(ContestEntry(contest_id=cid, user_id=user.id))
    try:
        await s.commit()
    except Exception:
        await s.rollback()
        raise HTTPException(400, "Вы уже участвуете")
    count = (await _counts(s, [cid])).get(cid, 0)
    overlay_push({"type": "contest_count", "id": cid, "count": count})
    return {"message": "Вы участвуете! Удачи 🍀", "count": count}


# ---------- Kick login ----------
@app.post("/api/kick/start")
async def kick_start(user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    if user.kick_id:
        raise HTTPException(400, "Kick уже подключён")
    return {"url": await make_kick_url(s, user.id)}


@app.get("/auth/kick/callback")
async def kick_callback(code: str = "", state: str = "", error: str = "", s: AsyncSession = Depends(get_session)):
    ka = await s.get(KickAuth, state) if state else None
    if ka:
        await s.delete(ka)  # состояние одноразовое
        await s.commit()
    if error or not code or not ka or ka.created < datetime.utcnow() - timedelta(minutes=10):
        return result_page("Не удалось войти", "Ссылка устарела или вход отменён. Вернитесь в Telegram и попробуйте снова.", False)
    try:
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": KICK_UA}) as c:
            r = await c.post("https://id.kick.com/oauth/token", data={
                "grant_type": "authorization_code", "client_id": KICK_ID, "client_secret": KICK_SECRET,
                "code": code, "redirect_uri": KICK_REDIRECT, "code_verifier": ka.verifier})
            r.raise_for_status()
            token = r.json()["access_token"]
            r = await c.get("https://api.kick.com/public/v1/users", headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            data = r.json()
        data = data.get("data", data)
        if isinstance(data, list):
            data = data[0]
        kid, kname = int(data["user_id"]), str(data.get("name") or data["user_id"])
    except Exception as e:
        log.warning("kick oauth failed: %s", e)
        return result_page("Kick не ответил", "Не удалось получить профиль Kick. Попробуйте позже.", False)
    user = await s.get(User, ka.tg_id)
    if not user:
        return result_page("Не удалось войти", "Пользователь не найден. Откройте бота и нажмите /start.", False)
    other = (await s.execute(select(User).where(User.kick_id == kid, User.id != ka.tg_id))).scalar_one_or_none()
    if other:
        return result_page("Этот Kick уже подключён", "Аккаунт Kick привязан к другому пользователю Telegram.", False)
    if user.kick_id and user.kick_id != kid:
        return result_page("Уже подключён другой Kick", "Смена аккаунта доступна через администратора.", False)
    user.kick_id, user.kick_name = kid, kname
    try:
        await s.commit()
    except Exception:
        await s.rollback()
        return result_page("Не удалось привязать", "Этот Kick уже используется.", False)
    notes = await try_pay_ref(s, user)
    await s.commit()
    for n in notes:
        await notify(*n)
    await notify(user.id, f"✅ Kick подключён: {kname}")
    return result_page("Kick подключён", f"Аккаунт {kname} привязан. Вернитесь в Telegram.")


# ---------- admin ----------
class ProjectIn(BaseModel):
    ico: str = "🎁"
    name: str
    cat: str = "Прочее"
    desc: str = ""
    url: str = ""
    top: bool = False
    support: str = ""
    promos: list[dict] = []


class TaskIn(BaseModel):
    ico: str = "✅"
    t: str
    d: str = ""
    r: int = 50
    u: str = ""
    kind: str = "link"
    chat_id: str = ""
    period: str = "once"
    minutes: int = 0


class ShopIn(BaseModel):
    ico: str = "🎁"
    n: str
    d: str = ""
    p: int = 100
    s: int = 1
    alert: bool = False
    instruction: str = ""


class SettingsIn(BaseModel):
    values: dict


class StatusIn(BaseModel):
    status: str


class BalanceIn(BaseModel):
    amount: int
    reason: str = "Корректировка админом"


def apply_project(p, b: ProjectIn):
    p.ico, p.name, p.cat, p.descr, p.url = b.ico, b.name, b.cat, b.desc, b.url
    p.is_top, p.support = b.top, b.support[:190]
    p.promos = [Promo(code=str(x.get("c", "—")), descr=str(x.get("d", "")), expires=str(x.get("e", ""))) for x in b.promos]


def apply_task(t, b: TaskIn):
    if b.kind not in ("link", "sub", "manual", "kick", "bonus"):
        raise HTTPException(400, "Неверный тип задания")
    if b.period not in ("once", "daily", "stream"):
        raise HTTPException(400, "Неверная периодичность")
    t.ico, t.title, t.descr, t.reward, t.url, t.kind, t.chat_id = b.ico, b.t, b.d, b.r, b.u, b.kind, b.chat_id.strip()
    t.period = b.period
    if b.minutes > 0:
        t.ends_at = datetime.utcnow() + timedelta(minutes=b.minutes)
    elif b.period != "stream":
        t.ends_at = None


def apply_shop(i, b: ShopIn):
    i.ico, i.name, i.descr, i.price, i.stock = b.ico, b.n, b.d, max(0, b.p), max(0, b.s)
    i.alert, i.instruction = b.alert, b.instruction


@app.get("/api/admin/data")
async def admin_data(_: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    tasks = (await s.execute(select(Task).order_by(Task.sort, Task.id))).scalars().all()
    shop = (await s.execute(select(ShopItem).order_by(ShopItem.id))).scalars().all()
    claims = (await s.execute(select(UserTask, User, Task).join(User, User.id == UserTask.user_id)
                              .join(Task, Task.id == UserTask.task_id).where(UserTask.status == "pending").order_by(UserTask.id))).all()
    orders = (await s.execute(select(Order, User).join(User, User.id == Order.user_id).order_by(Order.id.desc()).limit(50))).all()
    return {
        "projects": [j_project(p) for p in await all_projects(s)],
        "tasks": [j_task(t, admin=True) for t in tasks],
        "shop": [j_shop(i, admin=True) for i in shop],
        "claims": [{"id": ut.id, "user": display(u), "title": t.title} for ut, u, t in claims],
        "orders": [{"id": o.id, "user": display(u), "uid": u.id, "item": o.item_name, "price": o.price, "status": o.status, "kick": u.kick_name} for o, u in orders],
        "overlay_url": f"{WEBAPP_URL}/overlay?key={await get_setting(s, 'overlay_key', '')}",
        "require_kick": await get_setting(s, "require_kick", "0") == "1",
        "ref_reward": int(await get_setting(s, "ref_reward", "50")),
        "contests": await admin_contests(s),
        "codes": await admin_codes(s),
        "banners": await admin_banners(s),
        "settings": {k: await cfg(s, k) for k in DEFAULTS},
    }


@app.post("/api/admin/projects")
async def project_add(b: ProjectIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    p = Project(sort=int(time.time()))
    apply_project(p, b)
    s.add(p)
    await s.commit()
    return {"id": p.id}


@app.put("/api/admin/projects/{pid}")
async def project_edit(pid: int, b: ProjectIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    p = await s.get(Project, pid, options=[selectinload(Project.promos)])
    if not p:
        raise HTTPException(404)
    apply_project(p, b)
    await s.commit()
    return {"ok": True}


@app.delete("/api/admin/projects/{pid}")
async def project_del(pid: int, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    p = await s.get(Project, pid, options=[selectinload(Project.promos)])
    if p:
        await s.delete(p)
        await s.commit()
    return {"ok": True}


@app.post("/api/admin/tasks")
async def task_add(b: TaskIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    t = Task(sort=int(time.time()))
    apply_task(t, b)
    s.add(t)
    await s.commit()
    return {"id": t.id}


@app.put("/api/admin/tasks/{tid}")
async def task_edit(tid: int, b: TaskIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    t = await s.get(Task, tid)
    if not t:
        raise HTTPException(404)
    apply_task(t, b)
    await s.commit()
    return {"ok": True}


@app.delete("/api/admin/tasks/{tid}")
async def task_del(tid: int, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    await s.execute(delete(UserTask).where(UserTask.task_id == tid))
    await s.execute(delete(Task).where(Task.id == tid))
    await s.commit()
    return {"ok": True}


@app.post("/api/admin/shop")
async def shop_add(b: ShopIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    i = ShopItem()
    apply_shop(i, b)
    s.add(i)
    await s.commit()
    return {"id": i.id}


@app.put("/api/admin/shop/{iid}")
async def shop_edit(iid: int, b: ShopIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    i = await s.get(ShopItem, iid)
    if not i:
        raise HTTPException(404)
    apply_shop(i, b)
    await s.commit()
    return {"ok": True}


@app.delete("/api/admin/shop/{iid}")
async def shop_del(iid: int, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    await s.execute(delete(ShopItem).where(ShopItem.id == iid))
    await s.commit()
    return {"ok": True}


@app.post("/api/admin/claims/{cid}/{action}")
async def claim_action(cid: int, action: str, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    if action not in ("approve", "reject"):
        raise HTTPException(400, "Неверное действие")
    ut = await s.get(UserTask, cid, with_for_update=True)
    if not ut or ut.status != "pending":
        raise HTTPException(400, "Заявка не найдена")
    task, user = await s.get(Task, ut.task_id), await s.get(User, ut.user_id)
    notes = []
    if action == "approve":
        notes = await finish_task(s, user, task, ut)
        notes.append((user.id, f"✅ Заявка «{task.title}» одобрена. +{task.reward} монет!"))
    else:
        await s.delete(ut)  # можно выполнить заново
        notes.append((user.id, f"❌ Заявка «{task.title}» отклонена. Проверьте условия и попробуйте снова."))
    await s.commit()
    for n in notes:
        await notify(*n)
    return {"ok": True}


@app.post("/api/admin/orders/{oid}/status")
async def order_status(oid: int, b: StatusIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    o = await s.get(Order, oid, with_for_update=True)
    if not o or o.status != "new" or b.status not in ("done", "canceled"):
        raise HTTPException(400, "Нельзя изменить заказ")
    o.status = b.status
    if b.status == "canceled":
        await pay(s, o.user_id, o.price, f"Возврат за заказ #{o.id}")
        item = await s.get(ShopItem, o.item_id)
        if item:
            item.stock += 1
    await s.commit()
    overlay_push({"type": "done", "id": o.id})
    await notify(o.user_id, f"📦 Заказ #{o.id} «{o.item_name}»: " + ("выдан ✅" if b.status == "done" else "отменён, монеты возвращены"))
    return {"ok": True}




async def _num(s, stmt) -> int:
    return int((await s.execute(stmt)).scalar() or 0)


@app.get("/api/admin/stats")
async def admin_stats(_: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    day = datetime.utcnow() - timedelta(days=1)
    rows = (await s.execute(select(Project.name, func.count(Click.id), func.count(func.distinct(Click.user_id)))
                            .join(Click, Click.project_id == Project.id, isouter=True)
                            .group_by(Project.id, Project.name).order_by(func.count(Click.id).desc()))).all()
    return {
        "users": await _num(s, select(func.count()).select_from(User)),
        "new24": await _num(s, select(func.count()).select_from(User).where(User.created >= day)),
        "balance": await _num(s, select(func.coalesce(func.sum(User.balance), 0))),
        "issued": await _num(s, select(func.coalesce(func.sum(Tx.amount), 0)).where(Tx.amount > 0)),
        "spent": -await _num(s, select(func.coalesce(func.sum(Tx.amount), 0)).where(Tx.amount < 0)),
        "orders": await _num(s, select(func.count()).select_from(Order)),
        "orders_new": await _num(s, select(func.count()).select_from(Order).where(Order.status == "new")),
        "clicks": await _num(s, select(func.count()).select_from(Click)),
        "clicks24": await _num(s, select(func.count()).select_from(Click).where(Click.created >= day)),
        "projects": [{"name": n, "clicks": c, "users": u} for n, c, u in rows],
    }


@app.get("/api/admin/users")
async def admin_users(q: str = "", sort: str = "new", _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    cond = []
    q = q.strip().lstrip("@")
    if q:
        like = f"%{q}%"
        c = [User.username.ilike(like), User.first_name.ilike(like), User.kick_name.ilike(like)]
        if q.isdigit():
            c.append(User.id == int(q))
        cond.append(or_(*c))
    total = await _num(s, select(func.count()).select_from(User).where(*cond))
    order = User.balance.desc() if sort == "bal" else User.created.desc()
    users = (await s.execute(select(User).where(*cond).order_by(order).limit(30))).scalars().all()
    ids = [u.id for u in users]

    async def grp(col):
        if not ids:
            return {}
        return dict((await s.execute(select(col, func.count()).where(col.in_(ids)).group_by(col))).all())

    orders, clicks, invited = await grp(Order.user_id), await grp(Click.user_id), await grp(User.referrer_id)
    return {"total": total, "users": [{
        "id": u.id, "name": display(u), "kick": u.kick_name, "balance": u.balance, "banned": bool(u.banned),
        "orders": orders.get(u.id, 0), "clicks": clicks.get(u.id, 0), "invited": invited.get(u.id, 0)} for u in users]}


@app.get("/api/admin/users/{uid}")
async def admin_user_detail(uid: int, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    u = await s.get(User, uid)
    if not u:
        raise HTTPException(404, "Пользователь не найден")
    tx = (await s.execute(select(Tx).where(Tx.user_id == uid).order_by(Tx.id.desc()).limit(30))).scalars().all()
    orders = (await s.execute(select(Order).where(Order.user_id == uid).order_by(Order.id.desc()).limit(20))).scalars().all()
    clicks = (await s.execute(select(Project.name, func.count(Click.id), func.max(Click.created))
                              .join(Click, Click.project_id == Project.id).where(Click.user_id == uid)
                              .group_by(Project.id, Project.name).order_by(func.count(Click.id).desc()))).all()
    f = "%d.%m.%Y %H:%M"
    return {
        "user": {"id": u.id, "name": display(u), "kick": u.kick_name, "balance": u.balance, "banned": bool(u.banned), "created": u.created.strftime(f)},
        "tx": [{"a": t.amount, "w": t.reason, "d": t.created.strftime(f)} for t in tx],
        "orders": [{"id": o.id, "item": o.item_name, "price": o.price, "status": o.status, "date": o.created.strftime(f)} for o in orders],
        "clicks": [{"name": n, "count": c, "last": d.strftime(f)} for n, c, d in clicks],
    }


@app.post("/api/admin/users/{uid}/balance")
async def admin_balance(uid: int, b: BalanceIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    u = await s.get(User, uid, with_for_update=True)
    if not u:
        raise HTTPException(404, "Пользователь не найден")
    if b.amount == 0 or abs(b.amount) > 1_000_000 or u.balance + b.amount < 0:
        raise HTTPException(400, "Недопустимая сумма")
    await pay(s, uid, b.amount, f"{b.reason} (админ)")
    await s.commit()
    await notify(uid, f"💰 Баланс изменён: {b.amount:+d} монет. {b.reason}")
    return {"ok": True}


@app.post("/api/admin/overlay/test")
async def overlay_test(_: User = Depends(admin_user)):
    overlay_push({"type": "order", "test": True, "order": {"id": 0, "user": "Тест_Зритель", "item": "Бонус на стриме «50/50 плюса»", "ico": "🎬", "instruction": "Это тестовое оповещение — оверлей работает."}})
    return {"clients": len(OVERLAY_CLIENTS)}


@app.post("/api/admin/overlay/regenerate")
async def overlay_regen(_: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    await set_setting(s, "overlay_key", secrets.token_urlsafe(16))
    await s.commit()
    return {"ok": True}


class ContestIn(BaseModel):
    ico: str = "🎁"
    title: str
    descr: str = ""
    prize: str = ""
    coins: int = 0
    winners: int = 1
    minutes: int = 0
    need_kick: bool = False
    chat_id: str = ""
    notify: bool = False


def apply_contest(c, b: ContestIn):
    if not b.title.strip():
        raise HTTPException(400, "Укажите название конкурса")
    c.ico, c.title, c.descr, c.prize = b.ico, b.title, b.descr, b.prize
    c.coins, c.winners = max(0, b.coins), min(100, max(1, b.winners))
    c.need_kick, c.chat_id = b.need_kick, b.chat_id.strip()


@app.post("/api/admin/contests")
async def contest_add(b: ContestIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    c = Contest(ends_at=datetime.utcnow() + timedelta(minutes=max(1, b.minutes or 10)))
    apply_contest(c, b)
    s.add(c)
    await s.commit()
    overlay_push({"type": "contest", "contest": overlay_contest_json(c, 0)})
    if b.notify:
        asyncio.create_task(broadcast_contest(c.id))
    return {"id": c.id}


@app.put("/api/admin/contests/{cid}")
async def contest_edit(cid: int, b: ContestIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    c = await s.get(Contest, cid)
    if not c or c.status != "active":
        raise HTTPException(400, "Редактировать можно только идущий конкурс")
    apply_contest(c, b)
    if b.minutes > 0:
        c.ends_at = datetime.utcnow() + timedelta(minutes=b.minutes)
    await s.commit()
    overlay_push({"type": "contest", "contest": overlay_contest_json(c, (await _counts(s, [cid])).get(cid, 0))})
    return {"ok": True}


@app.delete("/api/admin/contests/{cid}")
async def contest_del(cid: int, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    await s.execute(delete(ContestEntry).where(ContestEntry.contest_id == cid))
    await s.execute(delete(Contest).where(Contest.id == cid))
    await s.commit()
    overlay_push({"type": "contest_off", "id": cid})
    return {"ok": True}


@app.post("/api/admin/contests/{cid}/draw")
async def contest_draw(cid: int, _: User = Depends(admin_user)):
    names = await draw_contest(cid)
    if names is None:
        raise HTTPException(400, "Конкурс уже завершён")
    return {"winners": names}


# ---------- bot ----------
async def bot_is_admin(s, uid):
    u = await s.get(User, uid)
    return uid in ADMIN_IDS or bool(u and u.is_admin)


@dp.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject):
    async with Session() as s:
        existed = await s.get(User, m.from_user.id)
        u = await touch_user(s, m.from_user.id, m.from_user.username, m.from_user.first_name)
        if u.banned:
            return await m.answer("Аккаунт заблокирован.")
        arg = command.args or ""
        if arg.startswith("ref_") and not existed and u.referrer_id is None:
            rid = int(arg[4:]) if arg[4:].isdigit() else 0
            ref = await s.get(User, rid) if rid else None
            if ref and rid != u.id and not ref.banned:
                u.referrer_id = rid
                u.captcha_ok = False  # друг засчитается только после капчи
                await s.commit()
        need_captcha = not u.captcha_ok
    if need_captcha:
        return await send_captcha(m.from_user.id)
    await send_welcome(m.from_user.id)


@dp.message(Command("stream"))
async def cmd_stream(m: Message):
    async with Session() as s:
        L = await live_state(s)
    if L["on"]:
        txt = "🔴 Сейчас идёт стрим на Kick — заходите!" + (f"\nЗрителей: {L['viewers']}" if L.get("viewers") is not None else "")
        btn = "🔴 Смотреть стрим"
    else:
        txt, btn = "⚫ Сейчас стрима нет. Подпишитесь на канал, чтобы не пропустить эфир!", "📺 Канал на Kick"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=btn, url=KICK_CHANNEL)]])
    await m.answer(txt, reply_markup=kb)


@dp.message(Command("kick"))
async def cmd_kick(m: Message):
    async with Session() as s:
        u = await touch_user(s, m.from_user.id, m.from_user.username, m.from_user.first_name)
        if u.kick_id:
            return await m.answer(f"Kick уже подключён: {u.kick_name} ✅")
        try:
            url = await make_kick_url(s, m.from_user.id)
        except HTTPException as e:
            return await m.answer(str(e.detail))
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🟢 Войти через Kick", url=url)]])
    await m.answer("Нажмите кнопку, войдите в Kick и разрешите доступ к профилю (бот видит только ваше имя). Ссылка действует 10 минут.", reply_markup=kb)


@dp.message(Command("id"))
async def cmd_id(m: Message):
    await m.answer(f"Ваш Telegram ID: {m.from_user.id}")


@dp.message(Command("addadmin"))
async def cmd_addadmin(m: Message, command: CommandObject):
    async with Session() as s:
        if not await bot_is_admin(s, m.from_user.id):
            return
        if not (command.args or "").strip().isdigit():
            return await m.answer("Использование: /addadmin <числовой ID>")
        uid = int(command.args.strip())
        u = await s.get(User, uid)
        if not u:
            u = User(id=uid, balance=0, ref_paid=False)
            s.add(u)
        u.is_admin = True
        await s.commit()
    await m.answer(f"✅ {uid} теперь админ")


@dp.message(Command("deladmin"))
async def cmd_deladmin(m: Message, command: CommandObject):
    async with Session() as s:
        if not await bot_is_admin(s, m.from_user.id):
            return
        if not (command.args or "").strip().isdigit():
            return await m.answer("Использование: /deladmin <числовой ID>")
        u = await s.get(User, int(command.args.strip()))
        if u:
            u.is_admin = False
            await s.commit()
    await m.answer("Готово. Админов из ADMIN_USERNAMES/ADMIN_IDS нужно убирать в настройках Railway.")


@dp.message(Command("unlinkkick"))
async def cmd_unlinkkick(m: Message, command: CommandObject):
    async with Session() as s:
        if not await bot_is_admin(s, m.from_user.id):
            return
        if not (command.args or "").strip().isdigit():
            return await m.answer("Использование: /unlinkkick <Telegram ID>")
        u = await s.get(User, int(command.args.strip()))
        if u:
            u.kick_id = u.kick_name = None
            await s.commit()
    await m.answer("Kick отвязан.")


@dp.message(Command("broadcast"))
async def cmd_broadcast(m: Message, command: CommandObject):
    async with Session() as s:
        if not await bot_is_admin(s, m.from_user.id):
            return
        text_ = (command.args or "").strip()
        if not text_:
            return await m.answer("Использование: /broadcast текст рассылки")
        ids = (await s.execute(select(User.id))).scalars().all()
    ok = 0
    for i in ids:
        try:
            await bot.send_message(i, text_)
            ok += 1
        except Exception:
            pass
        await asyncio.sleep(0.06)
    await m.answer(f"Рассылка завершена: доставлено {ok} из {len(ids)}")


# ======================= captcha, live, top, codes, settings, ban =======================
CAPTCHAS: dict = {}
CODE_TRIES: dict = {}
LIVE = {"api": False, "viewers": None, "title": ""}
_APP_TOKEN = {"v": "", "exp": 0.0}


async def live_state(s):
    mode = await cfg(s, "live_mode")
    on = True if mode == "on" else False if mode == "off" else bool(LIVE.get("api"))
    return {"on": on, "viewers": LIVE.get("viewers") if on else None, "title": LIVE.get("title", "") if on else "",
            "auto": bool(KICK_ID and KICK_SECRET)}


async def app_token(c: httpx.AsyncClient) -> str:
    if _APP_TOKEN["v"] and _APP_TOKEN["exp"] > time.time() + 300:
        return _APP_TOKEN["v"]
    r = await c.post("https://id.kick.com/oauth/token", data={"grant_type": "client_credentials", "client_id": KICK_ID, "client_secret": KICK_SECRET})
    r.raise_for_status()
    j = r.json()
    _APP_TOKEN["v"], _APP_TOKEN["exp"] = j["access_token"], time.time() + int(j.get("expires_in", 3600))
    return _APP_TOKEN["v"]


async def live_worker():
    """Раз в минуту спрашивает у Kick, идёт ли стрим (нужны KICK_CLIENT_ID/SECRET)."""
    while True:
        try:
            if KICK_ID and KICK_SECRET:
                async with httpx.AsyncClient(timeout=15, headers={"User-Agent": KICK_UA}) as c:
                    tok = await app_token(c)
                    r = await c.get("https://api.kick.com/public/v1/channels", params={"slug": KICK_SLUG}, headers={"Authorization": f"Bearer {tok}"})
                    r.raise_for_status()
                data = r.json().get("data", [])
                ch = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
                st = ch.get("stream") or {}
                LIVE.update(api=bool(st.get("is_live")), viewers=st.get("viewer_count"), title=ch.get("stream_title") or "")
        except Exception as e:
            log.warning("live poll: %s", e)
        await asyncio.sleep(60)


@app.get("/api/live")
async def api_live(user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    return {"live": await live_state(s), "code": await code_for(s, user)}


# ---- captcha (бот) ----
async def send_welcome(chat_id: int):
    async with Session() as s:
        coop = (await cfg(s, "coop_link")).strip()
        L = await live_state(s)
        gu = await s.get(User, chat_id)
        G = await gate_status(s, gu) if gu else {"ok": True, "chats": []}
    rows = []
    if WEBAPP_URL:
        rows.append([InlineKeyboardButton(text="🚪 Войти в логово", web_app=WebAppInfo(url=WEBAPP_URL))])
    rows.append([InlineKeyboardButton(text="🔴 Смотреть стрим — мы в эфире!" if L["on"] else "📺 Смотреть стрим на Kick", url=KICK_CHANNEL)])
    if coop:
        rows.append([InlineKeyboardButton(text="🤝 Сотрудничество", url=coop)])
    gate_note = ""
    if not G["ok"]:
        for ch in G["chats"]:
            if not ch["ok"] and ch["url"]:
                rows.append([InlineKeyboardButton(text=f"✈️ Подписаться: {ch['chat']}", url=ch["url"])])
        gate_note = "\n\n⚠️ Чтобы участвовать в конкурсах, заданиях и магазине, привяжите Kick (команда /kick) и подпишитесь на Telegram."
    tail = "\n\n🔴 Сейчас идёт стрим на Kick — заходите!" if L["on"] else "\n\n📺 Стрим идёт на Kick — заходите смотреть!"
    await bot.send_message(chat_id, "Добро пожаловать в «Фартовый фарм»! 🎰\nПромокоды партнёров, задания за монеты, конкурсы и магазин призов — всё внутри." + tail + gate_note,
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def send_captcha(uid: int):
    st = CAPTCHAS.get(uid, {})
    if st.get("block", 0) > time.time():
        return await bot.send_message(uid, "Слишком много ошибок. Попробуйте /start через несколько минут.")
    a, b = random.randint(2, 9), random.randint(2, 9)
    opts = {a + b}
    while len(opts) < 4:
        opts.add(random.randint(3, 18))
    opts = random.sample(sorted(opts), 4)
    CAPTCHAS[uid] = {"ans": a + b, "exp": time.time() + 600, "tries": st.get("tries", 0)}
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=str(o), callback_data=f"cap:{o}") for o in opts]])
    await bot.send_message(uid, f"🤖 Подтвердите, что вы человек.\nСколько будет {a} + {b}?", reply_markup=kb)


@dp.callback_query(F.data.startswith("cap:"))
async def cb_captcha(q: CallbackQuery):
    uid = q.from_user.id
    st = CAPTCHAS.get(uid)
    if not st or st["exp"] < time.time():
        CAPTCHAS.pop(uid, None)
        return await q.answer("Время вышло — отправьте /start ещё раз", show_alert=True)
    if q.data.split(":")[1] == str(st["ans"]):
        CAPTCHAS.pop(uid, None)
        notes = []
        async with Session() as s:
            u = await s.get(User, uid)
            if u:
                u.captcha_ok = True
                notes = await try_pay_ref(s, u)
                await s.commit()
        await q.answer("Верно ✅")
        try:
            await q.message.edit_text("✅ Проверка пройдена!")
        except Exception:
            pass
        for n in notes:
            await notify(*n)
        await send_welcome(uid)
    else:
        st["tries"] += 1
        if st["tries"] >= 3:
            st["block"], st["exp"] = time.time() + 300, 0
            return await q.answer("Слишком много ошибок. Попробуйте /start через 5 минут.", show_alert=True)
        await q.answer("Неверно, попробуйте ещё раз")


# ---- топ приглашений ----
async def season_start(s) -> datetime:
    v = await get_setting(s, "season_start", "")
    if not v:
        v = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        await set_setting(s, "season_start", v)
        await s.commit()
    return datetime.strptime(v, "%Y-%m-%d %H:%M:%S")


async def leaderboard(s, me_id=None, limit=10, with_ids=False):
    since = await season_start(s)
    B = aliased(User)
    rows = (await s.execute(select(User.referrer_id, func.count()).where(
        User.ref_paid.is_(True), User.ref_paid_at >= since, User.referrer_id.is_not(None),
        User.referrer_id.not_in(select(B.id).where(B.banned.is_(True)))).group_by(User.referrer_id).order_by(func.count().desc()).limit(1000))).all()
    ids = [r[0] for r in rows[:limit]]
    users = {u.id: u for u in (await s.execute(select(User).where(User.id.in_(ids)))).scalars()} if ids else {}
    top = []
    for i, n in rows[:limit]:
        item = {"name": pname(users[i]) if i in users else str(i), "count": n, "me": i == me_id}
        if with_ids:
            item["id"] = i
        top.append(item)
    mine = next(((k + 1, n) for k, (i, n) in enumerate(rows) if i == me_id), None)
    return {"prizes": await cfg(s, "lb_prizes"), "since": since.strftime("%d.%m.%Y"), "list": top,
            "me": {"rank": mine[0], "count": mine[1]} if mine else {"rank": None, "count": 0}}


@app.post("/api/admin/season/new")
async def season_new(_: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    lb = await leaderboard(s, None, 3, with_ids=True)
    prizes = [x for x in (await cfg(s, "lb_prizes")).split("\n") if x.strip()]
    lines, notes = [], []
    for i, x in enumerate(lb["list"]):
        pr = prizes[i] if i < len(prizes) else ""
        lines.append(f"{i + 1}. {x['name']} (id {x['id']}) — {x['count']} друзей" + (f" — приз: {pr}" if pr else ""))
        notes.append((x["id"], f"🏆 Вы заняли {i + 1} место в топе приглашений ({x['count']} друзей)!" + (f" Приз: {pr}." if pr else "") + " Администратор свяжется с вами."))
    report = "🏁 Сезон топа приглашений завершён.\n" + ("\n".join(lines) if lines else "Участников не было.")
    admins = await admin_ids(s)
    await set_setting(s, "season_start", datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
    await s.commit()
    for a in admins:
        await notify(a, report)
    for n in notes:
        await notify(*n)
    return {"ok": True}


# ---- настройки ----
@app.post("/api/admin/settings")
async def settings_save(b: SettingsIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    for k, v in b.values.items():
        if k not in DEFAULTS:
            continue
        v = str(v).strip()
        if k in ("ref_reward", "ref_daily_cap"):
            try:
                v = str(max(0, int(v or 0)))
            except ValueError:
                raise HTTPException(400, "Нужно целое число")
        elif k in ("ref_need_kick", "require_kick", "watch_need_kick", "gate_kick", "gate_tg"):
            v = "1" if v == "1" else "0"
        elif k == "live_mode" and v not in ("auto", "on", "off"):
            v = "auto"
        elif k == "coop_link" and v and not v.startswith("http"):
            v = "https://t.me/" + v.lstrip("@")
        elif k == "gate_chats":
            parts = [re.sub(r"^https?://t\.me/", "", x.strip()).lstrip("@") for x in re.split(r"[,\s]+", v) if x.strip()]
            v = ",".join(x if x.lstrip("-").isdigit() else "@" + x for x in parts)
        await set_setting(s, k, v[:190])
    await s.commit()
    return {"ok": True}


# ---- бан ----
class BanIn(BaseModel):
    banned: bool


@app.post("/api/admin/users/{uid}/ban")
async def admin_ban(uid: int, b: BanIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    u = await s.get(User, uid)
    if not u:
        raise HTTPException(404, "Пользователь не найден")
    if is_admin(u):
        raise HTTPException(400, "Админа заблокировать нельзя")
    u.banned = b.banned
    await s.commit()
    return {"ok": True}


# ---- кодовые слова за просмотр ----
class CodeClaimIn(BaseModel):
    word: str


class CodeAdminIn(BaseModel):
    word: str = ""
    coins: int = 50
    minutes: int = 5


async def active_codes(s):
    return (await s.execute(select(StreamCode).where(StreamCode.ends_at > datetime.utcnow()).order_by(StreamCode.id.desc()))).scalars().all()


async def code_for(s, user: User):
    codes = await active_codes(s)
    if not codes:
        return None
    claimed = set((await s.execute(select(CodeClaim.code_id).where(CodeClaim.user_id == user.id))).scalars())
    for c in codes:
        if c.id not in claimed:
            return {"coins": c.coins, "left": left_sec(c)}
    return None


def code_overlay_json(c):
    return {"id": c.id, "word": c.word, "coins": c.coins, "left": left_sec(c)}


async def overlay_codes():
    async with Session() as s:
        return [code_overlay_json(c) for c in await active_codes(s)]


async def admin_codes(s):
    cs = (await s.execute(select(StreamCode).order_by(StreamCode.id.desc()).limit(20))).scalars().all()
    ids = [c.id for c in cs]
    claims = dict((await s.execute(select(CodeClaim.code_id, func.count()).where(CodeClaim.code_id.in_(ids)).group_by(CodeClaim.code_id))).all()) if ids else {}
    return [{"id": c.id, "ico": "🎟", "word": c.word, "coins": c.coins, "left": left_sec(c), "claims": claims.get(c.id, 0)} for c in cs]


async def do_claim(s, user: User, word: str) -> int:
    if user.banned:
        raise HTTPException(403, "Аккаунт заблокирован")
    await require_gate(s, user)
    now = time.time()
    tries = [t for t in CODE_TRIES.get(user.id, []) if t > now - 60]
    if len(tries) >= 6:
        raise HTTPException(429, "Слишком много попыток — подождите минуту")
    w = word.strip().upper()
    c = (await s.execute(select(StreamCode).where(func.upper(StreamCode.word) == w, StreamCode.ends_at > datetime.utcnow()))).scalars().first() if w else None
    if not c:
        CODE_TRIES[user.id] = tries + [now]
        raise HTTPException(400, "Неверное или устаревшее кодовое слово")
    if await cfg(s, "watch_need_kick") == "1" and not user.kick_id:
        raise HTTPException(400, "Для получения монет подключите Kick в профиле")
    if (await s.execute(select(CodeClaim.id).where(CodeClaim.code_id == c.id, CodeClaim.user_id == user.id))).first():
        raise HTTPException(400, "Вы уже вводили это слово")
    s.add(CodeClaim(code_id=c.id, user_id=user.id))
    await pay(s, user.id, c.coins, "Просмотр стрима: кодовое слово")
    try:
        await s.commit()
    except Exception:
        await s.rollback()
        raise HTTPException(400, "Вы уже вводили это слово")
    return c.coins


@app.post("/api/code/claim")
async def code_claim(b: CodeClaimIn, user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    coins = await do_claim(s, user, b.word)
    return {"message": f"+{coins} монет за просмотр стрима! 🎉"}


@app.post("/api/admin/codes")
async def code_add(b: CodeAdminIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    word = (b.word.strip() or "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))).upper()[:40]
    c = StreamCode(word=word, coins=max(0, b.coins), ends_at=datetime.utcnow() + timedelta(minutes=max(1, b.minutes or 5)))
    s.add(c)
    await s.commit()
    overlay_push({"type": "code", "code": code_overlay_json(c)})
    return {"id": c.id, "word": word}


@app.put("/api/admin/codes/{cid}")
async def code_edit(cid: int, b: CodeAdminIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    c = await s.get(StreamCode, cid)
    if not c:
        raise HTTPException(404)
    if b.word.strip():
        c.word = b.word.strip().upper()[:40]
    c.coins = max(0, b.coins)
    if b.minutes > 0:
        c.ends_at = datetime.utcnow() + timedelta(minutes=b.minutes)
    await s.commit()
    overlay_push({"type": "code", "code": code_overlay_json(c)})
    return {"ok": True}


@app.delete("/api/admin/codes/{cid}")
async def code_del(cid: int, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    await s.execute(delete(CodeClaim).where(CodeClaim.code_id == cid))
    await s.execute(delete(StreamCode).where(StreamCode.id == cid))
    await s.commit()
    overlay_push({"type": "code_off", "id": cid})
    return {"ok": True}


# ---- команды бота: /code, /coop ----
@dp.message(Command("code"))
async def cmd_code(m: Message, command: CommandObject):
    word = (command.args or "").strip()
    if not word:
        return await m.answer("Использование: /code СЛОВО — кодовое слово смотрите на стриме.")
    async with Session() as s:
        u = await touch_user(s, m.from_user.id, m.from_user.username, m.from_user.first_name)
        try:
            coins = await do_claim(s, u, word)
        except HTTPException as e:
            return await m.answer("⚠️ " + (e.detail["message"] if isinstance(e.detail, dict) else str(e.detail)))
    await m.answer(f"✅ Принято! +{coins} монет за просмотр стрима.")


@dp.message(Command("coop"))
async def cmd_coop(m: Message):
    async with Session() as s:
        link = (await cfg(s, "coop_link")).strip()
    if not link:
        return await m.answer("Контакт для сотрудничества пока не указан.")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🤝 Написать в личку", url=link)]])
    await m.answer("🤝 По вопросам сотрудничества (реклама, партнёрки, коллаборации) пишите в личку:", reply_markup=kb)


# ======================= обязательная привязка Kick + Telegram, акции, главная =======================
_MEMBER: dict = {}
_STATS = {"ts": 0.0, "v": None}


async def is_member_cached(chat: str, uid: int) -> bool:
    k, now = (chat, uid), time.time()
    v = _MEMBER.get(k)
    if v and now - v[0] < (300 if v[1] else 20):
        return v[1]
    ok = await is_member(chat, uid)
    _MEMBER[k] = (now, ok)
    return ok


def chat_link(chat: str) -> str:
    name = chat.lstrip("@")
    return "" if name.lstrip("-").isdigit() else f"https://t.me/{name}"


async def gate_status(s, user: User) -> dict:
    need_kick = await cfg(s, "gate_kick") == "1"
    need_tg = await cfg(s, "gate_tg") == "1"
    chats = [c.strip() for c in (await cfg(s, "gate_chats")).split(",") if c.strip()]
    kick_ok = (not need_kick) or bool(user.kick_id)
    items, tg_ok = [], True
    if need_tg and chats:
        for c in chats:
            ok = await is_member_cached(c, user.id)
            items.append({"chat": c, "url": chat_link(c), "ok": ok})
            tg_ok = tg_ok and ok
    return {"need_kick": need_kick, "kick_ok": kick_ok, "need_tg": bool(need_tg and chats), "tg_ok": tg_ok,
            "chats": items, "ok": kick_ok and tg_ok}


async def require_gate(s, user: User):
    """Участие везде (конкурсы, задания, магазин, кодовые слова) — только с привязанным Kick и подпиской на Telegram."""
    if is_admin(user):
        return
    g = await gate_status(s, user)
    if not g["ok"]:
        raise HTTPException(403, detail={"gate": True, "message": "Для участия подключите Kick и подпишитесь на Telegram-канал"})


@app.post("/api/gate/check")
async def gate_check(user: User = Depends(current_user), s: AsyncSession = Depends(get_session)):
    for c in [x.strip() for x in (await cfg(s, "gate_chats")).split(",") if x.strip()]:
        _MEMBER.pop((c, user.id), None)  # свежая проверка подписки
    g = await gate_status(s, user)
    notes = await try_pay_ref(s, user) if g["ok"] else []
    await s.commit()
    for n in notes:
        await notify(*n)
    return {"gate": g}


async def public_stats(s):
    if _STATS["v"] and time.time() - _STATS["ts"] < 60:
        return _STATS["v"]
    v = {"users": await _num(s, select(func.count()).select_from(User)),
         "issued": await _num(s, select(func.coalesce(func.sum(Tx.amount), 0)).where(Tx.amount > 0)),
         "contests": await _num(s, select(func.count()).select_from(Contest).where(Contest.status == "ended"))}
    _STATS["v"], _STATS["ts"] = v, time.time()
    return v


async def news_for(s, user: User, contests, live, code, gate):
    n = []
    if not gate["ok"]:
        n.append({"ico": "⚠️", "title": "Привяжите Kick и Telegram", "text": "Без этого нельзя участвовать в конкурсах, заданиях и магазине", "go": "tab:gate"})
    if live["on"]:
        n.append({"ico": "🔴", "title": "Стрим идёт прямо сейчас!", "text": live.get("title") or "Выполняй стрим-задания и лови кодовое слово", "go": "tab:tasks:stream"})
    if code:
        n.append({"ico": "🎟", "title": "Кодовое слово в эфире", "text": f"Введи слово со стрима и получи +{code['coins']} монет", "go": "tab:projects"})
    for c in contests:
        if c["status"] == "active" and c["left"] > 0:
            n.append({"ico": c["ico"], "title": "Конкурс: " + c["title"], "text": f"{c['win']} × {c['prize']} · участников {c['count']}", "go": "tab:tasks:contests"})
    rows = (await s.execute(select(Banner).where(Banner.active.is_(True), or_(Banner.ends_at.is_(None), Banner.ends_at > datetime.utcnow()))
                            .order_by(Banner.sort, Banner.id.desc()).limit(10))).scalars().all()
    for b in rows:
        n.append({"ico": b.ico, "title": b.title, "text": b.text, "go": b.action})
    return n


# ---- акции (баннеры) в админке ----
class BannerIn(BaseModel):
    ico: str = "📣"
    title: str
    text: str = ""
    action: str = ""
    minutes: int = 0
    active: bool = True


def j_banner(b):
    left = int((b.ends_at - datetime.utcnow()).total_seconds()) if b.ends_at else 0
    return {"id": b.id, "ico": b.ico, "title": b.title, "text": b.text, "action": b.action, "active": bool(b.active),
            "forever": b.ends_at is None, "left": max(0, left)}


async def admin_banners(s):
    return [j_banner(b) for b in (await s.execute(select(Banner).order_by(Banner.id.desc()).limit(30))).scalars().all()]


def apply_banner(x, b: BannerIn):
    if not b.title.strip():
        raise HTTPException(400, "Укажите заголовок")
    x.ico, x.title, x.text, x.action, x.active = b.ico, b.title, b.text, b.action.strip(), b.active
    if b.minutes > 0:
        x.ends_at = datetime.utcnow() + timedelta(minutes=b.minutes)


@app.post("/api/admin/banners")
async def banner_add(b: BannerIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    x = Banner(ends_at=None)
    apply_banner(x, b)
    s.add(x)
    await s.commit()
    return {"id": x.id}


@app.put("/api/admin/banners/{bid}")
async def banner_edit(bid: int, b: BannerIn, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    x = await s.get(Banner, bid)
    if not x:
        raise HTTPException(404)
    apply_banner(x, b)
    await s.commit()
    return {"ok": True}


@app.delete("/api/admin/banners/{bid}")
async def banner_del(bid: int, _: User = Depends(admin_user), s: AsyncSession = Depends(get_session)):
    await s.execute(delete(Banner).where(Banner.id == bid))
    await s.commit()
    return {"ok": True}


# ======================= ежедневные и стрим-задания =======================
def day_key() -> str:
    return (datetime.utcnow() + timedelta(hours=DAY_OFFSET)).strftime("%Y-%m-%d")


def secs_to_reset() -> int:
    now = datetime.utcnow() + timedelta(hours=DAY_OFFSET)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((nxt - now).total_seconds())


def task_status(t, ut):
    """Для ежедневных/стрим-заданий статус «сбрасывается» с новым днём."""
    if not ut:
        return None
    if (t.period or "once") in ("daily", "stream") and ut.day != day_key():
        return None
    return ut.status


def task_visible(t, live: dict) -> bool:
    """Стрим-задания видны, пока идёт эфир (или пока не вышел таймер, заданный в админке)."""
    if (t.period or "once") != "stream":
        return True
    return bool(live.get("on")) or bool(t.ends_at and t.ends_at > datetime.utcnow())


async def ensure_default_tasks(s):
    if (await s.execute(select(func.count()).select_from(Task).where(Task.period.in_(["daily", "stream"])))).scalar():
        return
    s.add(Task(ico="🎁", title="Ежедневный бонус", descr="Заходи каждый день и забирай монеты.", reward=10, kind="bonus", period="daily", sort=1))
    s.add(Task(ico="📺", title="Зайти на стрим Kick", descr="Загляни на стрим — засчитывается раз в день.", reward=20, url=KICK_CHANNEL, kind="link", period="daily", sort=2))
    s.add(Task(ico="🔴", title="Отметиться на стриме", descr="Доступно, пока идёт эфир: загляни на стрим.", reward=30, url=KICK_CHANNEL, kind="link", period="stream", sort=3))
    await s.commit()
