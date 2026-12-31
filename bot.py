import asyncio
import logging
import re
from urllib.parse import quote
from uuid import uuid4

from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    PreCheckoutQuery,
    ReplyKeyboardMarkup, KeyboardButton,
)

from ai_service import analyze_photo, is_photo_allowed, PhotoModerationUnavailable
from card import generate_xray_card
from config import config, TARIFFS, ALL_TARIFFS, PRO_DAILY_LIMIT
from db import db
from payments.rollypay import create_sbp_invoice
from payments.platega import create_platega_payment, PlategaPaymentResult, PAYMENT_UNAVAILABLE_MESSAGE
from security import ImageValidationError, RateLimiter, esc, parse_ref_id, sanitize_image
from web_server import build_web_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)

bot = Bot(
    token=config.bot_token,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher(storage=MemoryStorage())

scan_limiter = RateLimiter(cooldown_sec=config.scan_cooldown_sec)
support_limiter = RateLimiter(cooldown_sec=30)


class SupportState(StatesGroup):
    waiting_message = State()

class PaymentEmailState(StatesGroup):
    waiting_email = State()

class AdminState(StatesGroup):
    user_search = State()
    ticket_reply = State()
    broadcast_audience = State()
    broadcast_content = State()

def reply_menu(user_id: int) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text="⚡ Сканировать фото")], [KeyboardButton(text="👤 Профиль"), KeyboardButton(text="🎁 Бонусы")], [KeyboardButton(text="📊 История"), KeyboardButton(text="💎 Тарифы")], [KeyboardButton(text="💬 Поддержка"), KeyboardButton(text="📄 Документы")]]
    if config.admin_id and user_id == config.admin_id:
        rows.append([KeyboardButton(text="🛠 Админка")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)

def menu_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚡ Сканировать фото", callback_data="scan_help")], [InlineKeyboardButton(text="👤 Профиль", callback_data="profile"), InlineKeyboardButton(text="🎁 Бонусы", callback_data="bonuses")], [InlineKeyboardButton(text="📊 История", callback_data="history"), InlineKeyboardButton(text="💎 Тарифы", callback_data="tariffs:0")], [InlineKeyboardButton(text="💬 Поддержка", callback_data="support"), InlineKeyboardButton(text="📄 Документы", callback_data="documents")]])

OFFER_TEXT = ("<b>Оферта и условия</b>\n\nСервис предоставляет развлекательно-информационный анализ стиля по фотографии. Бесплатная карточка содержит краткий результат; оплата открывает полный цифровой разбор. Возврат возможен при техническом сбое, если отчёт не доставлен. Отправляя фото, вы подтверждаете право на его передачу для анализа. Поддержка доступна через кнопку «💬 Поддержка».")

def consent_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Пользовательское соглашение", url=config.terms_url)], [InlineKeyboardButton(text="Политика конфиденциальности", url=config.privacy_url)], [InlineKeyboardButton(text="✅ Принять и продолжить", callback_data="offer_accept")]])

def support_contact_button() -> InlineKeyboardButton | None:
    contact = config.support_contact.strip()
    if contact.startswith("@"):
        return InlineKeyboardButton(text="✍️ Написать обращение", url=f"https://t.me/{contact[1:]}")
    if contact and "@" in contact:
        return InlineKeyboardButton(text="Контакт поддержки", callback_data="support_contact_show")
    return None

def documents_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="Пользовательское соглашение", url=config.terms_url)], [InlineKeyboardButton(text="Политика конфиденциальности", url=config.privacy_url)], [InlineKeyboardButton(text="Поддержка", callback_data="support")], [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)

