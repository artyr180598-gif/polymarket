"""Telegram Mini App sign-in: check the initData Telegram hands the page.

Telegram signs initData with a key derived from the bot token
(https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app).
A valid signature from the owner's own account (TELEGRAM_CHAT_ID) lets the
app read the bot's data without the dashboard PIN. Read-only: actions still
need the PIN.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

MAX_AGE_S = 24 * 3600


def init_user_id(init_data: str, bot_token: str, now: float | None = None,
                 max_age_s: float = MAX_AGE_S) -> int | None:
    """The signed-in Telegram user id, or None if the data is not genuine."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    given = pairs.pop("hash", "")
    if not given:
        return None
    check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, given):
        return None
    try:
        auth_date = int(pairs.get("auth_date", "0"))
        user = json.loads(pairs.get("user", "{}"))
        uid = int(user.get("id"))
    except (TypeError, ValueError):
        return None
    if (time.time() if now is None else now) - auth_date > max_age_s:
        return None
    return uid


def owner_ok(init_data: str, bot_token: str, owner_chat_id: str) -> bool:
    """True when the Mini App was opened by the owner's own Telegram account."""
    uid = init_user_id(init_data, bot_token)
    try:
        return uid is not None and int(str(owner_chat_id).strip()) == uid
    except ValueError:
        return False


def app_url(public_url: str, railway_domain: str) -> str:
    """https address of the app page, or "" when the bot does not know it."""
    base = (public_url or "").strip().rstrip("/")
    if not base and (railway_domain or "").strip():
        base = "https://" + railway_domain.strip().strip("/")
    if not base.startswith("https://"):
        return ""      # Telegram opens Mini Apps over https only
    return base + "/"
