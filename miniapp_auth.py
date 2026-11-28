# [context: stdlib only — no aiohttp, no DB, so it runs anywhere]
# *the doorman checks the Telegram seal on every initData*

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

MAX_AGE_SECONDS = 24 * 60 * 60
MAX_INIT_DATA_LEN = 4096


class AuthError(Exception):
    pass


def verify_init_data(init_data: str, bot_token: str,
                     max_age: int = MAX_AGE_SECONDS, now: int | None = None) -> dict:
    """Проверяет подпись Telegram WebApp (HMAC_SHA256 с ключом HMAC("WebAppData", BOT_TOKEN)).
    Возвращает словарь пользователя из поля user. Бросает AuthError при любой ошибке."""
    if not init_data or len(init_data) > MAX_INIT_DATA_LEN:
        raise AuthError("Нет данных авторизации Telegram")

    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=False)
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise AuthError("Повторяющиеся поля в данных авторизации")
    data = dict(pairs)

    received = data.pop("hash", None)
    if not received:
        raise AuthError("Нет подписи в данных авторизации")

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        raise AuthError("Подпись Telegram не сходится")

    try:
        auth_date = int(data.get("auth_date", "0"))
    except ValueError:
        raise AuthError("Некорректная дата авторизации")
    current = int(time.time()) if now is None else now
    if current - auth_date > max_age or auth_date - current > 60:
        raise AuthError("Сессия Telegram устарела, открой мини-апп заново")

    try:
        user = json.loads(data.get("user", ""))
    except (ValueError, TypeError):
        raise AuthError("Нет данных пользователя")
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        raise AuthError("Нет данных пользователя")
    return user


# ═══════════════════════════════════════════════════════
#  Короткая ссылка входа — для клиентов без initData (например, respegram)
# ═══════════════════════════════════════════════════════
# Токен = base64url({"id", "exp"}) + "." + HMAC. Ключ — производный от BOT_TOKEN, секрета в токене нет.

LOGIN_TTL_SECONDS = 10 * 60


def _login_key(bot_token: str) -> bytes:
    return hmac.new(b"miniapp-login", bot_token.encode(), hashlib.sha256).digest()


def make_login_token(tg_id: int, bot_token: str, ttl: int = LOGIN_TTL_SECONDS,
                     now: int | None = None) -> str:
    now = int(time.time()) if now is None else now
    raw = json.dumps({"id": tg_id, "exp": now + ttl}, separators=(",", ":")).encode()
    payload = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = hmac.new(_login_key(bot_token), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_login_token(token: str, bot_token: str, now: int | None = None) -> int:
    """Возвращает Telegram ID из токена или бросает AuthError."""
    if not token or len(token) > 512 or token.count(".") != 1:
        raise AuthError("Ссылка повреждена, открой игру заново из бота")
    payload, sig = token.split(".")
    expected = hmac.new(_login_key(bot_token), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise AuthError("Ссылка недействительна, открой игру заново из бота")
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, TypeError):
        raise AuthError("Ссылка повреждена, открой игру заново из бота")
    current = int(time.time()) if now is None else now
    if not isinstance(data, dict) or not isinstance(data.get("id"), int) or current > data.get("exp", 0):
        raise AuthError("Ссылка устарела, открой игру заново из бота")
    return data["id"]
