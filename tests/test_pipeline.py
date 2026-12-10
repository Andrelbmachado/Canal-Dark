"""Pipeline: monta o Ctx, liga os trabalhadores, pausa por canal e etapa, e roda o ciclo completo em ensaio."""
import asyncio
import json
import shutil
import sqlite3
import subprocess
import time
from collections import Counter, namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import NoKeyringError

from canaldark import pack
from canaldark import pipeline as pipeline_mod
from canaldark.capture import stage as capture_stage
from canaldark.capture.download import DownloadResult
from canaldark.db import claim, get_video, insert_video
from canaldark.drive import PastaDrive
from canaldark.edit import stage as edit_stage
from canaldark.edit.render import probe
from canaldark.models import Candidate, State
from canaldark.pipeline import Pipeline, build_ctx, load_keys, save_key
from canaldark.publish import stage as publish_stage
from canaldark.publish.base import PublishResult
from canaldark.publish.stage import DryRunUploader
from canaldark.rules import SP

REPO = Path(__file__).resolve().parent.parent
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg ausente")

CHANNEL = """\
id: {id}
nome: Canal {id}
fontes:
{fontes}
estilos:
  serio: {{faixa_cima: 0.5, faixa_dupla: 0.5}}
  meme: {{comentario: 1.0}}
manchete_padrao: ["Olha isso"]
horarios: ["09:00"]
contas: {{youtube: {id}, instagram: {id}, facebook: {id}, tiktok: {id}}}
"""
ONE_SEARCH = '  - {tipo: youtube_busca, busca: "teste"}'


def make_root(tmp_path: Path, *, channels=("teste",), fontes: str = ONE_SEARCH, platform: str = "pacote: 2\n") -> Path:
    """Raiz temporária: plataforma.yaml, canais/<id>.yaml e cópias de estilos/ e memes/*.yaml (sem clipes)."""
    root = tmp_path / "raiz"
    (root / "canais").mkdir(parents=True)
    for channel in channels:
        (root / "canais" / f"{channel}.yaml").write_text(CHANNEL.format(id=channel, fontes=fontes), encoding="utf-8")
    for folder in ("estilos", "memes"):
        (root / folder).mkdir()
        for f in (REPO / folder).glob("*.yaml"):
            shutil.copy(f, root / folder / f.name)
    (root / "plataforma.yaml").write_text(platform, encoding="utf-8")
    return root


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


@pytest.fixture(autouse=True)
def vault(monkeypatch):
    """Chaveiro em memória e sem as variáveis das chaves: nenhum teste lê o chaveiro de verdade."""
    monkeypatch.delenv("PEXELS_API_KEY", raising=False)
    monkeypatch.delenv("PIXABAY_API_KEY", raising=False)
    previous = keyring.get_keyring()
    memory = MemoryKeyring()
    keyring.set_keyring(memory)
    yield memory.data
    keyring.set_keyring(previous)


@pytest.fixture
def fast(monkeypatch):
    """Os trabalhadores ociosos olham a fila a cada 50 ms, em vez de 3 a 15 s."""
    for module, name in ((capture_stage, "IDLE_SLEEP"), (pack, "IDLE_SLEEP"), (edit_stage, "IDLE_SLEEP"),
                         (publish_stage, "IDLE_SLEEP"), (publish_stage, "ARCHIVE_IDLE_SLEEP")):
        monkeypatch.setattr(module, name, 0.05)


async def counts(db) -> dict[str, int]:
    async with db.execute("SELECT estado, COUNT(*) AS n FROM videos GROUP BY estado") as cur:
        return {r["estado"]: r["n"] for r in await cur.fetchall()}


async def wait_states(db, expected: dict[str, int], timeout: float = 60) -> dict[str, int]:
    """Consulta o banco até os estados baterem com `expected` (ou o tempo acabar) e devolve o que viu."""
    deadline = time.monotonic() + timeout
    got = await counts(db)
    while got != expected and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        got = await counts(db)
    return got


async def problems(db) -> list[str]:
    async with db.execute("SELECT dados FROM eventos WHERE tipo = 'log' ORDER BY id") as cur:
        logs = [json.loads(r["dados"]) for r in await cur.fetchall()]
    return [f"{d['stage']}: {d['msg']}" for d in logs if d["level"] != "info"]


