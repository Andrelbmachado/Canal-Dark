"""Publish stage: post each edited video to its destinations at the channel's slots, then archive it in the Drive."""
import asyncio
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from canaldark.context import Ctx
from canaldark.db import claim, get_video, now_iso, transition, update_fields
from canaldark.drive import CAPTADOS, EM_EDICAO, PUBLICADOS, USADOS, DriveError, pasta
from canaldark.edit import render
from canaldark.models import ChannelConfig, Destination, State, VideoRow
from canaldark.publish.base import AuthExpired, PublishResult, RetryLater, account_status, reconnect_command
from canaldark.publish.facebook import FB_DAILY_CAP, FacebookUploader
from canaldark.publish.instagram import IG_DAILY_CAP, InstagramUploader
from canaldark.publish.schedule import next_slot
from canaldark.publish.tiktok import TIKTOK_DAILY_CAP, TikTokUploader
from canaldark.publish.youtube import YouTubeUploader
from canaldark.rules import SP, publish_allowed

LIMITS_24H = {"instagram": IG_DAILY_CAP, "facebook": FB_DAILY_CAP, "tiktok": TIKTOK_DAILY_CAP}  # per account
YOUTUBE_DAILY = 90  # the upload quota belongs to the Google project, so it sums every YouTube account
COOLDOWN_AFTER_LIMIT = timedelta(hours=1)
# a video that went out waits this long, from its first post, for an account whose token expired: time to reconnect
# and press "Tentar de novo" (an OAuth app in Testing loses its token every 7 days; Instagram's lasts about 60)
EXPIRED_GRACE = timedelta(hours=24)
URGENT_SCORE = 12.0
IDLE_SLEEP = 15  # publishing follows the channel slots: no need to poll faster
ARCHIVE_IDLE_SLEEP = 3
# a stop waits this long for an upload under way: cut in the middle, the network may still post the video, and the
# restart would post it again (the service's ExitTimeOut leaves room for it)
UPLOAD_GRACE = 120
CANCEL_GRACE = 10  # past UPLOAD_GRACE, what the abandoned upload gets to unwind
POSTED = ("publicado", "rascunho")
RESOLVED = (*POSTED, "pulado")
FAILED = "falhou"  # the network took the video, then reported a failure: not resolved, so the retry sends it again
REEL_SECONDS = (3.0, 90.0)  # Facebook refuses Reels outside this, but only after the whole upload
REEL_LENGTH = "o Facebook só aceita Reels de 3 a 90 s"
ENSAIO_DAYS = 7  # dados/ensaio keeps what the dry run sent this long
PRUNE_EVERY = 24 * 3600  # the publish worker prunes dados/ensaio when it starts and then once a day
NAMES = {"youtube": "YouTube", "instagram": "Instagram", "facebook": "Facebook", "tiktok": "TikTok"}
RETRY_HINT = "e clique em Tentar de novo no quadro Contas"  # after the reconnect command, for an expired account
_DESTINATIONS = TypeAdapter(list[Destination])


class PublishBlocked(Exception):
    """`publish_now` refused; the message (in Portuguese) says why."""


class PublishWaiting(PublishBlocked):
    """`publish_now` ran, but the video stays editado: some destinations wait (a limit, an expired account, a stop)."""


class PublishFailed(Exception):
    """`publish_now` ran and the video went to erro; the message (in Portuguese) is the error."""


class DryRunUploader:
    """`--ensaio`: instead of publishing, puts the MP4 in dados/ensaio (one per video, whatever the networks) with a
    .txt per network holding what it would get: title, caption and hashtags."""

    def __init__(self, platform: str, out_dir: Path):
        self.platform, self.out_dir = platform, out_dir

    async def upload(self, video, title, description, tags, on_progress, synthetic=False, *,
                     on_sent=None) -> PublishResult:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        media = self.out_dir / _ensaio_name(video)
        await asyncio.to_thread(_keep, video, media)
        media.with_name(f"{media.stem}-{self.platform}.txt").write_text(
            f"{title}\n\n{description}\n\n{' '.join(tags)}", encoding="utf-8")
        await on_progress(100)
        result = PublishResult(id_externo="ensaio", url=media.resolve().as_uri())  # encoded: paths with spaces or %
        if on_sent is not None:
            await on_sent(result)
        return result


def _ensaio_name(video: Path) -> str:
    """<id>.mp4 for a final already named after its video, else <id>-<name> (finals live in editados/<id>/)."""
    return video.name if video.stem == video.parent.name else f"{video.parent.name}-{video.name}"


def _keep(video: Path, media: Path) -> None:
    """The video's one file in dados/ensaio: a hard link to the final, which takes no disk while the final exists and
    stays readable after the archive deletes it, or a copy where the two folders cannot share a file."""
    try:
        if media.samefile(video):  # another network of the same video
            os.utime(media)
            return
    except OSError:
        pass  # not there yet
    media.unlink(missing_ok=True)  # a leftover of an older database with the same id
    try:
        os.link(video, media)
    except OSError:
        shutil.copyfile(video, media)
    os.utime(media)  # ENSAIO_DAYS count from the dry run, not from the edit (the final shares this date)


