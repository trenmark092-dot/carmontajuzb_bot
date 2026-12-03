"""Telegram portfolio and order bot with a Render-compatible webhook server."""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import content
import database
import settings


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("portfolio_bot")

if not settings.BOT_TOKEN:
    raise RuntimeError(
        "Не задан BOT_TOKEN. Создайте файл .env по примеру .env.example "
        "и укажите токен, полученный у @BotFather."
    )

if settings.WEBHOOK_BASE_URL and not settings.WEBHOOK_SECRET:
    raise RuntimeError(
        "Для webhook-режима задайте WEBHOOK_SECRET в переменных окружения."
    )

# Conversation states for the order form.
CHOOSE_SERVICE, DESCRIPTION, BUDGET, DEADLINE, CONTACT, CONFIRM = range(6)
DRAFT_KEY = "order_draft"

STATUS_LABELS = content.STATUS_LABELS
VALID_STATUSES = set(STATUS_LABELS)


def main_menu_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🗂 Портфолио", callback_data="menu:portfolio")],
        [InlineKeyboardButton("🛠 Услуги", callback_data="menu:services")],
        [InlineKeyboardButton("📝 Оформить заказ", callback_data="menu:order")],
        [InlineKeyboardButton("📦 Мои заказы", callback_data="menu:myorders")],
        [InlineKeyboardButton("ℹ️ Обо мне", callback_data="menu:about")],
        [InlineKeyboardButton("📞 Контакты", callback_data="menu:contact")],
        [InlineKeyboardButton("❓ Частые вопросы", callback_data="menu:faq")],
    ]
    if user_id in settings.ADMIN_IDS:
        rows.append([InlineKeyboardButton("🔐 Панель администратора", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def _user_full_name(user: Any) -> str:
    if not user:
        return "Пользователь Telegram"
    return (user.full_name or "Пользователь Telegram")[:200]


def _format_created_at(value: datetime | None) -> str:
    if value is None:
        return "неизвестно"
    return value.strftime("%d.%m.%Y %H:%M UTC")


def _format_order(order: dict[str, Any], include_user: bool = False) -> str:
    lines = [
        f"📦 Заказ №{order['id']}",
        f"Статус: {STATUS_LABELS.get(order['status'], order['status'])}",
        f"Услуга: {order['service']}",
        f"Описание: {order['description']}",
        f"Бюджет: {order['budget']}",
        f"Срок: {order['deadline']}",
        f"Контакт: {order['contact']}",
        f"Дата: {_format_created_at(order['created_at'])}",
    ]
    if include_user:
        username = f"@{order['username']}" if order.get("username") else "не указан"
        lines.extend(
            [
                "",
                f"Клиент: {order['full_name']}",
                f"Username: {username}",
                f"Telegram ID: {order['user_id']}",
            ]
        )
    return "\n".join(lines)


def _admin_order_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⚙️ В работе", callback_data=f"admin:status:{order_id}:in_progress"),
                InlineKeyboardButton("✅ Завершён", callback_data=f"admin:status:{order_id}:completed"),
            ],
            [InlineKeyboardButton("❌ Отменён", callback_data=f"admin:status:{order_id}:cancelled")],
            [InlineKeyboardButton("📋 Все заказы", callback_data="admin:orders")],
        ]
    )


def _format_service_list() -> str:
    lines = ["🛠 Доступные услуги", ""]
    for item in content.SERVICES:
        lines.append(f"• {item['title']}\n  {item['description']}")
    lines.append("\nЧтобы отправить заявку, нажмите «Оформить заказ».")
    return "\n".join(lines)