async def until(check, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


def drain(sub) -> list[dict]:
    events = []
    while not sub.empty():
        events.append(sub.queue.get_nowait())
    return events


# ---- ciclo completo em ensaio ------------------------------------------------------


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> Path:
    """Clipe real de 2 s, em pé e com som; o download falso entrega uma cópia dele."""
    out = tmp_path_factory.mktemp("clipe") / "fonte.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=360x640:rate=30:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                    str(out)], check=True)
    return out


_DiskUsage = namedtuple("_DiskUsage", "total used free")


def fake_sources(monkeypatch, clip: Path) -> None:
    """3 candidatos com muitas views na última hora: nota >= URGENT_SCORE, então publicam fora dos horários."""
    async def list_candidates(spec, **kwargs):
        now = datetime.now(timezone.utc)
        return [Candidate(url=f"https://www.youtube.com/shorts/v{n}", titulo=f"Vídeo {n} #shorts", autor=f"@autor{n}",
                          duracao=30.0, views=views, publicado_em=now - timedelta(hours=1))
                for n, views in ((1, 10**8), (2, 10**7), (3, 10**6))]

    async def trending_terms(client, geo="BR", **kwargs):
        return []

    async def download(url, out_dir, on_progress, cookies_browser=None, *, name, require_cc=False,
                       direct_url=None, **kwargs):
        out_dir.mkdir(parents=True, exist_ok=True)
        video, info = out_dir / f"{name}.mp4", out_dir / f"{name}.info.json"
        shutil.copy(clip, video)
        info.write_text(json.dumps({"url": url}), encoding="utf-8")
        await on_progress(100.0)
        return DownloadResult(video=video, info=info, capa=None, meta={"duration": 2.0})

    def roomy_disk(path):  # o disco de quem roda os testes pode ter menos que DISK_FLOOR_GB livres
        return _DiskUsage(total=500 * 10**9, used=100 * 10**9, free=400 * 10**9)

    monkeypatch.setattr(capture_stage, "list_candidates", list_candidates)
    monkeypatch.setattr(capture_stage, "trending_terms", trending_terms)
    monkeypatch.setattr(capture_stage, "download", download)
    monkeypatch.setattr(capture_stage.shutil, "disk_usage", roomy_disk)


@needs_ffmpeg
async def test_full_cycle_in_ensaio(tmp_path, monkeypatch, fast, clip):
    root = make_root(tmp_path)  # pacote: 2; um canal com uma fonte youtube_busca; Drive na pasta local
    fake_sources(monkeypatch, clip)
    drive = root / "dados" / "drive" / "CanalDark" / "teste"

    # 1) captação com a edição pausada: os 3 vídeos sobem para o Drive e esperam em no_drive
    ctx = await build_ctx(root, dry_run=True)
    pipeline = Pipeline(ctx)
    pipeline.pause(stage="edicao")
    try:
        await pipeline.start()
        got = await wait_states(ctx.db, {"no_drive": 3})
        assert got == {"no_drive": 3}, await problems(ctx.db)
    finally:
        await pipeline.stop()
        await ctx.db.close()
    assert len(list((drive / "1-captados").glob("*.mp4"))) == 3 and not any((root / "dados/captados").rglob("*.mp4"))

    # 2) a plataforma reinicia: o pacote de 2 desce, é editado (FFmpeg de verdade), sai no ensaio e é arquivado.
    # O pacote só gira uma vez dentro do teste: assim o 3º vídeo continua em no_drive no fim, em vez de virar o
    # pacote 2 assim que o 1 termina (com um giro curto, o estado final do plano duraria só até o giro seguinte).
    ctx = await build_ctx(root, dry_run=True)
    pipeline = Pipeline(ctx, pack_every=600)
    assert pipeline.is_paused("teste", "edicao")  # a pausa sobrevive ao reinício (R4.2): o André a tira
    pipeline.resume(stage="edicao")
    try:
        try:
            await pipeline.start()
            got = await wait_states(ctx.db, {"arquivado": 2, "no_drive": 1})
            assert got == {"arquivado": 2, "no_drive": 1}, await problems(ctx.db)
        finally:
            await pipeline.stop()
        async with ctx.db.execute("SELECT id FROM videos ORDER BY id") as cur:
            rows = {r.url_origem.rsplit("/", 1)[-1]: r for r in [await get_video(ctx.db, x["id"])
                                                                for x in await cur.fetchall()]}
        async with ctx.db.execute("SELECT plataforma, status, motivo, COUNT(*) FROM publicacoes"
                                  " GROUP BY plataforma, status, motivo") as cur:
            published = {(r[0], r[1], r[2]): r[3] for r in await cur.fetchall()}
    finally:
        await ctx.db.close()

    finals = list((drive / "3-publicados").rglob("*.mp4"))
    assert len(finals) == 2
    assert len(list((root / "dados/ensaio").glob("*.mp4"))) == 2 and not any((root / "dados/pacote").rglob("*.mp4"))
    assert len(list((root / "dados/ensaio").glob("*.txt"))) == 2 * 3  # um .txt por rede que recebeu o vídeo
    # o pacote levou as 2 maiores notas; o terceiro continua no Drive, fora de pacote
    assert rows["v1"].pacote == rows["v2"].pacote == 1 and rows["v3"].pacote is None
    assert rows["v3"].estado == State.no_drive and (drive / "1-captados" / f"{rows['v3'].id}.mp4").is_file()
    assert sorted(f.name for f in finals) == sorted(f"{rows[v].id}.mp4" for v in ("v1", "v2"))
    # 2 vídeos × 3 redes, copiados para dados/ensaio; o final de 2 s é curto para o Facebook (Reels de 3 a 90 s), e o
    # ensaio pula o Facebook como a publicação de verdade pularia
    assert published == {("youtube", "publicado", None): 2, ("instagram", "publicado", None): 2,
                          ("tiktok", "publicado", None): 2,
                          ("facebook", "pulado", "o Facebook só aceita Reels de 3 a 90 s"): 2}
    info = await probe(finals[0])
    assert (info.width, info.height) == (1080, 1920) and info.has_audio and info.duration < 3


async def test_recover_on_start(tmp_path):
    ctx = await build_ctx(make_root(tmp_path), dry_run=True)
    vid = await insert_video(ctx.db, "teste", "https://youtu.be/x", "T", estado=State.editando, etapa_progresso=40)
    pipeline = Pipeline(ctx)
    pipeline.pause()  # nenhum trabalhador pega o vídeo depois que ele volta para a fila
    try:
        await pipeline.start(capture=False)
        row = await get_video(ctx.db, vid)
    finally:
        await pipeline.stop()
        await ctx.db.close()
    assert row.estado == State.pronto and row.etapa_progresso == 0


async def test_pause_stage_stops_claims(tmp_path, fast):
    ctx = await build_ctx(make_root(tmp_path), dry_run=True)
    ready = await insert_video(ctx.db, "teste", "https://youtu.be/p", "Pronto", estado=State.pronto)
    stored = await insert_video(ctx.db, "teste", "https://youtu.be/n", "No Drive", estado=State.no_drive,
                                remoto_bruto="teste/1-captados/n.mp4")
    pipeline = Pipeline(ctx, pack_every=0.05)
    pipeline.pause(stage="edicao")
    try:
        await pipeline.start(capture=False)
        await asyncio.sleep(0.5)  # umas 10 voltas da edição, da descida e do pacote
        assert (await get_video(ctx.db, ready)).estado == State.pronto
        assert (await get_video(ctx.db, stored)).estado == State.no_drive
        pipeline.resume(stage="edicao")
        # sem pausa, os dois saem da fila (e falham: não há arquivo nenhum)
        got = await wait_states(ctx.db, {"erro": 2}, timeout=20)
    finally:
        await pipeline.stop()
        await ctx.db.close()
    assert got == {"erro": 2}


# ---- pausas ---------------------------------------------------------------------------


async def test_pause_matches_channel_and_stage(ctx, cfg_factory):
    ctx.cfgs["b"] = cfg_factory(id="b")
    pipeline = Pipeline(ctx)
    assert ctx.channels_for("edicao") == ["teste", "b"]  # os trabalhadores perguntam ao Pipeline
    pipeline.pause("teste", "edicao")
    assert ctx.channels_for("edicao") == ["b"] and ctx.channels_for("captacao") == ["teste", "b"]
    pipeline.pause(stage="publicacao")
    assert pipeline.active("publicacao") == []
    pipeline.pause("b")
    assert pipeline.is_paused("b", "captacao") and not pipeline.is_paused("teste", "captacao")
    pipeline.resume("teste")  # só tira a pausa ("teste", None): a de ("teste", "edicao") continua
    assert pipeline.is_paused("teste", "edicao")
    pipeline.resume("teste", "edicao")
    assert not pipeline.is_paused("teste", "edicao")
    pipeline.pause()
    assert pipeline.active("captacao") == []
    pipeline.resume()
    assert pipeline.paused == {} and pipeline.active("edicao") == ["teste", "b"]


async def test_pause_until_is_sao_paulo_time_and_expires(ctx):
    pipeline = Pipeline(ctx)
    local = datetime.now(SP).replace(tzinfo=None) + timedelta(hours=1)  # sem fuso: horário de São Paulo
    pipeline.pause(stage="edicao", until=local)
    assert pipeline.is_paused("teste", "edicao")
    assert pipeline.paused[(None, "edicao")] == local.replace(tzinfo=SP)
    pipeline.pause(stage="captacao", until=datetime.now(timezone.utc) - timedelta(seconds=1))
    assert not pipeline.is_paused("teste", "captacao")
    assert (None, "captacao") not in pipeline.paused  # vencida, sai da lista


async def test_pause_rejects_unknown_stage(ctx):
    with pytest.raises(ValueError):
        Pipeline(ctx).pause(stage="edição")


async def logged(db) -> list[tuple[str, str]]:
    """(nível, mensagem) de cada linha do log, na ordem."""
    async with db.execute("SELECT dados FROM eventos WHERE tipo = 'log' ORDER BY id") as cur:
        return [(d["level"], d["msg"]) for d in (json.loads(r["dados"]) for r in await cur.fetchall())]


async def test_pauses_survive_a_restart(tmp_path, fast):
    # R4.2: o André pausa a Publicação e a plataforma reinicia (o kickstart -k depois de editar um YAML, o Mac que
    # reiniciou, o launchd religando depois de uma queda): o vídeo que ele segurou não pode sair na volta
    root = make_root(tmp_path)
    later = datetime.now(SP).replace(microsecond=0) + timedelta(hours=2)
    ctx = await build_ctx(root, dry_run=True)
    try:
        final = ctx.data / "editados" / "1" / "1.mp4"
        final.parent.mkdir(parents=True)
        final.write_bytes(b"x" * 1000)
        vid = await insert_video(ctx.db, "teste", "https://youtu.be/a", "A", estado=State.editado, nota=20.0,
                                 manchete="A", caminho_final=str(final))
        pipeline = Pipeline(ctx)
        pipeline.pause(stage="publicacao")
        pipeline.pause("teste", "edicao", until=later)
        pipeline.pause("teste", "captacao", until=datetime.now(SP) + timedelta(seconds=0.2))  # vence desligada
        await pipeline.start(capture=False)
        await pipeline.stop()
    finally:
        await ctx.db.close()
    await asyncio.sleep(0.3)

    ctx = await build_ctx(root, dry_run=True)  # a volta
    try:
        pipeline = Pipeline(ctx)
        assert pipeline.is_paused("teste", "publicacao")
        assert pipeline.paused == {(None, "publicacao"): None, ("teste", "edicao"): later}
        await pipeline.start(capture=False)
        try:
            await asyncio.sleep(0.5)  # umas 10 voltas do trabalhador de publicação
            assert (await get_video(ctx.db, vid)).estado == State.editado
        finally:
            await pipeline.stop()
        logs = await logged(ctx.db)
    finally:
        await ctx.db.close()
    kept = [msg for level, msg in logs if "mantida(s) da última vez" in msg]
    assert kept == [f"2 pausa(s) mantida(s) da última vez: a publicação em todos os canais; a edição de teste "
                    f"até {later:%d/%m %H:%M}"]


async def test_resume_and_expired_pauses_are_saved_too(ctx):
    pipeline = Pipeline(ctx)
    pipeline.pause("teste", "publicacao")
    pipeline.pause(stage="edicao", until=datetime.now(SP) + timedelta(seconds=0.1))
    pipeline.resume("teste", "publicacao")
    assert set(Pipeline(ctx).paused) == {(None, "edicao")}  # o que outra plataforma acharia ao ligar
    await asyncio.sleep(0.15)
    assert not pipeline.is_paused("teste", "edicao")  # venceu: sai da lista e do arquivo
    assert Pipeline(ctx).paused == {}
    pipeline.pause()
    pipeline.resume()
    assert Pipeline(ctx).paused == {}
    saved = json.loads((ctx.data / "pausas.json").read_text(encoding="utf-8"))
    assert saved == [] and not list(ctx.data.glob("*.tmp"))


async def test_a_pause_it_cannot_save_still_holds_and_says_why(ctx):
    ctx.root.joinpath("dados").write_text("um arquivo no lugar da pasta", encoding="utf-8")
    pipeline = Pipeline(ctx)
    problem = pipeline.pause(stage="publicacao")
    assert pipeline.is_paused("teste", "publicacao")  # vale até a plataforma reiniciar
    assert problem.startswith("não consegui gravar dados/pausas.json") and "reiniciar" in problem
    assert pipeline.resume() == problem  # o resume devolve o mesmo aviso
    ctx.root.joinpath("dados").unlink()
    assert pipeline.pause(stage="edicao") is None


async def test_a_pause_file_it_cannot_read_starts_without_pauses_and_says_so(ctx, monkeypatch):
    fake_workers(monkeypatch, [])
    ctx.data.mkdir(parents=True, exist_ok=True)
    (ctx.data / "pausas.json").write_text("[{quebrado", encoding="utf-8")
    pipeline = Pipeline(ctx)
    assert pipeline.paused == {}
    await pipeline.start(capture=False)
    await pipeline.stop()
    assert any(level == "aviso" and "dados/pausas.json" in msg for level, msg in await logged(ctx.db))

    # um canal que saiu de canais/ leva a pausa junto; uma linha estranha é ignorada com aviso
    (ctx.data / "pausas.json").write_text(json.dumps([
        {"canal": "sumiu", "etapa": None, "ate": None}, {"canal": None, "etapa": "edição", "ate": None},
        {"canal": "teste", "etapa": "edicao", "ate": None}]), encoding="utf-8")
    assert Pipeline(ctx).paused == {("teste", "edicao"): None}


# ---- trabalhadores ------------------------------------------------------------------------

WORKERS = ((capture_stage, "download_worker", "download"), (capture_stage, "drive_upload_worker", "drive_upload"),
           (pack, "pack_download_worker", "pack_download"), (edit_stage, "edit_worker", "edit"),
           (publish_stage, "publish_worker", "publish"), (publish_stage, "archive_worker", "archive"))


def fake_workers(monkeypatch, calls: list, **special) -> None:
    """Troca os trabalhadores por falsos que registram a chamada e esperam o ctx.stop (ou pelo `special`)."""
    def make(kind):
        async def worker(c):
            calls.append((kind, c))
            await c.stop.wait()
        return special.get(kind, worker)

    for module, name, kind in WORKERS:
        monkeypatch.setattr(module, name, make(kind))

    async def manager(c, every=15):
        calls.append(("pack_manager", every))
        await c.stop.wait()
    monkeypatch.setattr(pack, "pack_manager", manager)


async def test_start_spawns_workers_by_concurrency_and_stop_ends_them(ctx, monkeypatch):
    calls: list = []
    fake_workers(monkeypatch, calls)
    pipeline = Pipeline(ctx, pack_every=7)
    await pipeline.start(capture=False)
    try:
        assert await until(lambda: len(calls) == 8)
        kinds = Counter(kind for kind, _ in calls)
        assert kinds == {"download": 2, "drive_upload": 1, "pack_download": 1, "edit": 1, "publish": 1, "archive": 1,
                         "pack_manager": 1}
        assert ("pack_manager", 7) in calls
        assert all(c is ctx for kind, c in calls if kind != "pack_manager")
    finally:
        await asyncio.wait_for(pipeline.stop(), 5)
    assert ctx.stop.is_set()


async def test_a_failing_log_line_does_not_stop_the_platform(ctx, monkeypatch):
    """Um log que não grava (banco ocupado, disco cheio) não impede a plataforma de ligar nem o "Buscar agora"."""
    calls: list = []
    fake_workers(monkeypatch, calls)
    fake_cycle(monkeypatch, [], result=2)
    await insert_video(ctx.db, "teste", "https://youtu.be/r", "R", estado=State.editando)  # o recover vai logar

    async def broken_log(*args, **kwargs):
        raise sqlite3.OperationalError("cannot commit transaction - SQL statements in progress")

    monkeypatch.setattr(ctx.bus, "log", broken_log)
    pipeline = Pipeline(ctx)
    try:
        await pipeline.start(capture=False)
        assert await until(lambda: len(calls) == 8)
        assert await pipeline.capture_now("teste") == 2
    finally:
        await pipeline.stop()


async def test_stop_cancels_a_worker_that_ignores_stop(ctx, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "STOP_TIMEOUT", 0.2)
    cancelled = asyncio.Event()

    async def rendering(c):  # um render longo não olha o ctx.stop
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    fake_workers(monkeypatch, [], edit=rendering)
    pipeline = Pipeline(ctx)
    await pipeline.start(capture=False)
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await asyncio.wait_for(pipeline.stop(), 5)
    assert cancelled.is_set() and time.monotonic() - started < 2


class NetworkShapes:
    """Os dois jeitos de um envio de verdade estar no meio quando a plataforma para (nada sai da máquina):

    - "thread", como o YouTube: o envio inteiro roda numa thread, que o cancel não para;
    - "poll", como o Facebook e o TikTok: a rede já aceitou o vídeo (on_sent) e o envio está checando o status."""

    def __init__(self, shape: str):
        self.shape, self.posted, self.started = shape, [], False

    async def upload(self, video, title, description, tags, on_progress, synthetic=False, *, on_sent=None):
        self.started = True
        if self.shape == "thread":
            def send():
                time.sleep(0.3)  # os bytes subindo
                self.posted.append(video.name)  # o Short está no ar
                return PublishResult(id_externo=f"yt{len(self.posted)}", url="https://youtube.com/shorts/x")
            return await asyncio.to_thread(send)
        self.posted.append(video.name)  # o finish voltou: o Reel está no ar
        res = PublishResult(id_externo=f"fb{len(self.posted)}", url="https://www.facebook.com/reel/x")
        if on_sent is not None:
            await on_sent(res)
        if len(self.posted) == 1:
            await asyncio.sleep(30)  # a checagem do status, que a parada corta
        return res


@pytest.mark.parametrize("shape", ["thread", "poll"])
async def test_a_stop_mid_upload_never_posts_the_video_twice(tmp_path, monkeypatch, fast, shape):
    # R4.1: o André para a plataforma (Ctrl+C, launchd, reinstalar o serviço) no meio de um envio; na volta, o recover
    # devolve o vídeo à fila, e ele não pode sair de novo na mesma rede
    monkeypatch.setattr(pipeline_mod, "STOP_TIMEOUT", 0.1)
    monkeypatch.setattr(publish_stage, "UPLOAD_GRACE", 1.0)
    root = make_root(tmp_path)
    yaml = root / "canais" / "teste.yaml"
    yaml.write_text(yaml.read_text(encoding="utf-8").replace(
        "contas: {youtube: teste, instagram: teste, facebook: teste, tiktok: teste}", "contas: {youtube: teste}"),
        encoding="utf-8")
    network = NetworkShapes(shape)

    ctx = await build_ctx(root, dry_run=True)
    try:
        final = ctx.data / "editados" / "1" / "final.mp4"
        final.parent.mkdir(parents=True)
        final.write_bytes(b"x" * 1000)
        vid = await insert_video(ctx.db, "teste", "https://youtu.be/a", "A", estado=State.editado, nota=20.0,
                                 manchete="A", caminho_final=str(final))
        ctx.get_uploader = lambda platform, account: network
        pipeline = Pipeline(ctx)
        await pipeline.start(capture=False)
        assert await until(lambda: network.started)
        await asyncio.wait_for(pipeline.stop(), 10)
    finally:
        await ctx.db.close()

    ctx = await build_ctx(root, dry_run=True)  # a volta: o recover devolve o vídeo de publicando para editado
    try:
        ctx.get_uploader = lambda platform, account: network
        pipeline = Pipeline(ctx)
        try:
            await pipeline.start(capture=False)
            deadline = time.monotonic() + 10
            while (await get_video(ctx.db, vid)).estado not in (State.publicado, State.arquivando, State.arquivado) \
                    and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            estado = (await get_video(ctx.db, vid)).estado
        finally:
            await pipeline.stop()
    finally:
        await ctx.db.close()
    assert estado in (State.publicado, State.arquivando, State.arquivado)
    assert network.posted == ["final.mp4"]


async def test_stop_waits_for_a_publish_now_under_way(ctx, monkeypatch):
    # o "Publicar agora" roda fora da requisição: ao desligar, o uvicorn cancela a requisição, mas o stop() espera o
    # envio terminar e ser gravado antes de o banco fechar
    monkeypatch.setattr(pipeline_mod, "STOP_TIMEOUT", 0.1)
    ctx.cfgs["teste"] = ctx.cfgs["teste"].model_copy(update={"contas": {"youtube": "teste"}})
    network = NetworkShapes("thread")
    ctx.get_uploader = lambda platform, account: network
    final = ctx.data / "editados" / "1" / "final.mp4"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"x")
    vid = await insert_video(ctx.db, "teste", "https://youtu.be/a", "A", estado=State.editado, nota=1.0,
                             manchete="A", caminho_final=str(final))
    pipeline = Pipeline(ctx)
    pipeline.pause(stage="publicacao")  # o trabalhador não pega o vídeo: só o botão
    await pipeline.start(capture=False)
    request = asyncio.create_task(pipeline.publish_now(vid))
    try:
        assert await until(lambda: network.started)
        request.cancel()  # o uvicorn desistiu da requisição ao desligar
    finally:
        await asyncio.wait_for(pipeline.stop(), 10)
    async with ctx.db.execute("SELECT plataforma, status FROM publicacoes WHERE video_id = ?", (vid,)) as cur:
        assert [tuple(r) for r in await cur.fetchall()] == [("youtube", "publicado")]
    assert network.posted == ["final.mp4"]


