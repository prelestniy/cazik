# [context: aiohttp routes for the Telegram mini apps — same process as the bot]
# *every door checks the seal first; the browser only asks, the server decides*

from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import web

import miniapp as mp
from miniapp_auth import AuthError, verify_init_data, verify_login_token
from models import SessionMaker
from services import get_user

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "webapp"
MAX_BODY = 16 * 1024

_hits: dict[str, deque] = defaultdict(deque)


def _allow(key: str, per_sec: int) -> bool:
    """Скользящее окно в 1 секунду на ключ (юзер + группа эндпоинтов)."""
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] >= 1.0:
        q.popleft()
    if len(q) >= per_sec:
        return False
    q.append(now)
    return True


class Ctx:
    def __init__(self, tg: dict, admin: bool):
        self.tg = tg
        self.actor: int = tg["id"]
        self.admin = admin
        self.user: Any = None
        self.username: str = (tg.get("username") or "").lower()


def _err(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def _body(request: web.Request) -> dict:
    if request.content_length and request.content_length > MAX_BODY:
        raise mp.ApiError(413, "Слишком большой запрос")
    try:
        data = await request.json()
    except Exception:
        raise mp.ApiError(400, "Некорректный JSON")
    if not isinstance(data, dict):
        raise mp.ApiError(400, "Тело запроса должно быть объектом")
    return data


def _route_id(request: web.Request) -> int:
    try:
        return int(request.match_info["id"])
    except (KeyError, ValueError):
        raise mp.ApiError(400, "Некорректный ID")


def _endpoint(handler: Callable[..., Awaitable[dict]], *, bot_token: str,
              admins: set[str], admin: bool, bucket: str, per_sec: int):
    async def view(request: web.Request) -> web.Response:
        try:
            header = request.headers.get("Authorization", "")
            if header.startswith("tma "):
                # Официальный Telegram: initData подписан самим Telegram.
                tg = verify_init_data(header[4:].strip(), bot_token)
                token_auth = False
            elif header.startswith("tgt "):
                # Короткая ссылка из бота (клиенты без initData): подпись нашего бота, срок 10 минут.
                tg = {"id": verify_login_token(header[4:].strip(), bot_token)}
                token_auth = True
            else:
                raise AuthError("Нет данных авторизации")
            ctx = Ctx(tg, admin=admin)
            if not _allow(f"{bucket}:{ctx.actor}", per_sec):
                raise mp.ApiError(429, "Слишком часто, подожди секунду")
            body = await _body(request) if request.method == "POST" else {}
            async with SessionMaker() as session, session.begin():
                if token_auth:
                    # Профиль не трогаем: по токену только находим уже существующего игрока.
                    known = await get_user(session, ctx.actor)
                    if known is None:
                        raise AuthError("Аккаунт не найден, открой игру заново из бота")
                    ctx.user = known
                    ctx.username = (known.username or "").lower()
                else:
                    ctx.user = await mp.ensure_user(session, tg)
                if admin and ctx.username not in admins:
                    raise mp.ApiError(403, "Нет доступа")
                if not admin and ctx.user.is_blocked:
                    raise mp.ApiError(403, "Аккаунт заблокирован")
                result = await handler(session, ctx, request, body)
            return web.json_response(result)
        except AuthError as exc:
            return _err(401, str(exc))
        except mp.ApiError as exc:
            return _err(exc.status, exc.message)
        except Exception:
            log.exception("miniapp api failed: %s", request.path)
            return _err(500, "Внутренняя ошибка, попробуй ещё раз")
    return view


async def _idempotent(session, ctx: Ctx, body: dict, run: Callable[[], Awaitable[dict]]) -> dict:
    rid = mp.check_request_id(body.get("request_id"))
    cached = await mp.idem_get(session, ctx.actor, rid)
    if cached is not None:
        return cached
    result = await run()
    await mp.idem_put(session, ctx.actor, rid, result)
    return result


# ═══════════════════════════════════════════════════════
#  ИГРОК
# ═══════════════════════════════════════════════════════

def setup(app: web.Application, *, bot_token: str, admin_usernames: list[str], notify=None) -> None:
    """notify(session, kind, rid) -> сколько админов получили заявку ('withdraw' или 'nft')."""
    admins = {u.lower().lstrip("@") for u in admin_usernames}

    async def h_me(session, ctx, request, body):
        return await mp.player_state(session, ctx.user)

    async def h_play(session, ctx, request, body):
        game = str(body.get("game", ""))
        action = str(body.get("action", "play"))
        params = body.get("params") or {}
        if not isinstance(params, dict):
            raise mp.ApiError(400, "params должен быть объектом")

        async def run():
            user = await mp.lock_user(session, ctx.user.id)
            return await mp.play(session, user, game, action, body.get("bet"), params)
        return await _idempotent(session, ctx, body, run)

    async def _announce(session, kind: str, rid: int) -> None:
        # как в текстовом боте: если админы не получили, заявку не создаём (исключение откатит транзакцию)
        if notify is None:
            return
        if await notify(session, kind, rid) == 0:
            raise mp.ApiError(503, "Заявка не отправлена: админы недоступны. Попробуй позже.")

    async def h_withdraw(session, ctx, request, body):
        async def run():
            user = await mp.lock_user(session, ctx.user.id)
            res = await mp.player_withdraw(session, user, body.get("amount"))
            await _announce(session, "withdraw", res["id"])
            return res
        return await _idempotent(session, ctx, body, run)

    async def h_nft(session, ctx, request, body):
        async def run():
            user = await mp.lock_user(session, ctx.user.id)
            res = await mp.player_nft(session, user)
            await _announce(session, "nft", res["id"])
            return {"nft": res["nft"]}
        return await _idempotent(session, ctx, body, run)

    # ═══════════════════════════════════════════════════════
    #  АДМИН
    # ═══════════════════════════════════════════════════════

    def admin_write(fn):
        async def handler(session, ctx, request, body):
            async def run():
                return await fn(session, ctx, request, body)
            return await _idempotent(session, ctx, body, run)
        return handler

    async def h_admin_stats(session, ctx, request, body):
        return await mp.admin_stats(session)

    async def h_admin_users(session, ctx, request, body):
        q = request.query
        try:
            limit = min(max(int(q.get("limit", 20)), 1), 50)
            offset = max(int(q.get("offset", 0)), 0)
        except ValueError:
            raise mp.ApiError(400, "limit и offset должны быть числами")
        return await mp.admin_users(session, q.get("q", ""), q.get("filter", ""), limit, offset)

    async def h_admin_user(session, ctx, request, body):
        return await mp.admin_user_card(session, _route_id(request))

    @admin_write
    async def h_admin_balance(session, ctx, request, body):
        return await mp.admin_balance(session, ctx.actor, ctx.username, _route_id(request),
                                      body.get("mode"), body.get("amount"))

    @admin_write
    async def h_admin_vip(session, ctx, request, body):
        return await mp.admin_vip(session, ctx.actor, ctx.username, _route_id(request), body.get("vip"))

    @admin_write
    async def h_admin_reset(session, ctx, request, body):
        return await mp.admin_reset(session, ctx.actor, ctx.username, _route_id(request))

    async def h_admin_treasury(session, ctx, request, body):
        return await mp.admin_treasury(session)

    async def h_admin_deposits(session, ctx, request, body):
        q = request.query
        try:
            limit = min(max(int(q.get("limit", 20)), 1), 50)
            offset = max(int(q.get("offset", 0)), 0)
        except ValueError:
            raise mp.ApiError(400, "limit и offset должны быть числами")
        return await mp.admin_deposits(session, limit, offset)

    @admin_write
    async def h_admin_treasury_wd(session, ctx, request, body):
        return await mp.admin_treasury_withdraw(session, ctx.actor, ctx.username, body.get("amount"))

    @admin_write
    async def h_admin_wd(session, ctx, request, body):
        return await mp.admin_withdrawal(session, ctx.actor, ctx.username, _route_id(request),
                                         body.get("action"))

    def ep(handler, *, admin=False, bucket, per_sec):
        return _endpoint(handler, bot_token=bot_token, admins=admins, admin=admin,
                         bucket=bucket, per_sec=per_sec)

    app.router.add_get("/api/me", ep(h_me, bucket="me", per_sec=10))
    app.router.add_post("/api/me/play", ep(h_play, bucket="play", per_sec=5))
    app.router.add_post("/api/me/withdraw", ep(h_withdraw, bucket="wd", per_sec=2))
    app.router.add_post("/api/me/nft", ep(h_nft, bucket="nft", per_sec=2))

    app.router.add_get("/api/admin/stats", ep(h_admin_stats, admin=True, bucket="adm", per_sec=10))
    app.router.add_get("/api/admin/treasury", ep(h_admin_treasury, admin=True, bucket="adm", per_sec=10))
    app.router.add_get("/api/admin/deposits", ep(h_admin_deposits, admin=True, bucket="adm", per_sec=10))
    app.router.add_post("/api/admin/treasury/withdraw",
                        ep(h_admin_treasury_wd, admin=True, bucket="adm", per_sec=10))
    app.router.add_get("/api/admin/users", ep(h_admin_users, admin=True, bucket="adm", per_sec=10))
    app.router.add_get("/api/admin/users/{id}", ep(h_admin_user, admin=True, bucket="adm", per_sec=10))
    app.router.add_post("/api/admin/users/{id}/balance", ep(h_admin_balance, admin=True, bucket="adm", per_sec=10))
    app.router.add_post("/api/admin/users/{id}/vip", ep(h_admin_vip, admin=True, bucket="adm", per_sec=10))
    app.router.add_post("/api/admin/users/{id}/reset", ep(h_admin_reset, admin=True, bucket="adm", per_sec=10))
    app.router.add_post("/api/admin/withdrawals/{id}", ep(h_admin_wd, admin=True, bucket="adm", per_sec=10))

    # Страницы. Защита не в «секретности» URL: API всё равно проверяет initData и админа.
    def page(name: str):
        async def view(request: web.Request) -> web.Response:
            path = WEB_DIR / name
            if not path.is_file():
                return web.Response(status=404, text="Не найдено")
            return web.FileResponse(path, headers={
                "Cache-Control": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            })
        return view

    app.router.add_get("/app", page("index.html"))
    app.router.add_get("/admin-app", page("admin.html"))
