"""Etapa de publicação: destinos, legenda, contas conectadas, limites, horário, ensaio e arquivamento no Drive."""
import asyncio
import json
import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import NoKeyringError

from canaldark.db import claim, get_video, insert_video, now_iso, recover, transition, update_fields
from canaldark.drive import DriveError
from canaldark.edit import render
from canaldark.edit.render import MediaInfo
from canaldark.models import PLATFORMS, Destination, DriveConfig, PlatformConfig, State, VideoRow
from canaldark.pack import start_next_pack
from canaldark.publish import stage
from canaldark.publish.base import (AuthExpired, PublishResult, RetryLater, account_status, reconnect_command,
                                   save_secret)
from canaldark.publish.facebook import FacebookUploader
from canaldark.publish.instagram import InstagramUploader
from canaldark.publish.stage import (PublishBlocked, archive_video, caption, claim_due, destinations, publish_now,
                                     publish_video, real_uploaders)
from canaldark.publish.tiktok import TikTokUploader
from canaldark.publish.youtube import YouTubeUploader
from canaldark.rules import SP
from tests.fakes.uploader import uploaders


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.data.get((service, username))

    def set_password(self, service, username, password):
        self.data[(service, username)] = password

    def delete_password(self, service, username):
        self.data.pop((service, username), None)


class BrokenKeyring(MemoryKeyring):
    def get_password(self, service, username):
        raise NoKeyringError("sem chaveiro")


@pytest.fixture
def vault():
    """Keyring em memória: nenhum teste toca o chaveiro de verdade."""
    previous = keyring.get_keyring()
    memory = MemoryKeyring()
    keyring.set_keyring(memory)
    yield memory.data
    keyring.set_keyring(previous)


def connect(*platforms: str, account: str = "teste") -> None:
    for p in platforms:
        save_secret(p, account, {"token": "x"})


async def seed(ctx, n: int = 0, *, nota: float = 20.0, final: bool = True, **fields) -> int:
    """Vídeo editado do canal "teste"; nota 20 passa do URGENT_SCORE e publica fora dos horários."""
    fields.setdefault("estado", State.editado)
    fields.setdefault("manchete", f"Manchete {n}")
    vid = await insert_video(ctx.db, "teste", f"https://youtu.be/v{n}", f"Título {n}", nota=nota, autor="@autor",
                             **fields)
    if final:
        path = ctx.data / "editados" / str(vid) / "final.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"final")
        await update_fields(ctx.db, vid, caminho_final=str(path))
    return vid


async def pubs(ctx, vid: int) -> dict[str, tuple]:
    async with ctx.db.execute("SELECT plataforma, conta, status, motivo, url FROM publicacoes WHERE video_id = ?",
                              (vid,)) as cur:
        return {r["plataforma"]: (r["conta"], r["status"], r["motivo"], r["url"]) for r in await cur.fetchall()}


async def add_posts(ctx, platform: str, account: str, count: int, *, when: datetime, status="publicado") -> None:
    """Posts antigos de outro canal, para encher os limites de uma conta."""
    for i in range(count):
        vid = await insert_video(ctx.db, "outro", f"https://antigo/{platform}/{account}/{status}/{when}/{i}", "t",
                                 estado=State.arquivado)
        await ctx.db.execute(
            "INSERT INTO publicacoes (video_id, plataforma, conta, id_externo, url, status, publicado_em)"
            " VALUES (?, ?, ?, 'x', 'u', ?, ?)",
            (vid, platform, account, status, when.astimezone(timezone.utc).isoformat(timespec="seconds")))
    await ctx.db.commit()


async def log_messages(ctx) -> list[str]:
    return [e["data"]["msg"] for e in await ctx.bus.recent_logs(500)]


def at(day: int, h: int, m: int = 0) -> datetime:
    return datetime(2026, 10, day, h, m, tzinfo=SP)


def now() -> datetime:
    return datetime.now(SP)


def row(**over) -> VideoRow:
    base = dict(id=7, canal="teste", url_origem="https://youtu.be/abc", titulo_origem="Título original",
                estado=State.editado, manchete="Olha isso", autor="@GaiaMemes",
                criado_em="2026-10-17T00:00:00+00:00", atualizado_em="2026-10-17T00:00:00+00:00")
    return VideoRow(**{**base, **over})


# ---- contas ------------------------------------------------------------------


def test_account_status_reads_only_the_keyring(vault):
    connect("youtube")
    assert account_status("youtube", "teste") == "conectada"
    assert account_status("tiktok", "teste") == "falta"
    assert account_status("youtube", "outra") == "falta"
    assert json.loads(vault[("canaldark", "youtube:teste")]) == {"token": "x"}


def test_account_status_without_keyring_backend_is_falta():
    previous = keyring.get_keyring()
    keyring.set_keyring(BrokenKeyring())
    try:
        assert account_status("youtube", "teste") == "falta"
    finally:
        keyring.set_keyring(previous)


# ---- destinos e legenda ------------------------------------------------------


def test_destinations_default_and_override(cfg_factory):
    cfg = cfg_factory(contas={"youtube": "politica", "tiktok": "politica2"})
    assert destinations(row(), cfg) == [Destination(plataforma="youtube", conta="politica"),
                                        Destination(plataforma="tiktok", conta="politica2")]
    override = json.dumps([{"plataforma": "instagram", "conta": "jogos"}])
    assert destinations(row(destinos=override), cfg) == [Destination(plataforma="instagram", conta="jogos")]
    assert destinations(row(destinos="[]"), cfg) == []  # "não publicar" em todas as redes
    with pytest.raises(ValueError):
        destinations(row(destinos='[{"plataforma": "orkut", "conta": "x"}]'), cfg)
    with pytest.raises(ValueError):
        destinations(row(destinos="isso não é json"), cfg)


def test_destinations_keep_one_account_per_network(cfg_factory):
    # publicacoes guarda uma linha por rede: um segundo YouTube postaria de novo e apagaria o link do primeiro
    dup = json.dumps([{"plataforma": "youtube", "conta": "jogos"}, {"plataforma": "tiktok", "conta": "jogos"},
                      {"plataforma": "youtube", "conta": "politica"}])
    assert destinations(row(destinos=dup), cfg_factory()) == [Destination(plataforma="youtube", conta="jogos"),
                                                               Destination(plataforma="tiktok", conta="jogos")]


def test_caption_has_credit_and_hashtags(cfg_factory):
    r = row(manchete="Olha isso", autor="@GaiaMemes", url_origem="https://youtu.be/abc")
    assert caption(r, cfg_factory(hashtags=["#gta6", "games"])) == (
        "Olha isso\n\nCréditos: @GaiaMemes (https://youtu.be/abc)\n\n#gta6 #games")
    assert caption(r, cfg_factory()) == "Olha isso\n\nCréditos: @GaiaMemes (https://youtu.be/abc)"
    assert caption(row(manchete=None, autor=""), cfg_factory()) == (
        "Título original\n\nCréditos: https://youtu.be/abc")


