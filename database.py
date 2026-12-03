"""Small SQLAlchemy data layer (SQLite locally, PostgreSQL on Render)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, create_engine, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from settings import DATABASE_URL


class Base(DeclarativeBase):
    pass


class TelegramUser(Base):
    __tablename__ = "telegram_users"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    service: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text)
    budget: Mapped[str] = mapped_column(String(120), default="Не указан")
    deadline: Mapped[str] = mapped_column(String(120), default="Не указан")
    contact: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(32), default="new", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True
    )


_engine_kwargs: dict[str, Any] = {"pool_pre_ping": True}
if DATABASE_URL.startswith("sqlite"):
    _engine_kwargs["connect_args"] = {"check_same_thread": False}

engine = create_engine(DATABASE_URL, **_engine_kwargs)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    Base.metadata.create_all(bind=engine)


def upsert_user(user_id: int, username: str | None, full_name: str) -> None:
    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        user = session.get(TelegramUser, user_id)
        if user is None:
            user = TelegramUser(
                user_id=user_id,
                username=username,
                full_name=full_name or "Пользователь Telegram",
                first_seen_at=now,
                last_seen_at=now,
            )
            session.add(user)
        else:
            user.username = username
            user.full_name = full_name or user.full_name
            user.last_seen_at = now
        session.commit()


def _order_to_dict(order: Order) -> dict[str, Any]:
    return {
        "id": order.id,
        "user_id": order.user_id,
        "username": order.username,
        "full_name": order.full_name,
        "service": order.service,
        "description": order.description,
        "budget": order.budget,
        "deadline": order.deadline,
        "contact": order.contact,
        "status": order.status,
        "created_at": order.created_at,
    }


def create_order(data: dict[str, Any]) -> dict[str, Any]:
    with SessionLocal() as session:
        order = Order(**data)
        session.add(order)
        session.commit()
        session.refresh(order)
        return _order_to_dict(order)


def get_order(order_id: int) -> dict[str, Any] | None:
    with SessionLocal() as session:
        order = session.get(Order, order_id)
        return _order_to_dict(order) if order else None


def get_user_orders(user_id: int, limit: int = 10) -> list[dict[str, Any]]:
    with SessionLocal() as session:
        rows = session.scalars(
            select(Order)
            .where(Order.user_id == user_id)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(limit)
        ).all()
        return [_order_to_dict(row) for row in rows]


def get_recent_orders(limit: int = 10) -> list[dict[str, Any]]:
    with SessionLocal() as session:
        rows = session.scalars(
            select(Order).order_by(Order.created_at.desc(), Order.id.desc()).limit(limit)
        ).all()
        return [_order_to_dict(row) for row in rows]


def update_order_status(order_id: int, status: str) -> dict[str, Any] | None:
    with SessionLocal() as session:
        order = session.get(Order, order_id)
        if order is None:
            return None
        order.status = status
        session.commit()
        session.refresh(order)
        return _order_to_dict(order)


def cancel_user_order(order_id: int, user_id: int) -> dict[str, Any] | None:
    """A client can cancel only their own order while it is still new."""
    with SessionLocal() as session:
        order = session.get(Order, order_id)
        if order is None or order.user_id != user_id or order.status != "new":
            return None
        order.status = "cancelled"
        session.commit()
        session.refresh(order)
        return _order_to_dict(order)


def get_stats() -> dict[str, int]:
    with SessionLocal() as session:
        total_orders = session.scalar(select(func.count(Order.id))) or 0
        new_orders = session.scalar(
            select(func.count(Order.id)).where(Order.status == "new")
        ) or 0
        active_orders = session.scalar(
            select(func.count(Order.id)).where(Order.status == "in_progress")
        ) or 0
        completed_orders = session.scalar(
            select(func.count(Order.id)).where(Order.status == "completed")
        ) or 0
        users = session.scalar(select(func.count(TelegramUser.user_id))) or 0
        return {
            "total_orders": total_orders,
            "new_orders": new_orders,
            "active_orders": active_orders,
            "completed_orders": completed_orders,
            "users": users,
        }
