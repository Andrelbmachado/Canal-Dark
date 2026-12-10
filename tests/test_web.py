"""Painel de 3 abas: API, WebSocket, mídia e a guarda de acesso local, sobre um FakePipeline com o ctx de teste."""
import asyncio
import itertools
import json
import shutil
import time
import warnings
from datetime import datetime
from pathlib import Path

import keyring
import pytest
from keyring.backend import KeyringBackend
from starlette.websockets import WebSocketDisconnect

from canaldark.capture import trends
from canaldark.config import load_channels
from canaldark.db import get_video, insert_video, update_fields
from canaldark.drive import DriveError, DriveUsage
from canaldark.edit.layout import FONT
from canaldark.models import PLATFORMS, State
from canaldark.publish import stage as publish_stage
from canaldark.publish import base as publish_base
from canaldark.publish.base import AuthExpired, RetryLater, save_secret
from canaldark.rules import SP
from canaldark.web import app as webapp
from canaldark.web.app import create_app
from tests.fakes.drive import FakeDrive
from tests.fakes.uploader import uploaders

with warnings.catch_warnings():  # o TestClient do Starlette prefere o pacote httpx2, que não está no venv
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parent.parent
LOCAL = "http://localhost:8001"
WS_HEADERS = {"host": "localhost:8001"}
TABS = ("captacao", "edicao", "publicacao")
_n = itertools.count(1)


class FakePipeline:
    """O que o painel usa do Pipeline da T6: o ctx, as pausas, o "Buscar agora" e o "Publicar agora"."""

    def __init__(self, ctx, novos: int = 3):
        self.ctx, self.novos = ctx, novos
        self.paused: dict[tuple[str | None, str | None], datetime | None] = {}
        self.captured: list[str] = []

    def pause(self, channel=None, stage=None, until=None) -> None:
        self.paused[(channel, stage)] = until

    def resume(self, channel=None, stage=None) -> None:
        if channel is None and stage is None:
            self.paused.clear()
        else:
            self.paused.pop((channel, stage), None)

    def is_paused(self, channel: str, stage: str) -> bool:
        return any(c in (None, channel) and s in (None, stage) for c, s in self.paused)

    async def capture_now(self, channel: str) -> int:
        self.ctx.cfgs[channel]  # KeyError para canal desconhecido, como o Pipeline
        self.captured.append(channel)
        return self.novos

    async def publish_now(self, video_id: int):
        return await publish_stage.publish_now(self.ctx, video_id)  # o Pipeline só o roda fora da requisição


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


@pytest.fixture
def vault():
    """Keyring em memória: nenhum teste toca o chaveiro de verdade."""
    previous = keyring.get_keyring()
    keyring.set_keyring(MemoryKeyring())
    yield
    keyring.set_keyring(previous)


@pytest.fixture
def pipe(ctx):
    return FakePipeline(ctx)


@pytest.fixture
def client(pipe):
    with TestClient(create_app(pipe, 8001), base_url=LOCAL) as c:
        yield c


async def add(db, estado: State, canal: str = "teste", **fields) -> int:
    n = next(_n)
    return await insert_video(db, canal, f"https://www.youtube.com/shorts/v{n}", f"Título {n}", estado=estado,
                              **fields)


def ids(client, aba: str, **params) -> list[int]:
    return [c["id"] for c in client.get("/api/videos", params={"aba": aba, **params}).json()]


def card(client, aba: str, video_id: int) -> dict:
    return next(c for c in client.get("/api/videos", params={"aba": aba}).json() if c["id"] == video_id)


def make_files(ctx, video_id: int, local_dir: str = "pacote") -> dict[str, Path]:
    """Os arquivos locais de um vídeo, nos caminhos que as etapas usam."""
    local = ctx.data / local_dir / "teste" / f"{video_id}.mp4"
    work = ctx.data / "editados" / str(video_id)
    files = {"local": local, "info": local.with_suffix(".info.json"),
             "capa": ctx.data / "capas" / f"{video_id}-origem.jpg",
             "thumb": ctx.data / "capas" / f"{video_id}-final.jpg",
             "final": work / f"{video_id}.mp4", "faixa": work / "faixa.png"}
    for name, path in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
    return files


async def with_files(ctx, video_id: int, local_dir: str = "pacote") -> dict[str, Path]:
    files = make_files(ctx, video_id, local_dir)
    await update_fields(ctx.db, video_id, caminho_local=files["local"], caminho_capa=files["capa"],
                        caminho_final=files["final"])
    return files


# ---- listas das abas ------------------------------------------------------------


async def test_tabs_list_videos_by_state(ctx, client):
    descoberto = await add(ctx.db, State.descoberto, autor="@GaiaMemes", fonte="@GaiaMemes",
                           fonte_autorizada=True, tom="meme", nota=7.5)
    no_drive = await add(ctx.db, State.no_drive)
    pronto = await add(ctx.db, State.pronto, pacote=1)
    editando = await add(ctx.db, State.editando, etapa_progresso=40)
    editado = await add(ctx.db, State.editado, estilo="borrado", manchete="Olha isso")
    arquivado = await add(ctx.db, State.arquivado)
    await add(ctx.db, State.descartado)

    assert ids(client, "captacao") == [no_drive, descoberto]
    assert ids(client, "edicao") == [editado, editando, pronto]
    assert ids(client, "publicacao") == [editado, arquivado]  # a fila primeiro, na ordem de publicação (R5.2)

    first = card(client, "captacao", descoberto)
    assert {k: first[k] for k in ("canal", "titulo", "autor", "fonte", "autorizada", "tom", "nota", "estado",
                                  "status")} == {
        "canal": "teste", "titulo": first["titulo"], "autor": "@GaiaMemes", "fonte": "@GaiaMemes",
        "autorizada": True, "tom": "meme", "nota": 7.5, "estado": "descoberto", "status": "fila"}
    assert first["titulo"].startswith("Título ")
    assert card(client, "captacao", no_drive)["status"] == "ok"
    assert card(client, "edicao", pronto)["status"] == "fila" and card(client, "edicao", pronto)["pacote"] == 1
    working = card(client, "edicao", editando)
    assert working["status"] == "andamento" and working["progresso"] == 40
    in_edit, in_pub = card(client, "edicao", editado), card(client, "publicacao", editado)
    assert in_edit["status"] == "ok" and in_pub["status"] == "fila"
    assert in_edit["estilo"] == "borrado" and in_edit["manchete"] == "Olha isso"
    assert card(client, "publicacao", arquivado)["status"] == "ok"