# ---- publicação ----------------------------------------------------------------


async def test_publishes_to_connected_and_skips_missing(ctx, vault):
    ctx.dry_run = False
    connect("youtube")
    ups = uploaders(ctx)
    vid = await seed(ctx, manchete="M" * 150)

    r = await claim_due(ctx, now())
    assert (r.id, r.estado) == (vid, State.publicando)
    assert await publish_video(ctx, r) == State.publicado

    assert (await get_video(ctx.db, vid)).estado == State.publicado
    assert await pubs(ctx, vid) == {
        "youtube": ("teste", "publicado", None, "https://exemplo/1"),
        "instagram": ("teste", "pulado", "conta não conectada", None),
        "facebook": ("teste", "pulado", "conta não conectada", None),
        "tiktok": ("teste", "pulado", "conta não conectada", None)}
    (call,) = ups["youtube"].calls
    assert call["title"] == "M" * 100 and call["synthetic"] is False
    assert call["description"] == "M" * 150 + "\n\nCréditos: @autor (https://youtu.be/v0)"
    assert call["video"] == ctx.data / "editados" / str(vid) / "final.mp4"
    assert not any(ups[p].calls for p in ("instagram", "facebook", "tiktok"))


async def test_no_connected_account_pauses_channel(ctx, vault):
    ctx.dry_run = False
    ups = uploaders(ctx)
    vid = await seed(ctx)

    assert await claim_due(ctx, now()) is None
    with pytest.raises(PublishBlocked, match="nenhuma conta conectada"):
        await publish_now(ctx, vid)
    assert (await get_video(ctx.db, vid)).estado == State.editado
    assert await pubs(ctx, vid) == {} and not any(u.calls for u in ups.values())


async def test_override_to_unconnected_only_is_never_claimed(ctx, vault):
    ctx.dry_run = False
    connect("youtube")
    uploaders(ctx)
    vid = await seed(ctx, nota=30, destinos=json.dumps([{"plataforma": "tiktok", "conta": "teste"}]))

    assert await claim_due(ctx, now()) is None
    assert (await get_video(ctx.db, vid)).estado == State.editado
    other = await seed(ctx, 1, nota=20)  # um vídeo com destino conectado passa na frente do que não pode sair
    assert (await claim_due(ctx, now())).id == other


async def test_publish_video_never_marks_every_destination_skipped(ctx, vault):
    # mesmo pego por fora do claim_due, um vídeo sem nenhuma conta conectada não vira "publicado"
    ctx.dry_run = False
    uploaders(ctx)
    vid = await seed(ctx)
    r = await claim(ctx.db, State.editado, State.publicando, video_id=vid)
    assert await publish_video(ctx, r) == State.editado
    assert await pubs(ctx, vid) == {}


async def test_skipped_destination_is_retried_while_the_video_has_not_gone_out(ctx, vault):
    # o YouTube esperou e nada saiu ainda: o Instagram conectado nesse meio-tempo também recebe o vídeo
    ctx.dry_run = False
    connect("youtube")
    ups = uploaders(ctx, youtube=[RetryLater("cota do YouTube esgotada")])
    vid = await seed(ctx, destinos=json.dumps([{"plataforma": "youtube", "conta": "teste"},
                                               {"plataforma": "instagram", "conta": "teste"}]))
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.editado
    assert (await pubs(ctx, vid))["instagram"][1] == "pulado"

    connect("instagram")
    ctx.cooldown.clear()
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert {k: v[1] for k, v in (await pubs(ctx, vid)).items()} == {"youtube": "publicado", "instagram": "publicado"}
    assert len(ups["instagram"].calls) == 1


async def test_video_left_only_with_skipped_destinations_waits_for_a_connection(ctx, vault):
    ctx.dry_run = False
    connect("youtube")
    uploaders(ctx, youtube=[RetryLater("cota do YouTube esgotada")])
    vid = await seed(ctx, destinos=json.dumps([{"plataforma": "youtube", "conta": "teste"},
                                               {"plataforma": "instagram", "conta": "teste"}]))
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.editado
    await update_fields(ctx.db, vid, destinos=json.dumps([{"plataforma": "instagram", "conta": "teste"}]))  # na aba

    with pytest.raises(PublishBlocked, match="nenhuma conta conectada"):
        await publish_now(ctx, vid)
    connect("instagram")
    assert await publish_now(ctx, vid) == State.publicado
    assert (await pubs(ctx, vid))["instagram"][1] == "publicado"


async def test_video_with_no_network_chosen_is_never_published(ctx):
    ups = uploaders(ctx)
    vid = await seed(ctx, destinos="[]")
    assert await claim_due(ctx, now()) is None
    with pytest.raises(PublishBlocked, match="nenhuma rede escolhida"):
        await publish_now(ctx, vid)
    assert (await get_video(ctx.db, vid)).estado == State.editado and not any(u.calls for u in ups.values())


async def test_override_destinations_are_used(ctx):
    asked = []
    uploaders(ctx, asked)
    vid = await seed(ctx, destinos=json.dumps([{"plataforma": "youtube", "conta": "jogos"},
                                               {"plataforma": "tiktok", "conta": "politica"}]))
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert asked == [("youtube", "jogos"), ("tiktok", "politica")]
    assert {k: v[0] for k, v in (await pubs(ctx, vid)).items()} == {"youtube": "jogos", "tiktok": "politica"}


def final_lasts(monkeypatch, seconds: float) -> list:
    """O ffprobe diz que o final dura `seconds`; devolve a lista dos arquivos lidos."""
    probed = []

    async def probe(path):
        probed.append(Path(path))
        return MediaInfo(1080, 1920, seconds, True)

    monkeypatch.setattr(render, "probe", probe)
    return probed


@pytest.mark.parametrize("seconds,sent", [(2.0, False), (3.0, True), (90.0, True), (120.0, False)])
async def test_facebook_gets_only_reels_of_3_to_90_s(ctx, monkeypatch, seconds, sent):
    # R3.1: o Facebook recusa Reels fora de 3 a 90 s depois do envio inteiro; o destino pula, e as outras redes (o
    # TikTok, que vem depois) recebem o vídeo
    probed = final_lasts(monkeypatch, seconds)
    ups = uploaders(ctx)
    vid = await seed(ctx)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    facebook = (await pubs(ctx, vid))["facebook"][1:3]
    assert facebook == (("publicado", None) if sent else ("pulado", "o Facebook só aceita Reels de 3 a 90 s"))
    assert len(ups["facebook"].calls) == int(sent) and len(ups["tiktok"].calls) == 1
    assert probed == [ctx.data / "editados" / str(vid) / "final.mp4"]  # uma leitura por passada