def support_contact_kb() -> InlineKeyboardMarkup:
    rows = []
    button = support_contact_button()
    if button: rows.append([button])
    rows.extend([[InlineKeyboardButton(text="Оставить обращение в боте", callback_data="support_form")], [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def support_contact_text() -> str:
    contact = esc(config.support_contact) if config.support_contact else "не настроен"
    return f"<b>Поддержка</b>\nКонтакт: <code>{contact}</code>\nЕсли нужен ответ внутри бота, нажми «Написать обращение»."

TARIFF_DESCRIPTIONS = {
    "single": "Один полный AI-разбор стиля с 5 шагами улучшений. Результат автоматически выдаётся в боте.",
    "pack_5": "Пять полных AI-разборов стиля с 5 шагами улучшений для каждого. Результаты автоматически выдаются в боте.",
    "pro_30d": f"Доступ PRO на 30 дней: до {PRO_DAILY_LIMIT} полных AI-разборов в день с автоматической выдачей в боте.",
}

def profile_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📊 История", callback_data="history"), InlineKeyboardButton(text="💎 Тарифы", callback_data="tariffs:0")], [InlineKeyboardButton(text="📄 Документы", callback_data="documents")], [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]])

async def require_terms(user_id: int, chat_id: int) -> bool:
    if await db.accepted_terms(user_id): return True
    await bot.send_message(chat_id, "<b>Добро пожаловать в РЕНТГЕН // AI</b>\n\nМы анализируем стиль по фото. Полный разбор — платная цифровая услуга; детали и условия доступны в оферте. Чтобы продолжить, ознакомьтесь и примите условия.", reply_markup=consent_kb())
    return False


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👤 Мой профиль и история", callback_data="profile")],
            [
                InlineKeyboardButton(text="📄 Оферта", callback_data="terms"),
                InlineKeyboardButton(text="💬 Поддержка", callback_data="support"),
            ],
        ]
    )


def paywall_kb(analysis_id: int, tg_id: int, invited_count: int, free_unlocks: int) -> InlineKeyboardMarkup:
    progress = invited_count % 2
    ref_link = f"https://t.me/{config.bot_username}?start=ref_{tg_id}"
    share_url = (
        f"https://t.me/share/url?url={quote(ref_link, safe='')}"
        f"&text={quote('Проверь свой балл в Рентгене', safe='')}"
    )

    rows = []
    if free_unlocks > 0:
        rows.append([
            InlineKeyboardButton(
                text=f"🎁 Открыть бесплатно (доступно: {free_unlocks})",
                callback_data=f"unlock_free:{analysis_id}",
            )
        ])
    for code, tariff in TARIFFS.items():
        rows.append([InlineKeyboardButton(text=f"Выбрать: {tariff['title']} — {tariff['rub']} ₽", callback_data=f"tariff_select:{code}:{analysis_id}")])
    rows.append([
        InlineKeyboardButton(
            text=f"👥 Открыть за 2 друзей ({progress}/2)",
            url=share_url,
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tariff_menu_kb(analysis_id: int = 0) -> InlineKeyboardMarkup:
    rows = []
    for code, tariff in TARIFFS.items():
        rows.append([InlineKeyboardButton(text=f"{tariff['title']} — {tariff['rub']} ₽", callback_data=f"tariff_select:{code}:{analysis_id}")])
    rows.append([InlineKeyboardButton(text="⬅️ К результату" if analysis_id else "⬅️ В меню", callback_data=f"tariffback:{analysis_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tariff_card_text(code: str) -> str:
    tariff = TARIFFS[code]
    return (
        f"<b>{esc(tariff['title'])}</b>\n"
        f"{TARIFF_DESCRIPTIONS[code]}\n\n"
        f"Стоимость: <b>{tariff['rub']} ₽</b> или <b>{tariff['stars']} ⭐</b>."
    )


@dp.callback_query(F.data.startswith("tariff_select:"))
async def cb_tariff_select(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[1] not in TARIFFS or not parts[2].isdigit():
        await callback.answer("Тариф не найден", show_alert=True)
        return
    code, analysis_id = parts[1], int(parts[2])
    if analysis_id:
        analysis = await db.get_analysis(analysis_id)
        if not analysis or int(analysis["tg_id"]) != callback.from_user.id:
            await callback.answer("Скан не найден", show_alert=True)
            return
    tariff = TARIFFS[code]
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Оплатить — {tariff['rub']} ₽", callback_data=f"tariff_buy:{code}:{analysis_id}")],
        [InlineKeyboardButton(text="⬅️ Назад к тарифам", callback_data=f"tariffs:{analysis_id}")],
    ])
    await edit_text_or_caption(callback.message, tariff_card_text(code), keyboard)
    await callback.answer()


async def show_tariff_cards(chat_id: int, analysis_id: int = 0, edit_message: types.Message | None = None):
    intro = (
        "<b>Тарифы</b>\n"
        "Базовая карточка-превью бесплатна: балл, потенциал и сильная сторона.\n\n"
        "Платная услуга — полный AI-разбор стиля с 5 шагами улучшений и автоматической выдачей в боте.\n\n"
        + "\n\n".join(
            f"<b>{esc(TARIFFS[code]['title'])}</b> — {TARIFFS[code]['rub']} ₽ / {TARIFFS[code]['stars']} ⭐\n{TARIFF_DESCRIPTIONS[code]}"
            for code in TARIFFS
        )
        + "\n\nВыбери тариф по цене:"
    )
    if edit_message:
        await edit_text_or_caption(edit_message, intro, tariff_menu_kb(analysis_id))
    else:
        await bot.send_message(chat_id, intro, reply_markup=tariff_menu_kb(analysis_id))


def tariff_payment_kb(code: str, analysis_id: int = 0) -> InlineKeyboardMarkup:
    tariff = TARIFFS[code]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Оплатить (СБП) — {tariff['rub']} ₽", callback_data=f"platega_confirm:{code}:{analysis_id}")],
        [InlineKeyboardButton(text=f"Оплатить Stars — {tariff['stars']} ⭐", callback_data=f"tariffpay:stars:{code}:{analysis_id}")],
        [InlineKeyboardButton(text="⬅️ Назад к тарифам", callback_data=f"tariffs:{analysis_id}")],
    ])


def account_status(user: dict) -> str:
    until = user.get("subscription_until")
    if until:
        try:
            from datetime import datetime
            value = until if isinstance(until, datetime) else datetime.fromisoformat(str(until))
            now = datetime.now(value.tzinfo) if value.tzinfo else datetime.now()
            until_text = value.strftime("%d.%m.%Y") if value > now else "не активна"
        except ValueError:
            until_text = esc(until)
    else:
        until_text = "не активна"
    return f"Доступно разборов: <b>{int(user.get('credits') or 0)}</b>\nPRO-подписка: <b>{until_text}</b>"


async def main_menu_text(user_id: int) -> str:
    return "<b>РЕНТГЕН // AI</b>\nКодовое слово: Пейпинг\nВыбери действие или отправь фото.\n\n" + account_status(await db.get_user(user_id))


async def open_full_scan(chat_id: int, user_id: int, analysis_id: int):
    analysis = await db.get_analysis(analysis_id)
    if not analysis or int(analysis["tg_id"]) != int(user_id):
        await bot.send_message(chat_id, "Скан не найден.")
        return
    if analysis["is_unlocked"]:
        await send_full_report(chat_id, analysis_id)
        return
    access = await db.can_use_full_scan(user_id)
    if access == "limit":
        await bot.send_message(chat_id, f"Дневной лимит PRO — {PRO_DAILY_LIMIT} полных разборов — достигнут. Он обновится завтра.", reply_markup=tariff_menu_kb(analysis_id))
        return
    if access == "paywall":
        await bot.send_message(chat_id, "Баланс разборов закончился. Выбери тариф:", reply_markup=tariff_menu_kb(analysis_id))
        return
    result = await db.consume_full_scan(user_id, analysis_id)
    if result == "already_unlocked":
        await send_full_report(chat_id, analysis_id)
    elif result in ("pro", "credit"):
        await send_full_report(chat_id, analysis_id)
    elif result == "limit":
        await bot.send_message(chat_id, f"Дневной лимит PRO — {PRO_DAILY_LIMIT} полных разборов — достигнут. Он обновится завтра.", reply_markup=tariff_menu_kb(analysis_id))
    elif result == "paywall":
        await bot.send_message(chat_id, "Баланс разборов закончился. Выбери тариф:", reply_markup=tariff_menu_kb(analysis_id))
    else:
        await bot.send_message(chat_id, "Скан не найден.")


async def send_full_report(chat_id: int, analysis_id: int):
    row = await db.get_analysis(analysis_id)
    if not row:
        return
    await db.unlock_analysis(analysis_id)

    card_buf = await asyncio.to_thread(
        generate_xray_card, row, analysis_id, config.bot_username, False
    )
    full_text = f"<b>Полный разбор #{analysis_id}</b>\n\n{esc(row['full_report'])}"

    # Лимит подписи к фото в Telegram — 1024 символа
    if len(full_text) <= 1000:
        await bot.send_photo(
            chat_id=chat_id,
            photo=BufferedInputFile(card_buf.getvalue(), filename=f"xray_{analysis_id}.png"),
            caption=full_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚡ Новый скан", callback_data="scan_help"), InlineKeyboardButton(text="📊 В историю", callback_data="history")], [InlineKeyboardButton(text="👥 Позвать друга", callback_data="bonuses")], [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]]),
        )
    else:
        await bot.send_photo(
            chat_id=chat_id,
            photo=BufferedInputFile(card_buf.getvalue(), filename=f"xray_{analysis_id}.png"),
            caption=f"<b>Полный разбор #{analysis_id}</b>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚡ Новый скан", callback_data="scan_help"), InlineKeyboardButton(text="📊 В историю", callback_data="history")], [InlineKeyboardButton(text="👥 Позвать друга", callback_data="bonuses")], [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]]),
        )
        await bot.send_message(chat_id=chat_id, text=full_text)


@dp.error()
async def global_error_handler(event: ErrorEvent):
    logger.exception("Unhandled error in update handler: %s", event.exception)


@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    args = (message.text or "").split(maxsplit=1)
    ref_id = parse_ref_id(args[1]) if len(args) > 1 else None

    await db.get_or_create_user(message.from_user.id, message.from_user.username, ref_id)
    if not await db.accepted_terms(message.from_user.id):
        await message.answer("<b>Добро пожаловать в РЕНТГЕН // AI</b>\n\nМы анализируем стиль по фото. Полный разбор — платная цифровая услуга; детали и условия доступны в оферте. Чтобы продолжить, ознакомьтесь и примите условия.", reply_markup=consent_kb())
        await message.answer("Меню появится после принятия условий.", reply_markup=reply_menu(message.from_user.id))
        return
    await message.answer(await main_menu_text(message.from_user.id), reply_markup=menu_inline())
    await message.answer("Выбери действие ниже или отправь фото.", reply_markup=reply_menu(message.from_user.id))

