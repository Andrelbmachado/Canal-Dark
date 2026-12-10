"""Posting schedule: fixed daily slots per channel, in America/Sao_Paulo time."""
import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, time, timedelta

from canaldark.context import Ctx
from canaldark.models import ChannelConfig, Destination, VideoRow
from canaldark.rules import SP, publish_allowed

GRACE = timedelta(minutes=60)  # a slot stays open this long after its time
# why a queued video has no time, as the panel shows it
PAUSED = "canal pausado na Publicação"
ELECTION = "pausa eleitoral: o canal não publica na janela do TSE"
NO_ACCOUNT = "nenhuma conta do canal está conectada (veja o quadro Contas)"
NO_SLOT = "o canal não tem horários livres (veja horarios: no YAML do canal)"


def _slots(cfg: ChannelConfig, day) -> list[datetime]:
    return sorted(datetime.combine(day, time(int(h[:2]), int(h[3:])), tzinfo=SP) for h in cfg.horarios)


def next_slot(cfg: ChannelConfig, now: datetime, published_today: int, urgent: bool,
              last_published: datetime | None = None) -> datetime | None:
    now = now.astimezone(SP)
    tomorrow = _slots(cfg, now.date() + timedelta(days=1))
    if published_today >= cfg.max_por_dia:
        return tomorrow[0] if tomorrow else None
    if urgent:
        return now
    today = _slots(cfg, now.date())
    due = [s for s in today if s <= now]
    if due and now - due[-1] <= GRACE and (last_published is None or last_published < due[-1]):
        return due[-1]
    upcoming = [s for s in today if s > now]
    return upcoming[0] if upcoming else (tomorrow[0] if tomorrow else None)


async def _connections(ctx: Ctx, cfg: ChannelConfig, rows: list[VideoRow]) -> Callable[[Destination], bool]:
    """The publish stage's `connected` for every account the channel and its queued videos name, read once in a
    thread: the keyring can be slow (or locked), and the panel must not wait on it in the event loop."""
    from canaldark.publish import stage  # stage imports next_slot from this module

    dests = stage._channel_destinations(cfg)
    for row in rows:
        with suppress(ValueError):  # bad destinos: publish_video sends the video to erro with the reason
            dests += stage.destinations(row, cfg)
    pairs = {(d.plataforma, d.conta): d for d in dests}
    known = await asyncio.to_thread(lambda: {pair: stage.connected(ctx, d) for pair, d in pairs.items()})
    return lambda dest: known.get((dest.plataforma, dest.conta), False)


async def queue_times(ctx: Ctx, channel: str, now: datetime,
                      is_paused: Callable[[str, str], bool]) -> dict[int, datetime | str]:
    """Video id → when each edited video of `channel` goes out, or why it waits, in the order claim_due takes them.

    A video that went out and only has to be settled leaves first, at `now`, without a slot. Then, by nota DESC and id,
    each video claim_due could take gets next_slot, and its post is simulated before the next one: one more post that
    day (the count starts over on a new day), the last post at that slot. A video claim_due skips gets the reason, and
    so does every video of a channel the worker leaves alone: Publicação paused (`is_paused`, the one the worker
    uses), the election pause, no connected account."""
    from canaldark.publish import stage  # stage imports next_slot from this module

    cfg = ctx.cfgs.get(channel)
    rows = await stage.queued(ctx.db, channel)
    if cfg is None or not rows:
        return {}
    if is_paused(channel, "publicacao"):
        return dict.fromkeys((r.id for r in rows), PAUSED)
    if not publish_allowed(cfg, now):
        return dict.fromkeys((r.id for r in rows), ELECTION)
    is_connected = await _connections(ctx, cfg, rows)
    if not stage._publishable(cfg, now, is_connected):
        return dict.fromkeys((r.id for r in rows), NO_ACCOUNT)
    out: dict[int, datetime | str] = {}
    waiting = []
    for row in rows:
        if await stage._finish_only(ctx, row, cfg, is_connected, now):
            out[row.id] = now
        else:
            waiting.append(row)
    count, last = await stage._channel_stats(ctx.db, channel, now)
    clock = now
    for row in waiting:
        reason = await stage._blocker(ctx, row, cfg, now, is_connected)
        if reason:
            out[row.id] = reason
            continue
        slot = next_slot(cfg, clock, count, row.nota >= stage.URGENT_SCORE, last)
        if slot is None:
            out[row.id] = NO_SLOT
            continue
        out[row.id] = slot
        same_day = slot.astimezone(SP).date() == clock.astimezone(SP).date()
        count = count + 1 if same_day else 1
        clock, last = max(clock, slot), slot
    return out