async def test_video_that_goes_out_nowhere_goes_to_erro(ctx, cfg_factory, monkeypatch):
    # só o Facebook, e o final tem 120 s: sem nenhuma rede, o vídeo não vira publicado (seria arquivado sem ter saído)
    final_lasts(monkeypatch, 120.0)
    ctx.cfgs["teste"] = cfg_factory(contas={"facebook": "teste"})
    ups = uploaders(ctx)
    vid = await seed(ctx)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.erro
    v = await get_video(ctx.db, vid)
    assert (v.estado, v.fila_erro) == (State.erro, State.editado)
    assert "não saiu em nenhuma rede" in v.erro and "3 a 90 s" in v.erro
    assert ups["facebook"].calls == []


async def test_tiktok_draft_counts_as_done(ctx):
    ups = uploaders(ctx)
    ups["tiktok"].status = "rascunho"
    vid = await seed(ctx)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert (await pubs(ctx, vid))["tiktok"][1] == "rascunho"


async def test_reason_given_by_the_network_is_recorded_and_warned(ctx):
    # o YouTube aceitou, mas deixou o vídeo privado: o destino conta como publicado, com o motivo e um aviso no log
    ups = uploaders(ctx)
    reason = "o YouTube deixou o vídeo como privado: veja docs/contas.md"
    ups["youtube"].motivo = reason
    vid = await seed(ctx)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert (await pubs(ctx, vid))["youtube"][1:3] == ("publicado", reason)
    warned = [e["data"]["msg"] for e in await ctx.bus.recent_logs(100) if e["data"]["level"] == "aviso"]
    assert warned == [f"YouTube (teste): {reason}"]


async def test_daily_limit_keeps_video_pending(ctx):
    ups = uploaders(ctx)
    await add_posts(ctx, "instagram", "teste", 25, when=now() - timedelta(hours=23))
    vid = await seed(ctx)

    assert await publish_video(ctx, await claim_due(ctx, now())) == State.editado
    assert (await get_video(ctx.db, vid)).estado == State.editado
    assert ups["instagram"].calls == [] and all(len(ups[p].calls) == 1 for p in ("youtube", "facebook", "tiktok"))
    assert set(await pubs(ctx, vid)) == {"youtube", "facebook", "tiktok"}
    assert await claim_due(ctx, now()) is None  # só falta o Instagram, que está no limite


@pytest.mark.parametrize("platform,cap,status", [
    ("instagram", 25, "publicado"), ("facebook", 30, "publicado"), ("tiktok", 15, "rascunho")])
async def test_each_platform_cap_in_24h(ctx, platform, cap, status):
    ups = uploaders(ctx)
    await add_posts(ctx, platform, "teste", cap - 1, when=now() - timedelta(hours=1), status=status)
    await add_posts(ctx, platform, "teste", 5, when=now() - timedelta(hours=25))   # fora da janela de 24 h
    await add_posts(ctx, platform, "teste", 5, when=now() - timedelta(hours=1), status="pulado")  # não conta
    await add_posts(ctx, platform, "outra", 5, when=now() - timedelta(hours=1))     # outra conta
    first = await seed(ctx)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    second = await seed(ctx, 1)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.editado   # o post do first fechou a conta
    assert len(ups[platform].calls) == 1
    assert platform in await pubs(ctx, first) and platform not in await pubs(ctx, second)


@pytest.mark.parametrize("minutes,limited", [(1, True), (-1, False)])
async def test_youtube_daily_cap_sums_all_accounts_in_the_sp_day(ctx, minutes, limited):
    ups = uploaders(ctx)
    midnight = now().replace(hour=0, minute=0, second=0, microsecond=0)
    await add_posts(ctx, "youtube", "outra_conta", 90, when=midnight + timedelta(minutes=minutes))
    await seed(ctx)
    expected = State.editado if limited else State.publicado
    assert await publish_video(ctx, await claim_due(ctx, now())) == expected
    assert len(ups["youtube"].calls) == (0 if limited else 1)


async def test_retry_later_cooldown_and_auth_expired_pause(ctx):
    ups = uploaders(ctx, youtube=[RetryLater("cota do YouTube esgotada")], instagram=[AuthExpired("token vencido")])
    vid = await seed(ctx)

    assert await publish_video(ctx, await claim_due(ctx, now())) == State.editado
    wait = ctx.cooldown[("youtube", "teste")] - datetime.now(timezone.utc)
    assert timedelta(minutes=59) < wait <= timedelta(hours=1)
    assert ("instagram", "teste") in ctx.paused_accounts
    assert set(await pubs(ctx, vid)) == {"facebook", "tiktok"}
    assert any("canaldark auth instagram teste" in m for m in await log_messages(ctx))
    assert await claim_due(ctx, now()) is None  # YouTube esperando e Instagram pausado

    ctx.cooldown[("youtube", "teste")] = datetime.now(timezone.utc) - timedelta(seconds=1)  # a espera acabou
    # o YouTube sai; a conta vencida pausa só a si mesma e segura o vídeo por EXPIRED_GRACE, esperando a reconexão
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.editado
    assert (len(ups["youtube"].calls), len(ups["instagram"].calls)) == (2, 1)
    assert await claim_due(ctx, now()) is None
    await ctx.db.execute("UPDATE publicacoes SET publicado_em = ? WHERE video_id = ?", (hours_ago(25), vid))
    await ctx.db.commit()
    # passadas as 24 h do primeiro post, o vídeo termina sem ela
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert (len(ups["youtube"].calls), len(ups["instagram"].calls)) == (2, 1)
    expired = f"conta expirada; reconecte com `{reconnect_command('instagram', 'teste')}`"
    assert {k: v[1:3] for k, v in (await pubs(ctx, vid)).items()} == {
        "youtube": ("publicado", None), "instagram": ("pulado", expired), "facebook": ("publicado", None),
        "tiktok": ("publicado", None)}

    ctx.paused_accounts.clear()  # reconectou e clicou em Tentar de novo: o próximo vídeo vai também para o Instagram
    nxt = await seed(ctx, 1)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert len(ups["instagram"].calls) == 2
    assert {k: v[1] for k, v in (await pubs(ctx, nxt)).items()} == {p: "publicado" for p in PLATFORMS}


async def test_video_left_only_with_an_expired_account_finishes_without_a_slot(ctx):
    uploaders(ctx)
    both = json.dumps([{"plataforma": "youtube", "conta": "teste"}, {"plataforma": "tiktok", "conta": "teste"}])
    done = await seed(ctx, 0, nota=3, destinos=both)
    # saiu no YouTube 25 h antes: a conta vencida já não o segura (EXPIRED_GRACE)
    await stage._record(ctx.db, done, Destination(plataforma="youtube", conta="teste"), status="publicado",
                        id_externo="yt1", url="https://youtu.be/yt1", publicado_em=at(15, 7).isoformat())
    fresh = await seed(ctx, 1, nota=5)
    ctx.paused_accounts.add(("tiktok", "teste"))

    r = await claim_due(ctx, at(16, 8))  # antes do horário das 09:00: não há o que postar, só terminar
    assert r.id == done
    assert await publish_video(ctx, r) == State.publicado
    assert await claim_due(ctx, at(16, 8)) is None  # o outro espera o horário, que continua livre
    assert (await claim_due(ctx, at(16, 9, 5))).id == fresh


