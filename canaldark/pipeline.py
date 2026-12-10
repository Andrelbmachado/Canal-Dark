"""Liga as 3 etapas: monta o Ctx, devolve à fila o que ficou pela metade, roda os laços de captação, o gerente de
pacotes e os trabalhadores, com pausa por canal e por etapa."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

import keyring

from canaldark import pack
from canaldark.capture import stage as capture_stage
from canaldark.config import load_channels, load_memes, load_platform, load_styles
from canaldark.context import Ctx
from canaldark.db import open_db, recover
from canaldark.drive import make_drive
from canaldark.edit import stage as edit_stage
from canaldark.events import EventBus
from canaldark.publish import stage as publish_stage
from canaldark.publish.base import SERVICE
from canaldark.rules import SP

STAGES = ("captacao", "edicao", "publicacao")
STAGE_LABEL = {"captacao": "captação", "edicao": "edição", "publicacao": "publicação"}
PAUSES_FILE = "pausas.json"  # em dados/: as pausas valem também depois de a plataforma reiniciar
CONCURRENCY = {"download": 2, "drive_upload": 1, "pack_download": 1, "edit": 1, "publish": 1, "archive": 1}
LABELS = {"download": "download", "drive_upload": "envio ao Drive", "pack_download": "descida do Drive",
          "edit": "edição", "publish": "publicação", "archive": "arquivamento"}
KEY_ENV = {"pexels": "PEXELS_API_KEY", "pixabay": "PIXABAY_API_KEY"}
PACK_EVERY = 15  # segundos entre duas olhadas do gerente de pacotes
MINUTE = 60  # o laço de captação de um canal espera intervalo_captacao_min destes
STOP_TIMEOUT = 5  # stop() espera isso para os trabalhadores largarem o vídeo atual; depois cancela
RESTART_DELAY = 5  # espera antes de religar um trabalhador que caiu por um erro inesperado


def _workers() -> dict[str, Callable[[Ctx], Awaitable[None]]]:
    """Tipo de trabalhador → função da etapa (lida dos módulos a cada start)."""
    return {"download": capture_stage.download_worker, "drive_upload": capture_stage.drive_upload_worker,
            "pack_download": pack.pack_download_worker, "edit": edit_stage.edit_worker,
            "publish": publish_stage.publish_worker, "archive": publish_stage.archive_worker}


# ---- chaves do Pexels e do Pixabay ------------------------------------------------------


def _stored_key(service: str) -> str:
    try:
        return (keyring.get_password(SERVICE, f"{service}:chave") or "").strip()
    except Exception:  # sem chaveiro (Linux sem backend) ou chaveiro trancado: como se não houvesse chave
        return ""


def load_keys() -> dict[str, str]:
    """{"pexels": ..., "pixabay": ...} com as chaves que existem; a variável de ambiente ganha do chaveiro."""
    keys = {}
    for service, env in KEY_ENV.items():
        key = os.environ.get(env, "").strip() or _stored_key(service)
        if key:
            keys[service] = key
    return keys


def save_key(service: str, key: str) -> None:
    """Guarda a chave pura (o mesmo formato da variável de ambiente) em canaldark / "<serviço>:chave"."""
    keyring.set_password(SERVICE, f"{service}:chave", key)


# ---- contexto -------------------------------------------------------------------------------


async def build_ctx(root: Path, *, dry_run: bool) -> Ctx:
    """Lê plataforma.yaml, canais/, estilos/ e memes/, monta o Drive e abre dados/plataforma.db.

    Config ou Drive inválidos viram ValueError (com o nome do arquivo) antes de o banco ser aberto."""
    root = Path(root).expanduser().resolve()
    plat = load_platform(root / "plataforma.yaml")
    cfgs = load_channels(root / "canais")
    styles, memes = load_styles(root / "estilos"), load_memes(root / "memes")
    drive = make_drive(plat.drive, root)
    keys = load_keys()
    (root / "dados").mkdir(parents=True, exist_ok=True)
    db = await open_db(root / "dados" / "plataforma.db")
    ctx = Ctx(db=db, bus=EventBus(db), cfgs=cfgs, plat=plat, drive=drive, root=root, styles=styles, memes=memes,
              dry_run=dry_run, keys=keys)
    ctx.get_uploader = publish_stage.real_uploaders(ctx)
    return ctx


# ---- pausas gravadas --------------------------------------------------------------------------

PauseKey = tuple[str | None, str | None]


def describe_pause(channel: str | None, stage: str | None, until: datetime | None = None) -> str:
    """A pausa como o painel e o log a escrevem: "a publicação de jogos até 12/12 18:30"."""
    if channel and stage:
        what = f"a {STAGE_LABEL[stage]} de {channel}"
    elif channel:
        what = f"o canal {channel}"
    elif stage:
        what = f"a {STAGE_LABEL[stage]} em todos os canais"
    else:
        what = "tudo"
    return what + (f" até {until.astimezone(SP):%d/%m %H:%M}" if until else "")


def _pause_entry(item, channels) -> tuple[PauseKey, datetime | None] | None:
    """Uma linha de dados/pausas.json; ValueError quando ela não faz sentido."""
    if not isinstance(item, dict):
        raise ValueError(item)
    channel, stage, until = item.get("canal"), item.get("etapa"), item.get("ate")
    if not (channel is None or isinstance(channel, str)) or not (stage is None or stage in STAGES):
        raise ValueError(item)
    if channel is not None and channel not in channels:
        return None  # o canal saiu de canais/: a pausa sai junto
    if until is not None:
        until = datetime.fromisoformat(until)  # ValueError/TypeError para uma data estranha
        if until.tzinfo is None:
            raise ValueError(item)
        until = until.astimezone(SP)
    return (channel, stage), until


# ---- pipeline -------------------------------------------------------------------------------


class Pipeline:
    def __init__(self, ctx: Ctx, *, pack_every: float = PACK_EVERY):
        self.ctx = ctx
        self.pack_every = pack_every
        # (canal ou None = todos, etapa ou None = todas) → até quando (com fuso), ou None = até retomar.
        # Gravadas em dados/pausas.json: um reinício (launchd, kickstart -k, o Mac religando) não as tira.
        self.paused: dict[PauseKey, datetime | None] = {}
        self._loaded: list[PauseKey] = []  # as pausas que vieram do arquivo, para o log do start()
        self._load_problem: str | None = None  # o arquivo não pôde ser lido (o start() avisa no log)
        self._save_problem: str | None = None  # a última gravação falhou (o pause() e o resume() devolvem isso)
        self._load_pauses()
        self._tasks: list[asyncio.Task] = []
        self._jobs: set[asyncio.Task] = set()  # os "Publicar agora" em andamento: o stop() espera por eles também
        self._capture_locks: dict[str, asyncio.Lock] = {}
        ctx.active = self.active

    # ---- pausa ----------------------------------------------------------------------------

    @property
    def _pauses_file(self) -> Path:
        return self.ctx.data / PAUSES_FILE

    def _load_pauses(self) -> None:
        """Lê dados/pausas.json; deixa de fora as pausas que venceram com a plataforma desligada."""
        try:
            items = json.loads(self._pauses_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            self._load_problem = f"não consegui ler dados/{PAUSES_FILE} ({e}); a plataforma começa sem pausas"
            return
        if not isinstance(items, list):
            self._load_problem = f"dados/{PAUSES_FILE} não tem uma lista de pausas; a plataforma começa sem pausas"
            return
        now, odd = datetime.now(SP), 0
        for item in items:
            try:
                entry = _pause_entry(item, self.ctx.cfgs)
            except (ValueError, TypeError):
                odd += 1
                continue
            if entry is not None and (entry[1] is None or entry[1] > now):
                self.paused[entry[0]] = entry[1]
        self._loaded = list(self.paused)
        if odd:
            self._load_problem = f"ignorei {odd} pausa(s) que não entendi em dados/{PAUSES_FILE}"

    def _save_pauses(self) -> None:
        """Grava as pausas num arquivo temporário e troca de uma vez (os.replace): nunca fica um arquivo pela metade.

        Sem conseguir gravar, a pausa vale assim mesmo, até a plataforma reiniciar."""
        items = [{"canal": channel, "etapa": stage, "ate": until.isoformat() if until else None}
                 for (channel, stage), until in self.paused.items()]
        path = self._pauses_file
        tmp = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            self._save_problem = f"não consegui gravar dados/{PAUSES_FILE} ({e}): as pausas valem até a plataforma " \
                                 "reiniciar"
        else:
            self._save_problem = None

    @staticmethod
    def _check_stage(stage: str | None) -> None:
        if stage is not None and stage not in STAGES:
            raise ValueError(f"etapa desconhecida: {stage!r} (use captacao, edicao ou publicacao)")

    def pause(self, channel: str | None = None, stage: str | None = None, until: datetime | None = None) -> str | None:
        """Pausa o canal (None = todos) na etapa (None = todas); `until` sem fuso é horário de São Paulo.

        Devolve None, ou o aviso (em português) quando a pausa não pôde ser gravada para depois de um reinício."""
        self._check_stage(stage)
        if until is not None and until.tzinfo is None:
            until = until.replace(tzinfo=SP)
        self.paused[(channel, stage)] = until
        self._save_pauses()
        return self._save_problem

    def resume(self, channel: str | None = None, stage: str | None = None) -> str | None:
        """Sem argumentos tira todas as pausas; com eles, só a pausa exata (canal, etapa). Devolve o que o pause()."""
        self._check_stage(stage)
        if channel is None and stage is None:
            self.paused.clear()
        else:
            self.paused.pop((channel, stage), None)
        self._save_pauses()
        return self._save_problem

    def _drop_expired(self) -> None:
        now = datetime.now(SP)
        expired = [key for key, until in self.paused.items() if until is not None and until <= now]
        for key in expired:
            del self.paused[key]
        if expired:
            self._save_pauses()

    def is_paused(self, channel: str, stage: str) -> bool:
        self._drop_expired()
        return any(c in (None, channel) and s in (None, stage) for c, s in self.paused)

    def active(self, stage: str) -> list[str]:
        """Os canais que a etapa pode trabalhar agora: é o ctx.channels_for dos trabalhadores."""
        return [channel for channel in self.ctx.cfgs if not self.is_paused(channel, stage)]

    # ---- captação -------------------------------------------------------------------------

    async def _capture(self, channel: str) -> int:
        lock = self._capture_locks.setdefault(channel, asyncio.Lock())
        async with lock:  # o capture_cycle não é reentrante: o laço e o "Buscar agora" se revezam
            self.ctx.keys = await asyncio.to_thread(load_keys)  # uma chave guardada com a plataforma ligada já vale
            return await capture_stage.capture_cycle(self.ctx, channel)

    async def capture_now(self, channel: str) -> int:
        """O "Buscar agora": ignora as pausas; devolve quantos vídeos novos entraram. Canal desconhecido: KeyError."""
        if channel not in self.ctx.cfgs:
            raise KeyError(channel)
        await self._log("captacao", f"[{channel}] buscando agora")
        return await self._capture(channel)

    # ---- publicação -----------------------------------------------------------------------

    async def publish_now(self, video_id: int):
        """O "Publicar agora": roda fora da requisição, como um trabalho que o stop() espera. Ao desligar, o uvicorn
        cancela a requisição e o banco fecha logo depois; um envio cortado assim poderia postar o vídeo sem ninguém
        gravar, e a volta postaria de novo. Devolve o estado final (o mesmo do publish_stage.publish_now)."""
        job = asyncio.create_task(publish_stage.publish_now(self.ctx, video_id), name=f"canaldark: publicar {video_id}")
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)
        return await asyncio.shield(job)

    async def _capture_loop(self, channel: str) -> None:
        """Capta ao ligar e depois a cada intervalo_captacao_min; pula a vez se a captação do canal está pausada."""
        while not self.ctx.stop.is_set():
            if not self.is_paused(channel, "captacao"):
                try:
                    await self._capture(channel)
                except Exception as e:  # o laço do canal nunca morre por causa de um ciclo
                    await self._log("captacao", f"[{channel}] erro na captação: {e}", "erro")
            cfg = self.ctx.cfgs.get(channel)
            await self._wait(max(1, cfg.intervalo_captacao_min if cfg else 30) * MINUTE)

    # ---- ciclo de vida --------------------------------------------------------------------

    async def start(self, capture: bool = True) -> None:
        """Devolve à fila o que a última execução deixou pela metade e liga os laços e os trabalhadores."""
        if self._tasks:
            raise RuntimeError("a plataforma já está rodando")
        recovered = await recover(self.ctx.db)  # antes dos trabalhadores, para nenhum pegar um vídeo no meio da volta
        if recovered:
            await self._log("sistema", f"{recovered} vídeo(s) voltaram para a fila depois de uma parada")
        await self._log_kept_pauses()
        self.ctx.stop.clear()
        if capture:
            for channel in self.ctx.cfgs:
                self._spawn(f"captação ({channel})", lambda channel=channel: self._capture_loop(channel))
        self._spawn("pacotes", lambda: pack.pack_manager(self.ctx, every=self.pack_every))
        for kind, work in _workers().items():
            for _ in range(CONCURRENCY[kind]):
                self._spawn(LABELS[kind], lambda work=work: work(self.ctx))
        mode = " (ensaio: nada é publicado de verdade)" if self.ctx.dry_run else ""
        await self._log("sistema", f"plataforma iniciada com {len(self.ctx.cfgs)} canal(is){mode}")

    async def stop(self) -> None:
        """Pede para tudo parar; quem continuar no meio de um vídeo depois de STOP_TIMEOUT é cancelado (o FFmpeg e o
        rclone morrem junto, e na próxima vez o recover devolve o vídeo à fila).

        Um envio a uma rede não é cortado no meio: cancelada, a publicação ainda espera até UPLOAD_GRACE o envio
        terminar e ser gravado (veja publish_stage._shielded), e o gather abaixo espera por ela."""
        self.ctx.stop.set()
        tasks, self._tasks = self._tasks, []
        started = bool(tasks)
        tasks += list(self._jobs)
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=STOP_TIMEOUT)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if started:
            await self._log("sistema", "plataforma parada")

    async def _log_kept_pauses(self) -> None:
        """Diz, uma vez, quais pausas vieram de dados/pausas.json (e se o arquivo não pôde ser lido)."""
        if self._load_problem:
            await self._log("sistema", self._load_problem, "aviso")
        self._drop_expired()
        kept = [key for key in self._loaded if key in self.paused]
        self._loaded, self._load_problem = [], None
        if kept:
            what = "; ".join(describe_pause(c, s, self.paused[(c, s)]) for c, s in kept)
            await self._log("sistema", f"{len(kept)} pausa(s) mantida(s) da última vez: {what}")

    def _spawn(self, label: str, work: Callable[[], Awaitable[None]]) -> None:
        self._tasks.append(asyncio.create_task(self._keep_running(label, work), name=f"canaldark: {label}"))

    async def _keep_running(self, label: str, work: Callable[[], Awaitable[None]]) -> None:
        """Roda o trabalhador até o ctx.stop; se ele cair por um erro inesperado, registra e religa."""
        while not self.ctx.stop.is_set():
            try:
                await work()
            except Exception as e:
                await self._log("sistema", f"o trabalhador de {label} parou por um erro inesperado "
                                           f"({type(e).__name__}: {e}); religando", "erro")
            if not self.ctx.stop.is_set():
                await self._wait(RESTART_DELAY)

    async def _wait(self, seconds: float) -> None:
        """Espera `seconds`, mas volta na hora se a plataforma for parada."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.ctx.stop.wait(), seconds)

    async def _log(self, stage: str, msg: str, level: str = "info") -> None:
        with contextlib.suppress(Exception):
            await self.ctx.bus.log(stage, msg, level)