def _service_by_key(key: str) -> dict[str, str] | None:
    return next((item for item in content.SERVICES if item["key"] == key), None)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user:
        database.upsert_user(user.id, user.username, _user_full_name(user))
        await update.effective_message.reply_text(
            content.WELCOME_TEXT,
            reply_markup=main_menu_keyboard(user.id),
        )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "Команды бота:\n"
        "/start — главное меню\n"
        "/order — оформить заказ\n"
        "/myorders — посмотреть свои заявки\n"
        "/help — помощь\n"
        "/cancel — отменить заполнение заявки\n"
    )
    if update.effective_user and update.effective_user.id in settings.ADMIN_IDS:
        text += "/admin — панель администратора\n"
    await update.effective_message.reply_text(text, reply_markup=main_menu_keyboard(update.effective_user.id))


async def show_services(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        _format_service_list(),
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📝 Оформить заказ", callback_data="menu:order")],
             [InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")]]
        ),
    )


async def show_portfolio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not content.PORTFOLIO_ITEMS:
        await update.effective_message.reply_text(
            "Портфолио пока заполняется. Загляните позже или свяжитесь со мной через раздел «Контакты».",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("📞 Контакты", callback_data="menu:contact")],
                 [InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")]]
            ),
        )
        return

    await update.effective_message.reply_text("🗂 Мои работы\n\nНиже представлены проекты:")
    base_dir = Path(__file__).resolve().parent
    for index, item in enumerate(content.PORTFOLIO_ITEMS, start=1):
        text = f"{index}. {item['title']}\n\n{item['description']}"
        if item.get("link"):
            text += f"\n\n🔗 {item['link']}"
        photo = (item.get("photo") or "").strip()
        try:
            if photo:
                if photo.startswith(("https://", "http://")):
                    await update.effective_message.reply_photo(photo=photo, caption=text[:1024])
                else:
                    photo_path = (base_dir / photo).resolve()
                    if base_dir not in photo_path.parents and photo_path != base_dir:
                        raise ValueError("Путь к фотографии должен находиться внутри проекта.")
                    if photo_path.is_file():
                        with photo_path.open("rb") as photo_file:
                            await update.effective_message.reply_photo(photo=photo_file, caption=text[:1024])
                    else:
                        await update.effective_message.reply_text(text)
            else:
                await update.effective_message.reply_text(text)
        except (TelegramError, OSError, ValueError) as exc:
            logger.warning("Не удалось отправить изображение портфолио %s: %s", index, exc)
            await update.effective_message.reply_text(text)

    await update.effective_message.reply_text(
        "Хотите обсудить похожий проект?",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📝 Оформить заказ", callback_data="menu:order")],
             [InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")]]
        ),
    )


async def show_about(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        f"👤 {content.OWNER_NAME}\n\n{content.OWNER_BIO}",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📞 Контакты", callback_data="menu:contact")],
             [InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")]]
        ),
    )


async def show_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = ["📞 Контакты", ""]
    if content.CONTACT_USERNAME and content.CONTACT_USERNAME != "your_telegram":
        lines.append(f"Telegram: @{content.CONTACT_USERNAME.lstrip('@')}")
    if content.CONTACT_PHONE and "XX" not in content.CONTACT_PHONE:
        lines.append(f"Телефон: {content.CONTACT_PHONE}")
    if content.CONTACT_EMAIL and content.CONTACT_EMAIL != "your@email.com":
        lines.append(f"Email: {content.CONTACT_EMAIL}")
    if content.WEBSITE_URL:
        lines.append(f"Сайт: {content.WEBSITE_URL}")
    if len(lines) == 2:
        lines.append("Контактные данные ещё не добавлены владельцем бота.")

    buttons = []
    if content.CONTACT_USERNAME and content.CONTACT_USERNAME != "your_telegram":
        buttons.append([InlineKeyboardButton("Написать в Telegram", url=f"https://t.me/{content.CONTACT_USERNAME.lstrip('@')}")])
    if content.WEBSITE_URL.startswith(("https://", "http://")):
        buttons.append([InlineKeyboardButton("Открыть сайт", url=content.WEBSITE_URL)])
    buttons.append([InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")])
    await update.effective_message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))