def hours_ago(hours: float) -> str:
    """Um publicado_em de `hours` horas atrás no relógio de verdade, o mesmo que a publicação lê."""
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")


async def went_out_on_youtube(ctx, *, hours: float, nota: float = 20.0) -> int:
    """Vídeo editado para YouTube e TikTok que saiu no YouTube há `hours` horas; o token do TikTok venceu."""
    both = json.dumps([{"plataforma": "youtube", "conta": "teste"}, {"plataforma": "tiktok", "conta": "teste"}])
    vid = await seed(ctx, destinos=both, nota=nota)
    await stage._record(ctx.db, vid, Destination(plataforma="youtube", conta="teste"), status="publicado",
                        id_externo="yt1", url="https://youtu.be/yt1", publicado_em=hours_ago(hours))
    ctx.paused_accounts.add(("tiktok", "teste"))
    return vid


async def test_expired_account_holds_a_video_that_went_out_for_24_hours(ctx):
    """Um token vencido (o app do Google em Testing perde o token a cada 7 dias; o do Instagram dura uns 60) segura
    por EXPIRED_GRACE, contadas do primeiro post, o vídeo que já saiu em outra rede: dá tempo de reconectar e clicar
    em Tentar de novo. Passado isso, o vídeo termina sem a conta, como antes."""
    ups = uploaders(ctx)
    vid = await went_out_on_youtube(ctx, hours=23)

    assert await claim_due(ctx, now()) is None  # +23 h: espera a conta, com o destino pendente
    assert set(await pubs(ctx, vid)) == {"youtube"} and (await get_video(ctx.db, vid)).estado == State.editado
    async with ctx.db.execute("SELECT publicado_em FROM publicacoes WHERE video_id = ?", (vid,)) as cur:
        (stamp,) = await cur.fetchone()
    until = (datetime.fromisoformat(stamp) + timedelta(hours=24)).astimezone(SP)
    with pytest.raises(PublishBlocked) as blocked:
        await publish_now(ctx, vid)
    assert str(blocked.value) == (f"espera: TikTok (teste): conta expirada; reconecte com "
                                  f"`{reconnect_command('tiktok', 'teste')}` e clique em Tentar de novo no quadro "
                                  f"Contas (o vídeo espera por ela até {until:%d/%m %H:%M})")

    await stage._record(ctx.db, vid, Destination(plataforma="youtube", conta="teste"), status="publicado",
                        id_externo="yt1", url="https://youtu.be/yt1", publicado_em=hours_ago(24.02))
    r = await claim_due(ctx, now())  # +24 h: termina sem a conta, como hoje
    assert r.id == vid and await publish_video(ctx, r) == State.publicado
    expired = f"conta expirada; reconecte com `{reconnect_command('tiktok', 'teste')}`"
    assert {k: v[1:3] for k, v in (await pubs(ctx, vid)).items()} == {"youtube": ("publicado", None),
                                                                      "tiktok": ("pulado", expired)}
    assert not any(u.calls for u in ups.values())


async def test_expired_account_reconnected_inside_the_grace_gets_the_video(ctx):
    ups = uploaders(ctx)
    vid = await went_out_on_youtube(ctx, hours=23)
    assert await claim_due(ctx, now()) is None

    ctx.paused_accounts.discard(("tiktok", "teste"))  # canaldark auth e "Tentar de novo" no quadro Contas
    r = await claim_due(ctx, now())
    assert r.id == vid and await publish_video(ctx, r) == State.publicado
    assert {k: v[1] for k, v in (await pubs(ctx, vid)).items()} == {"youtube": "publicado", "tiktok": "publicado"}
    assert (len(ups["youtube"].calls), len(ups["tiktok"].calls)) == (0, 1)


async def test_token_that_expires_on_the_first_pass_holds_the_video(ctx):
    # o vídeo sai agora no YouTube e o TikTok recusa o token: ele espera em editado em vez de terminar sem o TikTok
    ups = uploaders(ctx, tiktok=[AuthExpired("token do TikTok recusado")])
    both = json.dumps([{"plataforma": "youtube", "conta": "teste"}, {"plataforma": "tiktok", "conta": "teste"}])
    vid = await seed(ctx, destinos=both)

    assert await publish_video(ctx, await claim_due(ctx, now())) == State.editado
    assert {k: v[1] for k, v in (await pubs(ctx, vid)).items()} == {"youtube": "publicado"}
    logged = [m for m in await log_messages(ctx) if m.startswith("TikTok (teste): token do TikTok recusado")]
    assert logged and logged[0].endswith("e clique em Tentar de novo no quadro Contas")
    assert await claim_due(ctx, now()) is None and len(ups["tiktok"].calls) == 1


async def test_expired_account_waits_while_the_video_has_not_gone_out(ctx):
    ups = uploaders(ctx, youtube=[AuthExpired("token vencido")])
    vid = await seed(ctx, destinos=json.dumps([{"plataforma": "youtube", "conta": "teste"}]))
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.editado  # pular aqui o tiraria de tudo
    assert await pubs(ctx, vid) == {} and len(ups["youtube"].calls) == 1
    assert await claim_due(ctx, now()) is None


async def test_other_failure_goes_to_erro_and_retry_skips_done(ctx):
    ups = uploaders(ctx, tiktok=[RuntimeError("TikTok respondeu 500")])
    vid = await seed(ctx)

    assert await publish_video(ctx, await claim_due(ctx, now())) == State.erro
    v = await get_video(ctx.db, vid)
    assert (v.estado, v.fila_erro) == (State.erro, State.editado) and "tiktok" in v.erro.lower()

    await transition(ctx.db, vid, State.editado)  # "Tentar de novo"
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert [len(ups[p].calls) for p in PLATFORMS] == [1, 1, 1, 2]


async def test_video_resolved_everywhere_before_a_crash_is_finished(ctx):
    # caiu depois de gravar todos os destinos e antes de virar publicado: o recover devolve o vídeo para editado
    ups = uploaders(ctx)
    vid = await seed(ctx, estado=State.publicando)
    for platform, status in {"youtube": "publicado", "instagram": "pulado", "facebook": "pulado",
                             "tiktok": "rascunho"}.items():
        await ctx.db.execute("INSERT INTO publicacoes (video_id, plataforma, conta, status, publicado_em)"
                             " VALUES (?, ?, 'teste', ?, ?)", (vid, platform, status, now_iso()))
    await ctx.db.commit()
    assert await recover(ctx.db) == 1

    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert not any(u.calls for u in ups.values())