async def test_videos_filter_by_channel_and_page(ctx, client, cfg_factory):
    ctx.cfgs["outro"] = cfg_factory(id="outro", nome="Outro canal")
    mine = [await add(ctx.db, State.descoberto) for _ in range(4)]
    await add(ctx.db, State.descoberto, canal="outro")

    assert ids(client, "captacao", channel="teste", limit=2) == [mine[3], mine[2]]
    assert ids(client, "captacao", channel="teste", limit=2, before_id=mine[2]) == [mine[1], mine[0]]
    r = client.get("/api/videos", params={"aba": "nada"})
    assert r.status_code == 422 and isinstance(r.json()["detail"], str) and "aba" in r.json()["detail"]
    r = client.get("/api/videos", params={"aba": "captacao", "channel": "nao_existe"})
    assert r.status_code == 404 and r.json() == {"detail": "canal não encontrado"}


async def test_error_shows_in_tab_of_its_queue(ctx, client):
    render = await add(ctx.db, State.erro, fila_erro=State.pronto, erro="FFmpeg falhou")
    upload = await add(ctx.db, State.erro, fila_erro=State.editado, erro="token vencido")
    download = await add(ctx.db, State.erro, fila_erro=State.descoberto, erro="robô")

    assert {aba: ids(client, aba) for aba in TABS} == {
        "captacao": [download], "edicao": [render], "publicacao": [upload]}
    failed = card(client, "edicao", render)
    assert (failed["status"], failed["estado"], failed["erro"]) == ("erro", "erro", "FFmpeg falhou")

    assert client.post(f"/api/videos/{render}/retry").status_code == 200
    row = await get_video(ctx.db, render)
    assert row.estado == State.pronto and row.erro is None
    r = client.post(f"/api/videos/{render}/retry")
    assert r.status_code == 409 and isinstance(r.json()["detail"], str)
    assert client.post("/api/videos/999/retry").json() == {"detail": "vídeo não encontrado"}


# ---- edição: estilo, texto, aprovar ----------------------------------------------


async def test_style_change_rerenders(ctx, client):
    vid = await add(ctx.db, State.editado, estilo="faixa_cima", manchete="Texto")
    assert client.post(f"/api/videos/{vid}/style", json={"estilo": "borrado"}).status_code == 200
    row = await get_video(ctx.db, vid)
    assert (row.estado, row.estilo, row.manchete) == (State.pronto, "borrado", "Texto")

    r = client.post(f"/api/videos/{vid}/style", json={"estilo": "nao_existe"})
    assert r.status_code == 422 and "nao_existe" in r.json()["detail"]
    r = client.post(f"/api/videos/{vid}/style", json={"estilo": "meme_shrek"})  # sem memes/shrek.mp4
    assert r.status_code == 422 and "falta o clipe memes/shrek.mp4" in r.json()["detail"]
    assert (await get_video(ctx.db, vid)).estilo == "borrado"

    (ctx.root / "memes" / "shrek.mp4").write_bytes(b"clipe")
    assert client.post(f"/api/videos/{vid}/style", json={"estilo": "meme_shrek"}).status_code == 200
    row = await get_video(ctx.db, vid)
    assert (row.estado, row.estilo) == (State.pronto, "meme_shrek")  # já estava em pronto: só grava

    review = await add(ctx.db, State.revisar, estilo="faixa_cima")
    failed_render = await add(ctx.db, State.erro, fila_erro=State.pronto, erro="falhou")
    failed_post = await add(ctx.db, State.erro, fila_erro=State.editado, erro="falhou")
    stored = await add(ctx.db, State.no_drive)
    for vid_, after in ((review, State.pronto), (failed_render, State.pronto), (failed_post, State.erro),
                        (stored, State.no_drive)):
        assert client.post(f"/api/videos/{vid_}/style", json={"estilo": "faixa_dupla"}).status_code == 200
        row = await get_video(ctx.db, vid_)
        assert (row.estado, row.estilo) == (after, "faixa_dupla")

    for estado in (State.editando, State.publicando, State.publicado, State.arquivado, State.descartado):
        locked = await add(ctx.db, estado, estilo="faixa_cima")
        r = client.post(f"/api/videos/{locked}/style", json={"estilo": "borrado"})
        assert r.status_code == 409 and isinstance(r.json()["detail"], str)
        row = await get_video(ctx.db, locked)
        assert (row.estado, row.estilo) == (estado, "faixa_cima")