async def test_crashed_worker_is_logged_and_restarted(ctx, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "RESTART_DELAY", 0.01)
    runs: list = []

    async def flaky(c):
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("bug no trabalhador")
        await c.stop.wait()

    fake_workers(monkeypatch, [], edit=flaky)
    sub = ctx.bus.subscribe()
    pipeline = Pipeline(ctx)
    await pipeline.start(capture=False)
    try:
        assert await until(lambda: len(runs) == 2)
    finally:
        await pipeline.stop()
    errors = [e["data"]["msg"] for e in drain(sub) if e["type"] == "log" and e["data"]["level"] == "erro"]
    assert any("bug no trabalhador" in msg for msg in errors)


# ---- captação -------------------------------------------------------------------------------


def fake_cycle(monkeypatch, calls: list, gate: asyncio.Event | None = None, result: int = 0):
    active = {"now": 0, "peak": 0}

    async def capture_cycle(c, channel, **kwargs):
        active["now"] += 1
        active["peak"] = max(active["peak"], active["now"])
        calls.append(channel)
        try:
            if gate is not None and len(calls) == 1:
                await gate.wait()
            return result
        finally:
            active["now"] -= 1

    monkeypatch.setattr(capture_stage, "capture_cycle", capture_cycle)
    return active


async def test_capture_loop_runs_right_after_start_skipping_paused(ctx, cfg_factory, monkeypatch):
    ctx.cfgs["b"] = cfg_factory(id="b")
    calls: list = []
    fake_cycle(monkeypatch, calls)
    fake_workers(monkeypatch, [])
    pipeline = Pipeline(ctx)
    pipeline.pause("b", "captacao")
    await pipeline.start()
    try:
        assert await until(lambda: calls == ["teste"])  # o intervalo (30 min) só conta depois do primeiro ciclo
        await asyncio.sleep(0.1)
        assert calls == ["teste"]
    finally:
        await pipeline.stop()


