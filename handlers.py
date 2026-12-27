# [context: Linux x86_64, aiogram 3.13, Python 3.12, casino bot]
# *handlers — where user intent meets database reality*

from __future__ import annotations
import html
import json
import shlex
import logging
from datetime import timedelta
from typing import Optional

from aiogram import Router, F, Bot
from aiogram.types import (Message, CallbackQuery, LabeledPrice, PreCheckoutQuery,
                           InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo)
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest

from sqlalchemy.ext.asyncio import AsyncSession

from config import ADMIN_USERNAMES, NFT_CONTACT, MINIAPP_BASE, BOT_TOKEN
from miniapp_auth import make_login_token
from models import User, SessionMaker, Withdrawal, NftClaim, AdminMessage, GameConfig, ApiRequest, Promo
from sqlalchemy import select
from services import (
    # user
    get_rank, get_leaderboard, get_transactions, find_user_admin, get_user_by_id,
    block_user, toggle_vip, admin_grant, admin_deduct,
    # game
    play_coinflip, play_dice, play_slots, game_stats,
    get_config, set_config, all_configs,
    # admin
    log_event, system_stats, recent_events,
    # task
    get_daily_tasks, advance_task, advance_top_rank, claim_reward, ensure_tasks,
    # payment
    SHOP_ITEMS, get_shop_item, process_payment,
    make_custom_item, CUSTOM_STARS_MIN,
    # fmt
    fmt_bal, fmt_winrate, progress_bar, fmt_time_left, fmt_username,
    # withdraw
    withdraw_min, cooldown_left, fmt_duration, create_withdrawal,
    decide_withdrawal, get_admin_users,
    admin_level, set_admin_level, admin_grants_list, is_full_admin, LVL_WITHDRAW, LVL_NFT,
    # free nft
    create_nft_claim, decide_nft_claim, get_nft_claims, nft_state,
)
from keyboards import (
    main_menu, games_menu, back_main, coinflip_choice, dice_choice,
    shop_keyboard, admin_menu, user_manage, back_admin, withdraw_decision, nft_decision,
)
from states import CoinflipSt, DiceSt, SlotsSt, AdminSt, WithdrawSt, MinesSt, RouletteSt, JokerSt, BjSt, WheelSt, PromoSt, BuySt
from services import promo_create, promo_redeem, promo_list, promo_deactivate, normalize_promo_code, fmt_stars, stars_word
from keyboards import admin_promos_kb
from keyboards import mines_board, roulette_kinds, bj_actions
from services import settle_game, calc_payout
from casino_games import (
    mines_place, mines_multiplier, MINES_SAFE, roulette_spin_for, roulette_win, RED_NUMBERS, keep_win,
    joker_draw_for, joker_multiplier, new_deck, hand_value, is_blackjack, blackjack_settle,
    dealer_play, wheel_spin,
)

log = logging.getLogger(__name__)
router = Router()


# ═══════════════════════════════════════════════════════
#  HELPERS
# ═══════════════════════════════════════════════════════

def _play_enabled() -> bool:
    """Кнопки мини-аппа показываем только при https-адресе: иначе Telegram отвечает BUTTON_URL_INVALID."""
    return MINIAPP_BASE.startswith("https://")


def _login_url(path: str, tg_id: int) -> str:
    """Короткая ссылка входа: путь + ?t=<подписанный токен на 10 минут>."""
    return f"{MINIAPP_BASE}{path}?t={make_login_token(tg_id, BOT_TOKEN)}"


def _is_admin(username: Optional[str]) -> bool:
    return is_full_admin(username)


async def _safe_edit(cq: CallbackQuery, text: str, **kwargs) -> None:
    try:
        await cq.message.edit_text(text, **kwargs)
    except TelegramBadRequest:
        pass


# ═══════════════════════════════════════════════════════
#  /start
# ═══════════════════════════════════════════════════════

@router.message(Command("start"))
async def cmd_start(message: Message, db_user: User, session: AsyncSession, command: CommandObject) -> None:
    # ссылка из карточки промокода: t.me/<bot>?start=promo_КОД
    if (command.args or "").startswith("promo_"):
        await _redeem_promo_and_reply(message, session, db_user, command.args[len("promo_"):])
        return
    is_new = db_user.total_games == 0 and db_user.balance == 100
    if is_new:
        text = (
            f"👋 Добро пожаловать в <b>Казино - BOT</b>, <b>{db_user.first_name}</b>!\n\n"
            f"🎁 Тебе начислено <b>100 стартовых звёзд</b>.\n\n"
            f"Играй в мини-игры, выполняй задания и зарабатывай звёзды!\n\n"
            f"💰 Баланс: <b>{fmt_stars(db_user.balance)}</b>"
        )
    else:
        vip_line = "\n⭐ VIP-статус активен: минимальный вывод 1000 звёзд" if db_user.is_vip else ""
        text = (
            f"👋 С возвращением, <b>{db_user.first_name}</b>!\n\n"
            f"💰 Баланс: <b>{fmt_stars(db_user.balance)}</b>{vip_line}"
        )
    await message.answer(text, parse_mode="HTML", reply_markup=main_menu(_play_enabled()))


# ═══════════════════════════════════════════════════════
#  MENU NAVIGATION
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "menu:play")
async def cb_menu_play(cq: CallbackQuery) -> None:
    if not _play_enabled() or cq.message is None:
        await cq.answer("Мини-апп пока не настроен", show_alert=True)
        return
    await cq.answer()
    # web_app-кнопка открывает мини-апп внутри Telegram. В адрес добавляем подписанный токен входа:
    # некоторые клиенты (например, respegram) не передают initData при запуске
    app_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎰 Открыть игру",
                             web_app=WebAppInfo(url=_login_url("/app", cq.from_user.id))),
    ]])
    await cq.message.answer(
        "🎰 <b>Игра</b>\n\nНажми кнопку, мини-апп откроется прямо в Telegram.",
        parse_mode="HTML", reply_markup=app_kb)


@router.callback_query(F.data == "menu:main")
async def cb_main_menu(cq: CallbackQuery, db_user: User, state: FSMContext) -> None:
    await state.clear()
    await cq.answer()
    vip_line = "\n⭐ VIP-статус активен" if db_user.is_vip else ""
    text = (
        f"🎰 <b>Главное меню</b>\n\n"
        f"💰 Баланс: <b>{fmt_stars(db_user.balance)}</b>{vip_line}"
    )
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=main_menu(_play_enabled()))


@router.callback_query(F.data == "menu:games")
async def cb_games(cq: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cq.answer()
    await _safe_edit(cq, "🎮 <b>Выбери игру:</b>",
                     parse_mode="HTML", reply_markup=games_menu())


@router.callback_query(F.data == "menu:help")
async def cb_help(cq: CallbackQuery) -> None:
    await cq.answer()
    text = (
        "❓ <b>Помощь</b>\n\n"
        "🪙 <b>Монетка</b> — угадай орёл/решка. Победа ×1.8\n"
        "🎲 <b>Кубик</b> — угадай точное число: ×5. Соседнее число — проигрыш\n"
        "🎰 <b>Слоты</b> — три одинаковых: ×10\n"
        "   Два одинаковых: ×2\n\n"
        "⭐ VIP-статус: минимальный вывод 1000 звёзд вместо 2000\n"
        "📋 Задания обновляются каждый день в 00:00 UTC"
    )
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_main())


# ═══════════════════════════════════════════════════════
#  PROFILE
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "menu:profile")
async def cb_profile(cq: CallbackQuery, db_user: User, session: AsyncSession) -> None:
    await cq.answer()
    rank = await get_rank(session, db_user)
    wr   = fmt_winrate(db_user.total_wins, db_user.total_games)
    vip  = "⭐ VIP" if db_user.is_vip else "—"
    text = (
        f"👤 <b>Профиль</b>\n\n"
        f"🔖 {fmt_username(db_user)}\n"
        f"💰 Баланс: <b>{fmt_stars(db_user.balance)}</b>\n"
        f"🏆 Место в рейтинге: <b>#{rank}</b>\n"
        f"🎮 Игр сыграно: <b>{db_user.total_games}</b>\n"
        f"✅ Побед: <b>{db_user.total_wins}</b> ({wr})\n"
        f"🔥 Серия побед: <b>{db_user.win_streak}</b> (макс: {db_user.max_win_streak})\n"
        f"⭐ VIP: {vip}\n"
        f"📅 В игре с: {db_user.created_at.strftime('%d.%m.%Y')}"
    )
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    b = InlineKeyboardBuilder()
    b.button(text="📜 История транзакций", callback_data="profile:txs")
    b.button(text="« Главное меню",         callback_data="menu:main")
    b.adjust(1)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=b.as_markup())


@router.callback_query(F.data == "profile:txs")
async def cb_transactions(cq: CallbackQuery, db_user: User, session: AsyncSession) -> None:
    await cq.answer()
    txs = await get_transactions(session, db_user.id)
    if not txs:
        text = "📜 <b>История транзакций</b>\n\nПока пусто."
    else:
        lines = []
        for tx in txs:
            sign = "+" if tx.type in ("GAME_WIN", "ADMIN_GRANT", "TASK_REWARD", "PURCHASE") else "−"
            lines.append(f"{sign}{fmt_bal(tx.amount)} | {tx.type} | {tx.created_at.strftime('%d.%m %H:%M')}")
        text = "📜 <b>Последние транзакции</b>\n\n" + "\n".join(lines)
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    b = InlineKeyboardBuilder()
    b.button(text="« Назад", callback_data="menu:profile")
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=b.as_markup())