async def test_text_change_validates(ctx, client):
    vid = await add(ctx.db, State.revisar, estilo="faixa_cima", manchete="Antigo")
    for bad in ("", "   ", "x" * 121):
        r = client.post(f"/api/videos/{vid}/text", json={"manchete": bad})
        assert r.status_code == 422 and isinstance(r.json()["detail"], str)
    row = await get_video(ctx.db, vid)
    assert (row.estado, row.manchete) == (State.revisar, "Antigo")

    assert client.post(f"/api/videos/{vid}/text", json={"manchete": "  Olha isso  "}).status_code == 200
    row = await get_video(ctx.db, vid)
    assert (row.estado, row.manchete) == (State.pronto, "Olha isso")

    stored = await add(ctx.db, State.no_drive)
    assert client.post(f"/api/videos/{stored}/text", json={"manchete": "y" * 120}).status_code == 200
    row = await get_video(ctx.db, stored)
    assert (row.estado, row.manchete) == (State.no_drive, "y" * 120)

    busy = await add(ctx.db, State.publicando)
    assert client.post(f"/api/videos/{busy}/text", json={"manchete": "novo"}).status_code == 409
    assert client.post("/api/videos/999/text", json={"manchete": "novo"}).status_code == 404


async def test_redo_shows_the_montage_until_the_new_render(ctx, client):
    vid = await add(ctx.db, State.editado, estilo="faixa_cima")
    files = await with_files(ctx, vid)
    before = card(client, "edicao", vid)
    assert before["video"].startswith(f"/media/{vid}/final.mp4")
    assert before["capa"].startswith(f"/media/{vid}/final.jpg")

    assert client.post(f"/api/videos/{vid}/text", json={"manchete": "Texto novo"}).status_code == 200
    after = card(client, "edicao", vid)
    assert files["final"].exists()  # o arquivo antigo fica até o novo render sobrescrever
    assert after["video"] is None and after["local"].startswith(f"/media/{vid}/local.mp4")
    assert after["capa"].startswith(f"/media/{vid}/origem.jpg")  # a miniatura antiga tem o texto velho


async def test_archived_card_keeps_the_final_cover(ctx, client):
    vid = await add(ctx.db, State.arquivado, estilo="faixa_cima")
    files = make_files(ctx, vid)  # o arquivamento apaga os MP4 locais, mas não as capas
    await update_fields(ctx.db, vid, caminho_capa=files["capa"])
    c = card(client, "publicacao", vid)
    assert c["capa"].startswith(f"/media/{vid}/final.jpg")
    assert c["video"] is None and c["local"] is None


async def test_approve_moves_review_to_edited(ctx, client):
    vid = await add(ctx.db, State.revisar)
    assert client.post(f"/api/videos/{vid}/approve").json()["estado"] == "editado"
    assert (await get_video(ctx.db, vid)).estado == State.editado
    r = client.post(f"/api/videos/{vid}/approve")
    assert r.status_code == 409 and isinstance(r.json()["detail"], str)
    assert client.post("/api/videos/999/approve").status_code == 404


async def test_styles_list_availability(ctx, client):
    by_name = {s["nome"]: s for s in client.get("/api/styles").json()}
    assert len(by_name) == 7
    assert by_name["faixa_cima"]["rotulo"] == "Faixa em cima"
    assert (by_name["faixa_cima"]["disponivel"], by_name["faixa_cima"]["motivo"]) == (True, None)
    assert by_name["meme_shrek"]["disponivel"] is False
    assert by_name["meme_shrek"]["motivo"] == "falta o clipe memes/shrek.mp4"


# ---- publicação ------------------------------------------------------------------


async def test_destinations_override_saved(ctx, client):
    vid = await add(ctx.db, State.editado)
    assert card(client, "publicacao", vid)["destinos"] == [{"plataforma": p, "conta": "teste"} for p in PLATFORMS]

    chosen = [{"plataforma": "youtube", "conta": "outra"}, {"plataforma": "tiktok", "conta": "teste"}]
    assert client.post(f"/api/videos/{vid}/destinations", json={"destinos": chosen}).status_code == 200
    assert json.loads((await get_video(ctx.db, vid)).destinos) == chosen
    assert card(client, "publicacao", vid)["destinos"] == chosen

    for bad in ([{"plataforma": "orkut", "conta": "x"}],
                [{"plataforma": "youtube", "conta": "a"}, {"plataforma": "youtube", "conta": "b"}],
                [{"plataforma": "youtube", "conta": "  "}]):
        r = client.post(f"/api/videos/{vid}/destinations", json={"destinos": bad})
        assert r.status_code == 422 and isinstance(r.json()["detail"], str)
    assert json.loads((await get_video(ctx.db, vid)).destinos) == chosen

    # nenhuma rede deixaria o vídeo em editado para sempre, segurando o pacote do canal: ou uma rede, ou descartar
    r = client.post(f"/api/videos/{vid}/destinations", json={"destinos": []})
    assert (r.status_code, r.json()) == (422, {"detail": "escolha pelo menos uma rede ou descarte o vídeo"})
    assert json.loads((await get_video(ctx.db, vid)).destinos) == chosen

    done = await add(ctx.db, State.publicado)
    assert client.post(f"/api/videos/{done}/destinations", json={"destinos": chosen}).status_code == 409
    assert client.post("/api/videos/999/destinations", json={"destinos": chosen}).status_code == 404


async def test_publication_card_has_next_slot_links_and_caption(ctx, client, monkeypatch):
    monkeypatch.setattr(webapp, "_now", lambda: datetime(2026, 12, 10, 8, 0, tzinfo=SP))
    waiting = await add(ctx.db, State.editado, nota=3.0)
    urgent = await add(ctx.db, State.editado, nota=15.0)
    done = await add(ctx.db, State.publicado, manchete="Olha isso", autor="@GaiaMemes")
    for platform, status, url in (("youtube", "publicado", "https://youtu.be/abc"), ("tiktok", "rascunho", ""),
                                  ("facebook", "pulado", None)):
        await ctx.db.execute("INSERT INTO publicacoes (video_id, plataforma, conta, url, status, publicado_em)"
                             " VALUES (?, ?, 'teste', ?, ?, '2026-12-09T12:00:00+00:00')",
                             (done, platform, url, status))
    await ctx.db.commit()

    cards = {c["id"]: c for c in client.get("/api/videos", params={"aba": "publicacao"}).json()}
    assert cards[waiting]["proximo_horario"] == "2026-12-10T09:00:00-03:00"
    assert cards[urgent]["proximo_horario"] == "2026-12-10T08:00:00-03:00"
    assert cards[done]["proximo_horario"] is None
    pubs = {p["plataforma"]: p for p in cards[done]["publicacoes"]}
    assert (pubs["youtube"]["status"], pubs["youtube"]["url"]) == ("publicado", "https://youtu.be/abc")
    assert pubs["facebook"]["status"] == "pulado"
    source = (await get_video(ctx.db, done)).url_origem
    assert pubs["tiktok"]["legenda"] == f"Olha isso\n\nCréditos: @GaiaMemes ({source})"
    assert pubs["youtube"].get("legenda") is None


