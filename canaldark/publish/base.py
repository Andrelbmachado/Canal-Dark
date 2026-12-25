"""Shared publishing types and OAuth token storage in the system keyring."""
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

import keyring

SERVICE = "canaldark"
# what `canaldark auth <network> <account>` also needs; "…" stands for the value the user fills in
# TikTok: no --client-secret here, the command asks for it hidden (a secret on argv lands in the shell history)
AUTH_ARGS = {"youtube": "", "instagram": " --ig-user-id …", "facebook": " --page-id …",
             "tiktok": " --client-key …"}


def reconnect_command(platform: str, account: str) -> str:
    """The command that connects platform:account again: the one the panel shows and the log asks to run."""
    return f"canaldark auth {platform} {account}{AUTH_ARGS.get(platform, '')}"


class AuthExpired(Exception):
    """The account token is missing, expired or revoked: the user must reconnect."""


class RetryLater(Exception):
    """Quota or rate limit: keep the video and try again on a later slot."""


@dataclass
class PublishResult:
    id_externo: str
    url: str
    status: Literal["publicado", "rascunho"] = "publicado"   # rascunho: TikTok inbox, the user posts from the app
    motivo: str | None = None  # the network took the video with a catch the user must see (in Portuguese)


class Uploader(Protocol):
    async def upload(self, video: Path, title: str, description: str, tags: list[str],
                     on_progress: Callable[[float], Awaitable[None]], synthetic: bool = False, *,
                     on_sent: Callable[[PublishResult], Awaitable[None]] | None = None) -> PublishResult:
        """Posts the video. `on_sent` is awaited once, the moment the network has accepted it (the post or draft
        exists from then on), before any status check that follows: the caller records the destination there, so a
        stop in the middle of those checks does not post the video again after the restart."""


def load_secret(platform: str, account: str) -> dict:
    raw = keyring.get_password(SERVICE, f"{platform}:{account}")
    if not raw:
        raise AuthExpired(f"conta {platform}:{account} não conectada; rode `canaldark auth {platform} {account}`")
    return json.loads(raw)


def save_secret(platform: str, account: str, data: dict) -> None:
    keyring.set_password(SERVICE, f"{platform}:{account}", json.dumps(data))


def account_status(platform: str, account: str) -> Literal["conectada", "falta"]:
    """Reads only the keyring (no network): "conectada" when a token is stored for platform:account."""
    try:
        raw = keyring.get_password(SERVICE, f"{platform}:{account}")
    except Exception:  # no keyring backend or a locked keychain: the account cannot be used
        return "falta"
    return "conectada" if raw else "falta"