async def test_capture_loop_repeats_every_interval(ctx, cfg_factory, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "MINUTE", 0.02)  # 1 minuto do canal = 20 ms
    ctx.cfgs["teste"] = cfg_factory(intervalo_captacao_min=1)
    ctx.cfgs["b"] = cfg_factory(id="b", intervalo_captacao_min=1)
    calls: list = []
    fake_cycle(monkeypatch, calls)
    fake_workers(monkeypatch, [])
    pipeline = Pipeline(ctx)
    pipeline.pause("b", "captacao")
    await pipeline.start()
    try:
        assert await until(lambda: calls.count("teste") >= 3)
        assert "b" not in calls
        pipeline.resume("b", "captacao")
        assert await until(lambda: "b" in calls)  # no giro seguinte do laço do canal b
    finally:
        await pipeline.stop()


async def test_capture_now_ignores_pause_and_waits_for_the_running_cycle(ctx, monkeypatch):
    calls: list = []
    gate = asyncio.Event()
    active = fake_cycle(monkeypatch, calls, gate, result=3)
    fake_workers(monkeypatch, [])
    pipeline = Pipeline(ctx)
    await pipeline.start()  # o laço começa o primeiro ciclo e fica preso no gate
    try:
        assert await until(lambda: calls == ["teste"])
        pipeline.pause("teste", "captacao")
        now = asyncio.create_task(pipeline.capture_now("teste"))
        await asyncio.sleep(0.1)
        assert calls == ["teste"] and not now.done()  # o capture_cycle não é reentrante: espera o do laço
        gate.set()
        assert await asyncio.wait_for(now, 5) == 3
        assert calls == ["teste", "teste"] and active["peak"] == 1
    finally:
        await pipeline.stop()


