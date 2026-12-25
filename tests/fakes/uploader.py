"""Uploader falso para os testes: registra cada envio, falha sob encomenda e avisa o envio aceito (on_sent)."""
from __future__ import annotations

from pathlib import Path

from canaldark.models import PLATFORMS
from canaldark.publish.base import PublishResult


class FakeUploader:
    """Cada item de `fails` é usado numa chamada (None = sucesso); a falha vem antes de a rede aceitar o vídeo."""

    def __init__(self, *fails, status: str = "publicado", motivo: str | None = None):
        self.fails, self.status, self.motivo, self.calls = list(fails), status, motivo, []

    async def upload(self, video, title, description, tags, on_progress, synthetic=False, *, on_sent=None):
        self.calls.append({"video": Path(video), "title": title, "description": description, "tags": list(tags),
                           "synthetic": synthetic})
        if self.fails:
            exc = self.fails.pop(0)
            if exc is not None:
                raise exc
        await on_progress(100)
        n = len(self.calls)
        result = PublishResult(id_externo=f"id{n}", url=f"https://exemplo/{n}", status=self.status, motivo=self.motivo)
        if on_sent is not None:  # como os uploaders de verdade: a rede aceitou o vídeo
            await on_sent(result)
        return result


def uploaders(ctx, asked: list | None = None, **fails) -> dict[str, FakeUploader]:
    """Um FakeUploader por rede em ctx.get_uploader; `asked` recebe cada (rede, conta) pedida."""
    ups = {p: FakeUploader(*fails.get(p, ())) for p in PLATFORMS}

    def get(platform, account):
        if asked is not None:
            asked.append((platform, account))
        return ups[platform]

    ctx.get_uploader = get
    return ups
