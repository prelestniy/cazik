# [context: stdlib only — no aiohttp, no DB, so it runs anywhere]
# *the doorman checks the Telegram seal on every initData*

from __future__ import annotations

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