async def show_faq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = "❓ Частые вопросы\n\n" + "\n\n".join(
        f"**{question}**\n{answer}" for question, answer in content.FAQ_ITEMS
    )
    # Plain text is used intentionally; Telegram Markdown parsing is not enabled.
    text = text.replace("**", "")
    await update.effective_message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📞 Задать вопрос", callback_data="menu:contact")],
             [InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")]]
        ),
    )


async def show_my_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    orders = database.get_user_orders(user.id, limit=10)
    if not orders:
        await update.effective_message.reply_text(
            "У вас пока нет заказов.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("📝 Оформить первый заказ", callback_data="menu:order")],
                 [InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")]]
            ),
        )
        return

    buttons = []
    for order in orders:
        buttons.append(
            [InlineKeyboardButton(
                f"№{order['id']} · {STATUS_LABELS.get(order['status'], order['status'])}",
                callback_data=f"user:order:{order['id']}",
            )]
        )
    buttons.append([InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")])
    await update.effective_message.reply_text("📦 Ваши последние заказы:", reply_markup=InlineKeyboardMarkup(buttons))


async def start_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
        message = update.callback_query.message
    else:
        message = update.effective_message
    user = update.effective_user
    if user:
        database.upsert_user(user.id, user.username, _user_full_name(user))
    context.user_data[DRAFT_KEY] = {}
    keyboard = [
        [InlineKeyboardButton(item["title"], callback_data=f"order:service:{item['key']}")]
        for item in content.SERVICES
    ]
    keyboard.append([InlineKeyboardButton("❌ Отмена", callback_data="order:cancel")])
    await message.reply_text("📝 Какую услугу вы хотите заказать?", reply_markup=InlineKeyboardMarkup(keyboard))
    return CHOOSE_SERVICE


async def choose_service(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    key = query.data.split(":", maxsplit=2)[-1]
    service = _service_by_key(key)
    if not service:
        await query.message.reply_text("Не удалось определить услугу. Нажмите /order и попробуйте ещё раз.")
        return ConversationHandler.END

    context.user_data.setdefault(DRAFT_KEY, {})["service"] = service["title"]
    await query.message.reply_text(
        f"Вы выбрали: {service['title']}\n\nОпишите, пожалуйста, что именно нужно сделать. "
        "Можно указать функции, пожелания и важные детали."
    )
    return DESCRIPTION


async def receive_description(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    description = (update.effective_message.text or "").strip()
    if len(description) < 5:
        await update.effective_message.reply_text("Добавьте немного подробностей (минимум 5 символов).")
        return DESCRIPTION
    if len(description) > 1500:
        await update.effective_message.reply_text("Описание слишком длинное. Сократите его до 1500 символов.")
        return DESCRIPTION
    context.user_data[DRAFT_KEY]["description"] = description
    await update.effective_message.reply_text(
        "💰 Какой бюджет вы планируете? Можно указать диапазон или пропустить этот шаг.",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Пропустить", callback_data="order:skip_budget")],
             [InlineKeyboardButton("❌ Отмена", callback_data="order:cancel")]]
        ),
    )
    return BUDGET


async def receive_budget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    value = (update.effective_message.text or "").strip()
    if len(value) > 120:
        await update.effective_message.reply_text("Укажите бюджет короче (до 120 символов).")
        return BUDGET
    context.user_data[DRAFT_KEY]["budget"] = value or "Не указан"
    await update.effective_message.reply_text(
        "📅 Когда нужен результат? Укажите дату или примерный срок.",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Пока не знаю", callback_data="order:skip_deadline")],
             [InlineKeyboardButton("❌ Отмена", callback_data="order:cancel")]]
        ),
    )
    return DEADLINE