def prune_ensaio(folder: Path, now: float | None = None) -> int:
    """Deletes the files of dados/ensaio older than ENSAIO_DAYS; returns how many went."""
    limit = (time.time() if now is None else now) - ENSAIO_DAYS * 86400
    try:
        entries = list(folder.iterdir())
    except FileNotFoundError:
        return 0
    gone = 0
    for entry in entries:
        try:
            if entry.is_file() and entry.stat().st_mtime < limit:
                entry.unlink()
                gone += 1
        except OSError:
            pass  # gone meanwhile or locked: the next prune tries again
    return gone


def _tiktok_mode(ctx: Ctx, account: str) -> str:
    for cfg in ctx.cfgs.values():
        if cfg.contas.get("tiktok") == account:
            return cfg.tiktok_modo
    return "rascunho"  # an account no channel lists: the safe mode


def real_uploaders(ctx: Ctx) -> Callable[[str, str], Any]:
    """(platform, account) → uploader, one per account; every platform copies to dados/ensaio in a dry run."""
    cache: dict[tuple[str, str, str | None], Any] = {}

    def get(platform: str, account: str):
        mode = _tiktok_mode(ctx, account) if platform == "tiktok" else None
        key = (platform, account, mode)
        if key not in cache:
            if ctx.dry_run:
                cache[key] = DryRunUploader(platform, ctx.data / "ensaio")
            elif platform == "youtube":
                cache[key] = YouTubeUploader(account)
            elif platform == "instagram":
                cache[key] = InstagramUploader(account)
            elif platform == "facebook":
                cache[key] = FacebookUploader(account)
            elif platform == "tiktok":
                cache[key] = TikTokUploader(account, modo=mode)
            else:
                return None
        return cache[key]
    return get


# ---- destinations, caption, accounts ------------------------------------------


def _channel_destinations(cfg: ChannelConfig) -> list[Destination]:
    return [Destination(plataforma=p, conta=c) for p, c in cfg.contas.items()]


def destinations(row: VideoRow, cfg: ChannelConfig) -> list[Destination]:
    """The destinations chosen for this video in the panel or, without them, the channel's `contas`.

    Raises ValueError when the stored JSON is not a list of destinations."""
    if not (row.destinos or "").strip():
        return _channel_destinations(cfg)
    chosen: dict[str, Destination] = {}
    for dest in _DESTINATIONS.validate_json(row.destinos):
        chosen.setdefault(dest.plataforma, dest)  # publicacoes keeps one row per network: the first account wins
    return list(chosen.values())


def caption(row: VideoRow, cfg: ChannelConfig) -> str:
    credit = f"{row.autor} ({row.url_origem})" if row.autor else row.url_origem
    text = f"{(row.manchete or row.titulo_origem).strip()}\n\nCréditos: {credit}"
    tags = [t if t.startswith("#") else f"#{t}" for t in (h.strip() for h in cfg.hashtags) if t]
    return f"{text}\n\n{' '.join(tags)}" if tags else text


def connected(ctx: Ctx, dest: Destination) -> bool:
    return ctx.dry_run or account_status(dest.plataforma, dest.conta) == "conectada"


def _connections(ctx: Ctx) -> Callable[[Destination], bool]:
    """`connected` remembered for one pass: every video asks about the same few accounts."""
    seen: dict[tuple[str, str], bool] = {}

    def check(dest: Destination) -> bool:
        key = (dest.plataforma, dest.conta)
        if key not in seen:
            seen[key] = connected(ctx, dest)
        return seen[key]
    return check


def _publishable(cfg: ChannelConfig, now: datetime, is_connected: Callable[[Destination], bool]) -> bool:
    return publish_allowed(cfg, now) and any(is_connected(d) for d in _channel_destinations(cfg))


def channel_publishable(ctx: Ctx, cfg: ChannelConfig, now: datetime) -> bool:
    return _publishable(cfg, now, lambda d: connected(ctx, d))


# ---- limits and history -------------------------------------------------------


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _day_start(now: datetime) -> datetime:
    return datetime.combine(now.astimezone(SP).date(), dtime(0), tzinfo=SP)


def _marks(values: tuple) -> str:
    return ", ".join("?" * len(values))


async def _limit_reached(db, dest: Destination, now: datetime) -> bool:
    """YouTube: 90 in the São Paulo day, all accounts together; the others: their cap in the last 24 h per account."""
    if dest.plataforma == "youtube":
        sql = f"SELECT COUNT(*) FROM publicacoes WHERE plataforma = 'youtube' AND status IN ({_marks(POSTED)})" \
              f" AND publicado_em >= ?"
        params, cap = (*POSTED, _utc(_day_start(now))), YOUTUBE_DAILY
    else:
        cap = LIMITS_24H.get(dest.plataforma)
        if cap is None:
            return False
        sql = f"SELECT COUNT(*) FROM publicacoes WHERE plataforma = ? AND conta = ? AND status IN ({_marks(POSTED)})" \
              f" AND publicado_em >= ?"
        params = (dest.plataforma, dest.conta, *POSTED, _utc(now - timedelta(hours=24)))
    async with db.execute(sql, params) as cur:
        (count,) = await cur.fetchone()
    return count >= cap


