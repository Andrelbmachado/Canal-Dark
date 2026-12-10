"""YouTube pela Data API v3: o corpo enviado, a privacidade devolvida e a parada entre pedaços (sem rede)."""
import pytest

from canaldark.publish.base import PublishResult
from canaldark.publish.youtube import YouTubeUploader


async def _nothing(pct):
    pass


async def test_title_and_description_lose_angle_brackets(tmp_path, monkeypatch):
    # o YouTube recusa < e > no título e na descrição (invalidTitle, invalidDescription)
    seen = {}

    def upload_sync(self, video, body, report, *rest):
        seen["body"] = body
        return PublishResult(id_externo="abc", url="https://youtube.com/shorts/abc")

    monkeypatch.setattr(YouTubeUploader, "_upload_sync", upload_sync)
    video = tmp_path / "1.mp4"
    video.write_bytes(b"x")
    await YouTubeUploader("teste").upload(video, "Gato <3 > cão", "iPhone 16 > Galaxy?\n\nCréditos: <@autor>",
                                          ["#gato"], _nothing)

    snippet = seen["body"]["snippet"]
    assert not any(c in snippet["title"] + snippet["description"] for c in "<>")
    assert snippet["title"] == "Gato ‹3 › cão"
    assert snippet["description"] == "iPhone 16 › Galaxy?\n\nCréditos: ‹@autor›"


class FakeRequest:
    """O pedido de envio retomável do googleapiclient: cada next_chunk manda um pedaço; o último traz a resposta."""

    def __init__(self, response: dict, chunks: int = 1):
        self.response, self.left, self.sent = response, chunks, 0

    def next_chunk(self):
        self.sent += 1
        self.left -= 1
        return (None, self.response) if self.left <= 0 else (None, None)


class FakeService:
    def __init__(self, request: FakeRequest):
        self.request, self.bodies = request, []

    def videos(self):
        return self

    def insert(self, part, body, media_body):
        self.bodies.append(body)
        return self.request


def fake_service(monkeypatch, response: dict, chunks: int = 1) -> FakeService:
    service = FakeService(FakeRequest(response, chunks))
    monkeypatch.setattr(YouTubeUploader, "_service", lambda self: service)
    return service


@pytest.mark.parametrize("privacy,label", [("private", "privado"), ("unlisted", "não listado")])
async def test_video_left_private_is_published_with_a_reason(tmp_path, monkeypatch, privacy, label):
    # projeto do Google Cloud sem auditoria: o YouTube aceita o envio, mas deixa o vídeo privado
    fake_service(monkeypatch, {"id": "abc", "status": {"privacyStatus": privacy}})
    video = tmp_path / "1.mp4"
    video.write_bytes(b"x")
    res = await YouTubeUploader("teste").upload(video, "Título", "Legenda", [], _nothing)
    assert (res.id_externo, res.url, res.status) == ("abc", "https://youtube.com/shorts/abc", "publicado")
    assert res.motivo == (f"o YouTube deixou o vídeo como {label}: projetos do Google Cloud não verificados só "
                          "publicam vídeos privados até passar na auditoria da API (veja docs/contas.md)")


async def test_public_video_has_no_reason(tmp_path, monkeypatch):
    fake_service(monkeypatch, {"id": "abc", "status": {"privacyStatus": "public"}})
    video = tmp_path / "1.mp4"
    video.write_bytes(b"x")
    assert (await YouTubeUploader("teste").upload(video, "Título", "Legenda", [], _nothing)).motivo is None