async def skip_budget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    context.user_data[DRAFT_KEY]["budget"] = "Не указан"
    await update.callback_query.message.reply_text(
        "📅 Когда нужен результат? Укажите дату или примерный срок.",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Пока не знаю", callback_data="order:skip_deadline")],
             [InlineKeyboardButton("❌ Отмена", callback_data="order:cancel")]]
        ),
    )
    return DEADLINE


async def receive_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    value = (update.effective_message.text or "").strip()
    if len(value) > 120:
        await update.effective_message.reply_text("Укажите срок короче (до 120 символов).")
        return DEADLINE
    context.user_data[DRAFT_KEY]["deadline"] = value or "Не указан"
    await _ask_contact(update.effective_message, "📱 Отправьте номер телефона для связи. Можно написать его текстом или поделиться контактом.")
    return CONTACT


async def skip_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    context.user_data[DRAFT_KEY]["deadline"] = "Не указан"
    await _ask_contact(
        update.callback_query.message,
        "📱 Отправьте номер телефона для связи. Можно написать его текстом или поделиться контактом.",
    )
    return CONTACT


async def _ask_contact(message: Any, text: str) -> None:
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📱 Поделиться номером", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await message.reply_text(
        text,
        reply_markup=keyboard,
    )


async def receive_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if message.contact:
        if message.contact.user_id and message.contact.user_id != update.effective_user.id:
            await message.reply_text("Пожалуйста, отправьте именно свой номер или введите его текстом.")
            return CONTACT
        contact = message.contact.phone_number
    else:
        contact = (message.text or "").strip()

    if not contact or len(contact) < 5 or len(contact) > 120:
        await message.reply_text("Не удалось распознать номер. Введите его ещё раз, например +998901234567.")
        return CONTACT

    draft = context.user_data[DRAFT_KEY]
    draft["contact"] = contact
    summary = (
        "Проверьте заявку перед отправкой:\n\n"
        f"Услуга: {draft['service']}\n"
        f"Описание: {draft['description']}\n"
        f"Бюджет: {draft.get('budget', 'Не указан')}\n"
        f"Срок: {draft.get('deadline', 'Не указан')}\n"
        f"Контакт: {contact}"
    )
    await message.reply_text(
        summary,
        reply_markup=ReplyKeyboardRemove(),
    )
    await message.reply_text(
        "Отправить эту заявку?",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("✅ Отправить заказ", callback_data="order:confirm")],
             [InlineKeyboardButton("🔄 Заполнить заново", callback_data="order:restart")],
             [InlineKeyboardButton("❌ Отмена", callback_data="order:cancel")]]
        ),
    )
    return CONFIRM


async def restart_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await start_order(update, context)


async def confirm_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get(DRAFT_KEY)
    user = update.effective_user
    if not draft or not user:
        await query.message.reply_text("Данные заявки не найдены. Начните заново командой /order.")
        return ConversationHandler.END

    try:
        order = database.create_order(
            {
                "user_id": user.id,
                "username": user.username,
                "full_name": _user_full_name(user),
                "service": draft["service"],
                "description": draft["description"],
                "budget": draft.get("budget", "Не указан"),
                "deadline": draft.get("deadline", "Не указан"),
                "contact": draft["contact"],
                "status": "new",
            }
        )
    except Exception:
        logger.exception("Не удалось сохранить заявку пользователя %s", user.id)
        await query.message.reply_text("Не удалось сохранить заказ из-за технической ошибки. Попробуйте позже.")
        return ConversationHandler.END

    context.user_data.pop(DRAFT_KEY, None)
    await query.message.reply_text(
        f"✅ Заявка №{order['id']} успешно отправлена!\n"
        "Владелец получил уведомление и свяжется с вами.\n\n"
        "Статус заявки можно посмотреть в разделе «Мои заказы».",
        reply_markup=main_menu_keyboard(user.id),
    )

    admin_text = (
        "🔔 НОВЫЙ ЗАКАЗ\n\n"
        + _format_order(order, include_user=True)
    )
    sent_to_admin = False
    for admin_id in settings.ADMIN_IDS:
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=admin_text,
                reply_markup=_admin_order_keyboard(order["id"]),
            )
            sent_to_admin = True
        except TelegramError as exc:
            logger.warning("Не удалось уведомить администратора %s о заказе %s: %s", admin_id, order["id"], exc)
    if not settings.ADMIN_IDS:
        logger.warning("ADMIN_IDS не настроен: заказ %s сохранён, но уведомить администратора некому.", order["id"])
    elif not sent_to_admin:
        logger.error("Ни одному администратору не удалось отправить уведомление о заказе %s", order["id"])
    return ConversationHandler.END


