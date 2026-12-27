# [context: Python 3.12, SQLAlchemy 2 async, PostgreSQL — no HTTP here]
# *the table where every bet is decided: the server rolls, the browser only watches*

from __future__ import annotations

import secrets
from datetime import datetime
from math import comb
from typing import Any, Optional

from sqlalchemy import select, func, delete, or_
from sqlalchemy.ext.asyncio import AsyncSession

import casino_games as cg
from services import fmt_stars, stars_word
from config import NFT_CONTACT
from models import User, GameResult, Withdrawal, NftClaim, GameSession, ApiRequest, AdminLog, Treasury, Transaction
from services import TREASURY_ID, treasury_balance
from services import (
    WITHDRAW_MIN, WITHDRAW_MIN_VIP, WITHDRAW_COOLDOWN, VIP_MULT,
    upsert_user, get_user_by_id, settle_game, create_withdrawal, decide_withdrawal,
    create_nft_claim, get_nft_claims, nft_state, cooldown_left, _add_tx,
)

# Криптостойкий генератор: исходы не зависят от Math.random и от браузера
_rng = secrets.SystemRandom()

NEW_MIN_BET = 100          # мины, рулетка, джокер, блэкджек, колесо
CLASSIC_MIN_BET = 1        # монетка, кубик, слоты — только больше 0
MAX_BALANCE = 10**12
START_BALANCE = 100        # стартовый баланс аккаунта (как default в модели)
HISTORY_LIMIT = 30

GAME_TYPES = {
    "coinflip": "COINFLIP", "dice": "DICE", "slots": "SLOTS", "mines": "MINES",
    "roulette": "ROULETTE", "joker": "JOKER", "blackjack": "BLACKJACK", "wheel": "WHEEL",
}
MINI_SLOT_SYMS = ["7", "BAR", "GRAPE", "LEMON"]   # те же символы, что на барабанах мини-аппа
MINE_OPTIONS = {1, 3, 5, 10, 15, 20}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def mines_mult(k: int, count: int) -> float:
    """Множитель после k открытых безопасных клеток при count минах (как на клиенте)."""
    if k <= 0:
        return 1.0
    return comb(cg.MINES_SIZE, k) / comb(cg.MINES_SIZE - count, k) * cg.MINES_EDGE


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def _int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, f"Поле «{name}» должно быть целым числом")
    if value < lo or value > hi:
        raise ApiError(400, f"Поле «{name}» вне диапазона {lo}–{hi}")
    return value


def _bet(value: Any, min_bet: int, balance: int) -> int:
    bet = _int(value, "ставка", min_bet, MAX_BALANCE)
    if bet > balance:
        raise ApiError(400, "Недостаточно звёзд")
    return bet


async def lock_user(session: AsyncSession, uid: int) -> User:
    """Блокирует строку юзера до конца транзакции: все операции с баланса идут по очереди."""
    r = await session.execute(select(User).where(User.id == uid).with_for_update())
    user = r.scalar_one()
    return user


async def ensure_user(session: AsyncSession, tg_user: dict) -> User:
    return await upsert_user(
        session, tg_id=tg_user["id"], username=tg_user.get("username"),
        first_name=tg_user.get("first_name") or "User", last_name=tg_user.get("last_name"),
    )


# ═══════════════════════════════════════════════════════
#  ИДЕМПОТЕНТНОСТЬ
# ═══════════════════════════════════════════════════════

async def idem_get(session: AsyncSession, actor: int, request_id: Optional[str]) -> Optional[dict]:
    if not request_id:
        return None
    r = await session.execute(select(ApiRequest).where(
        ApiRequest.actor_key == actor, ApiRequest.request_id == request_id))
    row = r.scalar_one_or_none()
    return row.response if row else None


async def idem_put(session: AsyncSession, actor: int, request_id: Optional[str], response: dict) -> None:
    if request_id:
        session.add(ApiRequest(actor_key=actor, request_id=request_id, response=response))