# ═══════════════════════════════════════════════════════
#  STATS
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "menu:stats")
async def cb_stats(cq: CallbackQuery, db_user: User, session: AsyncSession) -> None:
    await cq.answer()
    rows = await game_stats(session, db_user.id)
    if not rows:
        text = "📊 <b>Статистика</b>\n\nЕщё нет сыгранных игр."
    else:
        lines = []
        for row in rows:
            wr = fmt_winrate(row.wins or 0, row.total or 0)
            profit = (row.total_payout or 0) - (row.total_bet or 0)
            sign   = "+" if profit >= 0 else ""
            lines.append(
                f"<b>{row.game_type}</b>: {row.total} игр | {row.wins}/{row.total} побед ({wr}) | "
                f"P/L: {sign}{fmt_bal(profit)}"
            )
        text = "📊 <b>Статистика по играм</b>\n\n" + "\n".join(lines)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_main())


# ═══════════════════════════════════════════════════════
#  LEADERBOARD
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "menu:leaderboard")
async def cb_leaderboard(cq: CallbackQuery, db_user: User, session: AsyncSession) -> None:
    await cq.answer()
    top = await get_leaderboard(session, 10)
    lines = []
    medals = ["🥇", "🥈", "🥉"]
    for i, u in enumerate(top):
        prefix = medals[i] if i < 3 else f"{i + 1}."
        name   = fmt_username(u)
        is_me  = " 👈" if u.id == db_user.id else ""
        lines.append(f"{prefix} {name} — {fmt_bal(u.total_wins)} побед{is_me}")
    rank = await get_rank(session, db_user)
    footer = f"\n\n📍 Ваша позиция: <b>#{rank}</b>"
    text = "🏆 <b>Таблица лидеров</b>\n\n" + ("\n".join(lines) or "Пока пусто.") + footer
    # update TOP_RANK task progress
    await advance_top_rank(session, db_user.id, rank)
    await session.commit()
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_main())


# ═══════════════════════════════════════════════════════
#  TASKS
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "menu:tasks")
async def cb_tasks(cq: CallbackQuery, db_user: User, session: AsyncSession) -> None:
    await cq.answer()
    rows = await get_daily_tasks(session, db_user.id)
    await session.commit()
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    b = InlineKeyboardBuilder()
    lines = []
    for ut, t in rows:
        prog = min(ut.progress, t.target)
        bar  = progress_bar(prog, t.target)
        status = ""
        if ut.rewarded:
            status = "✅"
        elif ut.completed:
            status = "🎁"
            b.button(text=f"Забрать: {t.title} (+{fmt_bal(t.reward)})",
                     callback_data=f"task:claim:{ut.id}")
        else:
            status = f"{prog}/{t.target}"
        tl = fmt_time_left(ut.expires_at)
        lines.append(f"{status} <b>{t.title}</b>\n{t.description}\n{bar} ({tl})\n+{fmt_stars(t.reward)}")
    b.button(text="« Главное меню", callback_data="menu:main")
    b.adjust(1)
    text = "📋 <b>Ежедневные задания</b>\n\n" + "\n\n".join(lines)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=b.as_markup())


@router.callback_query(F.data.startswith("task:claim:"))
async def cb_task_claim(cq: CallbackQuery, db_user: User, session: AsyncSession) -> None:
    ut_id = int(cq.data.split(":")[2])
    result = await claim_reward(session, db_user.id, ut_id)
    await session.commit()
    if result:
        await cq.answer(f"🎉 Получено {fmt_stars(result['reward'])}!", show_alert=True)
    else:
        await cq.answer("❌ Нельзя получить награду", show_alert=True)
    # Refresh tasks view
    rows = await get_daily_tasks(session, db_user.id)
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    b = InlineKeyboardBuilder()
    lines = []
    for ut, t in rows:
        prog = min(ut.progress, t.target)
        bar  = progress_bar(prog, t.target)
        status = ""
        if ut.rewarded:
            status = "✅"
        elif ut.completed:
            status = "🎁"
            b.button(text=f"Забрать: {t.title} (+{fmt_bal(t.reward)})",
                     callback_data=f"task:claim:{ut.id}")
        else:
            status = f"{prog}/{t.target}"
        tl = fmt_time_left(ut.expires_at)
        lines.append(f"{status} <b>{t.title}</b>\n{t.description}\n{bar} ({tl})\n+{fmt_stars(t.reward)}")
    b.button(text="« Главное меню", callback_data="menu:main")
    b.adjust(1)
    text = "📋 <b>Ежедневные задания</b>\n\n" + "\n\n".join(lines)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=b.as_markup())


# ═══════════════════════════════════════════════════════
#  SHOP / BUY
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "menu:buy")
async def cb_buy_menu(cq: CallbackQuery, db_user: User) -> None:
    await cq.answer()
    vip_line = "⭐ VIP-статус: активен\n" if db_user.is_vip else ""
    text = (
        f"💎 <b>Магазин звёзд</b>\n\n"
        f"💰 Ваш баланс: <b>{fmt_stars(db_user.balance)}</b>\n"
        f"{vip_line}\n"
        f"📌 Оплата через Telegram Stars (⭐)"
    )
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=shop_keyboard())


@router.callback_query(F.data == "buy:custom")
async def cb_buy_custom_start(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await state.set_state(BuySt.amount)
    await cq.message.answer(
        f"✏️ Введи сумму в звёздах, минимум {CUSTOM_STARS_MIN}.\n"
        f"1 ⭐ = 1 очко. Оплата через Telegram Stars."
    )


@router.message(BuySt.amount)
async def msg_buy_custom_amount(message: Message, bot: Bot, state: FSMContext) -> None:
    txt = (message.text or "").strip()
    if not txt.isdigit():
        await message.answer(f"❌ Введи целое число, минимум {CUSTOM_STARS_MIN}:")
        return
    stars = int(txt)
    if stars < CUSTOM_STARS_MIN:
        await message.answer(f"❌ Сумма должна быть не меньше {CUSTOM_STARS_MIN} ⭐:")
        return
    await state.clear()
    item = make_custom_item(stars)
    await bot.send_invoice(
        chat_id=message.from_user.id,
        title=item["title"],
        description=f"{stars} виртуальных звёзд",
        payload=json.dumps({"item_id": "custom"}),
        currency="XTR",
        prices=[LabeledPrice(label=item["title"], amount=stars)],
    )


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy_item(cq: CallbackQuery, bot: Bot) -> None:
    await cq.answer()
    item_id = cq.data.split(":", 1)[1]
    item = get_shop_item(item_id)
    if not item:
        return
    desc = "VIP-статус: вывод от 1000 звёзд" if item["is_vip"] else f"{item['points']} виртуальных звёзд"
    await bot.send_invoice(
        chat_id=cq.from_user.id,
        title=item["title"],
        description=desc,
        payload=json.dumps({"item_id": item_id}),
        currency="XTR",
        prices=[LabeledPrice(label=item["title"], amount=item["stars"])],
    )


@router.pre_checkout_query()
async def pre_checkout(pq: PreCheckoutQuery) -> None:
    try:
        payload = json.loads(pq.invoice_payload)
    except Exception:
        payload = {}
    if payload.get("item_id") == "custom":
        if pq.total_amount < CUSTOM_STARS_MIN:
            await pq.answer(ok=False,
                            error_message=f"Сумма должна быть не меньше {CUSTOM_STARS_MIN} ⭐")
            return
    await pq.answer(ok=True)


@router.message(F.successful_payment)
async def on_payment(message: Message, db_user: User, session: AsyncSession) -> None:
    payment  = message.successful_payment
    charge_id = payment.telegram_payment_charge_id
    try:
        payload = json.loads(payment.invoice_payload)
    except Exception:
        log.error("bad payment payload: %s", payment.invoice_payload)
        return
    if payload.get("item_id") == "custom":
        # очки = сумма, которую Telegram реально списал
        item = make_custom_item(payment.total_amount)
    else:
        item = get_shop_item(payload.get("item_id", ""))
    if not item:
        return
    ok = await process_payment(session, db_user, item, charge_id)
    await session.commit()
    if not ok:
        await message.answer("✅ Платёж уже обработан ранее.")
        return
    if item["is_vip"]:
        text = "⭐ <b>VIP-статус активирован!</b>\n\nТеперь минимальный вывод — 1000 звёзд."
    else:
        text = (
            f"✅ <b>Успешная покупка!</b>\n\n"
            f"💰 Начислено: <b>{fmt_stars(item['points'])}</b>"
        )
    await message.answer(text, parse_mode="HTML")


# ═══════════════════════════════════════════════════════
#  COINFLIP
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "game:coinflip")
async def cb_coinflip_start(cq: CallbackQuery, db_user: User, session: AsyncSession,
                             state: FSMContext) -> None:
    await cq.answer()
    mn = 1  # без минимума: только больше 0
    mx = None  # без максимума
    text = (
        f"🪙 <b>Монетка</b>\n\n"
        f"💰 Баланс: {fmt_stars(db_user.balance)}\n"
        f"📌 Ставка: от {mn} {stars_word(mn)}, без максимума\n"
        f"🏆 Победа: ×1.8\n\n"
        f"Введи сумму ставки:"
    )
    await state.set_state(CoinflipSt.bet)
    await state.update_data(min_bet=mn, max_bet=mx)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_main())


@router.message(CoinflipSt.bet)
async def msg_coinflip_bet(message: Message, db_user: User, state: FSMContext,
                            session: AsyncSession) -> None:
    data = await state.get_data()
    mn, mx = data["min_bet"], data["max_bet"]
    if not message.text or not message.text.strip().isdigit():
        await message.answer(f"❌ Введи целое число больше 0:")
        return
    bet = int(message.text.strip())
    if bet < mn:
        await message.answer(f"❌ Ставка должна быть не меньше {mn} {stars_word(mn)}:")
        return
    if db_user.balance < bet:
        await message.answer(f"❌ Недостаточно звёзд. Баланс: {fmt_bal(db_user.balance)}")
        return
    await state.update_data(bet=bet)
    await state.set_state(None)
    await message.answer(
        f"🪙 Ставка <b>{fmt_bal(bet)}</b> звёзд. Выбери сторону:",
        parse_mode="HTML",
        reply_markup=coinflip_choice()
    )


