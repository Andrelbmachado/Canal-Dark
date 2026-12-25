"""Reels do Instagram pela Graph API: contêiner, envio retomável, status, media_publish e link (sem rede)."""
import httpx
import keyring
import pytest
from keyring.backend import KeyringBackend

from canaldark.publish import instagram as ig
from canaldark.publish.base import save_secret

GRAPH = "https://graph.facebook.com/v23.0"
RUPLOAD = "https://rupload.facebook.com/ig-api-upload/v23.0"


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
def video(tmp_path, monkeypatch):
    """Keyring em memória com a conta "teste" conectada, e as checagens de status sem espera."""
    previous = keyring.get_keyring()
    keyring.set_keyring(MemoryKeyring())
    monkeypatch.setattr(ig, "POLL_EVERY", 0)
    save_secret("instagram", "teste", {"token": "IGT", "ig_user_id": "IG1"})
    f = tmp_path / "5.mp4"
    f.write_bytes(b"abc")
    yield f
    keyring.set_keyring(previous)


def graph(seen: list, statuses, permalink: httpx.Response | None = None):
    """Responde como a Graph API: contêiner C1, envio aceito, status em sequência, post M1 e o link dele."""
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        url = str(request.url.copy_with(query=None))
        if request.method == "POST" and url == f"{GRAPH}/IG1/media":
            return httpx.Response(200, json={"id": "C1"})
        if request.method == "POST" and url == f"{RUPLOAD}/C1":
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and url == f"{GRAPH}/C1":
            return httpx.Response(200, json={"status_code": next(statuses)})
        if request.method == "POST" and url == f"{GRAPH}/IG1/media_publish":
            return httpx.Response(200, json={"id": "M1"})
        if request.method == "GET" and url == f"{GRAPH}/M1":
            return permalink or httpx.Response(200, json={"permalink": "https://www.instagram.com/reel/abc/"})
        return httpx.Response(404, json={"error": {"message": f"rota inesperada: {request.method} {url}"}})
    return handler


async def _upload(handler, video, **kwargs):
    async def on_progress(p):
        pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await ig.InstagramUploader("teste", client=client).upload(video, "Título", "Legenda #tag", ["#tag"],
                                                                          on_progress, **kwargs)


async def test_reel_is_reported_sent_right_after_media_publish(video):
    # o Reel está no ar assim que o media_publish devolve o id: a etapa grava o destino antes de pedir o link
    seen, sent = [], []

    async def on_sent(res):
        sent.append((str(seen[-1].url.copy_with(query=None)), res.id_externo, res.url))

    res = await _upload(graph(seen, iter(["IN_PROGRESS", "FINISHED"])), video, on_sent=on_sent)
    assert sent == [(f"{GRAPH}/IG1/media_publish", "M1", "")]
    assert (res.id_externo, res.url, res.status) == ("M1", "https://www.instagram.com/reel/abc/", "publicado")
    assert str(seen[-1].url.copy_with(query=None)) == f"{GRAPH}/M1"  # o link vem depois


async def test_link_that_fails_after_the_post_does_not_fail_the_upload(video):
    # o Reel já saiu: sem o link, ele continua publicado (com o link vazio), em vez de virar falha e sair de novo
    broken = httpx.Response(500, json={"error": {"code": 2, "message": "Service temporarily unavailable"}})
    res = await _upload(graph([], iter(["FINISHED"]), permalink=broken), video)
    assert (res.id_externo, res.url, res.status) == ("M1", "", "publicado")