def check_request_id(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not (8 <= len(value) <= 64):
        raise ApiError(400, "request_id должен быть строкой 8–64 символа")
    return value


# ═══════════════════════════════════════════════════════
#  ИГРОК: СОСТОЯНИЕ
# ═══════════════════════════════════════════════════════

async def active_games(session: AsyncSession, uid: int) -> dict:
    """Открытые мины и блэкджек, чтобы интерфейс вернул игрока к ним. Чужие карты и мины не отдаём."""
    out: dict[str, Any] = {"mines": None, "blackjack": None}
    mines = await _get_session(session, uid, "mines")
    if mines:
        k = len(mines.state["opened"])
        out["mines"] = {"bet": mines.bet, "count": mines.state["count"],
                        "opened": mines.state["opened"], "multiplier": mines_mult(k, mines.state["count"])}
    bj = await _get_session(session, uid, "blackjack")
    if bj:
        st = bj.state
        out["blackjack"] = {"bet": bj.bet, "player": st["player"], "dealer": [st["dealer"][0], "?"]}
    return out


def history_row(h: GameResult) -> dict:
    push = (h.payout == h.bet) and not h.won
    return {"at": iso(h.created_at), "game": h.game_type.lower(), "bet": h.bet,
            "payout": h.payout, "won": h.won, "push": push, "detail": h.result}


async def player_state(session: AsyncSession, user: User) -> dict:
    hist = (await session.execute(
        select(GameResult).where(GameResult.user_id == user.id)
        .order_by(GameResult.id.desc()).limit(HISTORY_LIMIT))).scalars().all()
    wds = (await session.execute(
        select(Withdrawal).where(Withdrawal.user_id == user.id)
        .order_by(Withdrawal.id.desc()).limit(10))).scalars().all()
    claims = await get_nft_claims(session, user.id)
    left = await cooldown_left(session, user.id)
    return {
        "active": await active_games(session, user.id),
        "balance": user.balance,
        "vip": user.is_vip,
        "nft": nft_state(claims).lower(),
        "history": [history_row(h) for h in hist],
        "withdrawals": [{"id": w.id, "amount": w.amount, "status": w.status.lower(),
                         "at": iso(w.created_at)} for w in wds],
        "stats": {"games": user.total_games, "wins": user.total_wins},
        "cooldownMs": int(left.total_seconds() * 1000) if left else 0,
        "config": {
            "withdrawMin": WITHDRAW_MIN, "withdrawMinVip": WITHDRAW_MIN_VIP,
            "withdrawCooldownMs": int(WITHDRAW_COOLDOWN.total_seconds() * 1000),
            "vipMult": VIP_MULT, "newMinBet": NEW_MIN_BET, "classicMinBet": CLASSIC_MIN_BET,
            "nftContact": NFT_CONTACT,
        },
    }


# ═══════════════════════════════════════════════════════
#  ИГРОК: ИГРЫ
# ═══════════════════════════════════════════════════════

async def _get_session(session: AsyncSession, uid: int, game: str) -> Optional[GameSession]:
    r = await session.execute(select(GameSession).where(
        GameSession.user_id == uid, GameSession.game == game))
    return r.scalar_one_or_none()


async def _settle(session: AsyncSession, user: User, game: str, bet: int,
                  result: str, mult: float) -> dict:
    try:
        out = await settle_game(session, user, GAME_TYPES[game], bet, result, mult)
    except ValueError as exc:
        raise ApiError(400, str(exc))
    return {"won": out.won, "payout": out.payout, "result": result, "balance": out.new_balance}


async def _single(session: AsyncSession, user: User, game: str, bet_raw: Any, params: dict) -> dict:
    if game == "coinflip":
        bet = _bet(bet_raw, CLASSIC_MIN_BET, user.balance)
        side = params.get("side")
        if side not in ("heads", "tails"):
            raise ApiError(400, "Выбери орёл или решку")
        roll = "heads" if _rng.random() < 0.5 else "tails"
        if roll == side and not cg.keep_win(_rng):
            roll = "tails" if side == "heads" else "heads"
        mult = 1.8 if roll == side else 0.0
        out = await _settle(session, user, game, bet, roll, mult)
        return {"roll": roll, **out}

    if game == "dice":
        bet = _bet(bet_raw, CLASSIC_MIN_BET, user.balance)
        guess = _int(params.get("guess"), "число", 1, 6)
        roll = _rng.randint(1, 6)
        if roll == guess and not cg.keep_win(_rng):
            roll = _rng.choice([x for x in range(1, 7) if x != guess])
        mult = 5.0 if roll == guess else 0.0  # соседнее число больше не возвращает ставку
        out = await _settle(session, user, game, bet, f"roll:{roll},guess:{guess}", mult)
        return {"roll": roll, **out}

    if game == "slots":
        bet = _bet(bet_raw, CLASSIC_MIN_BET, user.balance)
        reels = cg.slots_roll(MINI_SLOT_SYMS, _rng)
        all3 = reels[0] == reels[1] == reels[2]
        two = not all3 and (reels[0] == reels[1] or reels[1] == reels[2] or reels[0] == reels[2])
        mult = 10.0 if all3 else 2.0 if two else 0.0
        out = await _settle(session, user, game, bet, "|".join(reels), mult)
        return {"reels": reels, **out}

    if game == "roulette":
        bet = _bet(bet_raw, NEW_MIN_BET, user.balance)
        kind = params.get("kind")
        pick = None
        if kind == "number":
            pick = _int(params.get("number"), "число", 0, 36)
        elif kind not in ("red", "black", "even", "odd"):
            raise ApiError(400, "Неизвестная ставка на рулетке")
        spin = cg.roulette_spin_for(kind, pick, _rng)
        won, mult = cg.roulette_win(kind, pick, spin)
        out = await _settle(session, user, game, bet, f"{spin}:{kind}", mult)
        return {"spin": spin, **out}

    if game == "joker":
        bet = _bet(bet_raw, NEW_MIN_BET, user.balance)
        card = cg.joker_draw_for(_rng)
        out = await _settle(session, user, game, bet, card, cg.joker_multiplier(card))
        return {"card": card, **out}

    if game == "wheel":
        bet = _bet(bet_raw, NEW_MIN_BET, user.balance)
        mult = cg.wheel_spin(_rng)
        out = await _settle(session, user, game, bet, f"x{mult}", mult)
        return {"mult": mult, **out}

    raise ApiError(400, "Неизвестная игра")


async def _mines(session: AsyncSession, user: User, action: str, bet_raw: Any, params: dict) -> dict:
    sess = await _get_session(session, user.id, "mines")
    if action == "start":
        if sess:
            raise ApiError(409, "Игра уже идёт")
        bet = _bet(bet_raw, NEW_MIN_BET, user.balance)
        count = _int(params.get("count", 3), "мины", 1, 20)
        if count not in MINE_OPTIONS:
            raise ApiError(400, "Количество мин: 1, 3, 5, 10, 15 или 20")
        mines = _rng.sample(range(cg.MINES_SIZE), count)
        # doom: проигрышный раунд — первый клик попадает на мину (см. open ниже)
        session.add(GameSession(user_id=user.id, game="mines", bet=bet,
                                state={"mines": mines, "opened": [], "count": count,
                                       "doom": not cg.keep_win(_rng)}))
        return {"opened": [], "multiplier": 1.0, "balance": user.balance}
    if not sess:
        raise ApiError(409, "Нет активной игры")
    st = sess.state
    opened: list[int] = list(st["opened"])
    count = st["count"]

    if action == "open":
        cell = _int(params.get("cell"), "клетка", 0, cg.MINES_SIZE - 1)
        if cell in opened:
            raise ApiError(400, "Эта клетка уже открыта")
        mines_now = list(st["mines"])
        if st.get("doom") and not opened and cell not in mines_now:
            mines_now = [cell] + mines_now[:-1]  # проигрышный раунд: первая клетка оказывается миной
        if cell in mines_now:
            out = await _settle(session, user, "mines", sess.bet, f"boom:{len(opened)}", 0.0)
            await session.delete(sess)
            return {"boom": True, "mines": mines_now, "opened": opened, **out}
        opened.append(cell)
        k = len(opened)
        if k >= cg.MINES_SIZE - count:  # все безопасные открыты — авто-забор
            out = await _settle(session, user, "mines", sess.bet, f"cash:{k}", mines_mult(k, count))
            await session.delete(sess)
            return {"boom": False, "cashed": True, "mines": st["mines"], "opened": opened, **out}
        sess.state = {**st, "opened": opened}
        return {"boom": False, "opened": opened, "multiplier": mines_mult(k, count),
                "balance": user.balance}

    if action == "cash":
        k = len(opened)
        if k == 0:
            raise ApiError(400, "Сначала открой хотя бы одну клетку")
        out = await _settle(session, user, "mines", sess.bet, f"cash:{k}", mines_mult(k, count))
        await session.delete(sess)
        return {"boom": False, "cashed": True, "mines": st["mines"], "opened": opened, **out}

    raise ApiError(400, "Неизвестное действие")


def _bj_view(player: list[str], dealer: list[str], finished: bool) -> dict:
    shown = dealer if finished else [dealer[0], "?"]
    return {
        "player": player, "playerValue": cg.hand_value(player),
        "dealer": shown,
        "dealerValue": cg.hand_value(dealer) if finished else None,
    }


async def _blackjack(session: AsyncSession, user: User, action: str, bet_raw: Any, params: dict) -> dict:
    sess = await _get_session(session, user.id, "blackjack")

    async def finish(bet: int, deck: list[str], player: list[str], dealer: list[str]) -> dict:
        if cg.hand_value(player) <= 21:
            cg.dealer_play(dealer, deck)
        outcome, mult = cg.blackjack_settle(player, dealer)
        out = await _settle(session, user, "blackjack", bet, outcome, mult)
        if sess is not None:
            await session.delete(sess)
        return {"outcome": outcome, "finished": True, **_bj_view(player, dealer, True), **out}

    if action == "deal":
        if sess:
            raise ApiError(409, "Раздача уже идёт")
        bet = _bet(bet_raw, NEW_MIN_BET, user.balance)
        deck = cg.new_deck(_rng)
        player = [deck.pop(), deck.pop()]
        dealer = [deck.pop(), deck.pop()]
        if not cg.keep_win(_rng):
            dealer = ["A", "K"]  # проигрышный раунд: у дилера блэкджек
        if cg.is_blackjack(player) or cg.is_blackjack(dealer):
            outcome, mult = cg.blackjack_settle(player, dealer)
            out = await _settle(session, user, "blackjack", bet, outcome, mult)
            return {"outcome": outcome, "finished": True, **_bj_view(player, dealer, True), **out}
        session.add(GameSession(user_id=user.id, game="blackjack", bet=bet,
                                state={"deck": deck, "player": player, "dealer": dealer}))
        return {"finished": False, **_bj_view(player, dealer, False), "balance": user.balance}

    if not sess:
        raise ApiError(409, "Нет активной раздачи")
    st = sess.state
    deck, player, dealer = list(st["deck"]), list(st["player"]), list(st["dealer"])

    if action == "hit":
        player.append(deck.pop())
        if cg.hand_value(player) > 21:
            return await finish(sess.bet, deck, player, dealer)
        sess.state = {"deck": deck, "player": player, "dealer": dealer}
        return {"finished": False, **_bj_view(player, dealer, False), "balance": user.balance}

    if action == "stand":
        return await finish(sess.bet, deck, player, dealer)

    raise ApiError(400, "Неизвестное действие")


async def play(session: AsyncSession, user: User, game: str, action: str,
               bet: Any, params: dict) -> dict:
    if game not in GAME_TYPES:
        raise ApiError(400, "Неизвестная игра")
    if game == "mines":
        return await _mines(session, user, action, bet, params)
    if game == "blackjack":
        return await _blackjack(session, user, action, bet, params)
    if action not in ("", "play"):
        raise ApiError(400, "Неизвестное действие")
    return await _single(session, user, game, bet, params)


# ═══════════════════════════════════════════════════════
#  ИГРОК: ВЫВОД И NFT
# ═══════════════════════════════════════════════════════

async def player_withdraw(session: AsyncSession, user: User, amount: Any) -> dict:
    amt = _int(amount, "сумма", 1, MAX_BALANCE)
    try:
        w = await create_withdrawal(session, user.id, amt)
    except ValueError as exc:
        raise ApiError(400, str(exc))
    return {"id": w.id, "status": w.status.lower(), "amount": w.amount, "balance": user.balance}


async def player_nft(session: AsyncSession, user: User) -> dict:
    try:
        claim = await create_nft_claim(session, user.id)
    except ValueError as exc:
        raise ApiError(400, str(exc))
    return {"nft": "pending", "id": claim.id}


# ═══════════════════════════════════════════════════════
#  АДМИН
# ═══════════════════════════════════════════════════════

async def _log(session: AsyncSession, admin_tg: int, admin_username: Optional[str],
               action: str, target: Optional[int], before: Any, after: Any) -> None:
    session.add(AdminLog(admin_tg_id=admin_tg, admin_username=admin_username, action=action,
                         target_user_id=target,
                         before=None if before is None else str(before)[:255],
                         after=None if after is None else str(after)[:255]))


async def admin_stats(session: AsyncSession) -> dict:
    total_balance = (await session.execute(select(func.coalesce(func.sum(User.balance), 0)))).scalar_one()
    games = (await session.execute(select(func.coalesce(func.sum(User.total_games), 0)))).scalar_one()
    wins = (await session.execute(select(func.coalesce(func.sum(User.total_wins), 0)))).scalar_one()
    vip = (await session.execute(select(func.count(User.id)).where(User.is_vip.is_(True)))).scalar_one()
    pend = (await session.execute(select(Withdrawal.amount).where(Withdrawal.status == "PENDING"))).scalars().all()
    pending_nft = (await session.execute(select(func.count(NftClaim.id)).where(
        NftClaim.status == "PENDING"))).scalar_one()
    return {"totalBalance": int(total_balance), "games": int(games), "wins": int(wins),
            "vip": int(vip), "pendingWithdrawals": len(pend),
            "pendingWithdrawalsSum": int(sum(pend)), "pendingNft": int(pending_nft)}


def _user_row(u: User) -> dict:
    return {"id": u.id, "tgId": u.telegram_id, "name": f"{u.first_name} {u.last_name or ''}".strip(),
            "username": u.username, "balance": u.balance, "games": u.total_games,
            "wins": u.total_wins, "vip": u.is_vip, "blocked": u.is_blocked}


async def admin_users(session: AsyncSession, q: str, flt: str, limit: int, offset: int) -> dict:
    stmt = select(User)
    if flt == "vip":
        stmt = stmt.where(User.is_vip.is_(True))
    elif flt == "wd":
        stmt = stmt.where(User.id.in_(select(Withdrawal.user_id).where(Withdrawal.status == "PENDING")))
    elif flt:
        raise ApiError(400, "Неизвестный фильтр")
    q = q.strip()[:64]
    if q:
        if q.isdigit():
            n = int(q)
            stmt = stmt.where(or_(User.id == n, User.telegram_id == n))
        else:
            like = f"%{q.lower()}%"
            stmt = stmt.where(or_(func.lower(User.first_name).like(like),
                                  func.lower(User.last_name).like(like),
                                  func.lower(User.username).like(like)))
    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await session.execute(stmt.order_by(User.id.desc()).limit(limit).offset(offset))).scalars().all()
    return {"total": int(total), "items": [_user_row(u) for u in rows]}