async def test_queue_cards_have_their_own_slot_in_publish_order(ctx, pipe, client, monkeypatch, cfg_factory):
    """R5.2: cada vídeo da fila mostra o próprio horário, na ordem em que o trabalhador publica (nota maior antes);
    com a Publicação do canal pausada, o card diz o motivo em vez de um horário."""
    monkeypatch.setattr(webapp, "_now", lambda: datetime(2026, 12, 10, 8, 0, tzinfo=SP))
    ctx.cfgs["teste"] = cfg_factory(horarios=["09:00"], max_por_dia=1)
    low, high, mid = [await add(ctx.db, State.editado, nota=n) for n in (2.0, 9.0, 5.0)]
    older, old = [await add(ctx.db, State.arquivado) for _ in range(2)]

    listed = client.get("/api/videos", params={"aba": "publicacao"}).json()
    assert [(c["id"], c["proximo_horario"]) for c in listed] == [
        (high, "2026-12-10T09:00:00-03:00"), (mid, "2026-12-11T09:00:00-03:00"), (low, "2026-12-12T09:00:00-03:00"),
        (old, None), (older, None)]
    assert [(c["espera"], c["fila"]) for c in listed] == [(None, 0), (None, 1), (None, 2), (None, None), (None, None)]
    assert client.get(f"/api/videos/{mid}").json()["proximo_horario"] == "2026-12-11T09:00:00-03:00"
    # a fila vem inteira na primeira página; as páginas seguintes trazem só o resto, pelo id
    assert ids(client, "publicacao", limit=1) == [high, mid, low, old]
    assert ids(client, "publicacao", limit=1, before_id=old) == [older]

    pipe.pause("teste", "publicacao")
    listed = client.get("/api/videos", params={"aba": "publicacao"}).json()
    assert [(c["id"], c["proximo_horario"], c["espera"]) for c in listed[:3]] == [
        (high, None, "canal pausado na Publicação"), (mid, None, "canal pausado na Publicação"),
        (low, None, "canal pausado na Publicação")]


async def test_video_detail_has_row_and_publications(ctx, client):
    vid = await add(ctx.db, State.publicado, autor="@a")
    await ctx.db.execute("INSERT INTO publicacoes (video_id, plataforma, conta, url, status, publicado_em)"
                         " VALUES (?, 'youtube', 'teste', 'https://youtu.be/x', 'publicado', '2026-12-09T12:00:00+00:00')",
                         (vid,))
    await ctx.db.commit()
    detail = client.get(f"/api/videos/{vid}").json()
    row = await get_video(ctx.db, vid)
    assert (detail["url_origem"], detail["titulo_origem"], detail["estado"]) == (row.url_origem, row.titulo_origem,
                                                                                 "publicado")
    assert [(p["plataforma"], p["url"]) for p in detail["publicacoes"]] == [("youtube", "https://youtu.be/x")]
    assert client.get("/api/videos/999").json() == {"detail": "vídeo não encontrado"}


async def test_publish_now_in_ensaio_and_blocked(ctx, client, monkeypatch):
    vid = await add(ctx.db, State.editado, manchete="Olha")
    await with_files(ctx, vid)
    r = client.post(f"/api/videos/{vid}/publish-now")
    assert r.status_code == 200 and r.json()["estado"] == "publicado"
    assert (await get_video(ctx.db, vid)).estado == State.publicado
    assert len(list((ctx.data / "ensaio").glob("*.mp4"))) == 1  # um MP4 por vídeo, com um .txt por rede
    assert len(list((ctx.data / "ensaio").glob("*.txt"))) == len(PLATFORMS)

    early = await add(ctx.db, State.pronto)
    r = client.post(f"/api/videos/{early}/publish-now")
    assert r.status_code == 409 and isinstance(r.json()["detail"], str)
    assert (await get_video(ctx.db, early)).estado == State.pronto
    assert client.post("/api/videos/999/publish-now").status_code == 404

    async def blocked(ctx_, video_id, **kw):
        raise publish_stage.PublishBlocked("pausa eleitoral: motivo qualquer")
    monkeypatch.setattr(publish_stage, "publish_now", blocked)
    other = await add(ctx.db, State.editado)
    r = client.post(f"/api/videos/{other}/publish-now")
    assert r.status_code == 409 and r.json() == {"detail": "pausa eleitoral: motivo qualquer"}


async def test_publish_now_reports_a_failed_upload(ctx, client):
    # R5.3: o envio falhou e o vídeo foi para erro; o painel não pode dizer "Publicação concluída"
    uploaders(ctx, tiktok=[RuntimeError("TikTok respondeu 500")])
    vid = await add(ctx.db, State.editado, manchete="Olha", nota=1.0)
    await with_files(ctx, vid)
    r = client.post(f"/api/videos/{vid}/publish-now")
    assert (r.status_code, r.json()) == (502, {"detail": "falha ao publicar no TikTok (teste): TikTok respondeu 500"})
    assert (await get_video(ctx.db, vid)).estado == State.erro