@dp.callback_query(F.data == "offer_read")
async def offer_read(callback: types.CallbackQuery):
    await callback.message.edit_text(OFFER_TEXT, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Пользовательское соглашение", url=config.terms_url)], [InlineKeyboardButton(text="Политика конфиденциальности", url=config.privacy_url)], [InlineKeyboardButton(text="⬅️ Назад", callback_data="offer_back")]]))
    await callback.answer()

@dp.callback_query(F.data == "offer_back")
async def offer_back(callback: types.CallbackQuery):
    await callback.message.edit_text("Чтобы пользоваться ботом, примите условия оферты.", reply_markup=consent_kb())
    await callback.answer()

@dp.callback_query(F.data == "offer_accept")
async def offer_accept(callback: types.CallbackQuery):
    await db.accept_terms(callback.from_user.id)
    await callback.message.edit_text(await main_menu_text(callback.from_user.id), reply_markup=menu_inline())
    await callback.message.answer("Меню", reply_markup=reply_menu(callback.from_user.id))
    await callback.answer("Условия приняты")


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Действие отменено. Можешь отправить фото для нового разбора.")


async def _send_profile(tg_id: int, username: str | None, chat_id: int):
    await db.get_or_create_user(tg_id, username)
    user = await db.get_user(tg_id)
    history = await db.get_user_history(tg_id)
    ref_link = f"https://t.me/{config.bot_username}?start=ref_{tg_id}"

    lines = []
    for item in history:
        mark = "🔓" if item["is_unlocked"] else "🔒"
        lines.append(f"{mark} #{item['id']} — <b>{item['score']:.1f}/10</b> ({esc(item['archetype'])})")
    hist_text = "\n".join(lines) if lines else "Пока нет сканов — отправь первое фото."

    await bot.send_message(
        chat_id=chat_id,
        text=(
            "<b>Твой профиль</b>\n\n"
            f"{account_status(user)}\n\n"
            f"Приглашено друзей: <b>{user['invited_count']}</b>\n"
            f"Бесплатных открытий: <b>{user['free_unlocks']}</b>\n"
            f"Реферальная ссылка:\n<code>{esc(ref_link)}</code>\n\n"
            f"<b>Последние сканы:</b>\n{hist_text}"
        ), reply_markup=profile_kb(),
    )


@dp.message(Command("profile"))
async def cmd_profile(message: types.Message, state: FSMContext):
    await state.clear()
    if not await require_terms(message.from_user.id, message.chat.id): return
    await _send_profile(message.from_user.id, message.from_user.username, message.chat.id)


@dp.callback_query(F.data == "profile")
async def cb_profile(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    await _send_profile(callback.from_user.id, callback.from_user.username, callback.message.chat.id)
    await callback.answer()


@dp.message(Command("terms"))
async def cmd_terms(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "<b>Условия использования (Оферта)</b>\n\n"
        "Официальное пользовательское соглашение и политика конфиденциальности доступны по кнопкам ниже.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Пользовательское соглашение", url=config.terms_url)], [InlineKeyboardButton(text="Политика конфиденциальности", url=config.privacy_url)]]),
    )

@dp.message(Command("tariffs"))
async def cmd_tariffs(message: types.Message, state: FSMContext):
    await state.clear()
    await show_tariff_cards(message.chat.id)


@dp.callback_query(F.data == "terms")
async def cb_terms(callback: types.CallbackQuery):
    await callback.message.edit_text(OFFER_TEXT, reply_markup=documents_kb())
    await callback.answer()

@dp.callback_query(F.data == "documents")
async def cb_documents(callback: types.CallbackQuery):
    await callback.message.edit_text("<b>Документы</b>\nОфициальные условия сервиса и политика обработки данных.", reply_markup=documents_kb())
    await callback.answer()

@dp.message(Command("privacy"))
async def cmd_privacy(message: types.Message):
    await message.answer("Политика конфиденциальности:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть политику конфиденциальности", url=config.privacy_url)]]))


async def show_support_contact(chat_id: int):
    await bot.send_message(chat_id, support_contact_text(), reply_markup=support_contact_kb())


@dp.message(Command("help"))
@dp.message(Command("support"))
@dp.message(Command("paysupport"))
async def cmd_support(message: types.Message, state: FSMContext):
    await state.clear()
    await show_support_contact(message.chat.id)


@dp.callback_query(F.data == "support")
async def cb_support(callback: types.CallbackQuery):
    await callback.message.edit_text(support_contact_text(), reply_markup=support_contact_kb())
    await callback.answer()

@dp.callback_query(F.data == "support_contact_show")
async def cb_support_contact_show(callback: types.CallbackQuery):
    contact = esc(config.support_contact or "не настроен")
    await callback.answer(contact, show_alert=True)