def _blocked(ctx: Ctx, dest: Destination, now: datetime) -> bool:
    """The account's token expired (paused until reconnected) or it hit a limit less than an hour ago."""
    key = (dest.plataforma, dest.conta)
    if key in ctx.paused_accounts:
        return True
    until = ctx.cooldown.get(key)
    if until is None:
        return False
    if until <= now:
        ctx.cooldown.pop(key, None)
        return False
    return True


async def _resolved(db, video_id: int) -> dict[str, str]:
    """platform → status of the destinations already settled for the video.

    A "pulado" only settles once the video went out somewhere: until then an account connected meanwhile still gets
    the video, and a video whose destinations were all skipped waits for a connection instead of getting stuck."""
    async with db.execute(f"SELECT plataforma, status FROM publicacoes WHERE video_id = ? AND status IN "
                          f"({_marks(RESOLVED)})", (video_id, *RESOLVED)) as cur:
        done = {r["plataforma"]: r["status"] for r in await cur.fetchall()}
    return done if any(s in POSTED for s in done.values()) else {}


async def _channel_stats(db, channel: str, now: datetime) -> tuple[int, datetime | None]:
    """(videos of the channel posted today in São Paulo, time of the channel's last post)."""
    join = "FROM publicacoes p JOIN videos v ON v.id = p.video_id WHERE v.canal = ?"
    async with db.execute(f"SELECT COUNT(DISTINCT p.video_id) {join} AND p.status IN ({_marks(POSTED)})"
                          f" AND p.publicado_em >= ?", (channel, *POSTED, _utc(_day_start(now)))) as cur:
        (count,) = await cur.fetchone()
    async with db.execute(f"SELECT MAX(p.publicado_em) {join} AND p.status IN ({_marks(POSTED)})",
                          (channel, *POSTED)) as cur:
        (last,) = await cur.fetchone()
    return count, datetime.fromisoformat(last) if last else None


def _expired(ctx: Ctx, dest: Destination) -> bool:
    """The account's token expired: it waits for `canaldark auth` and its "Tentar de novo" in the Contas board."""
    return (dest.plataforma, dest.conta) in ctx.paused_accounts


async def _first_post(db, video_id: int) -> datetime | None:
    """When the video first went out (its earliest posted row), or None while it went out nowhere.

    A posted row without a readable time counts as long ago: the grace never holds a video for good."""
    async with db.execute(f"SELECT publicado_em FROM publicacoes WHERE video_id = ? AND status IN ({_marks(POSTED)})",
                          (video_id, *POSTED)) as cur:
        stamps = [r[0] for r in await cur.fetchall()]
    if not stamps:
        return None
    times = []
    for stamp in stamps:
        try:
            when = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            return datetime.min.replace(tzinfo=timezone.utc)
        times.append(when if when.tzinfo else when.replace(tzinfo=timezone.utc))
    return min(times)


def _kept_until(first: datetime | None, now: datetime) -> datetime | None:
    """Until when an expired account still holds a video that went out at `first`; None when it went out nowhere yet
    (it waits however long it takes) or the grace is over (the video finishes without the account)."""
    if first is None or now - first >= EXPIRED_GRACE:
        return None
    return first + EXPIRED_GRACE


async def _left(ctx: Ctx, row: VideoRow, cfg: ChannelConfig) -> tuple[list[Destination], datetime | None]:
    """(the destinations still pending, when the video first went out or None); ValueError on bad destinos."""
    dests = destinations(row, cfg)
    done = await _resolved(ctx.db, row.id)
    return [d for d in dests if d.plataforma not in done], await _first_post(ctx.db, row.id) if done else None


def _only_skips_left(ctx: Ctx, pending: list[Destination], first: datetime | None,
                     is_connected: Callable[[Destination], bool], now: datetime) -> bool:
    """The video went out and every destination left is a disconnected account, or an expired one past
    EXPIRED_GRACE: publish_video skips them and the video finishes, so an expired token never holds the channel's
    next pack for good. Inside the grace the video waits in editado for the reconnect."""
    if first is None:
        return False
    over = now - first >= EXPIRED_GRACE
    return all(not is_connected(d) or (over and _expired(ctx, d)) for d in pending)


async def _finish_only(ctx: Ctx, row: VideoRow, cfg: ChannelConfig,
                       is_connected: Callable[[Destination], bool], now: datetime) -> bool:
    """Publishing the video now would post nothing, only settle it: it needs no slot of the channel."""
    try:
        pending, first = await _left(ctx, row, cfg)
    except ValueError:
        return False
    return _only_skips_left(ctx, pending, first, is_connected, now)