async def test_malformed_destinations_go_to_erro(ctx):
    ups = uploaders(ctx)
    vid = await seed(ctx, destinos="{quebrado")
    r = await claim_due(ctx, now())
    assert r.id == vid
    assert await publish_video(ctx, r) == State.erro
    v = await get_video(ctx.db, vid)
    assert v.fila_erro == State.editado and "destinos" in v.erro
    assert not any(u.calls for u in ups.values())


async def test_missing_final_goes_to_erro_before_posting(ctx):
    ups = uploaders(ctx)
    vid = await seed(ctx, final=False)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.erro
    assert await pubs(ctx, vid) == {} and not any(u.calls for u in ups.values())


async def test_waits_for_the_channel_slot(ctx):
    uploaders(ctx)
    vid = await seed(ctx, nota=3)
    assert await claim_due(ctx, at(16, 8)) is None  # o horário do canal é 09:00
    assert (await claim_due(ctx, at(16, 9, 5))).id == vid


async def test_paused_channel_is_not_claimed(ctx):
    uploaders(ctx)
    await seed(ctx)
    ctx.active = lambda tab: [] if tab == "publicacao" else ["teste"]
    assert await claim_due(ctx, now()) is None


async def test_blackout_blocks_politics(ctx, cfg_factory):
    ctx.cfgs["teste"] = cfg_factory(regras="politica")
    uploaders(ctx)
    vid = await seed(ctx)
    assert await claim_due(ctx, at(24, 12)) is None
    with pytest.raises(PublishBlocked):
        await publish_now(ctx, vid, now=at(24, 12))
    assert (await get_video(ctx.db, vid)).estado == State.editado
    assert (await claim_due(ctx, at(28, 12))).id == vid


async def test_publish_now_requires_editado(ctx):
    ups = uploaders(ctx)
    vid = await seed(ctx, estado=State.pronto)
    with pytest.raises(PublishBlocked):
        await publish_now(ctx, vid)
    assert (await get_video(ctx.db, vid)).estado == State.pronto
    assert not any(u.calls for u in ups.values())


async def test_publish_now_ignores_the_slot(ctx):
    ups = uploaders(ctx)
    vid = await seed(ctx, nota=1)
    assert await claim_due(ctx, at(16, 8)) is None
    assert await publish_now(ctx, vid, now=at(16, 8)) == State.publicado
    assert all(len(ups[p].calls) == 1 for p in PLATFORMS)


async def test_dry_run_copies_to_ensaio(ctx):
    assert ctx.dry_run and ctx.get_uploader is None  # sem uploader definido, o ensaio usa o DryRunUploader
    vid = await seed(ctx)
    final = Path((await get_video(ctx.db, vid)).caminho_final)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado

    # um MP4 por vídeo, não um por rede, e um .txt por rede com o que cada uma receberia
    folder = ctx.data / "ensaio"
    media = folder / f"{vid}-final.mp4"
    notes = [f"{vid}-final-{p}.txt" for p in PLATFORMS]
    assert sorted(p.name for p in folder.iterdir()) == sorted([media.name, *notes])
    assert media.samefile(final)  # um link para o final: o ensaio não ocupa o disco de novo
    assert "Créditos: @autor (https://youtu.be/v0)" in (folder / f"{vid}-final-tiktok.txt").read_text(encoding="utf-8")
    assert {(status, url) for _, status, _, url in (await pubs(ctx, vid)).values()} == {
        ("publicado", media.resolve().as_uri())}
    shutil.rmtree(final.parent)  # o arquivamento apaga o final; a cópia do ensaio continua lá
    assert media.read_bytes() == b"final"


async def test_dry_run_copies_when_it_cannot_link(ctx, monkeypatch):
    def no_link(src, dst):
        raise OSError(18, "Invalid cross-device link")
    monkeypatch.setattr(stage.os, "link", no_link)
    vid = await seed(ctx)
    final = Path((await get_video(ctx.db, vid)).caminho_final)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    media = ctx.data / "ensaio" / f"{vid}-final.mp4"
    assert media.read_bytes() == b"final" and not media.samefile(final)
    assert len(list((ctx.data / "ensaio").glob("*.mp4"))) == 1


async def test_ensaio_link_survives_a_space_and_a_percent_in_the_path(tmp_path):
    # o projeto do André fica em ".../Trabalho/Canal Dark": o link precisa sair codificado, e o painel, lê-lo
    base = tmp_path / "Canal Dark 100%"
    video = base / "dados" / "editados" / "7" / "final.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"final")

    async def progress(pct):
        pass

    res = await stage.DryRunUploader("youtube", base / "dados" / "ensaio").upload(video, "T", "L", [], progress)
    assert res.url == (base / "dados" / "ensaio" / "7-final.mp4").resolve().as_uri()
    assert "/Canal%20Dark%20100%25/dados/ensaio/7-final.mp4" in res.url


def test_prune_ensaio_deletes_only_what_is_older_than_7_days(tmp_path):
    folder = tmp_path / "ensaio"
    folder.mkdir()
    week_ago = time.time() - 7 * 86400
    for name, mtime in (("1-final.mp4", week_ago - 60), ("1-final-youtube.txt", week_ago - 60),
                        ("2-final.mp4", week_ago + 3600)):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (mtime, mtime))
    assert stage.prune_ensaio(folder) == 2
    assert [p.name for p in folder.iterdir()] == ["2-final.mp4"]
    assert stage.prune_ensaio(tmp_path / "nunca-existiu") == 0


async def test_worker_prunes_ensaio_when_it_starts_and_then_once_a_day(ctx, monkeypatch):
    monkeypatch.setattr(stage, "IDLE_SLEEP", 0.01)
    monkeypatch.setattr(stage, "PRUNE_EVERY", 0.5)  # um dia, encurtado
    folder = ctx.data / "ensaio"
    folder.mkdir(parents=True)
    week_ago = time.time() - 7 * 86400

    def aged(name: str) -> Path:
        f = folder / name
        f.write_bytes(b"x")
        os.utime(f, (week_ago - 60, week_ago - 60))
        return f

    async def gone(f: Path) -> None:
        deadline = time.monotonic() + 3
        while f.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert not f.exists()

    first = aged("1-final.mp4")
    task = asyncio.create_task(stage.publish_worker(ctx))
    try:
        await gone(first)  # ao começar
        second = aged("2-final.mp4")
        await asyncio.sleep(0.2)
        assert second.exists()  # uma limpeza por dia, não a cada volta
        await gone(second)
    finally:
        ctx.stop.set()
        await asyncio.wait_for(task, 5)
    assert "dados/ensaio: 1 arquivo(s) com mais de 7 dias apagado(s)" in await log_messages(ctx)