@dp.callback_query(F.data == "support_form")
async def cb_support_form(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(SupportState.waiting_message)
    await callback.message.answer(
        "<b>Поддержка X-RAY</b>\n\n"
        "Опиши свой вопрос одним сообщением (если вопрос по оплате — укажи номер счёта или скана).\n"
        "Для отмены нажми кнопку ниже.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="support_cancel")]])
    )
    await callback.answer()

@dp.callback_query(F.data == "support_cancel")
async def support_cancel(callback: types.CallbackQuery, state: FSMContext):
    await state.clear(); await callback.message.edit_text("Обращение отменено."); await callback.answer()


@dp.message(SupportState.waiting_message, F.text)
async def process_support_ticket(message: types.Message, state: FSMContext):
    wait = support_limiter.check(message.from_user.id)
    if wait > 0:
        await message.answer(f"Подожди {wait} сек. перед следующим обращением.")
        return

    text = message.text.strip()[:1000]
    await db.get_or_create_user(message.from_user.id, message.from_user.username)
    ticket_id = await db.save_support_ticket(message.from_user.id, text)
    await state.clear()

    await message.answer(f"✅ Обращение #{ticket_id} принято. Ответим в течение 24 часов.")
    if config.admin_id:
        safe_user = esc(message.from_user.username or "без_юзернейма")
        try:
            await bot.send_message(
                config.admin_id,
                f"📩 <b>Новый тикет #{ticket_id}</b>\n"
                f"От: @{safe_user} (ID: <code>{message.from_user.id}</code>)\n\n"
                f"{esc(text)}\n\n"
                f"<i>Ответить: /reply {ticket_id} ваш ответ</i>",
            )
        except Exception as exc:
            logger.warning("Failed to notify admin on ticket #%s: %s", ticket_id, exc)


@dp.message(Command("reply"))
async def cmd_admin_reply(message: types.Message):
    if not config.admin_id or message.from_user.id != config.admin_id:
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer("Формат: <code>/reply &lt;id_тикета&gt; &lt;текст ответа&gt;</code>")
        return

    ticket_id = int(parts[1])
    answer_text = parts[2].strip()[:1500]
    ticket = await db.get_ticket(ticket_id)
    if not ticket:
        await message.answer(f"Тикет #{ticket_id} не найден.")
        return

    try:
        await bot.send_message(
            ticket["tg_id"],
            f"💬 <b>Ответ поддержки по обращению #{ticket_id}:</b>\n\n{esc(answer_text)}",
        )
        await db.close_ticket(ticket_id)
        await message.answer(f"✅ Ответ по тикету #{ticket_id} отправлен.")
    except Exception as exc:
        await message.answer(f"Не удалось доставить ответ: {esc(type(exc).__name__)}")


@dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if not config.admin_id or message.from_user.id != config.admin_id:
        return
    s = await db.get_stats()
    mode_db = "Supabase/PostgreSQL" if config.is_postgres else "SQLite"
    mode_ai = "Gemini Vision" if config.gemini_api_key else "MOCK"
    mode_pay = "LIVE" if config.platega_enabled else "заглушка"
    await message.answer(
        "<b>Статистика X-RAY</b>\n\n"
        f"БД: <b>{mode_db}</b> | AI: <b>{mode_ai}</b> | Platega: <b>{mode_pay}</b>\n\n"
        f"Пользователей: <b>{s['users']}</b>\n"
        f"Сканов: <b>{s['scans']}</b>\n"
        f"Оплачено заказов: <b>{s['paid']}</b>\n"
        f"Выручка Stars: <b>{s['stars_sum']} ⭐</b>\n"
        f"Выручка СБП: <b>{s['sbp_sum']} ₽</b>\n"
        f"Открытых тикетов: <b>{s['open_tickets']}</b>"
    )


@dp.message(F.photo)
async def handle_photo(message: types.Message):
    tg_id = message.from_user.id
    await db.get_or_create_user(tg_id, message.from_user.username)
    if not await require_terms(tg_id, message.chat.id): return
    wait = scan_limiter.check(tg_id)
    if wait > 0:
        await message.answer(f"⏳ Подожди {wait} сек. перед следующим сканом.")
        return

    photo = message.photo[-1]
    if photo.file_size and photo.file_size > config.max_photo_bytes:
        await message.answer("Фото слишком тяжёлое. Отправь обычное сжатое фото.")
        return

    await db.get_or_create_user(tg_id, message.from_user.username)
    status = await message.answer("⏳ Сканирую образ, свет и детали...")

    try:
        file = await bot.get_file(photo.file_id)
        downloaded = await bot.download_file(file.file_path)
        raw_bytes = downloaded.read()
        clean_jpeg = await asyncio.to_thread(sanitize_image, raw_bytes, config.max_photo_bytes)
    except ImageValidationError as err:
        await status.delete()
        await message.answer(f"⚠️ {esc(err)}")
        return
    except Exception as exc:
        logger.warning("Photo download/sanitize failed: %s", type(exc).__name__)
        await status.delete()
        await message.answer("Не удалось обработать фото. Попробуй отправить другое.")
        return

    try:
        allowed = await is_photo_allowed(clean_jpeg)
    except PhotoModerationUnavailable as exc:
        logger.warning("Photo moderation unavailable: %s", type(exc).__name__)
        allowed = False
    if not allowed:
        await status.delete()
        await message.answer("⚠️ Не удалось проверить фото или оно не подходит для анализа. Отправь обычное фото в одежде при хорошем освещении.")
        return

    # message.caption и прочие поля юзера намеренно НЕ передаются в AI
    result = await analyze_photo(clean_jpeg)
    analysis_id = await db.save_analysis(tg_id, result)

    # Реферальный скан засчитывается только после успешной проверки фото.
    reward = await db.mark_scanned_and_reward_referrer(tg_id)
    if reward:
        try:
            text = (
                "🎁 По твоей ссылке 2-й друг сделал скан! Тебе начислено +1 бесплатное открытие."
                if reward["got_reward"]
                else f"👤 По твоей ссылке друг сделал первый скан! Прогресс: {reward['invited_count'] % 2}/2."
            )
            await bot.send_message(reward["ref_id"], text)
        except Exception:
            pass
    user = await db.get_user(tg_id)

    card_buf = await asyncio.to_thread(
        generate_xray_card, result, analysis_id, config.bot_username, True
    )
    await status.delete()
    await message.answer_photo(
        photo=BufferedInputFile(card_buf.getvalue(), filename=f"xray_{analysis_id}_preview.png"),
        caption=(
            f"<b>Вердикт готов:</b> {float(result['score']):.1f} / 10 "
            f"(потенциал {float(result['potential']):.1f})\n"
            f"Типаж: <b>{esc(result['archetype'])}</b>\n\n"
            "Полный разбор ниже можно открыть мгновенно или позвав 2 друзей 👇"
        ),
        reply_markup=paywall_kb(
            analysis_id=analysis_id,
            tg_id=tg_id,
            invited_count=user["invited_count"],
            free_unlocks=user["free_unlocks"],
        ),
    )
    await show_tariff_cards(message.chat.id, analysis_id)


@dp.callback_query(F.data.startswith("unlock_free:"))
async def unlock_free(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    raw_id = callback.data.split(":", 1)[1]
    if not raw_id.isdigit():
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    analysis_id = int(raw_id)

    res = await db.use_free_unlock(callback.from_user.id, analysis_id)
    if res == "ok":
        await callback.answer("Разбор открыт!")
        await send_full_report(callback.message.chat.id, analysis_id)
    elif res == "already_unlocked":
        await callback.answer("Этот разбор уже открыт.", show_alert=True)
    elif res == "no_balance":
        await callback.answer("Недостаточно бесплатных открытий. Пригласи 2 друзей!", show_alert=True)
    else:
        await callback.answer("Скан не найден.", show_alert=True)


def edit_text_or_caption(message: types.Message, text: str, keyboard: InlineKeyboardMarkup):
    if message.photo:
        return message.edit_caption(caption=text, reply_markup=keyboard)
    return message.edit_text(text=text, reply_markup=keyboard)


@dp.callback_query(F.data.startswith("full_scan:"))
async def cb_full_scan(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    raw = callback.data.split(":", 1)[1]
    if not raw.isdigit(): await callback.answer("Некорректный скан", show_alert=True); return
    await callback.answer()
    await open_full_scan(callback.message.chat.id, callback.from_user.id, int(raw))


@dp.callback_query(F.data.startswith("tariffs:"))
async def cb_tariffs(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    raw = callback.data.split(":", 1)[1]
    analysis_id = int(raw) if raw.isdigit() else 0
    await show_tariff_cards(callback.message.chat.id, analysis_id, callback.message)
    await callback.answer()


@dp.callback_query(F.data.startswith("tariffback:"))
async def cb_tariff_back(callback: types.CallbackQuery):
    raw = callback.data.split(":", 1)[1]
    analysis_id = int(raw) if raw.isdigit() else 0
    if analysis_id:
        row = await db.get_analysis(analysis_id)
        user = await db.get_user(callback.from_user.id)
        if row and row["tg_id"] == callback.from_user.id:
            caption = (f"<b>Вердикт готов:</b> {float(row['score']):.1f} / 10 (потенциал {float(row['potential']):.1f})\nТипаж: <b>{esc(row['archetype'])}</b>\n\nПолный разбор можно открыть или позвать 2 друзей 👇")
            await edit_text_or_caption(callback.message, caption, paywall_kb(analysis_id, callback.from_user.id, user["invited_count"], user["free_unlocks"]))
    else:
        await callback.message.edit_text("<b>РЕНТГЕН // AI</b>\nВыбери действие или отправь фото.", reply_markup=menu_inline())
    await callback.answer()


@dp.callback_query(F.data.startswith("tariff:"))
async def cb_tariff(callback: types.CallbackQuery, state: FSMContext):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[1] not in TARIFFS or not parts[2].isdigit(): await callback.answer("Тариф не найден", show_alert=True); return
    code, analysis_id = parts[1], int(parts[2])
    await begin_tariff_purchase(callback, state, code, analysis_id)
    await callback.answer()


async def begin_tariff_purchase(callback: types.CallbackQuery, state: FSMContext, code: str, analysis_id: int):
    tariff = TARIFFS[code]
    if analysis_id:
        analysis = await db.get_analysis(analysis_id)
        if not analysis or int(analysis["tg_id"]) != callback.from_user.id:
            return
    user = await db.get_user(callback.from_user.id)
    if not user or not user.get("email"):
        await state.set_state(PaymentEmailState.waiting_email)
        await state.update_data(tariff_id=code, analysis_id=analysis_id)
        await edit_text_or_caption(
            callback.message,
            f"<b>{esc(tariff['title'])}</b>\nСтоимость по СБП: <b>{tariff['rub']} ₽</b>.\n\nДля продолжения укажи email.",
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="❌ Отмена", callback_data="payment_email_cancel")
            ]]),
        )
        return
    await show_tariff_confirmation(callback.message.chat.id, callback.from_user.id, code, analysis_id, user["email"], callback.message)