async def _blocker(ctx: Ctx, row: VideoRow, cfg: ChannelConfig, now: datetime,
                   is_connected: Callable[[Destination], bool]) -> str | None:
    """None when publish_video can do something for the video now: post it to a connected, pending destination, or
    settle what is left once it went out; otherwise the reason."""
    try:
        pending, first = await _left(ctx, row, cfg)
    except ValueError:
        return None  # publish_video sends it to erro with the reason, where the panel shows it
    if _only_skips_left(ctx, pending, first, is_connected, now):
        return None  # also when everything resolved but the move to publicado was lost in a crash
    if not pending:
        return "o vídeo não tem nenhuma rede escolhida"
    live = [d for d in pending if is_connected(d)]
    if not live:
        return "nenhuma conta conectada para os destinos deste vídeo"
    waits = []
    for d in live:
        if _blocked(ctx, d, now):
            waits.append(_held(ctx, d, _kept_until(first, now)))
        elif await _limit_reached(ctx.db, d, now):
            waits.append(f"{_label(d)}: limite de posts atingido")
        else:
            return None
    return f"{'espera' if len(waits) == 1 else 'esperam'}: {'; '.join(waits)}"


# ---- publishing -----------------------------------------------------------------


async def queued(db, channel: str) -> list[VideoRow]:
    """The channel's edited videos in the order claim_due takes them (the panel's queue walks the same list)."""
    async with db.execute("SELECT * FROM videos WHERE canal = ? AND estado = ? ORDER BY nota DESC, id",
                          (channel, State.editado.value)) as cur:
        return [VideoRow(**dict(r)) for r in await cur.fetchall()]


async def claim_due(ctx: Ctx, now: datetime) -> VideoRow | None:
    """The best edited video of a channel whose slot is due and that can go to at least one account now.

    A video that went out and has only disconnected accounts, or expired ones past EXPIRED_GRACE, left comes first and
    needs no slot: it posts nothing, it is only settled, and it would otherwise hold the channel's pack in editado."""
    is_connected = _connections(ctx)
    for channel in ctx.channels_for("publicacao"):
        cfg = ctx.cfgs.get(channel)
        if cfg is None or not _publishable(cfg, now, is_connected):
            continue
        chosen = None
        for row in await queued(ctx.db, channel):
            if await _finish_only(ctx, row, cfg, is_connected, now):
                claimed = await claim(ctx.db, State.editado, State.publicando, video_id=row.id)
                if claimed is not None:
                    return claimed
            elif chosen is None and await _blocker(ctx, row, cfg, now, is_connected) is None:
                chosen = row
        if chosen is None:
            continue
        count, last = await _channel_stats(ctx.db, channel, now)
        slot = next_slot(cfg, now, count, chosen.nota >= URGENT_SCORE, last)
        if slot is None or slot > now:
            continue
        claimed = await claim(ctx.db, State.editado, State.publicando, video_id=chosen.id)
        if claimed is not None:
            return claimed
    return None


async def _fail(ctx: Ctx, video_id: int, msg: str) -> None:
    """Moves the video to `erro` without ever raising (it may have been discarded meanwhile)."""
    try:
        await transition(ctx.db, video_id, State.erro, error=msg)
        await ctx.bus.publish("video.estado", {"id": video_id, "estado": State.erro.value, "erro": msg})
        await ctx.bus.log("publicacao", msg, "erro", video_id)
    except Exception as e:
        try:
            await ctx.bus.log("publicacao", f"{msg} (e não consegui marcar o erro: {e})", "erro", video_id)
        except Exception:
            pass


async def _record(db, video_id: int, dest: Destination, *, status: str, id_externo: str | None = None,
                  url: str | None = None, motivo: str | None = None, publicado_em: str | None = None) -> None:
    await db.execute(
        "INSERT INTO publicacoes (video_id, plataforma, conta, id_externo, url, status, motivo, publicado_em)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(video_id, plataforma) DO UPDATE SET conta = excluded.conta,"
        " id_externo = excluded.id_externo, url = excluded.url, status = excluded.status, motivo = excluded.motivo,"
        " publicado_em = excluded.publicado_em",
        (video_id, dest.plataforma, dest.conta, id_externo, url, status, motivo, publicado_em))
    await db.commit()


async def _hold(ctx: Ctx, dest: Destination, name: str, e: Exception, video_id: int) -> None:
    """AuthExpired pauses the account until it is reconnected; RetryLater rests it for COOLDOWN_AFTER_LIMIT."""
    key = (dest.plataforma, dest.conta)
    if isinstance(e, AuthExpired):
        ctx.paused_accounts.add(key)
        msg = f"{name}: {e} — reconecte com `{reconnect_command(dest.plataforma, dest.conta)}` {RETRY_HINT}"
    else:
        ctx.cooldown[key] = datetime.now(timezone.utc) + COOLDOWN_AFTER_LIMIT
        msg = f"{name}: {e}; tento de novo em 1 h"
    await ctx.bus.log("publicacao", msg, "aviso", video_id)


async def _announce(ctx: Ctx, video_id: int, name: str, res: PublishResult) -> None:
    if res.status == "rascunho":
        msg = f"{name}: rascunho na caixa de entrada do app; poste pelo celular com a legenda e os créditos"
    else:
        msg = f"publicado no {name}" + (f": {res.url}" if res.url else "")
    await ctx.bus.log("publicacao", msg, video_id=video_id)
    if res.motivo:  # it went out, but not as expected (a video the YouTube left private)
        await ctx.bus.log("publicacao", f"{name}: {res.motivo}", "aviso", video_id)