async def admin_user_card(session: AsyncSession, uid: int) -> dict:
    user = await get_user_by_id(session, uid)
    if not user:
        raise ApiError(404, "Пользователь не найден")
    hist = (await session.execute(select(GameResult).where(GameResult.user_id == uid)
            .order_by(GameResult.id.desc()).limit(HISTORY_LIMIT))).scalars().all()
    wds = (await session.execute(select(Withdrawal).where(Withdrawal.user_id == uid)
           .order_by(Withdrawal.id.desc()).limit(20))).scalars().all()
    claims = await get_nft_claims(session, uid)
    return {**_user_row(user), "tgId": user.telegram_id, "createdAt": iso(user.created_at),
            "nft": nft_state(claims).lower(),
            "history": [history_row(h) for h in hist],
            "withdrawals": [{"id": w.id, "amount": w.amount, "status": w.status.lower(),
                             "at": iso(w.created_at), "decidedAt": iso(w.decided_at)} for w in wds]}


async def admin_balance(session: AsyncSession, admin_tg: int, admin_username: Optional[str],
                        uid: int, mode: Any, amount: Any) -> dict:
    if mode not in ("add", "sub", "set"):
        raise ApiError(400, "Режим: add, sub или set")
    amt = _int(amount, "сумма", 0, MAX_BALANCE)
    if mode != "set" and amt <= 0:
        raise ApiError(400, "Сумма должна быть больше 0")
    user = await lock_user(session, uid)
    before = user.balance
    if mode == "add":
        after = min(MAX_BALANCE, before + amt)
    elif mode == "sub":
        if amt > before:
            raise ApiError(409, "Нельзя списать больше, чем на балансе")
        after = before - amt
    else:
        after = amt
    user.balance = after
    await _add_tx(session, uid, "ADMIN_ADJUST", abs(after - before),
                  f"admin {admin_tg} {mode} {amt}")
    await _log(session, admin_tg, admin_username, f"balance_{mode}", uid, before, after)
    return {"balance": after, "before": before}