async def show_tariff_confirmation(chat_id: int, user_id: int, code: str, analysis_id: int, email: str, message: types.Message | None = None):
    tariff = TARIFFS[code]
    text = (
        f"<b>Подтверждение оплаты</b>\n\n"
        f"Тариф: <b>{esc(tariff['title'])}</b>\n"
        f"СБП: <b>{tariff['rub']} ₽</b>\n"
        f"Telegram Stars: <b>{tariff['stars']} ⭐</b>\n"
        f"Email: <code>{esc(email)}</code>\n\n"
        f"{TARIFF_DESCRIPTIONS[code]}"
    )
    if message:
        await edit_text_or_caption(message, text, tariff_payment_kb(code, analysis_id))
    else:
        await bot.send_message(chat_id, text, reply_markup=tariff_payment_kb(code, analysis_id))


@dp.callback_query(F.data.startswith("tariff_buy:"))
async def cb_tariff_buy(callback: types.CallbackQuery, state: FSMContext):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[1] not in TARIFFS or not parts[2].isdigit():
        await callback.answer("Тариф не найден", show_alert=True); return
    await begin_tariff_purchase(callback, state, parts[1], int(parts[2]))
    await callback.answer()


@dp.message(PaymentEmailState.waiting_email, F.text)
async def process_payment_email(message: types.Message, state: FSMContext):
    email = message.text.strip()
    if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        await message.answer("Проверь email. Нужен формат name@example.com.")
        return
    await db.save_user_email(message.from_user.id, email)
    data = await state.get_data()
    await state.clear()
    tariff_id = data.get("tariff_id", "single")
    if tariff_id not in TARIFFS:
        await message.answer("Тариф не найден. Открой раздел тарифов и попробуй ещё раз.")
        return
    await show_tariff_confirmation(
        message.chat.id,
        message.from_user.id,
        tariff_id,
        int(data.get("analysis_id", 0)),
        email,
    )


@dp.callback_query(F.data == "payment_email_cancel")
async def payment_email_cancel(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await edit_text_or_caption(callback.message, "Ввод email отменён.", tariff_menu_kb())
    await callback.answer()


@dp.callback_query(F.data.startswith("platega_confirm:"))
async def cb_platega_confirm(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[1] not in TARIFFS or not parts[2].isdigit():
        await callback.answer("Некорректный тариф", show_alert=True); return
    code, analysis_id = parts[1], int(parts[2])
    tariff = TARIFFS[code]
    user = await db.get_user(callback.from_user.id)
    if not user or not user.get("email"):
        await callback.answer("Сначала укажи email", show_alert=True)
        await begin_tariff_purchase(callback, dp.fsm.get_context(bot=bot, chat_id=callback.message.chat.id, user_id=callback.from_user.id), code, analysis_id)
        return
    try:
        payment_id = None
        if config.platega_enabled and config.platega_merchant_id and config.platega_api_key:
            payment_id = await db.create_pending_payment(
                callback.from_user.id,
                "platega",
                f"pending_{uuid4().hex}",
                code,
                tariff["rub"],
                "RUB",
            )
        result = await create_platega_payment(
            callback.from_user.id, code, tariff["rub"], user["email"],
            f"Полный AI-разбор стиля — {tariff['title']}",
        )
        if result.available and result.transaction_id and payment_id is not None:
            await db.set_payment_external_id(payment_id, result.transaction_id)
        elif result.available:
            logger.error("Platega returned a payment but no local pending order was created")
            result = PlategaPaymentResult(available=False, message="Не удалось подготовить заказ. Попробуйте позже.")
    except Exception as exc:
        logger.exception("Platega payment setup failed: %s", type(exc).__name__)
        result = PlategaPaymentResult(
            available=False,
            message="Не удалось открыть оплату Platega. Попробуйте позже или обратитесь в поддержку.",
        )
    if result.available and result.payment_url:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Перейти к оплате", url=result.payment_url)]])
        await edit_text_or_caption(callback.message, f"Оплата тарифа «{esc(tariff['title'])}» — {tariff['rub']} ₽", kb)
    else:
        await edit_text_or_caption(
            callback.message,
            result.message or PAYMENT_UNAVAILABLE_MESSAGE,
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Назад к тарифам", callback_data=f"tariffs:{analysis_id}")],
                [InlineKeyboardButton(text="Поддержка", callback_data="support")],
            ]),
        )
    await callback.answer()