async def cancel_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop(DRAFT_KEY, None)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            "Заполнение заявки отменено.",
            reply_markup=main_menu_keyboard(update.effective_user.id),
        )
    elif update.effective_message:
        await update.effective_message.reply_text(
            "Заполнение заявки отменено.",
            reply_markup=ReplyKeyboardRemove(),
        )
        await update.effective_message.reply_text("Главное меню:", reply_markup=main_menu_keyboard(update.effective_user.id))
    return ConversationHandler.END


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or user.id not in settings.ADMIN_IDS:
        if update.callback_query:
            await update.callback_query.answer("Доступ запрещён.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("Эта команда доступна только администратору.")
        return

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📋 Последние заказы", callback_data="admin:orders")],
            [InlineKeyboardButton("📊 Статистика", callback_data="admin:stats")],
            [InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")],
        ]
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text("🔐 Панель администратора", reply_markup=keyboard)
    else:
        await update.effective_message.reply_text("🔐 Панель администратора", reply_markup=keyboard)


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data
    user = update.effective_user

    if data == "menu:home":
        await query.message.reply_text("Главное меню:", reply_markup=main_menu_keyboard(user.id))
        return
    if data == "menu:portfolio":
        await show_portfolio(update, context)
        return
    if data == "menu:services":
        await show_services(update, context)
        return
    if data == "menu:myorders":
        await show_my_orders(update, context)
        return
    if data == "menu:about":
        await show_about(update, context)
        return
    if data == "menu:contact":
        await show_contact(update, context)
        return
    if data == "menu:faq":
        await show_faq(update, context)
        return

    if data == "admin:panel":
        if user.id not in settings.ADMIN_IDS:
            await query.message.reply_text("Доступ запрещён.")
            return
        keyboard = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📋 Последние заказы", callback_data="admin:orders")],
                [InlineKeyboardButton("📊 Статистика", callback_data="admin:stats")],
                [InlineKeyboardButton("⬅️ В меню", callback_data="menu:home")],
            ]
        )
        await query.message.reply_text("🔐 Панель администратора", reply_markup=keyboard)
        return
    if data == "admin:stats":
        if user.id not in settings.ADMIN_IDS:
            await query.message.reply_text("Доступ запрещён.")
            return
        stats = database.get_stats()
        text = (
            "📊 Статистика бота\n\n"
            f"Пользователей: {stats['users']}\n"
            f"Всего заказов: {stats['total_orders']}\n"
            f"Новых: {stats['new_orders']}\n"
            f"В работе: {stats['active_orders']}\n"
            f"Завершённых: {stats['completed_orders']}"
        )
        await query.message.reply_text(
            text,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ В панель", callback_data="admin:panel")]]),
        )
        return
    if data == "admin:orders":
        if user.id not in settings.ADMIN_IDS:
            await query.message.reply_text("Доступ запрещён.")
            return
        orders = database.get_recent_orders(limit=10)
        if not orders:
            await query.message.reply_text("Заказов пока нет.")
            return
        buttons = [
            [InlineKeyboardButton(
                f"№{order['id']} · {order['service'][:28]} · {STATUS_LABELS.get(order['status'], order['status'])}",
                callback_data=f"admin:open:{order['id']}",
            )]
            for order in orders
        ]
        buttons.append([InlineKeyboardButton("⬅️ В панель", callback_data="admin:panel")])
        await query.message.reply_text("📋 Последние заказы:", reply_markup=InlineKeyboardMarkup(buttons))
        return
    if data.startswith("admin:open:"):
        if user.id not in settings.ADMIN_IDS:
            await query.message.reply_text("Доступ запрещён.")
            return
        try:
            order_id = int(data.split(":")[2])
        except (ValueError, IndexError):
            await query.message.reply_text("Некорректный номер заказа.")
            return
        order = database.get_order(order_id)
        if not order:
            await query.message.reply_text("Заказ не найден.")
            return
        await query.message.reply_text(_format_order(order, include_user=True), reply_markup=_admin_order_keyboard(order_id))
        return
    if data.startswith("admin:status:"):
        if user.id not in settings.ADMIN_IDS:
            await query.message.reply_text("Доступ запрещён.")
            return
        parts = data.split(":")
        if len(parts) != 4:
            await query.message.reply_text("Некорректные данные статуса.")
            return
        try:
            order_id = int(parts[2])
        except ValueError:
            await query.message.reply_text("Некорректный номер заказа.")
            return
        new_status = parts[3]
        if new_status not in VALID_STATUSES:
            await query.message.reply_text("Неизвестный статус.")
            return
        order = database.update_order_status(order_id, new_status)
        if not order:
            await query.message.reply_text("Заказ не найден.")
            return
        await query.message.reply_text(
            f"Статус заказа №{order_id} изменён: {STATUS_LABELS[new_status]}"
        )
        try:
            await context.bot.send_message(
                chat_id=order["user_id"],
                text=(
                    f"🔔 Обновление по заказу №{order_id}\n\n"
                    f"Новый статус: {STATUS_LABELS[new_status]}"
                ),
            )
        except TelegramError as exc:
            logger.info("Не удалось отправить обновление клиенту по заказу %s: %s", order_id, exc)
        return

    if data.startswith("user:order:"):
        try:
            order_id = int(data.split(":")[2])
        except (ValueError, IndexError):
            await query.message.reply_text("Некорректный номер заказа.")
            return
        order = database.get_order(order_id)
        if not order or order["user_id"] != user.id:
            await query.message.reply_text("Заказ не найден.")
            return
        buttons = []
        if order["status"] == "new":
            buttons.append([InlineKeyboardButton("❌ Отменить заказ", callback_data=f"user:cancel:{order_id}")])
        buttons.append([InlineKeyboardButton("⬅️ К моим заказам", callback_data="menu:myorders")])
        await query.message.reply_text(_format_order(order), reply_markup=InlineKeyboardMarkup(buttons))
        return
    if data.startswith("user:cancel:"):
        try:
            order_id = int(data.split(":")[2])
        except (ValueError, IndexError):
            await query.message.reply_text("Некорректный номер заказа.")
            return
        order = database.cancel_user_order(order_id, user.id)
        if not order:
            await query.message.reply_text(
                "Не удалось отменить заказ. Возможно, он уже взят в работу или не принадлежит вам."
            )
            return
        await query.message.reply_text(f"Заказ №{order_id} отменён.")
        for admin_id in settings.ADMIN_IDS:
            try:
                await context.bot.send_message(
                    chat_id=admin_id,
                    text=f"ℹ️ Клиент отменил заказ №{order_id}.",
                )
            except TelegramError:
                logger.exception("Не удалось уведомить администратора об отмене заказа %s", order_id)
        return


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    if error:
        logger.error(
            "Ошибка при обработке Telegram update: %s",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )


# ConversationHandler must be registered before the generic callback handler.
order_conversation = ConversationHandler(
    entry_points=[
        CommandHandler("order", start_order),
        CallbackQueryHandler(start_order, pattern=r"^menu:order$"),
    ],
    states={
        CHOOSE_SERVICE: [CallbackQueryHandler(choose_service, pattern=r"^order:service:")],
        DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_description)],
        BUDGET: [
            MessageHandler(filters.TEXT & ~filters.COMMAND, receive_budget),
            CallbackQueryHandler(skip_budget, pattern=r"^order:skip_budget$"),
        ],
        DEADLINE: [
            MessageHandler(filters.TEXT & ~filters.COMMAND, receive_deadline),
            CallbackQueryHandler(skip_deadline, pattern=r"^order:skip_deadline$"),
        ],
        CONTACT: [MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.CONTACT, receive_contact)],
        CONFIRM: [
            CallbackQueryHandler(confirm_order, pattern=r"^order:confirm$"),
            CallbackQueryHandler(restart_order, pattern=r"^order:restart$"),
        ],
    },
    fallbacks=[
        CommandHandler("cancel", cancel_order),
        CallbackQueryHandler(cancel_order, pattern=r"^order:cancel$"),
    ],
    allow_reentry=True,
    per_user=True,
    per_chat=True,
)