async def admin_vip(session: AsyncSession, admin_tg: int, admin_username: Optional[str],
                    uid: int, vip: Any) -> dict:
    if not isinstance(vip, bool):
        raise ApiError(400, "Поле «vip» должно быть true или false")
    user = await lock_user(session, uid)
    before = user.is_vip
    user.is_vip = vip
    await _log(session, admin_tg, admin_username, "vip", uid, before, vip)
    return {"vip": vip}


async def admin_treasury(session: AsyncSession) -> dict:
    """Казна = баланс всех игроков вместе (то же, что totalBalance в статистике)."""
    total = (await session.execute(select(func.coalesce(func.sum(User.balance), 0)))).scalar_one()
    return {"balance": int(total)}


async def admin_deposits(session: AsyncSession, limit: int, offset: int) -> dict:
    """Реальные пополнения: транзакции PURCHASE (оплата звёздами). Бонусы, промо и ручные выдачи сюда не входят."""
    purchase = Transaction.type == "PURCHASE"
    total = (await session.execute(select(func.coalesce(func.sum(Transaction.amount), 0))
                                   .where(purchase))).scalar_one()
    per_user = (select(Transaction.user_id.label("uid"),
                       func.sum(Transaction.amount).label("total"),
                       func.count(Transaction.id).label("cnt"))
                .where(purchase).group_by(Transaction.user_id))
    players = (await session.execute(select(func.count()).select_from(per_user.subquery()))).scalar_one()
    rows = (await session.execute(per_user.order_by(func.sum(Transaction.amount).desc(), Transaction.user_id)
                                  .limit(limit).offset(offset))).all()
    ids = [r.uid for r in rows]
    users = {}
    if ids:
        users = {u.id: u for u in (await session.execute(select(User).where(User.id.in_(ids)))).scalars().all()}
    items = []
    for r in rows:
        u = users.get(r.uid)
        if u is None:
            continue
        items.append({"id": u.id, "name": f"{u.first_name} {u.last_name or ''}".strip(),
                      "username": u.username, "total": int(r.total), "count": int(r.cnt)})
    return {"total": int(total), "players": int(players), "items": items}