async def test_real_uploaders_pick_platform_classes_and_tiktok_mode(ctx, cfg_factory):
    ctx.dry_run = False
    ctx.cfgs["jogos"] = cfg_factory(id="jogos", contas={"tiktok": "jogos"}, tiktok_modo="publicar")
    get = real_uploaders(ctx)
    assert isinstance(get("youtube", "teste"), YouTubeUploader)
    assert isinstance(get("instagram", "teste"), InstagramUploader)
    assert isinstance(get("facebook", "teste"), FacebookUploader)
    tiktok = get("tiktok", "jogos")
    assert isinstance(tiktok, TikTokUploader) and (tiktok.account, tiktok.modo) == ("jogos", "publicar")
    assert get("tiktok", "teste").modo == "rascunho" and get("tiktok", "sem_canal").modo == "rascunho"
    assert get("facebook", "teste") is get("facebook", "teste")


# ---- trabalhadores -------------------------------------------------------------


async def _run(ctx, *workers, until, timeout: float = 5.0) -> None:
    tasks = [asyncio.create_task(w(ctx)) for w in workers]
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not await until() and loop.time() < deadline:
            await asyncio.sleep(0.01)
    finally:
        ctx.stop.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)


async def test_workers_publish_then_archive(ctx, monkeypatch):
    monkeypatch.setattr(stage, "IDLE_SLEEP", 0.01)
    monkeypatch.setattr(stage, "ARCHIVE_IDLE_SLEEP", 0.01)
    uploaders(ctx)
    vid = await seed(ctx)

    async def archived():
        return (await get_video(ctx.db, vid)).estado == State.arquivado

    await _run(ctx, stage.publish_worker, stage.archive_worker, until=archived)
    assert await archived()


async def test_expired_account_pauses_only_itself_and_the_next_pack_starts(ctx, monkeypatch):
    # o vídeo saiu no YouTube há mais de 24 h (EXPIRED_GRACE) e o token do TikTok venceu: só a conta para, e o canal
    # ganha o pacote seguinte
    monkeypatch.setattr(stage, "IDLE_SLEEP", 0.01)
    monkeypatch.setattr(stage, "ARCHIVE_IDLE_SLEEP", 0.01)
    ups = uploaders(ctx)
    both = json.dumps([{"plataforma": "youtube", "conta": "teste"}, {"plataforma": "tiktok", "conta": "teste"}])
    vid = await seed(ctx, destinos=both, pacote=1)
    await stage._record(ctx.db, vid, Destination(plataforma="youtube", conta="teste"), status="publicado",
                        id_externo="yt1", url="https://youtu.be/yt1", publicado_em=hours_ago(25))
    ctx.paused_accounts.add(("tiktok", "teste"))
    waiting = [await insert_video(ctx.db, "teste", f"https://youtu.be/n{i}", "t", estado=State.no_drive)
               for i in range(2)]
    assert await start_next_pack(ctx, "teste") == []  # o pacote 1 ainda está aberto

    async def archived():
        return (await get_video(ctx.db, vid)).estado == State.arquivado

    await _run(ctx, stage.publish_worker, stage.archive_worker, until=archived, timeout=2.0)
    expired = f"conta expirada; reconecte com `{reconnect_command('tiktok', 'teste')}`"
    assert {k: v[1:3] for k, v in (await pubs(ctx, vid)).items()} == {"youtube": ("publicado", None),
                                                                      "tiktok": ("pulado", expired)}
    assert await archived() and not any(u.calls for u in ups.values())
    assert f"TikTok (teste): pulado, {expired}" in await log_messages(ctx)
    assert sorted(await start_next_pack(ctx, "teste")) == waiting


async def test_worker_warns_once_when_no_account_is_connected(ctx, vault, monkeypatch):
    monkeypatch.setattr(stage, "IDLE_SLEEP", 0.01)
    ctx.dry_run = False
    uploaders(ctx)
    await seed(ctx)

    async def never():
        return False

    await _run(ctx, stage.publish_worker, until=never, timeout=0.3)
    warnings = [m for m in await log_messages(ctx) if "nenhuma conta conectada" in m]
    assert len(warnings) == 1 and "teste" in warnings[0]
    assert all(f"`{reconnect_command(p, 'teste')}`" in warnings[0] for p in PLATFORMS)  # os comandos do quadro Contas


async def test_archive_worker_respects_paused_channel(ctx, monkeypatch):
    monkeypatch.setattr(stage, "ARCHIVE_IDLE_SLEEP", 0.01)
    vid = await seed(ctx, estado=State.publicado)
    ctx.active = lambda tab: []

    async def never():
        return False

    await _run(ctx, stage.archive_worker, until=never, timeout=0.2)
    assert (await get_video(ctx.db, vid)).estado == State.publicado


# ---- parada no meio de um envio ------------------------------------------------


class ThreadUploader:
    """Como o YouTubeUploader: o envio inteiro roda numa thread, e cancelar a tarefa não para a thread."""

    def __init__(self, seconds: float):
        self.seconds, self.done, self.started = seconds, [], threading.Event()

    async def upload(self, video, title, description, tags, on_progress, synthetic=False, **kwargs):
        def send():
            self.started.set()
            time.sleep(self.seconds)  # os bytes subindo
            self.done.append(Path(video).name)  # o envio terminou: o Short está no ar
            return PublishResult(id_externo=f"yt{len(self.done)}", url="https://youtube.com/shorts/x")

        return await asyncio.to_thread(send)


async def test_worker_cancelled_mid_upload_records_it_and_never_posts_twice(ctx, cfg_factory):
    # R3.2: o stop cancela o trabalhador no meio do envio ao YouTube, e a thread termina o envio mesmo assim. Depois do
    # recover, a volta seguinte não pode mandar o mesmo vídeo de novo
    ctx.cfgs["teste"] = cfg_factory(contas={"youtube": "teste"})
    up = ThreadUploader(0.3)
    ctx.get_uploader = lambda platform, account: up
    vid = await seed(ctx)
    worker = asyncio.create_task(stage.publish_worker(ctx))
    assert await asyncio.to_thread(up.started.wait, 5)
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(worker, 5)
    deadline = time.monotonic() + 5
    while not up.done and time.monotonic() < deadline:  # o Short vai ao ar mesmo com a tarefa cancelada
        await asyncio.sleep(0.01)

    assert await recover(ctx.db) == 1
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert up.done == ["final.mp4"]
    assert list((await pubs(ctx, vid)).values()) == [("teste", "publicado", None, "https://youtube.com/shorts/x")]