async def _send(ctx: Ctx, row: VideoRow, dest: Destination, name: str, uploader, video: Path, title: str,
                text: str, tags: list[str], on_progress) -> PublishResult:
    """One upload, recorded the moment the network accepts the video (on_sent) and again with its final result.

    Once the video is accepted, an AuthExpired or RetryLater (a status check refused) holds the account but keeps the
    post; any other failure marks the destination "falhou" (not resolved: the retry sends the video again)."""
    sent: PublishResult | None = None
    when: str | None = None

    async def on_sent(res: PublishResult) -> None:
        nonlocal sent, when
        if sent is not None:
            return
        stamp = now_iso()
        await _record(ctx.db, row.id, dest, status=res.status, id_externo=res.id_externo, url=res.url,
                      motivo=res.motivo, publicado_em=stamp)
        sent, when = res, stamp
        await _announce(ctx, row.id, name, res)

    try:
        res = await uploader.upload(video, title, text, tags, on_progress, synthetic=False, on_sent=on_sent)
    except (AuthExpired, RetryLater) as e:
        if sent is None:
            raise
        await _hold(ctx, dest, name, e, row.id)
        return sent
    except Exception as e:
        if sent is not None:
            await _record(ctx.db, row.id, dest, status=FAILED, id_externo=sent.id_externo, url=sent.url,
                          motivo=f"falha ao publicar no {name}: {e}")
        raise
    if sent is None:  # an uploader that reports only at the end
        await on_sent(res)
    else:  # the final word: the checks after the post may have brought the link (Instagram) or another status
        await _record(ctx.db, row.id, dest, status=res.status, id_externo=res.id_externo, url=res.url,
                      motivo=res.motivo, publicado_em=when)
        if res.motivo and res.motivo != sent.motivo:
            await ctx.bus.log("publicacao", f"{name}: {res.motivo}", "aviso", row.id)
    return res


async def _outlast(task: asyncio.Future, deadline: float) -> None:
    """Waits for `task` until the loop time `deadline`, ignoring the cancellations that arrive meanwhile."""
    loop = asyncio.get_running_loop()
    while not task.done():
        left = deadline - loop.time()
        if left <= 0:
            return
        try:
            await asyncio.wait({task}, timeout=left)
        except asyncio.CancelledError:
            pass  # a stop that insists: the deadline still holds


async def _note(ctx: Ctx, msg: str, level: str, video_id: int) -> None:
    """Logs without ever raising, not even on a repeated cancellation (used while a stop waits for an upload)."""
    try:
        await ctx.bus.log("publicacao", msg, level, video_id)
    except (Exception, asyncio.CancelledError):
        pass


async def _shielded(ctx: Ctx, job: Awaitable[PublishResult], name: str, video_id: int) -> PublishResult:
    """Runs one upload as its own task. A stop (a cancel) does not abandon it: cut in the middle, the network may post
    the video anyway, and the restart would post it again. So the cancel waits up to UPLOAD_GRACE for the upload to
    end and be recorded, however often it is repeated, and only then gives the upload up and goes on cancelling."""
    task = asyncio.ensure_future(job)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.done():
            raise
        loop = asyncio.get_running_loop()
        deadline = loop.time() + UPLOAD_GRACE
        await _note(ctx, f"a plataforma está parando: espero o envio ao {name} terminar (até "
                         f"{max(1, round(UPLOAD_GRACE / 60))} min) para não postar o vídeo duas vezes", "aviso",
                    video_id)
        await _outlast(task, deadline)
        if not task.done():
            task.cancel()
            await _outlast(task, loop.time() + CANCEL_GRACE)
        elif not task.cancelled() and task.exception() is not None:  # the video stays queued for the restart
            await _note(ctx, f"falha ao publicar no {name}: {task.exception()}", "erro", video_id)
        raise


async def _final_seconds(video: Path) -> float | None:
    """The final's length, or None when ffprobe cannot tell (the upload then goes ahead and the network decides)."""
    try:
        seconds = (await render.probe(video)).duration
    except Exception:
        return None
    return seconds or None


async def publish_video(ctx: Ctx, row: VideoRow) -> State:
    """Posts to every destination still pending; publicado when all are resolved, editado while some wait."""
    return (await _attempt(ctx, row))[0]


async def _attempt(ctx: Ctx, row: VideoRow) -> tuple[State, str]:
    """publish_video, plus why (in Portuguese) the outcome is not publicado: the error, or what waits."""
    try:
        return await _publish(ctx, row)
    except Exception as e:  # never let one video stop the queue
        msg = f"falha na publicação: {e}"
        await _fail(ctx, row.id, msg)
        return State.erro, msg


def _label(dest: Destination) -> str:
    return f"{NAMES.get(dest.plataforma, dest.plataforma)} ({dest.conta})"