@dp.callback_query(F.data.startswith("tariffpay:stars:"))
async def cb_tariff_stars(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    parts = callback.data.split(":")
    if len(parts) != 4 or parts[2] not in TARIFFS or not parts[3].isdigit():
        await callback.answer("Некорректный тариф", show_alert=True); return
    code, analysis_id = parts[2], int(parts[3])
    tariff = TARIFFS[code]
    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title=f"РЕНТГЕН // AI — {tariff['title']}",
        description=f"{tariff['title']}: полный AI-разбор стиля по фото.",
        payload=f"{code}:{callback.from_user.id}:{uuid4().hex[:8]}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=tariff["title"], amount=tariff["stars"])],
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("pay_stars:"))
async def pay_stars(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    await callback.message.answer("Оплата Telegram Stars пока недоступна. Попробуй позже.")
    await callback.answer()


@dp.pre_checkout_query()
async def process_pre_checkout(query: PreCheckoutQuery):
    parts = (query.invoice_payload or "").split(":")
    if len(parts) == 3 and parts[0] in ALL_TARIFFS:
        tariff_code, owner_id, nonce = parts
        tariff = ALL_TARIFFS[tariff_code]
        if not owner_id.isdigit() or len(nonce) != 8 or int(owner_id) != query.from_user.id or query.currency != "XTR" or query.total_amount != tariff["stars"]:
            await query.answer(ok=False, error_message="Параметры тарифа не совпали.")
            return
        await query.answer(ok=True)
        return
    if len(parts) != 3 or parts[0] != "xray" or not parts[1].isdigit() or not parts[2].isdigit():
        await query.answer(ok=False, error_message="Некорректные данные платежа.")
        return

    analysis_id, owner_id = int(parts[1]), int(parts[2])
    if owner_id != query.from_user.id or query.currency != "XTR" or query.total_amount != config.stars_price:
        await query.answer(ok=False, error_message="Параметры оплаты не совпали.")
        return

    an = await db.get_analysis(analysis_id)
    if not an or an["tg_id"] != query.from_user.id:
        await query.answer(ok=False, error_message="Скан не найден.")
        return
    if an["is_unlocked"]:
        await query.answer(ok=False, error_message="Этот разбор уже открыт — оплата не требуется.")
        return

    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def on_successful_payment(message: types.Message):
    sp = message.successful_payment
    parts = (sp.invoice_payload or "").split(":")
    if len(parts) == 3 and parts[0] in ALL_TARIFFS and parts[1].isdigit() and int(parts[1]) == message.from_user.id:
        tariff = ALL_TARIFFS[parts[0]]
        if sp.currency != "XTR" or sp.total_amount != tariff["stars"]:
            logger.error("Stars tariff payment mismatch for user %s", message.from_user.id)
            await message.answer("Не удалось подтвердить параметры оплаты. Напиши в поддержку и приложи чек.")
            return
        created = await db.grant_tariff(message.from_user.id, parts[0], "stars", sp.telegram_payment_charge_id, sp.total_amount, "XTR")
        if created:
            await message.answer("Оплата получена.\n" + account_status(await db.get_user(message.from_user.id)), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📊 История", callback_data="history")], [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]]))
        return
    if len(parts) != 3 or parts[0] != "xray" or not parts[1].isdigit():
        logger.warning("Unexpected payment payload: %s", sp.invoice_payload)
        return

    analysis_id = int(parts[1])
    created = await db.record_stars_payment(
        tg_id=message.from_user.id,
        analysis_id=analysis_id,
        amount=sp.total_amount,
        charge_id=sp.telegram_payment_charge_id,
    )
    if created:
        await send_full_report(message.chat.id, analysis_id)


async def on_tariff_paid(user_id: int, tariff_code: str):
    tariff = ALL_TARIFFS.get(tariff_code)
    if not tariff:
        return
    user = await db.get_user(user_id)
    await bot.send_message(user_id, f"Оплата за тариф «{esc(tariff['title'])}» подтверждена.\n{account_status(user)}", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📊 История", callback_data="history")], [InlineKeyboardButton(text="💎 Тарифы", callback_data="tariffs:0")]]))


@dp.callback_query(F.data.startswith("pay_sbp:"))
async def pay_sbp(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    raw_id = callback.data.split(":", 1)[1]
    if not raw_id.isdigit():
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    analysis_id = int(raw_id)

    an = await db.get_analysis(analysis_id)
    if not an or an["tg_id"] != callback.from_user.id:
        await callback.answer("Скан не найден.", show_alert=True)
        return
    if an["is_unlocked"]:
        await callback.answer("Этот разбор уже открыт!", show_alert=True)
        return

    order_id = await db.create_order(
        tg_id=callback.from_user.id,
        analysis_id=analysis_id,
        provider="rollypay_sbp",
        amount=config.sbp_price_rub,
    )

    try:
        invoice = await create_sbp_invoice(
            order_id=order_id,
            amount_rub=config.sbp_price_rub,
            description=f"Полный разбор стиля #{analysis_id}",
            user_id=callback.from_user.id,
        )
    except Exception as exc:
        logger.exception("Failed to create SBP invoice for order #%s: %s", order_id, exc)
        await callback.answer("Оплата по СБП временно недоступна. Попробуй Stars.", show_alert=True)
        return

    await db.set_order_external_id(order_id, invoice.external_id)

    if invoice.is_mock:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Подтвердить оплату (старый тестовый счёт)",
                        callback_data=f"mock_sbp_ok:{order_id}",
                    )
                ]
            ]
        )
        await callback.message.answer(
            f"<b>Счёт #{order_id} (старый тестовый заказ)</b>\n\n"
            f"Сумма: <b>{config.sbp_price_rub} ₽</b>\n"
            f"Услуга: Полный цифровой разбор стиля #{analysis_id}\n\n"
            "<i>Этот ранее созданный заказ сохранён для совместимости с историей платежей.</i>",
            reply_markup=kb,
        )
    else:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=f"💳 Перейти к оплате ({config.sbp_price_rub} ₽)", url=invoice.pay_url)]]
        )
        await callback.message.answer(
            f"<b>Счёт #{order_id} (СБП)</b>\n\n"
            f"Сумма: <b>{config.sbp_price_rub} ₽</b>\n"
            f"После оплаты полный разбор придёт автоматически.",
            reply_markup=kb,
        )
    await callback.answer()


@dp.callback_query(F.data.startswith("mock_sbp_ok:"))
async def mock_sbp_ok(callback: types.CallbackQuery):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    if not config.rollypay_mock_mode:
        await callback.answer("Тестовый режим отключён.", show_alert=True)
        return

    raw_order_id = callback.data.split(":", 1)[1]
    if not raw_order_id.isdigit():
        await callback.answer("Некорректный заказ.", show_alert=True)
        return
    order_id = int(raw_order_id)

    order = await db.get_order(order_id)
    if not order or order["tg_id"] != callback.from_user.id:
        await callback.answer("Заказ не найден.", show_alert=True)
        return

    updated = await db.mark_order_paid(order_id, external_id=f"mock_rp_{order_id}")
    if not updated:
        await callback.answer("Этот счёт уже оплачен.", show_alert=True)
        return

    await callback.message.edit_text(f"✅ Счёт #{order_id} подтверждён (тест). Выдаю полный разбор...")
    await send_full_report(callback.message.chat.id, updated["analysis_id"])
    await callback.answer("Готово!")


async def fallback_message(message: types.Message):
    txt = (message.text or "").strip()
    if txt == "⚡ Сканировать фото":
        if await require_terms(message.from_user.id, message.chat.id): await scan_help_message(message)
    elif txt == "👤 Профиль":
        if await require_terms(message.from_user.id, message.chat.id): await _send_profile(message.from_user.id, message.from_user.username, message.chat.id)
    elif txt == "🎁 Бонусы":
        if await require_terms(message.from_user.id, message.chat.id): await show_bonuses(message.chat.id, message.from_user.id)
    elif txt == "📊 История":
        if await require_terms(message.from_user.id, message.chat.id): await show_history(message.chat.id, message.from_user.id)
    elif txt == "💬 Поддержка":
        await message.answer(support_contact_text(), reply_markup=support_contact_kb())
    elif txt == "📄 Документы":
        await message.answer("<b>Документы</b>\nОфициальные условия сервиса и политика обработки данных.", reply_markup=documents_kb())
    elif txt == "💎 Тарифы":
        if await require_terms(message.from_user.id, message.chat.id): await show_tariff_cards(message.chat.id)
    elif txt == "🛠 Админка":
        if config.admin_id and message.from_user.id == config.admin_id: await show_admin(message.chat.id)
    else:
        await message.answer("Отправь фото для скана или выбери действие в меню.")

async def scan_help_message(message):
    await message.answer("<b>Подготовь фото</b>\n• мягкий свет спереди\n• камера на уровне лица\n• дистанция 1–2 метра", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]]))

