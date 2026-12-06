import os
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _url() -> str:
    u = os.getenv("DATABASE_URL") or "sqlite+aiosqlite:///./data.db"
    if u.startswith("postgres://"):
        u = u.replace("postgres://", "postgresql+asyncpg://", 1)
    elif u.startswith("postgresql://"):
        u = u.replace("postgresql://", "postgresql+asyncpg://", 1)
    return u


engine = create_async_engine(_url(), pool_pre_ping=True)
Session = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    balance: Mapped[int] = mapped_column(Integer, default=0)
    referrer_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ref_paid: Mapped[bool] = mapped_column(Boolean, default=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    kick_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, unique=True)
    kick_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    captcha_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    banned: Mapped[bool] = mapped_column(Boolean, default=False)
    ref_paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ico: Mapped[str] = mapped_column(String(16), default="🎁")
    name: Mapped[str] = mapped_column(String(120))
    cat: Mapped[str] = mapped_column(String(60), default="Прочее")
    descr: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(String(300), default="")
    sort: Mapped[int] = mapped_column(Integer, default=0)
    is_top: Mapped[bool] = mapped_column(Boolean, default=False)  # топ-партнёр (в сетке «Топ партнёры»)
    support: Mapped[str] = mapped_column(String(200), default="")  # что партнёр даёт на поддержку прямо сейчас
    promos: Mapped[list["Promo"]] = relationship(cascade="all, delete-orphan", order_by="Promo.id")


class Promo(Base):
    __tablename__ = "promos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    code: Mapped[str] = mapped_column(String(120), default="—")
    descr: Mapped[str] = mapped_column(Text, default="")
    expires: Mapped[str] = mapped_column(String(120), default="")


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ico: Mapped[str] = mapped_column(String(16), default="✅")
    title: Mapped[str] = mapped_column(String(200))
    descr: Mapped[str] = mapped_column(Text, default="")
    reward: Mapped[int] = mapped_column(Integer, default=50)
    url: Mapped[str] = mapped_column(String(300), default="")
    kind: Mapped[str] = mapped_column(String(10), default="link")  # link | sub | manual | kick
    chat_id: Mapped[str] = mapped_column(String(100), default="")
    sort: Mapped[int] = mapped_column(Integer, default=0)
    period: Mapped[str] = mapped_column(String(10), default="once")  # once | daily | stream
    ends_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # для стрим-заданий с таймером


class UserTask(Base):
    __tablename__ = "user_tasks"
    __table_args__ = (UniqueConstraint("user_id", "task_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    task_id: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(10), default="started")  # started | pending | done
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    day: Mapped[str | None] = mapped_column(String(10), nullable=True)  # для ежедневных/стрим-заданий: за какой день


class ShopItem(Base):
    __tablename__ = "shop_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ico: Mapped[str] = mapped_column(String(16), default="🎁")
    name: Mapped[str] = mapped_column(String(200))
    descr: Mapped[str] = mapped_column(Text, default="")
    price: Mapped[int] = mapped_column(Integer, default=100)
    stock: Mapped[int] = mapped_column(Integer, default=1)
    alert: Mapped[bool] = mapped_column(Boolean, default=False)  # показывать покупку на стриме
    instruction: Mapped[str] = mapped_column(Text, default="")  # что делать стримеру


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    item_id: Mapped[int] = mapped_column(Integer)
    item_name: Mapped[str] = mapped_column(String(200))
    price: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(10), default="new")  # new | done | canceled
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Tx(Base):
    __tablename__ = "transactions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    amount: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(300))
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[str] = mapped_column(String(200))


class KickAuth(Base):
    """Одноразовое состояние входа через Kick (PKCE). Живёт несколько минут."""
    __tablename__ = "kick_auth"
    state: Mapped[str] = mapped_column(String(80), primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger)
    verifier: Mapped[str] = mapped_column(String(200))
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Click(Base):
    """Переход пользователя по ссылке проекта-партнёра."""
    __tablename__ = "clicks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Contest(Base):
    """Конкурс (розыгрыш), создаётся в админке, идёт по таймеру."""
    __tablename__ = "contests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ico: Mapped[str] = mapped_column(String(16), default="🎁")
    title: Mapped[str] = mapped_column(String(200))
    descr: Mapped[str] = mapped_column(Text, default="")
    prize: Mapped[str] = mapped_column(String(200), default="")  # текст приза, например «1000 ₽»
    coins: Mapped[int] = mapped_column(Integer, default=0)  # монеты каждому победителю (автоматически)
    winners: Mapped[int] = mapped_column(Integer, default=1)
    ends_at: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(10), default="active")  # active | ended
    need_kick: Mapped[bool] = mapped_column(Boolean, default=False)
    chat_id: Mapped[str] = mapped_column(String(100), default="")  # канал/чат, на который нужно быть подписанным
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ContestEntry(Base):
    __tablename__ = "contest_entries"
    __table_args__ = (UniqueConstraint("contest_id", "user_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contest_id: Mapped[int] = mapped_column(Integer, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    won: Mapped[bool] = mapped_column(Boolean, default=False)
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class StreamCode(Base):
    """Кодовое слово за просмотр стрима: показывается в эфире, зритель вводит его и получает монеты."""
    __tablename__ = "stream_codes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    word: Mapped[str] = mapped_column(String(40))
    coins: Mapped[int] = mapped_column(Integer, default=50)
    ends_at: Mapped[datetime] = mapped_column(DateTime)
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class CodeClaim(Base):
    __tablename__ = "code_claims"
    __table_args__ = (UniqueConstraint("code_id", "user_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code_id: Mapped[int] = mapped_column(Integer, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Banner(Base):
    """Объявление/акция в ленте уведомлений вверху приложения (создаётся в админке)."""
    __tablename__ = "banners"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ico: Mapped[str] = mapped_column(String(16), default="📣")
    title: Mapped[str] = mapped_column(String(200))
    text: Mapped[str] = mapped_column(Text, default="")
    action: Mapped[str] = mapped_column(String(300), default="")  # tab:shop | tab:tasks:contests | https://...
    sort: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