def _held(ctx: Ctx, dest: Destination, kept_until: datetime | None = None) -> str:
    """Why a blocked account waits: expired until reconnected (holding the video until `kept_until`, when it went
    out elsewhere), or resting after a network limit."""
    key = (dest.plataforma, dest.conta)
    if key in ctx.paused_accounts:
        held = f" (o vídeo espera por ela até {kept_until.astimezone(SP):%d/%m %H:%M})" if kept_until else ""
        return (f"{_label(dest)}: conta expirada; reconecte com `{reconnect_command(dest.plataforma, dest.conta)}` "
                f"{RETRY_HINT}{held}")
    until = ctx.cooldown.get(key)
    return f"{_label(dest)}: no limite da rede" + (f" até {until.astimezone(SP):%H:%M}" if until else "")


def _summary(out: list[str], waits: list[str]) -> str:
    """What "Publicar agora" tells the panel when the video stays editado."""
    verb = "espera" if len(waits) == 1 else "esperam"
    if out:
        return f"saiu em {', '.join(out)}; ainda {verb}: {'; '.join(waits)}"
    return f"nada saiu agora; {verb}: {'; '.join(waits)}"


async def _publish(ctx: Ctx, row: VideoRow) -> tuple[State, str]:
    await ctx.bus.publish("video.estado", {"id": row.id, "estado": State.publicando.value})
    cfg = ctx.cfgs[row.canal]
    try:
        dests = destinations(row, cfg)
    except ValueError as e:
        raise RuntimeError("os destinos gravados neste vídeo são inválidos; escolha as contas de novo na aba "
                           "Publicação") from e
    done = await _resolved(ctx.db, row.id)
    pending = [d for d in dests if d.plataforma not in done]
    is_connected = _connections(ctx)
    if not any(s in POSTED for s in done.values()) and not any(is_connected(d) for d in pending):
        # never mark every destination "pulado": the video would be archived without going out anywhere
        await transition(ctx.db, row.id, State.editado)
        await ctx.bus.publish("video.estado", {"id": row.id, "estado": State.editado.value})
        await ctx.bus.log("publicacao", f"[{row.canal}] nenhuma conta conectada para este vídeo; ele espera em editado",
                          "aviso", row.id)
        return State.editado, "nenhuma conta conectada para os destinos deste vídeo"
    video = Path(row.caminho_final) if row.caminho_final else None
    if any(is_connected(d) for d in pending) and (video is None or not video.is_file()):
        raise RuntimeError(f"o arquivo final não está no disco: {row.caminho_final}")
    if ctx.get_uploader is None:
        ctx.get_uploader = real_uploaders(ctx)
    title = (row.manchete or row.titulo_origem)[:100]
    text = caption(row, cfg)
    posted = any(s in POSTED for s in done.values())
    out = [_label(d) for d in dests if done.get(d.plataforma) in POSTED]  # where the video went, for the summary
    waits: list[str] = []  # why each destination left for later waits
    expired: list[Destination] = []  # accounts with an expired token: skipped at the end if the video went out
    skipped: list[str] = []  # why each destination of this pass was skipped
    seconds: list[float | None] = []  # the final's length, read once per pass and only for the Facebook
    for n, dest in enumerate(pending):
        if ctx.stop.is_set():  # a stop never starts another upload: the networks left get the video after the restart
            await transition(ctx.db, row.id, State.editado)
            await ctx.bus.publish("video.estado", {"id": row.id, "estado": State.editado.value})
            stopping = "a plataforma está parando: as redes que faltam recebem o vídeo quando ela voltar"
            await ctx.bus.log("publicacao", f"[{row.canal}] {stopping}", video_id=row.id)
            return State.editado, stopping
        name = _label(dest)
        if not is_connected(dest):
            await _record(ctx.db, row.id, dest, status="pulado", motivo="conta não conectada")
            await ctx.bus.log("publicacao", f"{name}: pulado, a conta não está conectada", "aviso", row.id)
            skipped.append(f"{name}: a conta não está conectada")
            continue
        if dest.plataforma == "facebook":
            if not seconds:
                seconds.append(await _final_seconds(video))
            if seconds[0] is not None and not REEL_SECONDS[0] <= seconds[0] <= REEL_SECONDS[1]:
                await _record(ctx.db, row.id, dest, status="pulado", motivo=REEL_LENGTH)
                await ctx.bus.log("publicacao", f"{name}: pulado, {REEL_LENGTH} (este tem {seconds[0]:.0f} s)",
                                  "aviso", row.id)
                skipped.append(f"{name}: {REEL_LENGTH}")
                continue
        if _expired(ctx, dest):
            expired.append(dest)
            continue
        current = datetime.now(timezone.utc)
        if _blocked(ctx, dest, current):
            waits.append(_held(ctx, dest))
            continue
        if await _limit_reached(ctx.db, dest, current):
            await ctx.bus.log("publicacao", f"{name}: limite de posts atingido; fica para depois", "aviso", row.id)
            waits.append(f"{name}: limite de posts atingido")
            continue
        uploader = ctx.get_uploader(dest.plataforma, dest.conta)
        if uploader is None:
            raise RuntimeError(f"não há uploader para {name}")

        async def on_progress(pct: float, n=n) -> None:
            await ctx.bus.progress(row.id, (n + pct / 100) / len(pending) * 100)

        try:
            await _shielded(ctx, _send(ctx, row, dest, name, uploader, video, title, text, cfg.hashtags,
                                       on_progress), name, row.id)
        except (AuthExpired, RetryLater) as e:  # refused before the network took the video
            await _hold(ctx, dest, name, e, row.id)
            if isinstance(e, AuthExpired):
                expired.append(dest)
            else:
                waits.append(f"{name}: {e}")
            continue
        except Exception as e:
            msg = f"falha ao publicar no {name}: {e}"
            await _fail(ctx, row.id, msg)
            return State.erro, msg
        posted = True
        out.append(name)

    clock = datetime.now(timezone.utc)
    first = await _first_post(ctx.db, row.id) if expired else None
    over = first is not None and clock - first >= EXPIRED_GRACE
    if expired and posted and over and not waits:  # past the grace the video finishes without the expired accounts
        for dest in expired:
            motivo = f"conta expirada; reconecte com `{reconnect_command(dest.plataforma, dest.conta)}`"
            await _record(ctx.db, row.id, dest, status="pulado", motivo=motivo)
            await ctx.bus.log("publicacao", f"{_label(dest)}: pulado, {motivo}", "aviso", row.id)
    else:  # they wait: for the reconnect inside the grace, or because the video went out nowhere yet
        waits += [_held(ctx, d, _kept_until(first, clock)) for d in expired]
    if not waits and not posted:  # every destination skipped: publicado would archive a video that went nowhere
        msg = (f"o vídeo não saiu em nenhuma rede ({'; '.join(skipped)}); troque os destinos na aba Publicação e "
               "clique em Tentar de novo")
        await _fail(ctx, row.id, msg)
        return State.erro, msg
    final = State.editado if waits else State.publicado
    await transition(ctx.db, row.id, final)
    await ctx.bus.publish("video.estado", {"id": row.id, "estado": final.value})
    return final, _summary(out, waits) if waits else ""