async def test_publish_now_says_what_still_waits(ctx, client):
    # nenhuma rede aceitou o vídeo agora: ele continua em editado, e o painel diz o motivo de cada uma
    uploaders(ctx, **{p: [RetryLater(f"limite do {p} atingido")] for p in PLATFORMS})
    vid = await add(ctx.db, State.editado, manchete="Olha", nota=1.0)
    await with_files(ctx, vid)
    r = client.post(f"/api/videos/{vid}/publish-now")
    assert r.status_code == 409
    assert r.json()["detail"] == ("nada saiu agora; esperam: YouTube (teste): limite do youtube atingido; "
                                  "Instagram (teste): limite do instagram atingido; Facebook (teste): limite do "
                                  "facebook atingido; TikTok (teste): limite do tiktok atingido")
    assert (await get_video(ctx.db, vid)).estado == State.editado


async def test_publish_now_says_where_it_went_and_what_waits(ctx, client):
    uploaders(ctx, tiktok=[RetryLater("limite do TikTok atingido")])
    vid = await add(ctx.db, State.editado, manchete="Olha", nota=1.0)
    await with_files(ctx, vid)
    r = client.post(f"/api/videos/{vid}/publish-now")
    assert (r.status_code, r.json()) == (409, {"detail": "saiu em YouTube (teste), Instagram (teste), Facebook "
                                                         "(teste); ainda espera: TikTok (teste): limite do TikTok "
                                                         "atingido"})


async def test_logged_reconnect_command_is_the_panels(ctx, client, vault):
    # o log de um token vencido manda rodar o mesmo comando do quadro Contas, com as opções que cada rede pede
    ctx.dry_run = False
    for platform in PLATFORMS:
        save_secret(platform, "teste", {"token": "x"})
    uploaders(ctx, tiktok=[AuthExpired("token do TikTok (teste) recusado")])
    vid = await add(ctx.db, State.editado, manchete="Olha", nota=20.0)
    await with_files(ctx, vid)
    client.post(f"/api/videos/{vid}/publish-now")

    panel = client.get("/api/accounts").json()["tiktok"][0]["comando"]
    logged = [e["data"]["msg"] for e in await ctx.bus.recent_logs(100) if "TikTok (teste)" in e["data"]["msg"]]
    assert any(f"reconecte com `{panel}`" in msg for msg in logged), logged
    assert panel == publish_base.reconnect_command("tiktok", "teste") and "--client-key" in panel


async def test_accounts_status(ctx, client, vault, cfg_factory):
    ctx.cfgs["outro"] = cfg_factory(id="outro", nome="Outro", contas={"youtube": "outro", "tiktok": "teste"})
    save_secret("youtube", "teste", {"token": "x"})
    ctx.paused_accounts.add(("instagram", "teste"))
    ctx.dry_run = False

    accounts = client.get("/api/accounts").json()
    assert list(accounts) == list(PLATFORMS)
    status = {(p, a["conta"]): a["status"] for p in PLATFORMS for a in accounts[p]}
    assert status == {("youtube", "teste"): "conectada", ("youtube", "outro"): "falta",
                      ("instagram", "teste"): "expirada", ("facebook", "teste"): "falta",
                      ("tiktok", "teste"): "falta"}
    commands = {p: [a["comando"] for a in accounts[p]] for p in PLATFORMS}
    assert commands["youtube"] == ["canaldark auth youtube teste", "canaldark auth youtube outro"]
    assert commands["tiktok"][0].startswith("canaldark auth tiktok teste --client-key ")
    # o client secret é pedido na tela, escondido: no comando ele iria parar no histórico do terminal
    assert "--client-secret" not in commands["tiktok"][0]
    assert commands["instagram"][0].startswith("canaldark auth instagram teste --ig-user-id ")
    assert commands["facebook"][0].startswith("canaldark auth facebook teste --page-id ")

    ctx.dry_run = True  # no ensaio, a conta sem token publica na cópia de dados/ensaio
    status = {(p, a["conta"]): a["status"] for p, accs in client.get("/api/accounts").json().items() for a in accs}
    assert status[("youtube", "teste")] == "conectada" and status[("youtube", "outro")] == "ensaio"
    assert status[("instagram", "teste")] == "expirada"


async def test_retry_an_expired_account_keeps_the_other_pauses(ctx, pipe, client, vault):
    """R5.1: depois do `canaldark auth`, o "Tentar de novo" da conta a solta sozinha. As pausas que o André pôs de
    propósito (um canal, uma aba) continuam; antes, só o "Retomar tudo" soltava a conta, e levava tudo junto."""
    ctx.dry_run = False
    ctx.paused_accounts.update({("instagram", "teste"), ("tiktok", "teste")})
    ctx.cooldown[("instagram", "teste")] = datetime(2030, 1, 1, tzinfo=SP)
    pipe.pause("teste", "publicacao")
    pipe.pause(None, "captacao")
    save_secret("instagram", "teste", {"token": "novo"})

    r = client.post("/api/accounts/instagram/teste/retry")
    assert r.status_code == 200 and r.json() == {"ok": True, "status": "conectada"}
    assert ctx.paused_accounts == {("tiktok", "teste")} and ctx.cooldown == {}
    assert pipe.paused == {("teste", "publicacao"): None, (None, "captacao"): None}
    accounts = client.get("/api/accounts").json()
    assert [a["status"] for a in accounts["instagram"]] == ["conectada"]
    assert [a["status"] for a in accounts["tiktok"]] == ["expirada"]
    logs = [e["data"] for e in await ctx.bus.recent_logs(20)]
    assert ("sistema", "Instagram (teste): a conta volta a ser tentada") in [(d["stage"], d["msg"]) for d in logs]

    # sem token no chaveiro, ela sai da lista de expiradas e mostra o que falta
    assert client.post("/api/accounts/tiktok/teste/retry").json() == {"ok": True, "status": "falta"}
    assert ctx.paused_accounts == set()
    r = client.post("/api/accounts/tiktok/outra/retry")
    assert r.status_code == 404 and r.json() == {"detail": "conta não encontrada"}
    assert client.post("/api/accounts/orkut/teste/retry").status_code == 404