@router.callback_query(F.data.startswith("cf:"))
async def cb_coinflip_play(cq: CallbackQuery, db_user: User, session: AsyncSession,
                            state: FSMContext) -> None:
    data = await state.get_data()
    bet  = data.get("bet")
    if not bet:
        await cq.answer("❌ Сначала введи ставку через /start → Игры → Монетка")
        return
    choice = cq.data.split(":")[1]  # heads or tails
    await cq.answer()
    try:
        out = await play_coinflip(session, db_user, bet, choice)
        await session.commit()
    except ValueError as e:
        await cq.answer(str(e), show_alert=True)
        return

    emoji_map = {"heads": "🦅", "tails": "🪙"}
    result_emoji = emoji_map.get(out.result, "?")
    choice_emoji = emoji_map.get(choice, "?")
    if out.won:
        profit = out.payout - bet
        result_text = f"🎉 <b>Победа!</b> {result_emoji}\n+{fmt_stars(profit)} → итого {fmt_bal(out.payout)}"
    else:
        result_text = f"💀 <b>Проигрыш</b>\nВыпало {result_emoji}, ты ставил {choice_emoji}\n−{fmt_stars(bet)}"

    text = (
        f"🪙 <b>Монетка</b>\n\n"
        f"{result_text}\n\n"
        f"💰 Баланс: <b>{fmt_stars(out.new_balance)}</b>"
    )
    # advance tasks — same session; a loss resets WIN_STREAK progress
    await advance_task(session, db_user.id, "PLAY_GAMES")
    if out.won:
        await advance_task(session, db_user.id, "WIN_STREAK")
    else:
        await advance_task(session, db_user.id, "WIN_STREAK", inc=-999)
    await session.commit()

    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=games_menu())


# ═══════════════════════════════════════════════════════
#  DICE
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "game:dice")
async def cb_dice_start(cq: CallbackQuery, db_user: User, session: AsyncSession,
                         state: FSMContext) -> None:
    await cq.answer()
    mn = 1  # без минимума: только больше 0
    mx = None  # без максимума
    text = (
        f"🎲 <b>Кубик</b>\n\n"
        f"💰 Баланс: {fmt_stars(db_user.balance)}\n"
        f"📌 Ставка: от {mn} {stars_word(mn)}, без максимума\n"
        f"🏆 Точное попадание: ×5\n"
        f"🎯 Соседнее число (±1): проигрыш\n\n"
        f"Введи сумму ставки:"
    )
    await state.set_state(DiceSt.bet)
    await state.update_data(min_bet=mn, max_bet=mx)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_main())


@router.message(DiceSt.bet)
async def msg_dice_bet(message: Message, db_user: User, state: FSMContext,
                        session: AsyncSession) -> None:
    data = await state.get_data()
    mn, mx = data["min_bet"], data["max_bet"]
    if not message.text or not message.text.strip().isdigit():
        await message.answer(f"❌ Введи целое число больше 0:")
        return
    bet = int(message.text.strip())
    if bet < mn:
        await message.answer(f"❌ Ставка должна быть не меньше {mn} {stars_word(mn)}:")
        return
    if db_user.balance < bet:
        await message.answer(f"❌ Недостаточно звёзд. Баланс: {fmt_bal(db_user.balance)}")
        return
    await state.update_data(bet=bet)
    await state.set_state(None)
    await message.answer(
        f"🎲 Ставка <b>{fmt_bal(bet)}</b>. Выбери число от 1 до 6:",
        parse_mode="HTML",
        reply_markup=dice_choice(bet)
    )


@router.callback_query(F.data.startswith("dice:"))
async def cb_dice_play(cq: CallbackQuery, db_user: User, session: AsyncSession) -> None:
    parts = cq.data.split(":")
    guess = int(parts[1])
    bet   = int(parts[2])
    await cq.answer()
    try:
        out = await play_dice(session, db_user, bet, guess)
        await session.commit()
    except ValueError as e:
        await cq.answer(str(e), show_alert=True)
        return

    nums  = out.result  # "roll:4,guess:3"
    rpart = dict(p.split(":") for p in nums.split(","))
    roll  = int(rpart["roll"])

    if out.won and out.payout >= bet * 4:
        result_text = f"🎯 <b>Точное попадание!</b> Выпало {roll}\n+{fmt_stars(out.payout - bet)}"
    elif out.won:
        result_text = f"🎯 <b>Соседнее число!</b> Выпало {roll}, угадал {guess}\n+{fmt_stars(out.payout - bet)}"
    else:
        result_text = f"💀 <b>Промах</b>\nВыпало {roll}, ты угадывал {guess}\n−{fmt_stars(bet)}"

    text = (
        f"🎲 <b>Кубик</b>\n\n"
        f"{result_text}\n\n"
        f"💰 Баланс: <b>{fmt_stars(out.new_balance)}</b>"
    )
    await advance_task(session, db_user.id, "PLAY_GAMES")
    if out.won:
        await advance_task(session, db_user.id, "WIN_STREAK")
    else:
        await advance_task(session, db_user.id, "WIN_STREAK", inc=-999)  # reset streak
    await session.commit()

    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=games_menu())


# ═══════════════════════════════════════════════════════
#  SLOTS
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "game:slots")
async def cb_slots_start(cq: CallbackQuery, db_user: User, session: AsyncSession,
                          state: FSMContext) -> None:
    await cq.answer()
    mn = 1  # без минимума: только больше 0
    mx = None  # без максимума
    text = (
        f"🎰 <b>Слоты</b>\n\n"
        f"💰 Баланс: {fmt_stars(db_user.balance)}\n"
        f"📌 Ставка: от {mn} {stars_word(mn)}, без максимума\n"
        f"🏆 Три одинаковых: ×10\n"
        f"🎯 Два одинаковых: ×2\n\n"
        f"Введи сумму ставки:"
    )
    await state.set_state(SlotsSt.bet)
    await state.update_data(min_bet=mn, max_bet=mx)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_main())


@router.message(SlotsSt.bet)
async def msg_slots_bet(message: Message, db_user: User, state: FSMContext,
                         session: AsyncSession) -> None:
    data = await state.get_data()
    mn, mx = data["min_bet"], data["max_bet"]
    if not message.text or not message.text.strip().isdigit():
        await message.answer(f"❌ Введи целое число больше 0:")
        return
    bet = int(message.text.strip())
    if bet < mn:
        await message.answer(f"❌ Ставка должна быть не меньше {mn} {stars_word(mn)}:")
        return
    if db_user.balance < bet:
        await message.answer(f"❌ Недостаточно звёзд. Баланс: {fmt_bal(db_user.balance)}")
        return
    await state.set_state(None)
    # Spin immediately
    try:
        out = await play_slots(session, db_user, bet)
        await session.commit()
    except ValueError as e:
        await message.answer(f"❌ {e}")
        return

    reels = " ".join(out.reels or ["?", "?", "?"])
    if out.won and out.payout >= bet * 8:
        result_text = f"🎰 <b>ДЖЕКПОТ!</b>\n{reels}\n+{fmt_stars(out.payout - bet)}"
    elif out.won:
        result_text = f"🎯 <b>Два одинаковых!</b>\n{reels}\n+{fmt_stars(out.payout - bet)}"
    else:
        result_text = f"💀 <b>Не повезло</b>\n{reels}\n−{fmt_stars(bet)}"

    text = (
        f"🎰 <b>Слоты</b>\n\n"
        f"{result_text}\n\n"
        f"💰 Баланс: <b>{fmt_stars(out.new_balance)}</b>"
    )
    await advance_task(session, db_user.id, "PLAY_GAMES")
    if out.won:
        await advance_task(session, db_user.id, "WIN_STREAK")
    else:
        await advance_task(session, db_user.id, "WIN_STREAK", inc=-999)  # reset streak
    await session.commit()

    await message.answer(text, parse_mode="HTML", reply_markup=games_menu())


# ═══════════════════════════════════════════════════════
#  ADMIN PANEL
# ═══════════════════════════════════════════════════════

@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not _is_admin(message.from_user.username if message.from_user else None):
        await message.answer("⛔ Нет доступа.")
        return
    kb = admin_menu()
    if _play_enabled():
        app_btn = InlineKeyboardButton(text="🖥 Открыть админку",
                                       web_app=WebAppInfo(url=_login_url("/admin-app", message.from_user.id)))
        kb = InlineKeyboardMarkup(inline_keyboard=[[app_btn], *kb.inline_keyboard])
    await message.answer("🛠 <b>Панель администратора</b>\n\nВыберите действие:",
                         parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "admin:main")