async def test_capture_now_unknown_channel_raises_key_error(ctx):
    with pytest.raises(KeyError):
        await Pipeline(ctx).capture_now("nao_existe")


async def test_capture_uses_key_saved_while_running(ctx, monkeypatch):
    seen: list = []

    async def capture_cycle(c, channel, **kwargs):
        seen.append(dict(c.keys))
        return 0

    monkeypatch.setattr(capture_stage, "capture_cycle", capture_cycle)
    pipeline = Pipeline(ctx)
    save_key("pexels", "chave-nova")  # `canaldark auth pexels` com a plataforma já rodando
    assert await pipeline.capture_now("teste") == 0
    assert seen == [{"pexels": "chave-nova"}]


# ---- chaves e contexto ------------------------------------------------------------------------


def test_load_keys_env_wins_over_keyring(vault, monkeypatch):
    save_key("pexels", "do-chaveiro")
    save_key("pixabay", "pix")
    assert vault[("canaldark", "pexels:chave")] == "do-chaveiro"  # a chave pura, como na variável de ambiente
    monkeypatch.setenv("PEXELS_API_KEY", "do-ambiente")
    assert load_keys() == {"pexels": "do-ambiente", "pixabay": "pix"}


def test_load_keys_without_keyring_backend():
    keyring.set_keyring(BrokenKeyring())
    assert load_keys() == {}