# ---- captação: fontes, buscar agora -------------------------------------------------


async def test_sources_add_toggle_move_delete(ctx, client, tmp_path):
    shutil.copytree(REPO / "canais", tmp_path / "canais")
    ctx.cfgs = load_channels(tmp_path / "canais")
    jogos, tecnologia = tmp_path / "canais" / "jogos.yaml", tmp_path / "canais" / "tecnologia.yaml"
    kept = ["# Fontes do canal (também dá para editar na aba Captação)",
            "palavras_proibidas: [leak, vazado, vazamento]   # título com uma delas não entra"]

    listed = client.get("/api/sources", params={"channel": "jogos"}).json()
    assert [(s["index"], s["rotulo"], s["tom"]) for s in listed] == [
        (0, "@GaiaMemes", "meme"), (1, "busca: GTA 6", "serio"), (2, "busca: meme games", "meme")]

    new = {"channel": "jogos", "tipo": "youtube_canal", "url": " https://www.youtube.com/@NovoCanal ",
           "tom": "meme", "autorizado": False, "so_creative_commons": False}
    assert client.post("/api/sources", json=new).status_code == 200
    assert all(line in jogos.read_text(encoding="utf-8") for line in kept)
    on_disk = load_channels(tmp_path / "canais")["jogos"].fontes
    assert on_disk[-1].url == "https://www.youtube.com/@NovoCanal" and ctx.cfgs["jogos"].fontes == on_disk

    before = jogos.read_text(encoding="utf-8")
    for bad in ({**new, "url": ""}, {**new, "url": "@SemLink"}, {**new, "tipo": "orkut"}, new):
        r = client.post("/api/sources", json=bad)  # o último repete uma fonte que já existe
        assert r.status_code == 422 and isinstance(r.json()["detail"], str)
    r = client.post("/api/sources", json={**new, "url": "https://www.youtube.com/@Outro", "tons": "meme"})
    assert (r.status_code, r.json()) == (422, {"detail": "tons: campo desconhecido"})  # como no YAML (R4.3)
    assert jogos.read_text(encoding="utf-8") == before

    r = client.patch("/api/sources", json={"channel": "jogos", "index": 3, "autorizado": True, "tom": "serio"})
    assert r.status_code == 200
    changed = load_channels(tmp_path / "canais")["jogos"].fontes[3]
    assert (changed.autorizado, changed.tom) == (True, "serio") and ctx.cfgs["jogos"].fontes[3] == changed

    r = client.patch("/api/sources", json={"channel": "jogos", "index": 3, "mover_para": "tecnologia"})
    assert r.status_code == 200
    disk = load_channels(tmp_path / "canais")
    assert [f.rotulo() for f in disk["jogos"].fontes] == ["@GaiaMemes", "busca: GTA 6", "busca: meme games"]
    assert disk["tecnologia"].fontes[-1].rotulo() == "@NovoCanal" and disk["tecnologia"].fontes[-1].autorizado
    assert ctx.cfgs["jogos"] == disk["jogos"] and ctx.cfgs["tecnologia"] == disk["tecnologia"]
    assert all(line in jogos.read_text(encoding="utf-8") for line in kept)
    assert "# Publicação" in tecnologia.read_text(encoding="utf-8")

    last = len(disk["tecnologia"].fontes) - 1
    r = client.delete("/api/sources", params={"channel": "tecnologia", "index": last})
    assert r.status_code == 200
    assert "@NovoCanal" not in [f.rotulo() for f in load_channels(tmp_path / "canais")["tecnologia"].fontes]
    assert "@NovoCanal" not in [f.rotulo() for f in ctx.cfgs["tecnologia"].fontes]

    assert client.get("/api/sources", params={"channel": "nao_existe"}).status_code == 404
    assert client.delete("/api/sources", params={"channel": "jogos", "index": 9}).status_code == 404
    assert client.patch("/api/sources", json={"channel": "jogos", "index": 0, "mover_para": "nao_existe"}
                        ).status_code == 404
    assert client.patch("/api/sources", json={"channel": "jogos", "index": 0}).status_code == 422


async def test_capture_now(pipe, client):
    assert client.post("/api/capture-now", params={"channel": "teste"}).json() == {"novos": 3}
    assert pipe.captured == ["teste"]
    r = client.post("/api/capture-now", params={"channel": "nao_existe"})
    assert r.status_code == 404 and r.json() == {"detail": "canal não encontrado"}


async def test_unexpected_error_answers_in_portuguese_json(pipe, monkeypatch):
    async def broken(channel):
        raise RuntimeError("a rede caiu")
    monkeypatch.setattr(pipe, "capture_now", broken)
    with TestClient(create_app(pipe, 8001), base_url=LOCAL, raise_server_exceptions=False) as c:
        r = c.post("/api/capture-now", params={"channel": "teste"})
    assert r.status_code == 500 and r.json() == {"detail": "erro interno: a rede caiu"}


# ---- estado geral, pausas, Drive -----------------------------------------------------