async def test_stop_during_an_upload_starts_no_other(ctx):
    # parada pedida durante o envio ao YouTube: nenhuma rede nova começa; o vídeo volta para editado e as outras redes
    # recebem o vídeo quando a plataforma voltar
    ups = uploaders(ctx)
    youtube = ups["youtube"].upload

    async def stopping(*args, **kwargs):
        ctx.stop.set()  # o André parou a plataforma enquanto o YouTube recebia o vídeo
        return await youtube(*args, **kwargs)

    ups["youtube"].upload = stopping
    vid = await seed(ctx)
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.editado
    assert [p for p in PLATFORMS if ups[p].calls] == ["youtube"]
    assert (await get_video(ctx.db, vid)).estado == State.editado
    assert {k: v[1] for k, v in (await pubs(ctx, vid)).items()} == {"youtube": "publicado"}

    ctx.stop.clear()  # a plataforma voltou
    assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
    assert all(len(ups[p].calls) == 1 for p in PLATFORMS)


async def test_stop_waits_for_the_upload_under_way_even_when_asked_again(ctx, cfg_factory):
    # cortado no meio, o envio pode virar post mesmo assim, e a volta postaria de novo: a parada espera o envio
    # terminar e gravá-lo, e nem um segundo pedido de parada apressa a espera
    ctx.cfgs["teste"] = cfg_factory(contas={"youtube": "teste"})
    started, release = asyncio.Event(), asyncio.Event()

    class Slow:
        async def upload(self, video, title, description, tags, on_progress, synthetic=False, **kwargs):
            started.set()
            await release.wait()
            return PublishResult(id_externo="yt1", url="https://youtube.com/shorts/yt1")

    ctx.get_uploader = lambda platform, account: Slow()
    vid = await seed(ctx)
    task = asyncio.create_task(publish_video(ctx, await claim_due(ctx, now())))
    await asyncio.wait_for(started.wait(), 5)
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0.05)
    assert not task.done()  # ainda esperando o envio

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert (await pubs(ctx, vid))["youtube"][1] == "publicado"
    assert any("espero o envio ao YouTube (teste) terminar" in m for m in await log_messages(ctx))


async def test_upload_still_running_at_the_deadline_is_given_up(ctx, cfg_factory, monkeypatch):
    monkeypatch.setattr(stage, "UPLOAD_GRACE", 0.2)
    ctx.cfgs["teste"] = cfg_factory(contas={"youtube": "teste"})
    started, gave_up = asyncio.Event(), asyncio.Event()

    class Stuck:
        async def upload(self, video, title, description, tags, on_progress, synthetic=False, **kwargs):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                gave_up.set()
                raise

    ctx.get_uploader = lambda platform, account: Stuck()
    vid = await seed(ctx)
    task = asyncio.create_task(publish_video(ctx, await claim_due(ctx, now())))
    await asyncio.wait_for(started.wait(), 5)
    began = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    waited = time.monotonic() - began
    assert gave_up.is_set() and 0.15 < waited < 2
    assert await pubs(ctx, vid) == {}


def facebook_graph(polls: list, finishes: list):
    """A Graph API do Facebook, sem rede: start, rupload e finish dão certo; cada status vem, em ordem, de `polls`."""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if request.method == "POST" and url.endswith("/123/video_reels"):
            if b"upload_phase=start" in request.content:
                return httpx.Response(200, json={"video_id": "V9"})
            finishes.append(request)
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and "rupload.facebook.com" in url:
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and url.endswith("/V9"):
            return httpx.Response(200, json={"status": polls.pop(0)})
        return httpx.Response(404, json={"error": {"message": f"rota inesperada: {request.method} {url}"}})
    return handler


async def test_facebook_failure_after_finish_leaves_the_destination_open(ctx, cfg_factory, vault, monkeypatch):
    # o Reel saiu no finish, e a checagem do status disse depois que o processamento falhou: o destino fica "falhou"
    # (fora dos resolvidos), o vídeo vai para erro, e o "Tentar de novo" envia o Reel outra vez
    from canaldark.publish import facebook as fb

    monkeypatch.setattr(fb, "POLL_EVERY", 0)
    ctx.dry_run = False
    ctx.cfgs["teste"] = cfg_factory(contas={"facebook": "teste"})
    save_secret("facebook", "teste", {"token": "PTK", "page_id": "123"})
    broken = {"video_status": "error",
              "processing_phase": {"status": "error", "error": {"message": "vídeo corrompido"}}}
    polls, finishes = [broken], []
    client = httpx.AsyncClient(transport=httpx.MockTransport(facebook_graph(polls, finishes)))
    uploader = FacebookUploader("teste", client=client)
    ctx.get_uploader = lambda platform, account: uploader
    vid = await seed(ctx)
    try:
        assert await publish_video(ctx, await claim_due(ctx, now())) == State.erro
        _, status, motivo, _ = (await pubs(ctx, vid)).get("facebook", (None,) * 4)
        assert status == "falhou" and status not in stage.RESOLVED and "vídeo corrompido" in motivo
        v = await get_video(ctx.db, vid)
        assert (v.estado, v.fila_erro) == (State.erro, State.editado) and "vídeo corrompido" in v.erro

        await transition(ctx.db, vid, State.editado)  # "Tentar de novo"
        polls.append({"video_status": "ready", "publishing_phase": {"status": "complete"}})
        assert await publish_video(ctx, await claim_due(ctx, now())) == State.publicado
        assert len(finishes) == 2 and (await pubs(ctx, vid))["facebook"][1] == "publicado"
    finally:
        await client.aclose()


async def test_dry_run_reports_the_copy_as_sent(ctx):
    video = ctx.data / "editados" / "1" / "final.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"final")
    sent = []

    async def on_sent(res):
        sent.append(res)

    async def progress(pct):
        pass

    res = await stage.DryRunUploader("youtube", ctx.data / "ensaio").upload(video, "T", "L", [], progress,
                                                                            on_sent=on_sent)
    assert sent == [res]


# ---- arquivamento --------------------------------------------------------------


async def seed_published(ctx) -> VideoRow:
    """Vídeo publicado com tudo que o arquivamento mexe: final, fonte local, capas, original e info.json no Drive."""
    vid = await insert_video(ctx.db, "teste", "https://youtu.be/pub", "Título", estado=State.publicado)
    work = ctx.data / "editados" / str(vid)
    work.mkdir(parents=True)
    (work / "final.mp4").write_bytes(b"final")
    (work / "faixa.png").write_bytes(b"png")
    local = ctx.data / "pacote" / "teste" / f"{vid}.mp4"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"orig")
    capas = ctx.data / "capas"
    capas.mkdir(parents=True)
    (capas / f"{vid}-origem.jpg").write_bytes(b"jpg")
    (capas / f"{vid}-final.jpg").write_bytes(b"jpg")
    ctx.drive.files[f"teste/2-em-edicao/{vid}.mp4"] = b"orig"
    ctx.drive.files[f"teste/1-captados/{vid}.info.json"] = b"{}"
    await update_fields(ctx.db, vid, caminho_final=str(work / "final.mp4"), caminho_local=str(local),
                        caminho_capa=str(capas / f"{vid}-origem.jpg"), remoto_bruto=f"teste/2-em-edicao/{vid}.mp4")
    return await claim(ctx.db, State.publicado, State.arquivando, video_id=vid)