async def admin_treasury_withdraw(session: AsyncSession, admin_tg: int, admin_username: Optional[str],
                                  amount: Any) -> dict:
    amt = _int(amount, "сумма", 1, MAX_BALANCE)
    row = (await session.execute(select(Treasury).where(Treasury.id == TREASURY_ID)
                                 .with_for_update())).scalar_one_or_none()
    if row is None:
        raise ApiError(409, "Казна ещё не создана, перезапусти бота")
    if amt > row.balance:
        raise ApiError(409, "В казне меньше, чем сумма вывода")
    before = row.balance
    row.balance -= amt
    await _log(session, admin_tg, admin_username, "treasury_withdraw", None, before, row.balance)
    return {"balance": int(row.balance)}


async def admin_reset(session: AsyncSession, admin_tg: int, admin_username: Optional[str],
                      uid: int) -> dict:
    user = await lock_user(session, uid)
    before = user.balance
    for model in (GameResult, Withdrawal, NftClaim, GameSession):
        col = model.user_id
        await session.execute(delete(model).where(col == uid))
    user.balance = START_BALANCE
    user.total_games = 0
    user.total_wins = 0
    user.win_streak = 0
    user.max_win_streak = 0
    await _log(session, admin_tg, admin_username, "reset", uid, before, START_BALANCE)
    return {"balance": START_BALANCE}


async def admin_withdrawal(session: AsyncSession, admin_tg: int, admin_username: Optional[str],
                           wid: int, action: Any) -> dict:
    if action not in ("approve", "reject"):
        raise ApiError(400, "Действие: approve или reject")
    w = await decide_withdrawal(session, wid, action == "approve")
    if w is None:
        raise ApiError(409, "Заявка не найдена или уже обработана")
    await _log(session, admin_tg, admin_username, f"withdraw_{action}", w.user_id, w.amount, w.status)
    return {"id": w.id, "status": w.status.lower()}
