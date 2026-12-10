import itertools
import json
from datetime import datetime

from canaldark.db import insert_video
from canaldark.models import ChannelConfig, Destination, State
from canaldark.publish import stage
from canaldark.publish.schedule import next_slot, queue_times
from canaldark.publish.stage import claim_due
from canaldark.rules import SP

CFG = ChannelConfig(id="jogos", nome="Jogos", fontes=[{"tipo": "youtube_busca", "busca": "GTA 6"}],
                    estilos={"serio": {"faixa_cima": 1.0}, "meme": {"comentario": 1.0}}, manchete_padrao=["Olha isso"],
                    horarios=["09:00", "12:00", "18:00", "21:00"], contas={"youtube": "jogos"}, max_por_dia=4)
_n = itertools.count(1)


def at(h, m=0, day=16):
    return datetime(2026, 10, day, h, m, tzinfo=SP)


def test_next_slot_skips_past_times():
    assert next_slot(CFG, at(15), 0, False) == at(18)


def test_current_slot_is_due_within_grace():
    assert next_slot(CFG, at(18, 10), 1, False) == at(18)


def test_slot_already_used_moves_to_next():
    assert next_slot(CFG, at(18, 10), 2, False, last_published=at(18, 1)) == at(21)


def test_daily_cap_moves_to_tomorrow():
    assert next_slot(CFG, at(10), 4, False) == at(9, day=17)


def test_after_last_slot_goes_to_tomorrow():
    assert next_slot(CFG, at(23), 1, False) == at(9, day=17)


def test_urgent_publishes_now():
    assert next_slot(CFG, at(15, 7), 0, True) == at(15, 7)


# ---- a fila do painel: o horário de cada vídeo editado, na ordem do trabalhador -----------------


def never_paused(channel: str, stage_name: str) -> bool:
    return False


async def editado(ctx, nota: float, **fields) -> int:
    return await insert_video(ctx.db, "teste", f"https://youtu.be/fila{next(_n)}", "t", estado=State.editado,
                              nota=nota, **fields)


async def test_queue_simulates_each_post_in_the_workers_order(ctx, cfg_factory):
    ctx.cfgs["teste"] = cfg_factory(horarios=["09:00", "18:00"], max_por_dia=2)
    five, urgent, seven, six = [await editado(ctx, n) for n in (5.0, 20.0, 7.0, 6.0)]

    times = await queue_times(ctx, "teste", at(8), never_paused)
    assert list(times.items()) == [(urgent, at(8)), (seven, at(9)), (six, at(9, day=17)), (five, at(18, day=17))]


async def test_queue_starts_from_what_the_channel_already_posted_today(ctx, cfg_factory):
    ctx.cfgs["teste"] = cfg_factory(horarios=["09:00", "18:00"], max_por_dia=2)
    old = await insert_video(ctx.db, "teste", "https://youtu.be/antigo", "t", estado=State.arquivado)
    await stage._record(ctx.db, old, Destination(plataforma="youtube", conta="teste"), status="publicado",
                        publicado_em=at(9, 5).isoformat())
    first, second = [await editado(ctx, n) for n in (9.0, 8.0)]

    times = await queue_times(ctx, "teste", at(10), never_paused)  # o das 09:00 já saiu: sobra o das 18:00
    assert times == {first: at(18), second: at(9, day=17)}


async def test_queue_gives_the_reason_when_the_channel_does_not_publish(ctx, cfg_factory, monkeypatch):
    vids = [await editado(ctx, n) for n in (9.0, 3.0)]

    def publication_paused(channel, stage_name):
        return (channel, stage_name) == ("teste", "publicacao")

    assert await queue_times(ctx, "teste", at(8), publication_paused) == {v: "canal pausado na Publicação"
                                                                          for v in vids}

    ctx.cfgs["teste"] = cfg_factory(regras="politica")  # 72 h antes do 2º turno de 25/10/2026
    election = await queue_times(ctx, "teste", datetime(2026, 10, 23, 8, 0, tzinfo=SP), never_paused)
    assert election == {v: "pausa eleitoral: o canal não publica na janela do TSE" for v in vids}

    ctx.cfgs["teste"] = cfg_factory()
    ctx.dry_run = False
    monkeypatch.setattr(stage, "account_status", lambda platform, account: "falta")  # nada no chaveiro
    unconnected = await queue_times(ctx, "teste", at(8), never_paused)
    assert unconnected == {v: "nenhuma conta do canal está conectada (veja o quadro Contas)" for v in vids}


async def test_queue_blocked_and_settle_only_videos(ctx):
    youtube_only = json.dumps([{"plataforma": "youtube", "conta": "teste"}])
    both = json.dumps([{"plataforma": "youtube", "conta": "teste"}, {"plataforma": "tiktok", "conta": "teste"}])
    nowhere = await editado(ctx, 9.0, destinos="[]")
    resting = await editado(ctx, 8.0, destinos=youtube_only)
    best = await editado(ctx, 7.0)
    settle = await editado(ctx, 1.0, destinos=both)  # saiu no YouTube há 25 h; o token do TikTok venceu
    await stage._record(ctx.db, settle, Destination(plataforma="youtube", conta="teste"), status="publicado",
                        publicado_em=at(7, day=15).isoformat())
    ctx.paused_accounts.add(("tiktok", "teste"))
    ctx.cooldown[("youtube", "teste")] = at(9, 30)

    times = await queue_times(ctx, "teste", at(8), never_paused)
    # o que só falta terminar sai já, sem gastar horário; os bloqueados dizem por quê; o melhor livre fica às 09:00
    assert list(times.items()) == [
        (settle, at(8)), (nowhere, "o vídeo não tem nenhuma rede escolhida"),
        (resting, "espera: YouTube (teste): no limite da rede até 09:30"), (best, at(9))]
    assert (await claim_due(ctx, at(8))).id == settle  # o trabalhador concorda: termina o que saiu, sem horário
    assert await claim_due(ctx, at(8)) is None and (await claim_due(ctx, at(9))).id == best