async def test_build_ctx_reads_configs_and_opens_db(tmp_path, monkeypatch):
    root = make_root(tmp_path, channels=("teste", "outro"), platform="pacote: 2\ntendencias_geo: PT\n")
    monkeypatch.setenv("PIXABAY_API_KEY", "pix")
    ctx = await build_ctx(root, dry_run=True)
    try:
        assert set(ctx.cfgs) == {"teste", "outro"} and (ctx.plat.pacote, ctx.plat.tendencias_geo) == (2, "PT")
        assert ctx.root == root and ctx.dry_run and ctx.keys == {"pixabay": "pix"}
        assert len(ctx.styles) == 7 and set(ctx.memes) == {"shrek", "dicaprio"}
        assert isinstance(ctx.drive, PastaDrive) and ctx.drive.root == root / "dados" / "drive" / "CanalDark"
        assert (root / "dados" / "plataforma.db").is_file()
        assert isinstance(ctx.get_uploader("youtube", "teste"), DryRunUploader)
        assert await insert_video(ctx.db, "teste", "https://youtu.be/a", "A") is not None
    finally:
        await ctx.db.close()


async def test_a_commit_in_the_middle_of_a_claim_does_not_fail(tmp_path):
    """O db.claim deixa o UPDATE ... RETURNING aberto entre dois passos do aiosqlite; o commit de outra corrotina
    nesse meio (um log, a transição de outro trabalhador) não pode estourar com "SQL statements in progress"."""
    root = make_root(tmp_path)
    ctx = await build_ctx(root, dry_run=True)
    try:
        vid = await insert_video(ctx.db, "teste", "https://youtu.be/c", "C", estado=State.pronto)
        log = asyncio.create_task(ctx.bus.log("sistema", "no meio da pega"))  # o commit cai entre os passos do claim
        claimed = asyncio.create_task(claim(ctx.db, State.pronto, State.editando))
        await asyncio.gather(log, claimed)
        assert claimed.result().id == vid
    finally:
        await ctx.db.close()
    con = sqlite3.connect(root / "dados" / "plataforma.db")  # e os dois ficaram gravados
    try:
        assert con.execute("SELECT estado FROM videos").fetchall() == [("editando",)]
        assert con.execute("SELECT COUNT(*) FROM eventos WHERE tipo = 'log'").fetchone() == (1,)
    finally:
        con.close()


@pytest.mark.parametrize("file,text,match", [
    ("canais/teste.yaml", "id: teste\nnome: x\n", "teste.yaml"),
    ("plataforma.yaml", "drive: {tipo: rclone, remote: gdrive}\n", "remote do rclone"),
])
async def test_build_ctx_config_errors_raise_value_error_before_opening_db(tmp_path, file, text, match):
    root = make_root(tmp_path)
    (root / file).write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        await build_ctx(root, dry_run=False)
    assert not (root / "dados" / "plataforma.db").exists()