application: Application = (
    Application.builder()
    .token(settings.BOT_TOKEN)
    .concurrent_updates(False)
    .build()
)
application.add_handler(order_conversation)
application.add_handler(CommandHandler("start", start))
application.add_handler(CommandHandler("help", help_command))
application.add_handler(CommandHandler("myorders", show_my_orders))
application.add_handler(CommandHandler("admin", admin_panel))
application.add_handler(
    CallbackQueryHandler(
        menu_callback,
        pattern=r"^(menu:(?!order$)|admin:|user:)",
    )
)
application.add_error_handler(error_handler)


@asynccontextmanager
async def lifespan(_api: FastAPI):
    """Initialize PTB and register Telegram's webhook on Render."""
    database.init_db()
    await application.initialize()
    await application.start()
    try:
        webhook_url = f"{settings.WEBHOOK_BASE_URL}/telegram/webhook"
        await application.bot.set_webhook(
            url=webhook_url,
            secret_token=settings.TELEGRAM_WEBHOOK_SECRET,
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
        )
        logger.info("Webhook настроен: %s", webhook_url)
        yield
    finally:
        await application.stop()
        await application.shutdown()


api = FastAPI(title="Portfolio Telegram Bot", lifespan=lifespan)


@api.get("/")
async def root() -> dict[str, str]:
    return {"status": "ok", "service": "portfolio-telegram-bot"}


@api.get("/health")
async def health() -> dict[str, str]:
    return {"status": "healthy"}


@api.post("/telegram/webhook")
async def telegram_webhook(request: Request) -> JSONResponse:
    received_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not settings.TELEGRAM_WEBHOOK_SECRET or not hmac.compare_digest(
        received_secret, settings.TELEGRAM_WEBHOOK_SECRET
    ):
        raise HTTPException(status_code=403, detail="Forbidden")

    try:
        payload = await request.json()
        update = Update.de_json(payload, application.bot)
        # Queue updates so ConversationHandler state is processed sequentially.
        # Application.start() runs the queue consumer because concurrent_updates=False.
        await application.update_queue.put(update)
    except (ValueError, TypeError) as exc:
        logger.warning("Некорректный webhook update: %s", exc)
        raise HTTPException(status_code=400, detail="Invalid update") from exc
    except Exception:
        logger.exception("Ошибка обработки Telegram webhook")
        raise HTTPException(status_code=500, detail="Update processing failed")

    return JSONResponse({"ok": True})


if __name__ == "__main__":
    database.init_db()
    if settings.WEBHOOK_BASE_URL:
        import uvicorn

        uvicorn.run(api, host="0.0.0.0", port=settings.PORT, log_level="info")
    else:
        logger.info("Запуск в локальном режиме polling. Для Render задайте WEBHOOK_SECRET.")
        application.run_polling(allowed_updates=Update.ALL_TYPES)