async def start_support_message(message, state):
    await state.set_state(SupportState.waiting_message)
    await message.answer("<b>Поддержка X-RAY</b>\nОпиши вопрос одним сообщением. Для отмены нажми кнопку.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="support_cancel")]]))

async def show_history(chat_id, tg_id):
    rows = await db.get_user_history(tg_id, 10)
    buttons = [[InlineKeyboardButton(text=f"{'🔓' if r['is_unlocked'] else '🔒'} #{r['id']:04d} • {r['score']:.1f}/10", callback_data=f"history_open:{r['id']}")] for r in rows]
    buttons.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")])
    await bot.send_message(chat_id, "<b>Последние сканы</b>" if rows else "Сканов пока нет.", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

async def show_bonuses(chat_id, tg_id):
    user = await db.get_user(tg_id); count = user['invited_count']; progress = count % 2
    bar = "■" * progress + "□" * (2-progress)
    link = f"https://t.me/{config.bot_username}?start=ref_{tg_id}"
    share = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote('Попробуй узнать на сколько ты привлекателен', safe='')}"
    await bot.send_message(chat_id, f"<b>Бонусы</b>\nПрогресс: {bar} {progress}/2\nВсего приглашений: {count}\nБесплатных открытий: {user['free_unlocks']}", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📤 Поделиться с другом", url=share)], [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]]))

@dp.callback_query(F.data == "menu")
async def cb_menu(callback):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    await callback.message.edit_text(await main_menu_text(callback.from_user.id), reply_markup=menu_inline()); await callback.answer()

@dp.callback_query(F.data == "scan_help")
async def cb_scan_help(callback):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    await callback.message.edit_text("<b>Подготовь фото</b>\n• мягкий свет спереди\n• камера на уровне лица\n• дистанция 1–2 метра", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]])); await callback.answer()

@dp.callback_query(F.data == "history")
async def cb_history(callback):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    await show_history(callback.message.chat.id, callback.from_user.id); await callback.answer()

@dp.callback_query(F.data.startswith("history_open:"))
async def cb_history_open(callback):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    raw=callback.data.split(":",1)[1]
    if not raw.isdigit(): await callback.answer("Некорректный скан", show_alert=True); return
    row=await db.get_analysis(int(raw))
    if not row or row['tg_id'] != callback.from_user.id: await callback.answer("Скан не найден", show_alert=True); return
    if row['is_unlocked']: await callback.answer(); await send_full_report(callback.message.chat.id, int(raw)); return
    await callback.answer()
    await open_full_scan(callback.message.chat.id, callback.from_user.id, int(raw))

@dp.callback_query(F.data == "bonuses")
async def cb_bonuses(callback):
    if not await require_terms(callback.from_user.id, callback.message.chat.id): await callback.answer(); return
    await show_bonuses(callback.message.chat.id, callback.from_user.id); await callback.answer()

def is_admin(user_id): return bool(config.admin_id and user_id == config.admin_id)

def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📊 Статистика",callback_data="adm:stats"),InlineKeyboardButton(text="💳 Последние оплаты",callback_data="adm:orders:all:0")],[InlineKeyboardButton(text="👤 Пользователь",callback_data="adm:user"),InlineKeyboardButton(text="📩 Тикеты",callback_data="adm:tickets:0")],[InlineKeyboardButton(text="📢 Рассылка",callback_data="adm:broadcast")]])

async def show_admin(chat_id): await bot.send_message(chat_id,"<b>Админ-панель</b>",reply_markup=admin_kb())

async def admin_stats_text():
    s=await db.admin_stats(); users=s['users'] or 0; conv=(s['payers']*100/users) if users else 0
    tariff_stats=await db.tariff_revenue()
    revenue_lines=[]
    for code,tariff in ALL_TARIFFS.items():
        rub=tariff_stats.get((code,"RUB"),{"count":0,"total":0}); stars=tariff_stats.get((code,"XTR"),{"count":0,"total":0})
        revenue_lines.append(f"{esc(tariff['title'])}: {rub['count']} покупок / {rub['total']} ₽; {stars['count']} / {stars['total']} ⭐")
    return (f"<b>📊 Статистика</b>\nПользователи: {users} (оферту приняли {s['accepted']})\nНовые: {s['new24']} за 24ч / {s['new7']} за 7д\nСканы: {s['scans']} (открыто {s['unlocked']})\nПлатящих: {s['payers']} ({conv:.1f}%)\nStars: {s['stars_count']} оплат / {s['stars_sum']} ⭐\nСБП: {s['sbp_count']} оплат / {s['sbp_sum']} ₽\n<b>Тарифы:</b>\n"+"\n".join(revenue_lines)+f"\nБесплатные открытия: {s['free']}\nТикеты: {(await db.get_stats())['open_tickets']} открытых\nБД: {'Supabase' if config.is_postgres else 'SQLite'} | AI: {'Gemini' if config.gemini_api_key else 'MOCK'} | Platega: {'LIVE' if config.platega_enabled else 'заглушка'}")

@dp.message(Command("admin"))
async def cmd_admin(message):
    if not is_admin(message.from_user.id): return
    await show_admin(message.chat.id)