def sp_day() -> str:
    return datetime.now(SP).strftime("%Y-%m-%d")


async def test_archive_moves_final_and_deletes_original(ctx):
    r = await seed_published(ctx)
    before = sp_day()
    assert await archive_video(ctx, r) == State.arquivado
    after = sp_day()

    v = await get_video(ctx.db, r.id)
    assert v.estado == State.arquivado
    day = v.remoto_final.split("/")[2]
    assert day in {before, after} and v.remoto_final == f"teste/3-publicados/{day}/{r.id}.mp4"
    assert ctx.drive.files == {v.remoto_final: b"final"}  # o original e o info.json saíram do Drive
    assert not (ctx.data / "editados" / str(r.id)).exists()
    assert not (ctx.data / "pacote" / "teste" / f"{r.id}.mp4").exists()
    assert (ctx.data / "capas" / f"{r.id}-origem.jpg").exists() and (ctx.data / "capas" / f"{r.id}-final.jpg").exists()
    assert (v.caminho_local, v.caminho_final, v.remoto_bruto) == (None, None, None)


async def test_archive_keeps_original_when_configured(ctx):
    ctx.plat = PlatformConfig(drive=DriveConfig(manter_originais=True))
    r = await seed_published(ctx)
    assert await archive_video(ctx, r) == State.arquivado

    v = await get_video(ctx.db, r.id)
    assert v.remoto_bruto == f"teste/4-originais-usados/{r.id}.mp4"
    assert ctx.drive.files == {v.remoto_final: b"final", f"teste/4-originais-usados/{r.id}.mp4": b"orig",
                               f"teste/4-originais-usados/{r.id}.info.json": b"{}"}


async def test_archive_resumes_when_the_kept_original_moved_before_a_crash(ctx):
    # R3.3: caiu logo depois de o original ir para 4-originais-usados, antes de o banco saber; o banco ainda diz
    # 2-em-edicao. A volta não pode ficar presa em erro tentando mover um arquivo que já saiu de lá
    ctx.plat = PlatformConfig(drive=DriveConfig(manter_originais=True))
    r = await seed_published(ctx)
    kept = f"teste/4-originais-usados/{r.id}.mp4"
    ctx.drive.files[kept] = ctx.drive.files.pop(f"teste/2-em-edicao/{r.id}.mp4")
    remoto = f"teste/3-publicados/2026-10-16/{r.id}.mp4"
    ctx.drive.files[remoto] = b"final"
    Path(r.caminho_final).unlink()
    await update_fields(ctx.db, r.id, remoto_final=remoto)
    assert await recover(ctx.db) == 1
    r = await claim(ctx.db, State.publicado, State.arquivando, video_id=r.id)

    assert await archive_video(ctx, r) == State.arquivado
    assert (await get_video(ctx.db, r.id)).remoto_bruto == kept
    assert ctx.drive.files == {remoto: b"final", kept: b"orig", f"teste/4-originais-usados/{r.id}.info.json": b"{}"}


async def test_kept_original_is_recorded_before_it_moves(ctx, monkeypatch):
    # como o remoto_final: o caminho novo vai para o banco antes do mover, e uma queda logo depois não perde o arquivo
    ctx.plat = PlatformConfig(drive=DriveConfig(manter_originais=True))
    r = await seed_published(ctx)
    move = ctx.drive.mover

    async def dies_right_after(remoto, folder):
        dest = await move(remoto, folder)
        if remoto.endswith(".mp4"):
            raise asyncio.CancelledError  # o SIGTERM chegou logo depois de o rclone mover o original
        return dest

    monkeypatch.setattr(ctx.drive, "mover", dies_right_after)
    with pytest.raises(asyncio.CancelledError):
        await archive_video(ctx, r)
    assert (await get_video(ctx.db, r.id)).remoto_bruto == f"teste/4-originais-usados/{r.id}.mp4"


async def test_archive_resumes_after_crash(ctx):
    # caiu depois que o final subiu: o local já sumiu e o remoto_final está gravado
    r = await seed_published(ctx)
    remoto = f"teste/3-publicados/2026-10-16/{r.id}.mp4"  # a data da tentativa que caiu
    ctx.drive.files[remoto] = b"final"
    Path(r.caminho_final).unlink()
    await update_fields(ctx.db, r.id, remoto_final=remoto)
    assert await recover(ctx.db) == 1
    r = await claim(ctx.db, State.publicado, State.arquivando, video_id=r.id)

    assert await archive_video(ctx, r) == State.arquivado
    assert "enviar" not in [c[0] for c in ctx.drive.calls]
    v = await get_video(ctx.db, r.id)
    assert v.remoto_final == remoto and ctx.drive.files == {remoto: b"final"}


async def test_archive_resends_when_final_is_still_local(ctx):
    # caiu no meio do envio: o remoto_final está gravado, mas o final ainda está no disco
    r = await seed_published(ctx)
    remoto = f"teste/3-publicados/2026-10-16/{r.id}.mp4"
    ctx.drive.files[remoto] = b"pedaco"
    await update_fields(ctx.db, r.id, remoto_final=remoto)
    assert await recover(ctx.db) == 1
    r = await claim(ctx.db, State.publicado, State.arquivando, video_id=r.id)

    assert await archive_video(ctx, r) == State.arquivado
    assert [c[2] for c in ctx.drive.calls if c[0] == "enviar"] == ["teste/3-publicados/2026-10-16"]
    assert ctx.drive.files == {remoto: b"final"}


async def test_archive_failure_goes_to_erro_publicado_and_retry_works(ctx):
    r = await seed_published(ctx)
    ctx.drive.fail["enviar"] = DriveError("sem rede")
    assert await archive_video(ctx, r) == State.erro

    v = await get_video(ctx.db, r.id)
    assert (v.estado, v.fila_erro) == (State.erro, State.publicado) and "sem rede" in v.erro
    assert Path(v.caminho_final).read_bytes() == b"final"  # nada se perdeu
    assert f"teste/2-em-edicao/{r.id}.mp4" in ctx.drive.files

    await transition(ctx.db, r.id, State.publicado)  # "Tentar de novo"
    r = await claim(ctx.db, State.publicado, State.arquivando, video_id=r.id)
    assert await archive_video(ctx, r) == State.arquivado
    v = await get_video(ctx.db, r.id)
    assert ctx.drive.files == {v.remoto_final: b"final"}


async def test_archive_without_final_file_keeps_the_original(ctx):
    r = await seed_published(ctx)
    Path(r.caminho_final).unlink()
    assert await archive_video(ctx, r) == State.erro
    v = await get_video(ctx.db, r.id)
    assert v.remoto_final is None and ctx.drive.files[f"teste/2-em-edicao/{r.id}.mp4"] == b"orig"