async def cb_admin_main(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await state.clear()
    await cq.answer()
    await _safe_edit(cq, "🛠 <b>Панель администратора</b>\n\nВыберите действие:",
                     parse_mode="HTML", reply_markup=admin_menu())


@router.callback_query(F.data == "admin:stats")
async def cb_admin_stats(cq: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await cq.answer()
    s = await system_stats(session)
    text = (
        f"📊 <b>Системная статистика</b>\n\n"
        f"👥 Всего пользователей: <b>{s['total_users']}</b>\n"
        f"🟢 Активных за 24ч: <b>{s['active_users_24h']}</b>\n"
        f"🎮 Всего игр: <b>{s['total_games']}</b>\n"
        f"🏆 Топ игра: <b>{s['top_game']}</b>"
    )
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_admin())


@router.callback_query(F.data == "admin:events")
async def cb_admin_events(cq: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await cq.answer()
    evs = await recent_events(session, 15)
    lines = []
    for ev, uname, fname in evs:
        name = f"@{uname}" if uname else (fname or "system")
        t    = ev.created_at.strftime("%H:%M:%S")
        lines.append(f"[{t}] <code>{ev.event_type}</code> — {name}")
    text = "📋 <b>Последние события</b>\n\n" + ("\n".join(lines) or "Пусто.")
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_admin())


@router.callback_query(F.data == "admin:configs")
async def cb_admin_configs(cq: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await cq.answer()
    cfgs = await all_configs(session)
    lines = [f"<code>{c.key}</code> = <b>{c.value}</b>" for c in cfgs]
    text = (
        "⚙️ <b>Конфигурация игр</b>\n\n"
        + "\n".join(lines)
        + "\n\nДля изменения: <code>/setconfig ключ значение</code>"
    )
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_admin())


@router.message(Command("setconfig"))
async def cmd_setconfig(message: Message, session: AsyncSession) -> None:
    if not _is_admin(message.from_user.username if message.from_user else None):
        await message.answer("⛔ Нет доступа."); return
    args = (message.text or "").split(None, 2)[1:]
    if len(args) < 2:
        await message.answer("Использование: /setconfig ключ значение"); return
    key, value = args[0], args[1]
    await set_config(session, key, value)
    await session.commit()
    if message.from_user:
        await log_event(session, "ADMIN_CONFIG_CHANGE", message.from_user.id,
                        {"key": key, "value": value})
        await session.commit()
    await message.answer(f"✅ <code>{key}</code> = <b>{value}</b>", parse_mode="HTML")


@router.callback_query(F.data == "admin:find_user")
async def cb_admin_find(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await cq.answer()
    await state.set_state(AdminSt.find_user)
    await cq.message.answer("🔍 Введите Telegram ID, @username или внутренний ID:")


@router.message(AdminSt.find_user)
async def msg_admin_find(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if not _is_admin(message.from_user.username if message.from_user else None):
        return
    q = (message.text or "").strip()
    await state.clear()
    found = await find_user_admin(session, q)
    if not found:
        await message.answer("❌ Пользователь не найден.")
        return
    info = (
        f"👤 <b>Пользователь</b>\n\n"
        f"🆔 ID: <code>{found.id}</code>\n"
        f"📱 Telegram ID: <code>{found.telegram_id}</code>\n"
        f"👤 Имя: {found.first_name} {found.last_name or ''}\n"
        f"🔖 Username: {'@' + found.username if found.username else 'нет'}\n"
        f"💰 Баланс: <b>{fmt_bal(found.balance)}</b>\n"
        f"🎮 Игр: {found.total_games} | Побед: {found.total_wins}\n"
        f"⭐ VIP: {'Да' if found.is_vip else 'Нет'}\n"
        f"🚫 Блок: {'Да' if found.is_blocked else 'Нет'}\n"
        f"📅 Регистрация: {found.created_at.strftime('%d.%m.%Y')}"
    )
    await message.answer(info, parse_mode="HTML",
                         reply_markup=user_manage(found.id, found.is_blocked, found.is_vip))


@router.callback_query(F.data.startswith("admin:block:"))
async def cb_admin_block(cq: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    parts  = cq.data.split(":")
    uid, v = int(parts[2]), bool(int(parts[3]))
    try:
        updated = await block_user(session, uid, v)
        await log_event(session, "ADMIN_BLOCK_TOGGLE", cq.from_user.id, {"uid": uid, "blocked": v})
        await session.commit()
        await cq.answer("🚫 Заблокирован" if v else "✅ Разблокирован", show_alert=True)
        try:
            await cq.message.edit_reply_markup(
                reply_markup=user_manage(uid, updated.is_blocked, updated.is_vip))
        except TelegramBadRequest:
            pass
    except ValueError as e:
        await session.rollback()
        await cq.answer(f"❌ {e}", show_alert=True)
    except Exception as e:
        await session.rollback()
        log.error("block_user failed uid=%s: %s", uid, e)
        await cq.answer("❌ Ошибка при блокировке", show_alert=True)


@router.callback_query(F.data.startswith("admin:vip:"))
async def cb_admin_vip(cq: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    parts  = cq.data.split(":")
    uid, v = int(parts[2]), bool(int(parts[3]))
    try:
        updated = await toggle_vip(session, uid, v)
        await log_event(session, "ADMIN_VIP_TOGGLE", cq.from_user.id, {"uid": uid, "vip": v})
        await session.commit()
        await cq.answer("⭐ VIP выдан" if v else "❌ VIP снят", show_alert=True)
        try:
            await cq.message.edit_reply_markup(
                reply_markup=user_manage(uid, updated.is_blocked, updated.is_vip))
        except TelegramBadRequest:
            pass
    except ValueError as e:
        await session.rollback()
        await cq.answer(f"❌ {e}", show_alert=True)
    except Exception as e:
        await session.rollback()
        log.error("toggle_vip failed uid=%s: %s", uid, e)
        await cq.answer("❌ Ошибка при изменении VIP", show_alert=True)


@router.callback_query(F.data.startswith("admin:grant:"))
async def cb_admin_grant_start(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await cq.answer()
    uid = int(cq.data.split(":")[2])
    await state.set_state(AdminSt.grant_amount)
    await state.update_data(target_uid=uid)
    await cq.message.answer(f"➕ Введите количество звёзд для начисления пользователю #{uid}:")


@router.message(AdminSt.grant_amount)
async def msg_admin_grant(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if not _is_admin(message.from_user.username if message.from_user else None):
        return
    data = await state.get_data()
    uid  = data["target_uid"]
    txt  = (message.text or "").strip()
    if not txt.isdigit() or int(txt) <= 0:
        await message.answer("❌ Введи положительное число:"); return
    amount = int(txt)
    await state.clear()
    await admin_grant(session, uid, amount, message.from_user.id)
    await log_event(session, "ADMIN_GRANT", message.from_user.id, {"uid": uid, "amount": amount})
    await session.commit()
    await message.answer(f"✅ Начислено {fmt_stars(amount)} пользователю #{uid}")


@router.callback_query(F.data.startswith("admin:deduct:"))
async def cb_admin_deduct_start(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await cq.answer()
    uid = int(cq.data.split(":")[2])
    await state.set_state(AdminSt.deduct_amount)
    await state.update_data(target_uid=uid)
    await cq.message.answer(f"➖ Введите количество звёзд для снятия с пользователя #{uid}:")


@router.message(AdminSt.deduct_amount)
async def msg_admin_deduct(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if not _is_admin(message.from_user.username if message.from_user else None):
        return
    data = await state.get_data()
    uid  = data["target_uid"]
    txt  = (message.text or "").strip()
    if not txt.isdigit() or int(txt) <= 0:
        await message.answer("❌ Введи положительное число:"); return
    amount = int(txt)
    await state.clear()
    await admin_deduct(session, uid, amount, message.from_user.id)
    await log_event(session, "ADMIN_DEDUCT", message.from_user.id, {"uid": uid, "amount": amount})
    await session.commit()
    await message.answer(f"✅ Снято {fmt_stars(amount)} с пользователя #{uid}")


@router.callback_query(F.data == "admin:broadcast")
async def cb_admin_broadcast_start(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await cq.answer()
    await state.set_state(AdminSt.broadcast)
    await cq.message.answer(
        "📢 Введите сообщение для рассылки всем пользователям.\n"
        "Поддерживается HTML. /cancel для отмены."
    )


@router.message(AdminSt.broadcast)
async def msg_admin_broadcast(message: Message, bot: Bot, state: FSMContext,
                               session: AsyncSession) -> None:
    if not _is_admin(message.from_user.username if message.from_user else None):
        return
    if message.text == "/cancel":
        await state.clear()
        await message.answer("❌ Отменено.")
        return
    text = message.text or message.caption or ""
    await state.clear()
    await message.answer("📤 Начинаю рассылку...")
    from sqlalchemy import select as sa_select
    from models import User as UserModel
    r = await session.execute(sa_select(UserModel).where(UserModel.is_blocked == False))
    users = list(r.scalars())
    sent = failed = 0
    for u in users:
        try:
            await bot.send_message(u.telegram_id, text, parse_mode="HTML")
            sent += 1
        except Exception:
            failed += 1
    await log_event(session, "BROADCAST", message.from_user.id if message.from_user else None,
                    {"sent": sent, "failed": failed})
    await session.commit()
    await message.answer(f"✅ Рассылка завершена\n📤 Отправлено: {sent}\n❌ Ошибок: {failed}")


# ═══════════════════════════════════════════════════════
#  FALLBACK
# ═══════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════
#  WITHDRAW (вывод звёзд, одобряет админ)
# ═══════════════════════════════════════════════════════

@router.callback_query(F.data == "menu:withdraw")
async def cb_withdraw_start(cq: CallbackQuery, db_user: User, session: AsyncSession,
                            state: FSMContext) -> None:
    await cq.answer()
    await state.clear()
    left = await cooldown_left(session, db_user.id)
    if left:
        text = (
            "💸 <b>Вывод звёзд</b>\n\n"
            f"⏳ Заявка уже подана сегодня. Следующая будет доступна через <b>{fmt_duration(left)}</b>"
        )
        await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_main())
        return
    mn = withdraw_min(db_user)
    text = (
        "💸 <b>Вывод звёзд</b>\n\n"
        f"💰 Баланс: <b>{fmt_stars(db_user.balance)}</b>\n"
        f"📌 Минимум: {fmt_stars(mn)}{' (VIP)' if db_user.is_vip else ''}\n"
        "📅 Одна заявка в сутки, максимума нет\n\n"
        "Введи сумму для вывода:"
    )
    await state.set_state(WithdrawSt.amount)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_main())


@router.message(WithdrawSt.amount)
async def msg_withdraw_amount(message: Message, bot: Bot, db_user: User, state: FSMContext,
                              session: AsyncSession) -> None:
    txt = (message.text or "").strip()
    if not txt.isdigit():
        await message.answer("❌ Введи целое число звёзд:")
        return
    try:
        w = await create_withdrawal(session, db_user.id, int(txt))
    except ValueError as e:
        # ничего не менялось до raise, откат не нужен (и опасен: сбрасывает db_user)
        await message.answer(f"❌ {e}")
        if "в сутки" in str(e):
            await state.clear()
        return

    # уведомляем админов с кнопками; если никто не получил — заявку не создаём
    sent = await send_request_card(bot, session, "withdraw", w.id)
    if sent == 0:
        await session.rollback()
        await state.clear()
        await message.answer("❌ Заявка не отправлена: админы недоступны. Звёзды не списаны, попробуй позже.")
        return

    await session.commit()
    await state.clear()
    await message.answer(
        f"✅ Заявка #{w.id} на <b>{fmt_stars(w.amount)}</b> отправлена.\n"
        "Ответ придёт сюда после проверки.",
        parse_mode="HTML", reply_markup=back_main(),
    )


@router.callback_query(F.data.startswith("wd:"))
async def cb_withdraw_decide(cq: CallbackQuery, bot: Bot, session: AsyncSession) -> None:
    if await admin_level(session, cq.from_user.username) < LVL_WITHDRAW:
        await cq.answer("⛔"); return
    _, action, wid_s = cq.data.split(":")
    approve = action == "approve"
    w = await decide_withdrawal(session, int(wid_s), approve)
    if w is None:
        await session.rollback()
        await cq.answer("Заявка уже обработана", show_alert=True)
        try:
            await cq.message.edit_reply_markup(reply_markup=NO_KEYBOARD)
        except TelegramBadRequest:
            pass
        return

    user = await get_user_by_id(session, w.user_id)
    await log_event(session, "WITHDRAW_APPROVED" if approve else "WITHDRAW_REJECTED",
                    cq.from_user.id, {"wid": w.id, "amount": w.amount})
    await session.commit()

    # у всех админов убираем кнопки и дописываем, кто решил
    verdict = (f"✅ Принято {_by(cq)}" if approve
               else f"❌ Отклонено {_by(cq)}, звёзды возвращены")
    await _resolve_admin_messages(bot, session, "withdraw", w.id, verdict, cq.message)

    # ответ юзеру
    try:
        if approve:
            contact = f"\nСвязаться: @{cq.from_user.username}" if cq.from_user.username else ""
            msg = f"✅ Вывод <b>{fmt_stars(w.amount)}</b> (заявка #{w.id}) одобрен.{contact}"
        else:
            msg = (f"❌ Заявка #{w.id} на вывод отклонена. "
                   f"<b>{fmt_stars(w.amount)}</b> вернулись на баланс.")
        await bot.send_message(user.telegram_id, msg, parse_mode="HTML")
    except Exception as exc:
        log.warning("withdraw notify user failed: %s", exc)
    await cq.answer("Готово")


# ═══════════════════════════════════════════════════════
#  FREE NFT (админ одобряет; после отказа можно подать снова)
# ═══════════════════════════════════════════════════════

def _by(cq: CallbackQuery) -> str:
    """Кто решил: @username или id, если username нет."""
    u = cq.from_user.username
    return f"@{u}" if u else str(cq.from_user.id)


async def _notify_admins(bot: Bot, session: AsyncSession, kind: str, rid: int, text: str, markup) -> int:
    """Шлёт карточку всем админам и запоминает каждое сообщение, чтобы потом обновить его у всех.
    Возвращает, сколько админов получили карточку."""
    sent = 0
    for adm in await get_admin_users(session, LVL_WITHDRAW if kind == "withdraw" else LVL_NFT):
        try:
            msg = await bot.send_message(adm.telegram_id, text, parse_mode="HTML", reply_markup=markup)
        except Exception as exc:
            log.warning("notify admin failed admin=%s: %s", adm.telegram_id, exc)
            continue
        session.add(AdminMessage(kind=kind, rid=rid, chat_id=adm.telegram_id,
                                 message_id=msg.message_id, text=text))
        sent += 1
    return sent


async def _request_card(session: AsyncSession, kind: str, rid: int) -> tuple[str, object]:
    """Текст и кнопки карточки заявки. Одинаковые для бота и мини-аппа."""
    if kind == "withdraw":
        w = await session.get(Withdrawal, rid)
        user = await session.get(User, w.user_id)
        text = (
            f"💸 <b>Заявка на вывод #{w.id}</b>\n"
            f"👤 Юз: {html.escape(user.username) if user.username else 'без юза'} (tg: <code>{user.telegram_id}</code>)\n"
            f"💰 Сумма: <b>{fmt_stars(w.amount)}</b>\n"
            f"⭐ VIP: {'да' if user.is_vip else 'нет'}"
        )
        return text, withdraw_decision(w.id)
    claim = await session.get(NftClaim, rid)
    user = await session.get(User, claim.user_id)
    resubmit = len(await get_nft_claims(session, user.id)) > 1
    text = (
        f"🎁 <b>Заявка на бесплатный NFT #{claim.id}</b>"
        f"{' (повторная)' if resubmit else ''}\n"
        f"👤 {html.escape(fmt_username(user))} (tg: <code>{user.telegram_id}</code>)"
    )
    return text, nft_decision(claim.id, allow_deny=resubmit)


async def send_request_card(bot: Bot, session: AsyncSession, kind: str, rid: int,
                            verdict: str | None = None) -> int:
    """Заявка (вывод или NFT) уходит админам тем же текстом и с теми же кнопками,
    откуда бы ни была подана. verdict — уже готовое решение: тогда карточка без кнопок.
    Возвращает, сколько админов получили (0 — заявку нужно откатить)."""
    text, markup = await _request_card(session, kind, rid)
    if verdict:
        return await _notify_admins(bot, session, kind, rid, f"{text}\n\n{verdict}", None)
    return await _notify_admins(bot, session, kind, rid, text, markup)


async def notify_mini_request(bot: Bot, session: AsyncSession, kind: str, rid: int) -> int:
    """Вызывается из мини-аппа (webapp.py)."""
    return await send_request_card(bot, session, kind, rid)


NO_KEYBOARD = InlineKeyboardMarkup(inline_keyboard=[])  # пустая клавиатура реально снимает кнопки


async def _edit_admin_card(bot: Bot, chat_id: int, message_id: int, text: str) -> None:
    try:
        await bot.edit_message_text(text=text, chat_id=chat_id, message_id=message_id,
                                    parse_mode="HTML", reply_markup=NO_KEYBOARD)
    except TelegramBadRequest as exc:
        log.info("admin card edit skipped chat=%s msg=%s: %s", chat_id, message_id, exc)
    except Exception as exc:
        log.warning("admin card edit failed chat=%s msg=%s: %s", chat_id, message_id, exc)


async def _resolve_admin_messages(bot: Bot, session: AsyncSession, kind: str, rid: int,
                                  verdict: str, current=None) -> None:
    """После решения: у всех админов, которым ушла заявка, убираем кнопки и дописываем, кто решил.
    current — сообщение, с которого нажали кнопку (на случай старых карточек без учёта)."""
    rows = (await session.execute(select(AdminMessage).where(
        AdminMessage.kind == kind, AdminMessage.rid == rid))).scalars().all()
    done = set()
    for row in rows:
        await _edit_admin_card(bot, row.chat_id, row.message_id, f"{row.text}\n\n{verdict}")
        done.add((row.chat_id, row.message_id))
    if current is not None and (current.chat.id, current.message_id) not in done:
        base = html.escape(getattr(current, "text", None) or "")
        await _edit_admin_card(bot, current.chat.id, current.message_id, f"{base}\n\n{verdict}")


BACKFILL_KEY = "admin_requests_backfill"


DECIDED_VERDICT = {
    ("withdraw", "APPROVED"): "✅ Принято",
    ("withdraw", "REJECTED"): "❌ Отклонено, звёзды возвращены",
    ("nft", "APPROVED"): "✅ Принято",
    ("nft", "REJECTED"): "❌ Отклонено",
    ("nft", "DENIED"): "🚫 Отказано полностью",
}


async def _submitted_in_app(session: AsyncSession, user_id: int, created_at) -> bool:
    """Заявка подана в мини-аппе: в эту минуту от игрока есть запись идемпотентности мини-аппа.
    Бот такие записи не пишет, поэтому заявки из бота сюда не попадают."""
    user = await session.get(User, user_id)
    lo, hi = created_at - timedelta(seconds=60), created_at + timedelta(seconds=60)
    hit = (await session.execute(select(ApiRequest.id).where(
        ApiRequest.actor_key == user.telegram_id,
        ApiRequest.created_at.between(lo, hi)).limit(1))).first()
    return hit is not None


async def backfill_admin_requests(bot: Bot, session: AsyncSession) -> int:
    """Разовая рассылка заявок, поданных в мини-аппе: висящих — с кнопками, уже решённых — с итогом.
    Заявки из бота не дублируются: у них уже есть сообщения админам.
    Флаг ставится, только если всем подходящим заявкам удалось дойти хотя бы до одного админа."""
    flag = (await session.execute(select(GameConfig).where(GameConfig.key == BACKFILL_KEY))).scalar_one_or_none()
    if flag is not None:
        return 0
    rows = [("withdraw", w) for w in (await session.execute(
        select(Withdrawal).order_by(Withdrawal.id))).scalars()]
    rows += [("nft", c) for c in (await session.execute(
        select(NftClaim).order_by(NftClaim.id))).scalars()]
    sent_requests = 0
    all_delivered = True
    for kind, obj in rows:
        if obj.status == "PENDING":
            verdict = None
        elif (kind, obj.status) in DECIDED_VERDICT:
            verdict = DECIDED_VERDICT[(kind, obj.status)]
        else:
            continue
        if not await _submitted_in_app(session, obj.user_id, obj.created_at):
            continue
        tracked = (await session.execute(select(AdminMessage.id).where(
            AdminMessage.kind == kind, AdminMessage.rid == obj.id).limit(1))).first()
        if tracked is not None:
            continue
        if await send_request_card(bot, session, kind, obj.id, verdict) > 0:
            sent_requests += 1
        else:
            all_delivered = False
    if all_delivered:
        session.add(GameConfig(key=BACKFILL_KEY, value="done", description="Заявки мини-аппа разосланы админам"))
    return sent_requests


def _nft_contact() -> str:
    c = NFT_CONTACT.strip()
    return c if c.startswith("@") else f"@{c}"


@router.callback_query(F.data == "menu:nft")
async def cb_nft_start(cq: CallbackQuery, bot: Bot, db_user: User, session: AsyncSession) -> None:
    claims = await get_nft_claims(session, db_user.id)
    state = nft_state(claims)

    # ответы без новых сообщений админам
    if state == "APPROVED":
        text = ("🎁 <b>Бесплатный NFT</b>\n\n✅ Заявка одобрена. "
                f"Напишите сюда за своим бесплатным NFT: {_nft_contact()}")
        await cq.answer()
        await _safe_edit(cq, text, parse_mode="HTML", reply_markup=back_main())
        return
    if state == "DENIED":
        await cq.answer()
        await _safe_edit(cq, "🎁 <b>Бесплатный NFT</b>\n\n🚫 NFT увы, но вы не получите.",
                         parse_mode="HTML", reply_markup=back_main())
        return
    if state == "PENDING":
        await cq.answer()
        await _safe_edit(cq, "🎁 <b>Бесплатный NFT</b>\n\n⏳ Заявка на рассмотрении. Ответ придёт сюда после проверки.",
                         parse_mode="HTML", reply_markup=back_main())
        return

    # новая заявка или подача после отказа
    resubmit = bool(claims)
    try:
        claim = await create_nft_claim(session, db_user.id)
    except ValueError as e:
        await cq.answer(str(e), show_alert=True)
        return

    if await send_request_card(bot, session, "nft", claim.id) == 0:
        await session.rollback()  # заявку не создаём, чтобы юзер мог попробовать позже
        await cq.answer("❌ Заявка не отправлена: админы недоступны. Попробуй позже.", show_alert=True)
        return

    await session.commit()
    await cq.answer()
    await _safe_edit(
        cq,
        "🎁 <b>Бесплатный NFT</b>\n\n✅ Заявка отправлена. Ответ придёт сюда после проверки.",
        parse_mode="HTML", reply_markup=back_main(),
    )


@router.callback_query(F.data.startswith("nft:"))
async def cb_nft_decide(cq: CallbackQuery, bot: Bot, session: AsyncSession) -> None:
    # Ошибка больше не молчит: без ответа на callback кнопка просто крутится, и админ не понимает, что случилось.
    try:
        await _nft_decide(cq, bot, session)
    except Exception:
        log.exception("nft decide failed: %s", cq.data)
        await session.rollback()
        try:
            await cq.answer("⚠️ Не получилось обработать, смотри логи", show_alert=True)
        except Exception:
            pass


async def _nft_decide(cq: CallbackQuery, bot: Bot, session: AsyncSession) -> None:
    if await admin_level(session, cq.from_user.username) < LVL_NFT:
        await cq.answer("⛔"); return
    _, action, cid_s = cq.data.split(":")
    if action not in ("approve", "reject", "deny"):
        await cq.answer("❓ Неизвестное действие"); return

    claim = await decide_nft_claim(session, int(cid_s), action)
    if claim is None:
        await session.rollback()
        await cq.answer("Заявка уже обработана", show_alert=True)
        try:
            await cq.message.edit_reply_markup(reply_markup=NO_KEYBOARD)
        except TelegramBadRequest:
            pass
        return

    user = await get_user_by_id(session, claim.user_id)
    await log_event(session, f"NFT_{action.upper()}", cq.from_user.id, {"cid": claim.id})
    await session.commit()

    verdict = {"approve": "✅ Принято", "reject": "❌ Отклонено",
               "deny": "🚫 Отказано полностью"}[action]
    await _resolve_admin_messages(bot, session, "nft", claim.id, f"{verdict} {_by(cq)}", cq.message)

    # игроку пишем юзернейм админа, который одобрил; если его нет — общий контакт
    approver = f"@{cq.from_user.username}" if cq.from_user.username else _nft_contact()
    user_msgs = {
        "approve": f"Напишите сюда за своим бесплатным NFT: {approver}",
        "reject": "❌ Заявка на бесплатный NFT отклонена. Можно подать снова.",
        "deny": "NFT увы, но вы не получите.",
    }
    try:
        await bot.send_message(user.telegram_id, user_msgs[action])
    except Exception as exc:
        log.warning("nft notify user failed: %s", exc)
    await cq.answer("Готово")


# ═══════════════════════════════════════════════════════
#  NEW GAMES: мины, рулетка, джокер, блэкджек, колесо
#  Правила и множители — в casino_games.py. Ставка от NEW_MIN_BET, без максимума.
# ═══════════════════════════════════════════════════════

NEW_MIN_BET = 100

RULES = {
    "mines": "Поле 5×5, 4 мины. Открывай клетки: каждая безопасная поднимает множитель. "
             "Забрать можно в любой момент. На мине ставка сгорает.",
    "roulette": "Числа 0–36. Цвет или чётное/нечётное ×2, конкретное число ×36. "
                "0 зелёный: на цвет и чётность ставка проигрывает.",
    "joker": "Одна карта из 53 (с джокером). Джокер ×3, J/Q/K/A ×2, остальные проигрыш.",
    "blackjack": "Дилер берёт до 17. Победа ×2, блэкджек ×2.5, ничья — возврат ставки. Перебор — проигрыш.",
    "wheel": "8 секторов от ×0 до ×10. Сектор выпадает случайно, с весом.",
}


def _bet_prompt(title: str, key: str, db_user: User) -> str:
    return (f"{title}\n\n{RULES[key]}\n\n"
            f"💰 Баланс: <b>{fmt_stars(db_user.balance)}</b>\n"
            f"📌 Ставка: от {NEW_MIN_BET}, без максимума\n\n"
            "Введи сумму ставки:")


def _check_bet(text: Optional[str], balance: int) -> tuple[Optional[int], Optional[str]]:
    t = (text or "").strip()
    if not t.isdigit():
        return None, f"❌ Введи целое число, от {NEW_MIN_BET}:"
    bet = int(t)
    if bet < NEW_MIN_BET:
        return None, f"❌ Минимальная ставка {NEW_MIN_BET} {stars_word(NEW_MIN_BET)}:"
    if bet > balance:
        return None, f"❌ Недостаточно звёзд. Баланс: {fmt_bal(balance)}"
    return bet, None


async def _start_bet(cq: CallbackQuery, db_user: User, state: FSMContext,
                     key: str, title: str, bet_state) -> None:
    await cq.answer()
    await state.clear()
    await state.set_state(bet_state)
    await _safe_edit(cq, _bet_prompt(title, key, db_user), parse_mode="HTML", reply_markup=back_main())


async def _after_game(session: AsyncSession, uid: int, won: bool) -> None:
    await advance_task(session, uid, "PLAY_GAMES")
    if won:
        await advance_task(session, uid, "WIN_STREAK")
    else:
        await advance_task(session, uid, "WIN_STREAK", inc=-999)  # проигрыш сбрасывает серию


async def _settle_report(session: AsyncSession, db_user: User, bet: int, game_type: str,
                         base_mult: float, result: str, title: str, detail: str) -> str:
    """Расчёт ставки + текст результата. При ошибке баланса возвращает текст ошибки."""
    try:
        out = await settle_game(session, db_user, game_type, bet, result, base_mult)
    except ValueError as e:
        return f"❌ {e}"
    await _after_game(session, db_user.id, out.won)
    await session.commit()
    if out.won:
        head = f"🎉 <b>Выиграл!</b> +{fmt_stars(out.payout - bet)}"
    elif out.payout == bet:
        head = "🤝 <b>Ничья</b>, ставка возвращена"
    else:
        head = f"💀 <b>Проигрыш</b> −{fmt_stars(bet)}"
    return f"{title}\n\n{detail}\n\n{head}\n💰 Баланс: <b>{fmt_stars(out.new_balance)}</b>"


# ─── МИНЫ ───────────────────────────────────────────────

def _mines_text(bet: int, opened: list[int], db_user: User) -> str:
    k = len(opened)
    mult = mines_multiplier(k)
    text = (f"💣 <b>Мины</b>\nСтавка: {fmt_bal(bet)}\n"
            f"Открыто безопасных: {k}/{MINES_SAFE}\nМножитель: ×{mult:.2f}")
    if k:
        text += f"\nЗабрать: <b>{fmt_bal(calc_payout(db_user, bet, mult))}</b>"
    return text


@router.callback_query(F.data == "game:mines")
async def cb_mines_start(cq: CallbackQuery, db_user: User, state: FSMContext) -> None:
    await _start_bet(cq, db_user, state, "mines", "💣 <b>Мины</b>", MinesSt.bet)


@router.message(MinesSt.bet)
async def msg_mines_bet(message: Message, db_user: User, state: FSMContext) -> None:
    bet, err = _check_bet(message.text, db_user.balance)
    if err:
        await message.answer(err)
        return
    await state.set_state(MinesSt.playing)
    await state.update_data(bet=bet, mines=mines_place(), opened=[], doom=not keep_win())
    await message.answer(_mines_text(bet, [], db_user), parse_mode="HTML",
                         reply_markup=mines_board([], None, None))


@router.callback_query(F.data.startswith("mines:"))
async def cb_mines_play(cq: CallbackQuery, db_user: User, session: AsyncSession, state: FSMContext) -> None:
    if await state.get_state() != MinesSt.playing.state:
        await cq.answer("Игра уже закончилась", show_alert=True)
        return
    parts = cq.data.split(":")
    if parts[1] == "noop":
        await cq.answer()
        return
    data = await state.get_data()
    bet, mines, opened = data["bet"], data["mines"], list(data["opened"])
    doom = data.get("doom", False)

    if parts[1] == "cash":
        if not opened:
            await cq.answer("Сначала открой клетку", show_alert=True)
            return
        await cq.answer()
        await _mines_end(cq, session, db_user, state, bet, opened, mines, win=True)
        return

    i = int(parts[2])
    if i in opened:
        await cq.answer()
        return
    await cq.answer()
    if doom and not opened and i not in mines:
        mines = [i] + mines[:-1]  # проигрышный раунд: первая клетка оказывается миной
        await state.update_data(mines=mines, doom=False)
    if i in mines:
        await _mines_end(cq, session, db_user, state, bet, opened, mines, win=False)
        return

    opened.append(i)
    if len(opened) == MINES_SAFE:  # все безопасные открыты — авто-забор
        await _mines_end(cq, session, db_user, state, bet, opened, mines, win=True)
        return
    await state.update_data(opened=opened)
    pay = calc_payout(db_user, bet, mines_multiplier(len(opened)))
    await _safe_edit(cq, _mines_text(bet, opened, db_user), parse_mode="HTML",
                     reply_markup=mines_board(opened, None, f"💰 Забрать {fmt_bal(pay)}"))


async def _mines_end(cq: CallbackQuery, session: AsyncSession, db_user: User, state: FSMContext,
                     bet: int, opened: list[int], mines: list[int], win: bool) -> None:
    k = len(opened)
    base = mines_multiplier(k) if win else 0.0
    result = f"cash:{k}" if win else f"boom:{k}"
    try:
        out = await settle_game(session, db_user, "MINES", bet, result, base)
    except ValueError as e:
        await state.clear()
        await _safe_edit(cq, f"❌ {e}", reply_markup=back_main())
        return
    await _after_game(session, db_user.id, out.won)
    await session.commit()
    await state.clear()
    if win:
        head = f"💎 <b>Забрал!</b> ×{base:.2f}, +{fmt_stars(out.payout - bet)}"
    else:
        head = f"💥 <b>Мина!</b> Ставка {fmt_bal(bet)} сгорела"
    text = f"💣 <b>Мины</b>\n\n{head}\n💰 Баланс: <b>{fmt_stars(out.new_balance)}</b>"
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=mines_board(opened, mines, None))


# ─── РУЛЕТКА ────────────────────────────────────────────

async def _roulette_play(session: AsyncSession, db_user: User, bet: int, kind: str,
                         pick: Optional[int]) -> str:
    spin = roulette_spin_for(kind, pick)
    _, mult = roulette_win(kind, pick, spin)
    color = "🟢" if spin == 0 else ("🔴" if spin in RED_NUMBERS else "⚫")
    return await _settle_report(session, db_user, bet, "ROULETTE", mult, f"{spin}:{kind}",
                                "🎡 <b>Рулетка</b>", f"Выпало: {color} <b>{spin}</b>")


@router.callback_query(F.data == "game:roulette")
async def cb_roulette_start(cq: CallbackQuery, db_user: User, state: FSMContext) -> None:
    await _start_bet(cq, db_user, state, "roulette", "🎡 <b>Рулетка</b>", RouletteSt.bet)


@router.message(RouletteSt.bet)
async def msg_roulette_bet(message: Message, db_user: User, state: FSMContext) -> None:
    bet, err = _check_bet(message.text, db_user.balance)
    if err:
        await message.answer(err)
        return
    await state.update_data(bet=bet)
    await state.set_state(RouletteSt.kind)
    await message.answer(f"🎡 Ставка <b>{fmt_bal(bet)}</b>. Выбери ставку:", parse_mode="HTML",
                         reply_markup=roulette_kinds())


@router.callback_query(F.data.startswith("roul:"))
async def cb_roulette_kind(cq: CallbackQuery, db_user: User, session: AsyncSession, state: FSMContext) -> None:
    if await state.get_state() != RouletteSt.kind.state:
        await cq.answer("Начни игру заново", show_alert=True)
        return
    kind = cq.data.split(":")[1]
    await cq.answer()
    if kind == "num":
        await state.set_state(RouletteSt.number)
        await cq.message.answer("🎯 Введи число от 0 до 36:")
        return
    bet = (await state.get_data())["bet"]
    await state.clear()
    text = await _roulette_play(session, db_user, bet, kind, None)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=games_menu())


@router.message(RouletteSt.number)
async def msg_roulette_number(message: Message, db_user: User, session: AsyncSession, state: FSMContext) -> None:
    t = (message.text or "").strip()
    if not t.isdigit() or not 0 <= int(t) <= 36:
        await message.answer("❌ Введи число от 0 до 36:")
        return
    bet = (await state.get_data())["bet"]
    await state.clear()
    text = await _roulette_play(session, db_user, bet, "number", int(t))
    await message.answer(text, parse_mode="HTML", reply_markup=games_menu())


# ─── ДЖОКЕР ─────────────────────────────────────────────

@router.callback_query(F.data == "game:joker")
async def cb_joker_start(cq: CallbackQuery, db_user: User, state: FSMContext) -> None:
    await _start_bet(cq, db_user, state, "joker", "🃏 <b>Джокер</b>", JokerSt.bet)


@router.message(JokerSt.bet)
async def msg_joker_bet(message: Message, db_user: User, session: AsyncSession, state: FSMContext) -> None:
    bet, err = _check_bet(message.text, db_user.balance)
    if err:
        await message.answer(err)
        return
    card = joker_draw_for()
    mult = joker_multiplier(card)
    await state.clear()
    text = await _settle_report(session, db_user, bet, "JOKER", mult, card,
                                "🃏 <b>Джокер</b>", f"Карта: <b>{card}</b> (×{mult:g})")
    await message.answer(text, parse_mode="HTML", reply_markup=games_menu())


# ─── БЛЭКДЖЕК ───────────────────────────────────────────

def _bj_table(player: list[str], dealer: list[str], hidden: bool) -> str:
    dealer_str = f"{dealer[0]} 🂠" if hidden else f"{' '.join(dealer)} = {hand_value(dealer)}"
    return (f"🃏 <b>Блэкджек</b>\nДилер: {dealer_str}\n"
            f"Ты: {' '.join(player)} = {hand_value(player)}")


@router.callback_query(F.data == "game:blackjack")
async def cb_bj_start(cq: CallbackQuery, db_user: User, state: FSMContext) -> None:
    await _start_bet(cq, db_user, state, "blackjack", "🃏 <b>Блэкджек</b>", BjSt.bet)


@router.message(BjSt.bet)
async def msg_bj_bet(message: Message, db_user: User, session: AsyncSession, state: FSMContext) -> None:
    bet, err = _check_bet(message.text, db_user.balance)
    if err:
        await message.answer(err)
        return
    deck = new_deck()
    player = [deck.pop(), deck.pop()]
    dealer = [deck.pop(), deck.pop()]
    if not keep_win():
        dealer = ["A", "K"]  # проигрышный раунд: у дилера блэкджек
    if is_blackjack(player) or is_blackjack(dealer):  # натуральный блэкджек — сразу расчёт
        outcome, mult = blackjack_settle(player, dealer)
        await state.clear()
        text = await _settle_report(session, db_user, bet, "BLACKJACK", mult, outcome,
                                    "🃏 <b>Блэкджек</b>", _bj_table(player, dealer, hidden=False))
        await message.answer(text, parse_mode="HTML", reply_markup=games_menu())
        return
    await state.set_state(BjSt.playing)
    await state.update_data(bet=bet, deck=deck, player=player, dealer=dealer)
    await message.answer(_bj_table(player, dealer, hidden=True) + f"\n\nСтавка: {fmt_bal(bet)}",
                         parse_mode="HTML", reply_markup=bj_actions())


@router.callback_query(F.data.in_({"bj:hit", "bj:stand"}))
async def cb_bj_play(cq: CallbackQuery, db_user: User, session: AsyncSession, state: FSMContext) -> None:
    if await state.get_state() != BjSt.playing.state:
        await cq.answer("Игра уже закончилась", show_alert=True)
        return
    await cq.answer()
    data = await state.get_data()
    bet, deck, player, dealer = data["bet"], data["deck"], data["player"], data["dealer"]

    if cq.data == "bj:hit":
        player.append(deck.pop())
        if hand_value(player) > 21:  # перебор
            await state.clear()
            text = await _settle_report(session, db_user, bet, "BLACKJACK", 0.0, "bust",
                                        "🃏 <b>Блэкджек</b>", _bj_table(player, dealer, hidden=False))
            await _safe_edit(cq, text, parse_mode="HTML", reply_markup=games_menu())
            return
        await state.update_data(deck=deck, player=player)
        await _safe_edit(cq, _bj_table(player, dealer, hidden=True) + f"\n\nСтавка: {fmt_bal(bet)}",
                         parse_mode="HTML", reply_markup=bj_actions())
        return

    # stand: дилер добирает до 17, потом расчёт
    dealer_play(dealer, deck)
    outcome, mult = blackjack_settle(player, dealer)
    await state.clear()
    text = await _settle_report(session, db_user, bet, "BLACKJACK", mult, outcome,
                                "🃏 <b>Блэкджек</b>", _bj_table(player, dealer, hidden=False))
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=games_menu())


# ─── КОЛЕСО ФОРТУНЫ ─────────────────────────────────────

@router.callback_query(F.data == "game:wheel")
async def cb_wheel_start(cq: CallbackQuery, db_user: User, state: FSMContext) -> None:
    await _start_bet(cq, db_user, state, "wheel", "🎠 <b>Колесо фортуны</b>", WheelSt.bet)


@router.message(WheelSt.bet)
async def msg_wheel_bet(message: Message, db_user: User, session: AsyncSession, state: FSMContext) -> None:
    bet, err = _check_bet(message.text, db_user.balance)
    if err:
        await message.answer(err)
        return
    mult = wheel_spin()
    await state.clear()
    text = await _settle_report(session, db_user, bet, "WHEEL", mult, f"x{mult:g}",
                                "🎠 <b>Колесо фортуны</b>", f"Сектор: <b>×{mult:g}</b>")
    await message.answer(text, parse_mode="HTML", reply_markup=games_menu())


# ═══════════════════════════════════════════════════════
#  ПРОМОКОДЫ
# ═══════════════════════════════════════════════════════

def _promo_card(code: str, amount: int, uses: int) -> str:
    return (
        f"🎁 <b>ПРОМОКОД НА {fmt_bal(amount)} ⭐</b>\n\n"
        f"🎟 Код: <code>{code}</code>\n"
        f"👥 Активаций: <b>{uses}</b>\n\n"
        "Введи код в боте, звёзды сразу на балансе.\n"
        "⚡ Кто первый, тот и забрал!"
    )


async def _redeem_promo_and_reply(message: Message, session: AsyncSession, db_user: User, raw: str) -> None:
    try:
        amount, balance = await promo_redeem(session, db_user.id, raw)
    except ValueError as e:
        # без rollback: он сбросит db_user; до изменений ValueError не доходит
        await message.answer(f"❌ {e}", reply_markup=back_main())
        return
    await log_event(session, "PROMO_REDEEM", message.from_user.id,
                    {"code": normalize_promo_code(raw), "amount": amount})
    await session.commit()
    await message.answer(
        f"✅ Промокод активирован! Начислено <b>{fmt_bal(amount)} ⭐</b>\n"
        f"💰 Баланс: <b>{fmt_stars(balance)}</b>",
        parse_mode="HTML", reply_markup=main_menu(_play_enabled()),
    )


@router.callback_query(F.data == "menu:promo")
async def cb_menu_promo(cq: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(PromoSt.code)
    await cq.answer()
    await _safe_edit(cq, "🎟 <b>Промокод</b>\n\nВведи код одним сообщением:",
                     parse_mode="HTML", reply_markup=back_main())


@router.message(PromoSt.code)
async def msg_promo_code_player(message: Message, db_user: User, session: AsyncSession,
                                state: FSMContext) -> None:
    await state.clear()
    await _redeem_promo_and_reply(message, session, db_user, message.text or "")


def _split_args(raw: str) -> list[str]:
    try:
        return shlex.split(raw)
    except ValueError:  # незакрытая кавычка — просто по пробелам
        return raw.split()


async def _send_promo_card(bot: Bot, message: Message, promo: Promo, after_menu=None) -> None:
    await message.answer(_promo_card(promo.code, promo.amount, promo.max_uses), parse_mode="HTML")
    await message.answer(
        f"✅ Промокод <code>{promo.code}</code> создан. Перешли карточку выше в канал: "
        "игрокам достаточно ввести код в боте.",
        parse_mode="HTML", reply_markup=after_menu,
    )


async def _quick_create_promo(message: Message, bot: Bot, session: AsyncSession, parts: list[str]) -> None:
    raw_code, raw_amount, raw_uses = parts
    if not raw_amount.isdigit() or not (1 <= int(raw_amount) <= 1_000_000):
        await message.answer("❌ Звёзды: целое число от 1 до 1 000 000"); return
    if not raw_uses.isdigit() or not (1 <= int(raw_uses) <= 100_000):
        await message.answer("❌ Активации: целое число от 1 до 100 000"); return
    code = None
    if raw_code != "-":
        code = normalize_promo_code(raw_code)
        if code is None:
            await message.answer("❌ Код: 3–32 символа, латиница, цифры, _ или -. Или «-», чтобы сгенерировать."); return
    try:
        promo = await promo_create(session, message.from_user.id, int(raw_amount), int(raw_uses), code)
    except ValueError as e:
        await message.answer(f"❌ {e}"); return
    await log_event(session, "PROMO_CREATE", message.from_user.id,
                    {"code": promo.code, "amount": promo.amount, "uses": promo.max_uses})
    await session.commit()
    await _send_promo_card(bot, message, promo)


@router.message(Command("promo"))
async def cmd_promo(message: Message, command: CommandObject, bot: Bot, db_user: User, session: AsyncSession,
                    state: FSMContext) -> None:
    parts = _split_args(command.args or "")
    if _is_admin(message.from_user.username if message.from_user else None) and len(parts) > 1:
        # админ: /promo КОД ЗВЁЗДЫ АКТИВАЦИИ
        if len(parts) == 3:
            await _quick_create_promo(message, bot, session, parts); return
        await message.answer(
            "Формат: <code>/promo КОД ЗВЁЗДЫ АКТИВАЦИИ</code>\n"
            "Например: <code>/promo SUMMER 500 10</code>. Код «-» — сгенерировать самому.",
            parse_mode="HTML")
        return
    if not parts:
        await state.set_state(PromoSt.code)
        await message.answer("🎟 Введи промокод одним сообщением:", reply_markup=back_main())
        return
    await _redeem_promo_and_reply(message, session, db_user, parts[0])


async def _render_admin_promos(cq: CallbackQuery, session: AsyncSession) -> None:
    promos = await promo_list(session)
    lines = [
        f"{'✅' if p.active else '⛔'} <code>{p.code}</code> — {fmt_bal(p.amount)} ⭐, {p.used_count}/{p.max_uses}"
        for p in promos
    ]
    text = "🎟 <b>Промокоды</b>\n\n" + ("\n".join(lines) if lines else "Пока нет ни одного промокода.")
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=admin_promos_kb(promos))


@router.callback_query(F.data == "admin:promos")
async def cb_admin_promos(cq: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await cq.answer()
    await _render_admin_promos(cq, session)


@router.callback_query(F.data.startswith("admin:promo_off:"))
async def cb_admin_promo_off(cq: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    pid = int(cq.data.split(":")[2])
    p = await promo_deactivate(session, pid)
    if p is None:
        await session.rollback()
        await cq.answer("Промокод не найден", show_alert=True); return
    await log_event(session, "PROMO_DEACTIVATE", cq.from_user.id, {"code": p.code})
    await session.commit()
    await cq.answer(f"{p.code} отключён")
    await _render_admin_promos(cq, session)


@router.callback_query(F.data == "admin:promo_new")
async def cb_admin_promo_new(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cq.from_user.username):
        await cq.answer("⛔"); return
    await cq.answer()
    await state.set_state(AdminSt.promo_amount)
    await cq.message.answer("🎁 Сколько звёзд на промокод? (целое число)")


@router.message(AdminSt.promo_amount)
async def msg_promo_amount(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.username if message.from_user else None):
        return
    txt = (message.text or "").strip()
    if not txt.isdigit() or not (1 <= int(txt) <= 1_000_000):
        await message.answer("❌ Введи целое число от 1 до 1 000 000:"); return
    await state.update_data(promo_amount=int(txt))
    await state.set_state(AdminSt.promo_uses)
    await message.answer("👥 Сколько активаций? (сколько людей смогут ввести код)")


@router.message(AdminSt.promo_uses)
async def msg_promo_uses(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.username if message.from_user else None):
        return
    txt = (message.text or "").strip()
    if not txt.isdigit() or not (1 <= int(txt) <= 100_000):
        await message.answer("❌ Введи целое число от 1 до 100 000:"); return
    await state.update_data(promo_uses=int(txt))
    await state.set_state(AdminSt.promo_code)
    await message.answer("🔤 Код: латиница и цифры, 3–32 символа. Или отправь «-», и я сгенерирую сам.")


@router.message(AdminSt.promo_code)
async def msg_promo_code_admin(message: Message, bot: Bot, state: FSMContext, session: AsyncSession) -> None:
    if not _is_admin(message.from_user.username if message.from_user else None):
        return
    data = await state.get_data()
    raw = (message.text or "").strip()
    code = None
    if raw != "-":
        code = normalize_promo_code(raw)
        if code is None:
            await message.answer("❌ Код: 3–32 символа, латиница, цифры, _ или -. Попробуй ещё раз или «-»:")
            return
    try:
        promo = await promo_create(session, message.from_user.id, data["promo_amount"],
                                   data["promo_uses"], code)
    except ValueError as e:
        await message.answer(f"❌ {e}. Введи другой код или «-»:")
        return
    await log_event(session, "PROMO_CREATE", message.from_user.id,
                    {"code": promo.code, "amount": promo.amount, "uses": promo.max_uses})
    await session.commit()
    await state.clear()
    await _send_promo_card(bot, message, promo, after_menu=admin_menu())


# Должен быть последним: ловит только кнопки, которых не обработал ни один хендлер выше.
@router.callback_query()
async def cb_fallback(cq: CallbackQuery) -> None:
    await cq.answer("❓ Неизвестное действие")


@router.message(Command("admin_grant"))
async def cmd_admin_grant(message: Message, command: CommandObject, session: AsyncSession) -> None:
    uname = message.from_user.username if message.from_user else None
    if (uname or "").lower() not in ADMIN_USERNAMES:
        return  # команда видна только владельцу
    parts = (command.args or "").split()
    if not parts:
        rows = await admin_grants_list(session)
        body = "\n".join(f"@{u} — уровень {lvl}" for u, lvl in rows) or "Выданных доступов нет."
        await message.answer(f"👑 <b>Доступы админов</b>\n\n{body}\n\n"
                             "1 — выводы, 2 — выводы и NFT, 3 — всё", parse_mode="HTML")
        return
    if len(parts) != 2 or parts[1] not in ("0", "1", "2", "3"):
        await message.answer("Формат: <code>/admin_grant @user 1</code>\n"
                             "1 — выводы, 2 — выводы и NFT, 3 — всё, 0 — забрать доступ")
        return
    target = parts[0].lstrip("@").lower()
    level = int(parts[1])
    await set_admin_level(session, target, level)
    await session.commit()
    if level:
        await message.answer(f"✅ @{target}: уровень {level}. Карточки придут, если он хотя бы раз запускал бота.")
    else:
        await message.answer(f"✅ @{target}: доступ забран")