@dp.callback_query(F.data.startswith("adm:"))
async def admin_callback(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id): return
    data=callback.data.split(":")
    if data[1] in ("home",): await state.clear(); await callback.message.edit_text("<b>Админ-панель</b>",reply_markup=admin_kb())
    elif data[1] == "stats": await callback.message.edit_text(await admin_stats_text(),reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 Обновить",callback_data="adm:stats")],[InlineKeyboardButton(text="⬅️ В админку",callback_data="adm:home")]]))
    elif data[1] == "orders":
        filt=data[2]; off=int(data[3]); orders=await db.admin_orders(filt,off); lines=[]
        for o in orders: lines.append(f"#{o['id']} • ID {o['tg_id']} @{esc(o.get('username') or '—')} • {esc(o['provider'])} {o['amount']} • {esc(o['status'])} • {esc(o['created_at'])}")
        rows=[[InlineKeyboardButton(text="Все",callback_data="adm:orders:all:0"),InlineKeyboardButton(text="Stars",callback_data="adm:orders:stars:0"),InlineKeyboardButton(text="СБП",callback_data="adm:orders:sbp:0"),InlineKeyboardButton(text="Ожидают",callback_data="adm:orders:pending:0")],[InlineKeyboardButton(text="⬅️",callback_data=f"adm:orders:{filt}:{max(0,off-10)}"),InlineKeyboardButton(text="➡️",callback_data=f"adm:orders:{filt}:{off+10}")],[InlineKeyboardButton(text="⬅️ В админку",callback_data="adm:home")]]
        await callback.message.edit_text("<b>Последние оплаты</b>\n"+("\n".join(lines) or "Нет заказов"),reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    elif data[1] == "user": await state.set_state(AdminState.user_search); await callback.message.edit_text("Введи tg_id или @username.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В админку",callback_data="adm:home")]]))
    elif data[1] == "tickets":
        offset=int(data[2]); tickets=await db.admin_tickets(offset); rows=[[InlineKeyboardButton(text=f"#{t['id']} • {t['tg_id']} @{t.get('username') or '—'}",callback_data=f"adm:ticket:{t['id']}")] for t in tickets]; rows += [[InlineKeyboardButton(text="⬅️",callback_data=f"adm:tickets:{max(0,offset-10)}"),InlineKeyboardButton(text="➡️",callback_data=f"adm:tickets:{offset+10}")],[InlineKeyboardButton(text="⬅️ В админку",callback_data="adm:home")]]
        await callback.message.edit_text("<b>Открытые тикеты</b>",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    elif data[1] == "ticket":
        t=await db.get_ticket(int(data[2])); await state.update_data(ticket_id=int(data[2])); await callback.message.edit_text(f"<b>Тикет #{t['id']}</b> от <code>{t['tg_id']}</code>\n\n{esc(t['message_text'])}",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✍️ Ответить",callback_data=f"adm:reply:{t['id']}"),InlineKeyboardButton(text="✅ Закрыть тикет",callback_data=f"adm:close:{t['id']}")],[InlineKeyboardButton(text="⬅️ В админку",callback_data="adm:home")]]))
    elif data[1] == "close": await db.close_ticket(int(data[2])); await callback.message.edit_text("Тикет закрыт.",reply_markup=admin_kb())
    elif data[1] == "reply": await state.update_data(ticket_id=int(data[2])); await state.set_state(AdminState.ticket_reply); await callback.message.edit_text("Введи ответ пользователю.")
    elif data[1] == "broadcast": await state.set_state(AdminState.broadcast_audience); await callback.message.edit_text("Выбери аудиторию",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Всем пользователям",callback_data="adm:aud:all"),InlineKeyboardButton(text="Только не оплатившим",callback_data="adm:aud:unpaid")],[InlineKeyboardButton(text="⬅️ В админку",callback_data="adm:home")]]))
    elif data[1] == "aud": await state.update_data(unpaid=data[2]=="unpaid"); await state.set_state(AdminState.broadcast_content); await callback.message.edit_text("Отправь текст или фото с подписью для рассылки.")
    elif data[1] == "send":
        payload=await state.get_data(); targets=await db.broadcast_targets(payload.get('unpaid',False)); delivered=errors=0
        for uid in targets:
            try:
                if payload.get('photo'): await bot.send_photo(uid,payload['photo'],caption=esc(payload['text']))
                else: await bot.send_message(uid,esc(payload['text']))
                delivered+=1; await asyncio.sleep(0.05)
            except Exception: errors+=1
        await state.clear(); await callback.message.edit_text(f"Рассылка завершена. Доставлено: {delivered}. Ошибок: {errors}.",reply_markup=admin_kb())
    elif data[1] == "grant": await db.add_free_unlock(int(data[2]))
    elif data[1] == "addcredits5": await db.admin_add_credits(int(data[2]),5); await callback.answer("Начислено 5 кредитов"); return
    elif data[1] == "addpro30": await db.admin_add_pro_days(int(data[2]),30); await callback.answer("Добавлено 30 дней PRO"); return
    elif data[1] == "resetbal": await db.admin_reset_balance(int(data[2])); await callback.answer("Баланс и PRO сброшены"); return
    elif data[1] == "uscan":
        tid=int(data[2]); rows=await db.get_user_history(tid,10); await callback.message.edit_text("\n".join(f"{'🔓' if x['is_unlocked'] else '🔒'} #{x['id']} {x['score']:.1f}/10" for x in rows) or "Сканов нет",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В админку",callback_data="adm:home")]]))
    await callback.answer()

@dp.message(AdminState.user_search, F.text)
async def admin_user_search(message, state):
    if not is_admin(message.from_user.id): return
    u=await db.find_user(message.text.strip())
    if not u: await message.answer("Пользователь не найден."); return
    c=await db.admin_user_counts(u['tg_id']); await state.update_data(target_id=u['tg_id'])
    until=account_status(u)
    await message.answer(f"<b>Пользователь {u['tg_id']} @{esc(u.get('username') or '—')}</b>\nРегистрация: {esc(u['created_at'])}\nОферта: {'да' if u.get('terms_accepted') else 'нет'}\nПригласил: {esc(str(u.get('referrer_id') or '—'))}\nПриглашено: {c['invited']}\nБесплатных открытий: {u['free_unlocks']}\n{until}\nPRO-сканов сегодня: {u.get('pro_scans_today',0)}\nСканы: {c['scans']}\nОплаты: {c['payments']}",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎁 +1 бесплатный разбор",callback_data=f"adm:grant:{u['tg_id']}"),InlineKeyboardButton(text="➕ +5 разборов",callback_data=f"adm:addcredits5:{u['tg_id']}")],[InlineKeyboardButton(text="➕ +30 дней PRO",callback_data=f"adm:addpro30:{u['tg_id']}"),InlineKeyboardButton(text="🧹 Сбросить баланс",callback_data=f"adm:resetbal:{u['tg_id']}")],[InlineKeyboardButton(text="📊 Его сканы",callback_data=f"adm:uscan:{u['tg_id']}")],[InlineKeyboardButton(text="⬅️ В админку",callback_data="adm:home")]]))

@dp.message(AdminState.ticket_reply, F.text)
async def admin_ticket_reply(message,state):
    if not is_admin(message.from_user.id): return
    d=await state.get_data(); t=await db.get_ticket(d['ticket_id']); answer=message.text[:1500]
    try: await bot.send_message(t['tg_id'],f"💬 <b>Ответ поддержки по обращению #{t['id']}:</b>\n\n{esc(answer)}"); await db.close_ticket(t['id']); await message.answer("Ответ отправлен, тикет закрыт.")
    except Exception as exc: await message.answer(f"Не удалось доставить: {esc(type(exc).__name__)}")
    await state.clear()

@dp.message(AdminState.broadcast_content)
async def admin_broadcast_preview(message,state):
    if not is_admin(message.from_user.id): return
    photo=message.photo[-1].file_id if message.photo else None; txt=message.caption or message.text or ""; await state.update_data(photo=photo,text=txt)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🚀 Отправить",callback_data="adm:send"),InlineKeyboardButton(text="❌ Отмена",callback_data="adm:home")]])
    if photo: await message.answer_photo(photo,caption=f"Предпросмотр:\n{esc(txt)}",reply_markup=kb)
    else: await message.answer(f"Предпросмотр:\n{esc(txt)}",reply_markup=kb)

@dp.message(F.text == "💬 Поддержка")
async def support_reply_button(message: types.Message, state: FSMContext):
    await message.answer(support_contact_text(), reply_markup=support_contact_kb())

@dp.message()
async def fallback_dispatch(message: types.Message):
    await fallback_message(message)


async def _start_web_server() -> web.AppRunner:
    app = build_web_app(on_paid=send_full_report, on_tariff_paid=on_tariff_paid)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=config.web_host, port=config.port)
    await site.start()
    logger.info("HTTP server listening on %s:%s", config.web_host, config.port)
    return runner


async def main():
    if not config.bot_token:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения!")

    await db.init()
    logger.info(
        "Database: %s | AI: %s | Platega checkout: %s",
        "Supabase/PostgreSQL" if config.is_postgres else f"SQLite ({config.sqlite_path})",
        config.gemini_model if config.gemini_api_key else "MOCK",
        "LIVE" if config.platega_enabled else "stub",
    )

    await bot.set_my_commands([
        BotCommand(command="start", description="Запустить РЕНТГЕН"),
        BotCommand(command="profile", description="Мой профиль и история"),
        BotCommand(command="terms", description="Оферта и условия"),
        BotCommand(command="privacy", description="Политика конфиденциальности"),
        BotCommand(command="tariffs", description="Тарифы и цены"),
        BotCommand(command="help", description="Поддержка"),
        BotCommand(command="support", description="Написать в поддержку"),
        BotCommand(command="paysupport", description="Вопросы по оплате"),
        BotCommand(command="admin", description="Админ-панель"),
    ])

    runner = await _start_web_server()
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await runner.cleanup()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