async def test_state_has_pack_progress_and_drive(ctx, pipe, client, cfg_factory, monkeypatch):
    ctx.cfgs["outro"] = cfg_factory(id="outro", nome="Outro canal", texto_base="Siga para mais")
    await add(ctx.db, State.arquivado, pacote=1)
    for estado in (State.editado, State.publicado, State.revisar, State.pronto, State.descendo, State.descartado):
        await add(ctx.db, estado, pacote=2)
    await add(ctx.db, State.erro, pacote=2, fila_erro=State.pronto, erro="render")
    await add(ctx.db, State.erro, pacote=2, fila_erro=State.editado, erro="post")
    await add(ctx.db, State.no_drive)
    for estado in (State.descoberto, State.baixado, State.no_drive):
        await add(ctx.db, estado, canal="outro")
    ctx.drive.usage = DriveUsage(95, 100)
    monkeypatch.setitem(trends._cache, "BR", (time.monotonic(), ["Lula", "GTA 6"]))
    pipe.pause("teste", "edicao")
    pipe.pause(None, "publicacao")

    st = client.get("/api/state").json()
    assert [(c["id"], c["nome"]) for c in st["canais"]] == [("teste", "Canal de teste"), ("outro", "Outro canal")]
    assert st["canais"][1]["texto_base"] == "Siga para mais"  # a faixa de baixo da prévia do faixa_dupla
    assert st["ensaio"] is True
    assert st["pacotes"] == {"teste": {"numero": 2, "feitos": 4, "total": 7}, "outro": None}
    assert st["estoque"] == {"teste": {"atual": 1, "max": 60}, "outro": {"atual": 3, "max": 60}}
    assert st["drive"]["tipo"] == "pasta" and st["drive"]["uso"] == {"usado": 95, "total": 100, "fracao": 0.95}
    assert st["tendencias"] == ["Lula", "GTA 6"]
    assert sorted(st["pausas"], key=str) == sorted([{"channel": "teste", "stage": "edicao", "until": None},
                                                    {"channel": None, "stage": "publicacao", "until": None}], key=str)
    assert st["etapas_pausadas"] == {"captacao": [], "edicao": ["teste"], "publicacao": ["teste", "outro"]}


async def test_stock_meter_counts_what_the_capture_counts(ctx, client):
    """O medidor de estoque do painel é o mesmo número que a captação usa para parar: os vídeos da aba Captação e os
    que falharam no envio ao Drive (o MP4 segue no disco). Os que falharam no download não contam."""
    await add(ctx.db, State.no_drive)
    await add(ctx.db, State.erro, fila_erro=State.baixado, erro="rclone copyto falhou")
    await add(ctx.db, State.erro, fila_erro=State.descoberto, erro="não é Creative Commons")

    assert client.get("/api/state").json()["estoque"]["teste"] == {"atual": 2, "max": 60}


async def test_state_drive_usage_is_cached_and_never_blocks(ctx, pipe, monkeypatch):
    ctx.drive.usage = DriveUsage(95, 100)
    with TestClient(create_app(pipe, 8001), base_url=LOCAL) as c:
        assert c.get("/api/state").json()["drive"]["uso"]["usado"] == 95
        ctx.drive.usage = DriveUsage(10, None)
        assert c.get("/api/state").json()["drive"]["uso"]["usado"] == 95  # do cache
        assert ctx.drive.calls.count(("uso",)) == 1
        monkeypatch.setattr(webapp, "DRIVE_CACHE_SECONDS", 0.0)
        assert c.get("/api/state").json()["drive"]["uso"] == {"usado": 10, "total": None, "fracao": None}

    ctx.drive.fail["uso"] = DriveError("rclone about falhou")
    with TestClient(create_app(pipe, 8001), base_url=LOCAL) as c:
        assert c.get("/api/state").json()["drive"]["uso"] is None

    class SlowDrive(FakeDrive):
        async def uso(self):
            await asyncio.sleep(30)

    monkeypatch.setattr(webapp, "DRIVE_TIMEOUT", 0.2)
    ctx.drive = SlowDrive()
    with TestClient(create_app(pipe, 8001), base_url=LOCAL) as c:
        start = time.monotonic()
        assert c.get("/api/state").json()["drive"]["uso"] is None
        assert time.monotonic() - start < 5


async def test_pause_resume_and_expired_accounts(ctx, pipe, client):
    assert client.post("/api/pause", json={"stage": "captacao"}).status_code == 200
    assert client.post("/api/pause", json={"channel": "teste", "stage": "edicao",
                                           "until": "2026-12-10T18:30:00"}).status_code == 200
    assert pipe.paused == {(None, "captacao"): None,
                           ("teste", "edicao"): datetime(2026, 12, 10, 18, 30, tzinfo=SP)}
    r = client.post("/api/pause", json={"stage": "nada"})
    assert r.status_code == 422 and isinstance(r.json()["detail"], str)
    assert client.post("/api/pause", json={"channel": "nao_existe"}).status_code == 404

    ctx.paused_accounts.add(("tiktok", "teste"))
    assert client.post("/api/resume", json={"channel": "teste", "stage": "edicao"}).status_code == 200
    assert pipe.paused == {(None, "captacao"): None} and ctx.paused_accounts == {("tiktok", "teste")}
    assert client.post("/api/resume", json={}).status_code == 200
    # "Retomar tudo" tira só as pausas: a conta expirada tem o seu "Tentar de novo" (R5.1)
    assert pipe.paused == {} and ctx.paused_accounts == {("tiktok", "teste")}


async def test_a_pause_that_could_not_be_saved_is_warned_in_the_log(ctx, pipe, client, monkeypatch):
    problem = "não consegui gravar dados/pausas.json (disco cheio): as pausas valem até a plataforma reiniciar"
    monkeypatch.setattr(pipe, "pause", lambda *a, **k: problem)
    monkeypatch.setattr(pipe, "resume", lambda *a, **k: problem)
    assert client.post("/api/pause", json={"stage": "publicacao"}).status_code == 200
    assert client.post("/api/resume", json={"stage": "publicacao"}).status_code == 200
    warned = [e["data"] for e in await ctx.bus.recent_logs(20) if e["data"]["msg"] == problem]
    assert [(d["stage"], d["level"]) for d in warned] == [("sistema", "aviso"), ("sistema", "aviso")]