async def publish_now(ctx: Ctx, video_id: int, *, now: datetime | None = None) -> State:
    """The "Publicar agora" button: ignores the slot, but not the election pause, the accounts or the limits.

    Returns publicado; raises PublishBlocked when it cannot start, PublishWaiting when the video stays editado and
    PublishFailed when it went to erro, each with the reason in Portuguese for the panel."""
    now = now or datetime.now(SP)
    row = await get_video(ctx.db, video_id)
    if row is None:
        raise PublishBlocked("vídeo não encontrado")
    if row.estado != State.editado:
        raise PublishBlocked(f"o vídeo está em {row.estado.value}; só dá para publicar agora um vídeo editado")
    cfg = ctx.cfgs.get(row.canal)
    if cfg is None:
        raise PublishBlocked(f"o canal {row.canal} não está configurado")
    if not publish_allowed(cfg, now):
        raise PublishBlocked("pausa eleitoral: este canal não publica na janela do TSE "
                             "(desligue com pausa_eleitoral: false)")
    reason = await _blocker(ctx, row, cfg, now, _connections(ctx))
    if reason:
        raise PublishBlocked(reason)
    claimed = await claim(ctx.db, State.editado, State.publicando, video_id=video_id)
    if claimed is None:
        raise PublishBlocked("o vídeo saiu de editado antes de publicar")
    estado, why = await _attempt(ctx, claimed)
    if estado == State.erro:
        raise PublishFailed(why)
    if estado != State.publicado:
        raise PublishWaiting(why)
    return estado


async def _idle(ctx: Ctx, seconds: float) -> None:
    try:
        await asyncio.wait_for(ctx.stop.wait(), seconds)
    except asyncio.TimeoutError:
        pass


async def _log_safely(ctx: Ctx, msg: str) -> None:
    try:
        await ctx.bus.log("publicacao", msg, "erro")
    except Exception:
        pass


async def _warn_unconnected(ctx: Ctx, warned: set[str]) -> None:
    """Logs once per channel when none of its accounts is connected (its publishing stays paused)."""
    if ctx.dry_run:
        return
    for channel in ctx.channels_for("publicacao"):
        cfg = ctx.cfgs.get(channel)
        if cfg is None:
            continue
        if any(connected(ctx, d) for d in _channel_destinations(cfg)):
            warned.discard(channel)
        elif channel not in warned:
            warned.add(channel)
            if cfg.contas:
                commands = ", ".join(f"`{reconnect_command(p, c)}`" for p, c in cfg.contas.items())
                how = f"até você conectar uma delas: {commands}"
            else:
                how = "até você pôr as contas em `contas:` no YAML do canal e conectá-las com `canaldark auth`"
            await ctx.bus.log("publicacao", f"[{channel}] nenhuma conta conectada: a publicação do canal fica em "
                                            f"pausa {how}", "aviso")


async def _prune_ensaio(ctx: Ctx) -> None:
    """Frees dados/ensaio of what a dry run left there more than ENSAIO_DAYS ago; never raises."""
    try:
        gone = await asyncio.to_thread(prune_ensaio, ctx.data / "ensaio")
        if gone:
            await ctx.bus.log("publicacao", f"dados/ensaio: {gone} arquivo(s) com mais de {ENSAIO_DAYS} dias "
                                            "apagado(s)")
    except Exception as e:  # a folder it cannot read: only the disk stays full
        await _log_safely(ctx, f"não consegui limpar dados/ensaio: {e}")


