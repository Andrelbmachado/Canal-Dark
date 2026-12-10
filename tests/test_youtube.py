"""YouTube pela Data API v3: o corpo enviado, a privacidade que o YouTube devolve e a parada entre pedaços (sem rede)."""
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