# ---- descarte, mídia, guarda local, WebSocket ----------------------------------------


async def test_discard_removes_local_and_remote(ctx, client):
    vid = await add(ctx.db, State.editado)
    files = await with_files(ctx, vid)
    bruto = f"teste/2-em-edicao/{vid}.mp4"
    ctx.drive.files.update({bruto: b"bruto", f"teste/1-captados/{vid}.info.json": b"{}",
                            "teste/1-captados/999.mp4": b"outro"})
    await update_fields(ctx.db, vid, remoto_bruto=bruto)

    assert client.post(f"/api/videos/{vid}/discard").status_code == 200
    assert (await get_video(ctx.db, vid)).estado == State.descartado
    assert [name for name, path in files.items() if path.exists()] == []
    assert not (ctx.data / "editados" / str(vid)).exists()
    assert ctx.drive.files == {"teste/1-captados/999.mp4": b"outro"}

    captured = await add(ctx.db, State.baixado)  # ainda no disco, com o info.json ao lado
    files = await with_files(ctx, captured, local_dir="captados")
    assert client.post(f"/api/videos/{captured}/discard").status_code == 200
    assert not files["local"].exists() and not files["info"].exists() and not files["capa"].exists()

    for estado in (State.publicado, State.editando, State.arquivado):
        kept = await add(ctx.db, estado)
        files = await with_files(ctx, kept)
        ctx.drive.files[f"teste/1-captados/{kept}.info.json"] = b"{}"
        r = client.post(f"/api/videos/{kept}/discard")
        assert r.status_code == 409 and isinstance(r.json()["detail"], str)
        assert (await get_video(ctx.db, kept)).estado == estado
        assert all(path.exists() for path in files.values())
        assert f"teste/1-captados/{kept}.info.json" in ctx.drive.files
    assert client.post("/api/videos/999/discard").status_code == 404


async def test_media_routes(ctx, client):
    vid = await add(ctx.db, State.editado)
    files = await with_files(ctx, vid)
    for name, key in (("final.mp4", "final"), ("local.mp4", "local"), ("origem.jpg", "capa"), ("final.jpg", "thumb")):
        r = client.get(f"/media/{vid}/{name}")
        assert r.status_code == 200 and r.content == key.encode()
    c = card(client, "publicacao", vid)
    assert c["video"].startswith(f"/media/{vid}/final.mp4") and c["local"].startswith(f"/media/{vid}/local.mp4")
    assert c["capa"].startswith(f"/media/{vid}/final.jpg")
    files["thumb"].unlink()  # sem a miniatura do final, a capa é a da origem
    assert card(client, "publicacao", vid)["capa"].startswith(f"/media/{vid}/origem.jpg")

    for path in (f"/media/{vid}/final.jpg", f"/media/{vid}/outro.mp4", "/media/999/final.mp4"):
        r = client.get(path)
        assert r.status_code == 404 and isinstance(r.json()["detail"], str)

    font = client.get("/fonte.ttf")
    assert font.status_code == 200 and font.content == FONT.read_bytes()
    for path in ("/", "/static/app.js", "/static/style.css"):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    page = client.get("/").text
    assert "Canal Dark" in page and "/static/app.js" in page
    assert client.get("/static/nada.js").json() == {"detail": "não encontrado"}


async def test_local_only_blocks_other_hosts(pipe):
    app = create_app(pipe, 8001)
    for base in ("http://evil.example", "http://localhost:8000"):
        with TestClient(app, base_url=base) as c:
            r = c.get("/api/state")
            assert r.status_code == 403 and r.json() == {"detail": "acesso permitido só pelo painel local"}
    with TestClient(app, base_url=LOCAL) as c:
        assert c.post("/api/pause", json={}, headers={"Origin": "https://evil.example"}).status_code == 403
        assert pipe.paused == {}
        assert c.post("/api/pause", json={}, headers={"Origin": LOCAL}).status_code == 200
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws", headers={**WS_HEADERS, "origin": "https://evil.example"}) as ws:
                ws.receive_json()
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws", headers={"host": "evil.example"}) as ws:
                ws.receive_json()


async def test_ws_streams_events(ctx, client):
    assert client.post("/api/pause", json={"stage": "captacao"}).status_code == 200  # um log antes de conectar
    vid = await add(ctx.db, State.editado, estilo="faixa_cima")
    with client.websocket_connect("/ws", headers=WS_HEADERS) as ws:
        replay = ws.receive_json()
        assert replay["type"] == "log" and "pausad" in replay["data"]["msg"]
        assert client.post(f"/api/videos/{vid}/style", json={"estilo": "borrado"}).status_code == 200
        events = [ws.receive_json(), ws.receive_json()]
        # Fecha do lado do cliente e espera o servidor terminar a limpeza antes de sair do with: o TestClient cancela a
        # tarefa do servidor logo depois de mandar o fechamento, e com a máquina ocupada esse cancelamento pegava a
        # limpeza no meio e a tarefa terminava como cancelada (o teste falhava de vez em quando).
        ws.close(1000)
        deadline = time.monotonic() + 5
        while ctx.bus._subs and time.monotonic() < deadline:
            time.sleep(0.01)
    assert {"type": "video.estado", "data": {"id": vid, "estado": "pronto"}} in [
        {"type": e["type"], "data": e["data"]} for e in events]
    assert any(e["type"] == "log" and e["data"]["video_id"] == vid for e in events)