async def publish_worker(ctx: Ctx) -> None:
    warned: set[str] = set()
    pruned: float | None = None  # when dados/ensaio was last pruned (monotonic clock)
    while not ctx.stop.is_set():
        if pruned is None or time.monotonic() - pruned >= PRUNE_EVERY:
            pruned = time.monotonic()
            await _prune_ensaio(ctx)
        row = None
        try:
            await _warn_unconnected(ctx, warned)
            row = await claim_due(ctx, datetime.now(SP))
        except Exception as e:  # keep the worker alive
            await _log_safely(ctx, f"erro ao procurar vídeo para publicar: {e}")
        if row is None:
            await _idle(ctx, IDLE_SLEEP)
            continue
        await publish_video(ctx, row)


# ---- archive --------------------------------------------------------------------


def _final_file(row: VideoRow) -> Path | None:
    """The final MP4 on disk: caminho_final, or the <id>.mp4 it is renamed to right before the upload."""
    if not row.caminho_final:
        return None
    path = Path(row.caminho_final)
    for candidate in (path, path.with_name(f"{row.id}.mp4")):
        if candidate.is_file():
            return candidate
    return None


async def _drop_original(ctx: Ctx, row: VideoRow) -> None:
    """The source leaves the Drive with its info.json, or goes to 4-originais-usados with manter_originais."""
    info = pasta(row.canal, CAPTADOS, f"{row.id}.info.json")
    if ctx.plat.drive.manter_originais:
        usados = pasta(row.canal, USADOS)
        if row.remoto_bruto:
            name = row.remoto_bruto.rsplit("/", 1)[-1]
            kept = pasta(row.canal, USADOS, name)
            if row.remoto_bruto == kept:  # recorded by an attempt that fell: the pack had left it in 2-em-edicao
                source = pasta(row.canal, EM_EDICAO, name)
            else:  # recorded before the move, like remoto_final: no crash leaves the database naming a gone file
                source = row.remoto_bruto
                await update_fields(ctx.db, row.id, remoto_bruto=kept)
            try:
                await ctx.drive.mover(source, usados)
            except DriveError:
                pass  # it moved before a crash; at worst a copy stays orphaned in 2-em-edicao, and nothing is lost
        try:
            await ctx.drive.mover(info, usados)
        except DriveError:
            pass  # a source without info.json, or a retry after it already moved
        return
    if row.remoto_bruto:
        await ctx.drive.apagar(row.remoto_bruto)
        await update_fields(ctx.db, row.id, remoto_bruto=None)
    await ctx.drive.apagar(info)


async def archive_video(ctx: Ctx, row: VideoRow) -> State:
    """`row` is in arquivando: final to 3-publicados/<day>/<id>.mp4, original out of the Drive, local files gone."""
    try:
        await _archive(ctx, row)
    except Exception as e:
        await _fail(ctx, row.id, f"falha ao arquivar no Drive: {e}")
        return State.erro
    return State.arquivado


async def _archive(ctx: Ctx, row: VideoRow) -> None:
    await ctx.bus.publish("video.estado", {"id": row.id, "estado": State.arquivando.value})
    name = f"{row.id}.mp4"
    local = _final_file(row)
    remoto = row.remoto_final
    if local is None and remoto is None:
        raise RuntimeError(f"o arquivo final não está no disco: {row.caminho_final}")
    if remoto is None:
        # recorded before the upload: after a crash, the retry knows the file may already be in the Drive
        remoto = pasta(row.canal, PUBLICADOS, datetime.now(SP).strftime("%Y-%m-%d"), name)
        await update_fields(ctx.db, row.id, remoto_final=remoto)
    if local is not None:  # no local file and remoto_final recorded: it went up before the crash
        if local.name != name:  # the Drive names finals <id>.mp4, whatever the edit stage called the file
            local = local.replace(local.with_name(name))
            await update_fields(ctx.db, row.id, caminho_final=str(local))
        await ctx.drive.enviar(local, remoto.rsplit("/", 1)[0])
    await _drop_original(ctx, row)
    shutil.rmtree(ctx.data / "editados" / str(row.id), ignore_errors=True)
    if row.caminho_local:
        Path(row.caminho_local).unlink(missing_ok=True)
    await update_fields(ctx.db, row.id, caminho_local=None, caminho_final=None)
    await transition(ctx.db, row.id, State.arquivado)
    await ctx.bus.publish("video.estado", {"id": row.id, "estado": State.arquivado.value})
    await ctx.bus.log("publicacao", f"[{row.canal}] arquivado no Drive: {remoto}", video_id=row.id)


async def archive_worker(ctx: Ctx) -> None:
    while not ctx.stop.is_set():
        row = None
        try:
            row = await claim(ctx.db, State.publicado, State.arquivando, channels=ctx.channels_for("publicacao"))
        except Exception as e:  # keep the worker alive
            await _log_safely(ctx, f"erro ao procurar vídeo para arquivar: {e}")
        if row is None:
            await _idle(ctx, ARCHIVE_IDLE_SLEEP)
            continue
        await archive_video(ctx, row)
