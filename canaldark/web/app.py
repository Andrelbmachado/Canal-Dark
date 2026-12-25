"""Local web panel: REST API, realtime WebSocket and the static page with the three tabs."""
import asyncio
import json
import shutil
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from canaldark.capture.stage import stock_count
from canaldark.capture.trends import cached_terms
from canaldark.config import replace_sources
from canaldark.context import Ctx
from canaldark.db import TAB_OF_QUEUE, TAB_STATES, WORKING, InvalidTransition, get_video, transition, update_fields
from canaldark.drive import CAPTADOS, pasta
from canaldark.edit.layout import FONT
from canaldark.edit.styles import available_styles
from canaldark.models import PLATFORMS, ChannelConfig, Destination, SourceSpec, State, Tone, VideoRow
from canaldark.pipeline import describe_pause
from canaldark.publish import stage as publish_stage
from canaldark.publish.base import account_status, reconnect_command
from canaldark.publish.schedule import queue_times
from canaldark.rules import SP

STATIC = Path(__file__).parent / "static"
TABS = ("captacao", "edicao", "publicacao")
Tab = Literal["captacao", "edicao", "publicacao"]
NO_CACHE = {"Cache-Control": "no-cache"}  # on the Mac the browser kept serving stale panel files
DRIVE_TIMEOUT = 2.0  # /api/state never waits longer than this for the Drive usage
DRIVE_CACHE_SECONDS = 60.0
MAX_HEADLINE = 120

S = State
QUEUES = (S.descoberto, S.baixado, S.separado, S.pronto)
EDITED = (S.revisar, S.editado, S.publicando, S.publicado, S.arquivando, S.arquivado)  # the final on disk is current
LOCKED = (*WORKING, S.publicado, S.arquivado, S.descartado)  # style and text can no longer change
SENT = (S.publicando, S.publicado, S.arquivando, S.arquivado, S.descartado)  # destinations can no longer change
REDO_FROM = (S.editado, S.revisar)
RETRY_LABEL = {S.descoberto: "o download", S.baixado: "o envio ao Drive", S.separado: "a descida do Drive",
               S.pronto: "a edição", S.editado: "a publicação", S.publicado: "o arquivamento"}
URL_SOURCES = ("youtube_canal", "tiktok_perfil", "instagram_perfil")
HTTP_PT = {"Not Found": "não encontrado", "Method Not Allowed": "método não permitido",
           "Internal Server Error": "erro interno"}


def _now() -> datetime:
    return datetime.now(SP)


# ---- cards ------------------------------------------------------------------------


def card_status(row: VideoRow, tab: str) -> str:
    if row.estado in (S.erro, S.revisar):
        return row.estado.value
    if row.estado in WORKING:
        return "andamento"
    if row.estado == S.editado:  # done for the Edição tab, waiting for its slot in the Publicação tab
        return "fila" if tab == "publicacao" else "ok"
    return "fila" if row.estado in QUEUES else "ok"


def _progress(row: VideoRow, status: str) -> float:
    if status == "andamento":
        return row.etapa_progresso
    return 100 if status in ("ok", "revisar") else 0


def _final_thumb(ctx: Ctx, video_id: int) -> Path:
    return ctx.data / "capas" / f"{video_id}-final.jpg"


def _file_url(video_id: int, name: str, path: str | Path | None) -> str | None:
    """`/media/<id>/<name>` while the file exists; the mtime in the query makes a re-render a new URL."""
    if not path:
        return None
    try:
        stamp = Path(path).stat().st_mtime_ns
    except OSError:
        return None
    return f"/media/{video_id}/{name}?v={stamp}"


def _media(ctx: Ctx, row: VideoRow) -> dict:
    # After "Refazer" the old final stays on disk until the new render: the preview goes back to the montage.
    ready = row.estado in EDITED or (row.estado == S.erro and row.fila_erro in (S.editado, S.publicado))
    capa = _file_url(row.id, "final.jpg", _final_thumb(ctx, row.id)) if ready else None
    return {"capa": capa or _file_url(row.id, "origem.jpg", row.caminho_capa),
            "video": _file_url(row.id, "final.mp4", row.caminho_final) if ready else None,
            "local": _file_url(row.id, "local.mp4", row.caminho_local)}


def _destinations(row: VideoRow, cfg: ChannelConfig | None) -> list[dict]:
    if cfg is None:
        return []
    try:
        return [d.model_dump() for d in publish_stage.destinations(row, cfg)]
    except ValueError:  # malformed JSON: the publish stage sends the video to erro with the reason
        return []


def _with_caption(pub: dict, row: VideoRow, cfg: ChannelConfig | None) -> dict:
    """A TikTok draft is posted from the phone: the card carries the caption and credits to paste there."""
    if pub["plataforma"] == "tiktok" and pub["status"] == "rascunho" and cfg is not None:
        return {**pub, "legenda": publish_stage.caption(row, cfg)}
    return pub


def card(ctx: Ctx, row: VideoRow, tab: str, pubs: list[dict], turn: datetime | str | None = None,
         place: int | None = None) -> dict:
    """`turn` is when the edited video goes out, or why it waits; `place` its position in the Publicação queue."""
    status = card_status(row, tab)
    cfg = ctx.cfgs.get(row.canal)
    return {
        "id": row.id, "canal": row.canal, "titulo": row.titulo_origem, "manchete": row.manchete,
        "autor": row.autor, "fonte": row.fonte, "autorizada": row.fonte_autorizada, "tom": row.tom,
        "url_origem": row.url_origem, "duracao": row.duracao,
        "estado": row.estado.value, "status": status, "progresso": _progress(row, status),
        "erro": row.erro if row.estado == S.erro else None,
        "fila_erro": row.fila_erro.value if row.fila_erro else None, "nota": row.nota,
        "estilo": row.estilo, "pacote": row.pacote,
        "destinos": _destinations(row, cfg),
        "publicacoes": [_with_caption(p, row, cfg) for p in pubs],
        "proximo_horario": turn.isoformat() if isinstance(turn, datetime) else None,
        "espera": turn if isinstance(turn, str) else None,
        "fila": place,
        **_media(ctx, row),
    }


async def _publications(ctx: Ctx, video_ids: list[int]) -> dict[int, list[dict]]:
    if not video_ids:
        return {}
    marks = ", ".join("?" * len(video_ids))
    async with ctx.db.execute(f"SELECT video_id, plataforma, conta, status, url, motivo, publicado_em "
                              f"FROM publicacoes WHERE video_id IN ({marks}) ORDER BY id", video_ids) as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    out: dict[int, list[dict]] = {}
    for r in rows:
        out.setdefault(r.pop("video_id"), []).append(r)
    return out


async def _turns(ctx: Ctx, channels: list[str], is_paused: Callable[[str, str], bool]) -> dict[int, tuple]:
    """Video id → (its turn from queue_times, its position in the queue of `channels` merged by time; the videos
    that wait for a reason come after, channel by channel, in the worker's order)."""
    now, order = _now(), list(ctx.cfgs)
    keyed = {}
    for rank, channel in enumerate(sorted(channels, key=order.index)):
        for pos, (vid, turn) in enumerate((await queue_times(ctx, channel, now, is_paused)).items()):
            keyed[vid] = turn, ((0, turn, rank, pos) if isinstance(turn, datetime) else (1, rank, pos))
    ranked = sorted(keyed, key=lambda vid: keyed[vid][1])
    return {vid: (keyed[vid][0], place) for place, vid in enumerate(ranked)}


async def cards(ctx: Ctx, rows: list[VideoRow], tab: str, is_paused: Callable[[str, str], bool]) -> list[dict]:
    """The cards of `rows`, in their order; in the Publicação tab an edited video also gets its turn in the queue."""
    pubs = await _publications(ctx, [r.id for r in rows])
    turns: dict[int, tuple] = {}
    if tab == "publicacao":
        channels = {r.canal for r in rows if r.estado == S.editado and r.canal in ctx.cfgs}
        turns = await _turns(ctx, list(channels), is_paused)
    return [card(ctx, row, tab, pubs.get(row.id, []), *turns.get(row.id, ())) for row in rows]


def _stage_of(row: VideoRow) -> str:
    if row.estado == S.erro:
        return TAB_OF_QUEUE.get(row.fila_erro, "sistema")
    return next((tab for tab in TABS if row.estado in TAB_STATES[tab]), "sistema")


# ---- /api/state ---------------------------------------------------------------------


class _DriveUsage:
    """Drive usage for /api/state: waits at most DRIVE_TIMEOUT and keeps a reading for DRIVE_CACHE_SECONDS.

    `rclone about` takes 1-2 s and retries for half a minute when it fails, so the reading runs in a task that
    outlives a request that timed out: the next request gets its result instead of starting over."""

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.value: dict | None = None
        self.read_at: float | None = None
        self.task: asyncio.Task | None = None

    async def get(self) -> dict | None:
        if self.read_at is not None and time.monotonic() - self.read_at < DRIVE_CACHE_SECONDS:
            return self.value
        if self.task is None:
            self.task = asyncio.create_task(self._read())
        try:
            await asyncio.wait_for(asyncio.shield(self.task), DRIVE_TIMEOUT)
        except TimeoutError:
            return None
        return self.value

    async def _read(self) -> None:
        try:
            usage = await self.ctx.drive.uso()
            value = None if usage is None else {"usado": usage.usado, "total": usage.total, "fracao": usage.fracao}
        except Exception:  # rclone missing, offline or a bad answer: the meter just shows nothing
            value = None
        self.value, self.read_at, self.task = value, time.monotonic(), None

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task


async def _packs(ctx: Ctx) -> dict[str, dict | None]:
    """Channel → its current pack ("Pacote N · X de total editados"), or None before the first pack."""
    edited = [s.value for s in EDITED]
    marks = ", ".join("?" * len(edited))
    out: dict[str, dict | None] = {}
    for channel in ctx.cfgs:
        async with ctx.db.execute("SELECT MAX(pacote) FROM videos WHERE canal = ?", (channel,)) as cur:
            (number,) = await cur.fetchone()
        if number is None:
            out[channel] = None
            continue
        async with ctx.db.execute(
                f"SELECT SUM(estado != 'descartado'), SUM(estado IN ({marks}) OR (estado = 'erro' AND fila_erro IN "
                f"('editado', 'publicado'))) FROM videos WHERE canal = ? AND pacote = ?",
                (*edited, channel, number)) as cur:
            total, done = await cur.fetchone()
        out[channel] = {"numero": number, "feitos": done or 0, "total": total or 0}
    return out


# ---- request bodies --------------------------------------------------------------------


class StyleBody(BaseModel):
    estilo: str


class TextBody(BaseModel):
    manchete: str


class DestinationsBody(BaseModel):
    destinos: list[Destination]


class NewSource(SourceSpec):
    channel: str


class SourcePatch(BaseModel):
    channel: str
    index: int
    tom: Tone | None = None
    autorizado: bool | None = None
    mover_para: str | None = None


class PauseBody(BaseModel):
    channel: str | None = None
    stage: Tab | None = None
    until: datetime | None = None


def _validation_message(errors: list[dict]) -> str:
    """The first validation error, in Portuguese (pydantic writes them in English)."""
    if not errors:
        return "pedido inválido"
    err = errors[0]
    where = ".".join(str(p) for p in err.get("loc", ()) if p not in ("body", "query", "path"))
    kind, info = err.get("type", ""), err.get("ctx") or {}
    if kind == "missing":
        msg = "campo obrigatório"
    elif kind == "extra_forbidden":  # the source models refuse unknown keys, like the YAML they are written to
        msg = "campo desconhecido"
    elif kind == "value_error" and "error" in info:  # our own validators already speak Portuguese
        msg = str(info["error"])
    elif kind == "literal_error":
        msg = f"valor inválido; use {info.get('expected', '')}".replace(" or ", " ou ")
    elif kind in ("greater_than_equal", "greater_than"):
        msg = f"precisa ser no mínimo {info.get('ge', info.get('gt'))}"
    elif kind in ("less_than_equal", "less_than"):
        msg = f"precisa ser no máximo {info.get('le', info.get('lt'))}"
    elif kind.startswith("int"):
        msg = "precisa ser um número inteiro"
    elif kind.startswith("bool"):
        msg = "precisa ser verdadeiro ou falso"
    elif kind.startswith(("datetime", "date", "time")):
        msg = "data e hora inválidas"
    elif kind.startswith("string"):
        msg = "precisa ser texto"
    elif kind == "list_type":
        msg = "precisa ser uma lista"
    elif kind in ("dict_type", "model_type", "model_attributes_type"):
        msg = "precisa ser um objeto"
    elif kind == "json_invalid":
        msg = "JSON inválido"
    else:
        msg = "valor inválido"
    return f"{where}: {msg}" if where else msg


def _source_dict(index: int, spec: SourceSpec) -> dict:
    return {"index": index, "tipo": spec.tipo, "url": spec.url, "busca": spec.busca, "tom": spec.tom,
            "autorizado": spec.autorizado, "so_creative_commons": spec.so_creative_commons, "rotulo": spec.rotulo()}


def _source_key(spec: SourceSpec) -> tuple[str, str]:
    return spec.tipo, (spec.url or spec.busca or "").strip().rstrip("/").lower()


def _clean_source(body: NewSource) -> SourceSpec:
    """Keeps only the field the source type reads, trimmed; a profile or channel needs the full link."""
    data = body.model_dump(exclude={"channel"})
    if body.tipo in URL_SOURCES:
        url = (body.url or "").strip()
        if not url.startswith(("https://", "http://")):
            raise HTTPException(422, "cole o link completo da fonte, começando com https://")
        data.update(url=url, busca=None)
    else:
        data.update(busca=(body.busca or "").strip(), url=None)
    return SourceSpec(**data)


# ---- local-only guard ---------------------------------------------------------------------


class LocalOnly:
    """Rejects requests from other websites (Origin) and DNS rebinding (Host): the panel is for this machine."""

    def __init__(self, app, port: int):
        self.app = app
        self.hosts = {f"{h}:{port}" for h in ("localhost", "127.0.0.1", "[::1]")} | {"localhost", "127.0.0.1"}
        self.origins = {f"http://{h}" for h in self.hosts}

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            origin = headers.get("origin")
            if headers.get("host") not in self.hosts or (origin is not None and origin not in self.origins):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body",
                            "body": json.dumps({"detail": "acesso permitido só pelo painel local"},
                                               ensure_ascii=False).encode()})
                return
        await self.app(scope, receive, send)


class _NoCacheStatic(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


# ---- the app ----------------------------------------------------------------------------------


def create_app(pipeline, port: int = 8001) -> FastAPI:
    """The panel for `pipeline` (pause, resume, is_paused, capture_now and its `ctx`), served on `port`."""
    ctx: Ctx = pipeline.ctx
    usage = _DriveUsage(ctx)

    @asynccontextmanager
    async def lifespan(app):
        yield
        await usage.close()

    app = FastAPI(title="Canal Dark", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.pipeline = pipeline

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc: StarletteHTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else "erro"
        return JSONResponse({"detail": HTTP_PT.get(detail, detail)}, status_code=exc.status_code,
                            headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc: RequestValidationError):
        return JSONResponse({"detail": _validation_message(list(exc.errors()))}, status_code=422)

    @app.exception_handler(Exception)
    async def crashed(request, exc: Exception):  # the server still logs the traceback
        return JSONResponse({"detail": f"erro interno: {exc}"}, status_code=500)

    async def must_get(video_id: int) -> VideoRow:
        row = await get_video(ctx.db, video_id)
        if row is None:
            raise HTTPException(404, "vídeo não encontrado")
        return row

    def must_channel(channel: str) -> ChannelConfig:
        cfg = ctx.cfgs.get(channel)
        if cfg is None:
            raise HTTPException(404, "canal não encontrado")
        return cfg

    async def changed(row: VideoRow, estado: State, stage: str, msg: str, level: str = "info") -> dict:
        await ctx.bus.publish("video.estado", {"id": row.id, "estado": estado.value})
        await ctx.bus.log(stage, f"[{row.canal}] {msg}", level, row.id)
        return {"ok": True, "estado": estado.value}

    async def moved(row: VideoRow, to: State, stage: str, msg: str) -> dict:
        try:
            await transition(ctx.db, row.id, to)
        except InvalidTransition as e:  # it changed state meanwhile (a worker picked it up)
            raise HTTPException(409, str(e)) from None
        return await changed(row, to, stage, msg)

    async def redo(row: VideoRow, fields: dict, what: str) -> dict:
        """Saves a new style or text; an edited video (or one whose render failed) goes back to pronto."""
        if row.estado in LOCKED:
            raise HTTPException(409, f"não dá para trocar {what} de um vídeo em {row.estado.value}")
        await update_fields(ctx.db, row.id, **fields)
        if row.estado in REDO_FROM or (row.estado == S.erro and row.fila_erro == S.pronto):
            return await moved(row, S.pronto, "edicao", f"{what} trocado; o vídeo vai ser refeito")
        return await changed(row, row.estado, "edicao", f"{what} trocado")

    # ---- general state --------------------------------------------------------------------

    @app.get("/api/state")
    async def state():
        now = _now()
        pauses = [{"channel": c, "stage": s, "until": u.isoformat() if u else None}
                  for (c, s), u in list(pipeline.paused.items()) if u is None or u > now]
        stock = {channel: {"atual": await stock_count(ctx.db, channel), "max": cfg.estoque_max}
                 for channel, cfg in ctx.cfgs.items()}
        return {
            "canais": [{"id": channel, "nome": cfg.nome, "texto_base": cfg.texto_base}
                       for channel, cfg in ctx.cfgs.items()],
            "ensaio": ctx.dry_run,
            "pausas": pauses,
            "etapas_pausadas": {stage: [c for c in ctx.cfgs if pipeline.is_paused(c, stage)] for stage in TABS},
            "drive": {"tipo": ctx.plat.drive.tipo, "limite": ctx.plat.drive.limite_uso, "uso": await usage.get()},
            "tendencias": cached_terms(ctx.plat.tendencias_geo),
            "pacote_tamanho": ctx.plat.pacote,
            "pacotes": await _packs(ctx),
            "estoque": stock,
        }

    # ---- videos ------------------------------------------------------------------------------

    @app.get("/api/videos")
    async def videos(aba: Tab, channel: str | None = None, limit: int = Query(30, ge=1, le=100),
                     before_id: int | None = None):
        if channel is not None:
            must_channel(channel)
        states = [s.value for s in TAB_STATES[aba]]
        queues = [q.value for q, tab in TAB_OF_QUEUE.items() if tab == aba]
        where = (f"(estado IN ({', '.join('?' * len(states))}) OR "
                 f"(estado = 'erro' AND fila_erro IN ({', '.join('?' * len(queues))})))")
        params: list = [*states, *queues]
        if channel is not None:
            where += " AND canal = ?"
            params.append(channel)
        queue: list[VideoRow] = []
        if aba == "publicacao":  # the whole queue comes first, by publish time; the pages go through the rest by id
            where += " AND estado != ?"
            params.append(S.editado.value)
            if before_id is None:
                mine = [channel] if channel is not None else []
                async with ctx.db.execute(f"SELECT * FROM videos WHERE estado = ?{' AND canal = ?' if mine else ''}",
                                          (S.editado.value, *mine)) as cur:
                    queue = [VideoRow(**dict(r)) for r in await cur.fetchall()]
        if before_id is not None:
            where += " AND id < ?"
            params.append(before_id)
        async with ctx.db.execute(f"SELECT * FROM videos WHERE {where} ORDER BY id DESC LIMIT ?",
                                  (*params, limit)) as cur:
            rows = [VideoRow(**dict(r)) for r in await cur.fetchall()]
        listed = await cards(ctx, queue + rows, aba, pipeline.is_paused)
        first = sorted(listed[:len(queue)], key=lambda c: (c["fila"] is None, c["fila"] or 0, -c["id"]))
        return first + listed[len(queue):]

    @app.get("/api/videos/{video_id}")
    async def detail(video_id: int):
        row = await must_get(video_id)
        tab = "publicacao" if row.estado == S.editado else _stage_of(row)  # an edited video shows its turn
        (info,) = await cards(ctx, [row], tab, pipeline.is_paused)
        return {**row.model_dump(mode="json"), **info}

    @app.post("/api/videos/{video_id}/retry")
    async def retry(video_id: int):
        row = await must_get(video_id)
        if row.estado != S.erro or row.fila_erro is None:
            raise HTTPException(409, "só dá para tentar de novo um vídeo com erro")
        return await moved(row, row.fila_erro, TAB_OF_QUEUE.get(row.fila_erro, "sistema"),
                           f"tentando de novo {RETRY_LABEL.get(row.fila_erro, row.fila_erro.value)}")

    @app.post("/api/videos/{video_id}/approve")
    async def approve(video_id: int):
        row = await must_get(video_id)
        if row.estado != S.revisar:
            raise HTTPException(409, "só dá para aprovar um vídeo em revisar")
        return await moved(row, S.editado, "edicao", "aprovado; vai para a fila de publicação")

    async def drop_files(row: VideoRow) -> list[str]:
        """Deletes the video's local files, covers and Drive files; returns what could not be deleted."""
        problems = []
        local = Path(row.caminho_local) if row.caminho_local else None
        paths = [local, local.with_suffix(".info.json") if local else None,
                 Path(row.caminho_final) if row.caminho_final else None,
                 Path(row.caminho_capa) if row.caminho_capa else None, _final_thumb(ctx, row.id)]
        for path in filter(None, paths):
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                problems.append(f"{path.name}: {e}")
        shutil.rmtree(ctx.data / "editados" / str(row.id), ignore_errors=True)
        gone = set()
        for remoto in filter(None, (row.remoto_bruto, pasta(row.canal, CAPTADOS, f"{row.id}.info.json"))):
            try:
                await ctx.drive.apagar(remoto)
                gone.add(remoto)
            except Exception as e:
                problems.append(f"{remoto} no Drive: {e}")
        remote = {"remoto_bruto": None} if row.remoto_bruto in gone else {}
        await update_fields(ctx.db, row.id, caminho_local=None, caminho_final=None, caminho_capa=None, **remote)
        return problems

    @app.post("/api/videos/{video_id}/discard")
    async def discard(video_id: int):
        row = await must_get(video_id)
        try:
            await transition(ctx.db, row.id, S.descartado)
        except InvalidTransition:  # working states, publicado and arquivado keep everything
            current = await get_video(ctx.db, row.id) or row
            raise HTTPException(409, f"não dá para descartar um vídeo em {current.estado.value}") from None
        problems = await drop_files(row)
        result = await changed(row, S.descartado, _stage_of(row),
                               f"descartado: {row.titulo_origem or row.fonte or row.url_origem}")
        if problems:
            await ctx.bus.log(_stage_of(row), f"[{row.canal}] não consegui apagar: {'; '.join(problems)}", "aviso",
                              row.id)
        return {**result, "avisos": problems}

    @app.post("/api/videos/{video_id}/style")
    async def set_style(video_id: int, body: StyleBody):
        row = await must_get(video_id)
        reasons = available_styles(ctx.styles, ctx.memes, ctx.root / "memes")
        if body.estilo not in reasons:
            raise HTTPException(422, f"estilo desconhecido: {body.estilo}")
        if reasons[body.estilo]:
            raise HTTPException(422, f"o estilo {ctx.styles[body.estilo].rotulo} está indisponível: "
                                     f"{reasons[body.estilo]}")
        return await redo(row, {"estilo": body.estilo}, "o estilo")

    @app.post("/api/videos/{video_id}/text")
    async def set_text(video_id: int, body: TextBody):
        row = await must_get(video_id)
        text = " ".join(body.manchete.split())
        if not 1 <= len(text) <= MAX_HEADLINE:
            raise HTTPException(422, f"o texto precisa ter de 1 a {MAX_HEADLINE} caracteres")
        return await redo(row, {"manchete": text}, "o texto")

    @app.post("/api/videos/{video_id}/destinations")
    async def set_destinations(video_id: int, body: DestinationsBody):
        row = await must_get(video_id)
        chosen = [Destination(plataforma=d.plataforma, conta=d.conta.strip()) for d in body.destinos]
        if not chosen:  # publish_worker would never take it, and the video would hold the channel's pack in editado
            raise HTTPException(422, "escolha pelo menos uma rede ou descarte o vídeo")
        if any(not d.conta for d in chosen):
            raise HTTPException(422, "escolha uma conta para cada rede")
        networks = [d.plataforma for d in chosen]
        if len(set(networks)) != len(networks):
            raise HTTPException(422, "cada rede pode aparecer só uma vez")
        if row.estado in SENT:
            raise HTTPException(409, f"não dá para trocar os destinos de um vídeo em {row.estado.value}")
        await update_fields(ctx.db, row.id, destinos=json.dumps([d.model_dump() for d in chosen], ensure_ascii=False))
        where = ", ".join(f"{d.plataforma}:{d.conta}" for d in chosen)
        return await changed(row, row.estado, "publicacao", f"destinos trocados: {where}")

    @app.post("/api/videos/{video_id}/publish-now")
    async def publish_now(video_id: int):
        await must_get(video_id)
        try:  # through the pipeline: a stop waits for an upload under way instead of cutting it with the request
            estado = await pipeline.publish_now(video_id)
        except publish_stage.PublishBlocked as e:  # it could not start, or the video stays editado (what waits)
            raise HTTPException(409, str(e)) from None
        except publish_stage.PublishFailed as e:  # the video went to erro
            raise HTTPException(502, str(e)) from None
        return {"ok": True, "estado": estado.value}

    # ---- sources -----------------------------------------------------------------------------

    def save_sources(channel: str, fontes: list[SourceSpec]) -> ChannelConfig:
        try:
            cfg = replace_sources(ctx.root / "canais" / f"{channel}.yaml", fontes)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        except OSError as e:
            raise HTTPException(500, f"não consegui gravar canais/{channel}.yaml: {e}") from None
        ctx.cfgs[channel] = cfg
        return cfg

    def listed(cfg: ChannelConfig) -> list[dict]:
        return [_source_dict(i, spec) for i, spec in enumerate(cfg.fontes)]

    def source_at(cfg: ChannelConfig, index: int) -> SourceSpec:
        if not 0 <= index < len(cfg.fontes):
            raise HTTPException(404, "fonte não encontrada")
        return cfg.fontes[index]

    @app.get("/api/sources")
    async def sources(channel: str):
        return listed(must_channel(channel))

    @app.post("/api/sources")
    async def add_source(body: NewSource):
        cfg = must_channel(body.channel)
        spec = _clean_source(body)
        if any(_source_key(spec) == _source_key(f) for f in cfg.fontes):
            raise HTTPException(422, "essa fonte já está no canal")
        cfg = save_sources(body.channel, [*cfg.fontes, spec])
        await ctx.bus.log("captacao", f"[{body.channel}] fonte adicionada: {spec.rotulo()}")
        return listed(cfg)

    @app.patch("/api/sources")
    async def change_source(body: SourcePatch):
        cfg = must_channel(body.channel)
        spec = source_at(cfg, body.index)
        updates = {k: v for k, v in (("tom", body.tom), ("autorizado", body.autorizado)) if v is not None}
        if not updates and body.mover_para is None:
            raise HTTPException(422, "nada para mudar: mande tom, autorizado ou mover_para")
        spec = spec.model_copy(update=updates)
        rest = [f for i, f in enumerate(cfg.fontes) if i != body.index]
        if body.mover_para is None:
            save_sources(body.channel, [*rest[:body.index], spec, *rest[body.index:]])
            await ctx.bus.log("captacao", f"[{body.channel}] fonte alterada: {spec.rotulo()}")
            return listed(ctx.cfgs[body.channel])
        if body.mover_para == body.channel:
            raise HTTPException(422, "a fonte já está nesse canal")
        target = must_channel(body.mover_para)
        target_file = ctx.root / "canais" / f"{body.mover_para}.yaml"
        target_text = target_file.read_text(encoding="utf-8")
        save_sources(body.mover_para, [*target.fontes, spec])
        try:
            save_sources(body.channel, rest)
        except HTTPException:  # keep the source in one channel only: undo the copy
            target_file.write_text(target_text, encoding="utf-8")
            ctx.cfgs[body.mover_para] = target
            raise
        await ctx.bus.log("captacao", f"[{body.channel}] fonte {spec.rotulo()} movida para {body.mover_para}")
        return listed(ctx.cfgs[body.channel])

    @app.delete("/api/sources")
    async def delete_source(channel: str, index: int):
        cfg = must_channel(channel)
        spec = source_at(cfg, index)
        cfg = save_sources(channel, [f for i, f in enumerate(cfg.fontes) if i != index])
        await ctx.bus.log("captacao", f"[{channel}] fonte removida: {spec.rotulo()}")
        return listed(cfg)

    @app.post("/api/capture-now")
    async def capture_now(channel: str):
        must_channel(channel)
        try:
            return {"novos": await pipeline.capture_now(channel)}
        except KeyError:
            raise HTTPException(404, "canal não encontrado") from None

    # ---- styles and accounts ------------------------------------------------------------------

    @app.get("/api/styles")
    async def styles():
        reasons = available_styles(ctx.styles, ctx.memes, ctx.root / "memes")
        return [{"nome": name, "rotulo": preset.rotulo, "tipo": preset.tipo, "disponivel": reasons.get(name) is None,
                 "motivo": reasons.get(name)} for name, preset in ctx.styles.items()]

    def account_state(pair: tuple[str, str], stored: str) -> str:
        """What the Contas board says: expired first, then what the keyring holds."""
        if pair in ctx.paused_accounts:
            return "expirada"
        if stored == "conectada":
            return "conectada"
        return "ensaio" if ctx.dry_run else "falta"  # in a dry run a missing token still "publishes" to dados/ensaio

    @app.get("/api/accounts")
    async def accounts():
        pairs: list[tuple[str, str]] = []  # every (network, account) of the channels, first seen first
        for cfg in ctx.cfgs.values():
            for platform, account in cfg.contas.items():
                if (platform, account) not in pairs:
                    pairs.append((platform, account))
        keyring = await asyncio.to_thread(lambda: {pair: account_status(*pair) for pair in pairs})
        out: dict[str, list[dict]] = {p: [] for p in PLATFORMS}
        for platform, account in pairs:
            pair = (platform, account)
            out[platform].append({"conta": account, "status": account_state(pair, keyring[pair]),
                                  "comando": reconnect_command(platform, account)})
        return out

    @app.post("/api/accounts/{platform}/{account}/retry")
    async def retry_account(platform: str, account: str):
        """The account's "Tentar de novo", after `canaldark auth`: it leaves the expired list and its rest after a
        network limit, and the next publication tries it. No pause is lifted."""
        pair = (platform, account)
        if not any(cfg.contas.get(platform) == account for cfg in ctx.cfgs.values()):
            raise HTTPException(404, "conta não encontrada")
        ctx.paused_accounts.discard(pair)
        ctx.cooldown.pop(pair, None)
        name = publish_stage.NAMES.get(platform, platform)
        await ctx.bus.log("sistema", f"{name} ({account}): a conta volta a ser tentada")
        return {"ok": True, "status": account_state(pair, await asyncio.to_thread(account_status, platform, account))}

    # ---- pause, resume ------------------------------------------------------------------------

    @app.post("/api/pause")
    async def pause(body: PauseBody):
        if body.channel is not None:
            must_channel(body.channel)
        until = None
        if body.until is not None:  # a time without timezone means São Paulo time
            until = body.until.replace(tzinfo=SP) if body.until.tzinfo is None else body.until.astimezone(SP)
        problem = pipeline.pause(body.channel, body.stage, until)
        await ctx.bus.log("sistema", f"pausado: {describe_pause(body.channel, body.stage, until)}")
        if problem:  # a pausa vale, mas não foi gravada para depois de um reinício
            await ctx.bus.log("sistema", problem, "aviso")
        return {"ok": True}

    @app.post("/api/resume")
    async def resume(body: PauseBody):
        if body.channel is not None:
            must_channel(body.channel)
        problem = pipeline.resume(body.channel, body.stage)  # pauses only: an expired account has its own retry
        await ctx.bus.log("sistema", f"retomado: {describe_pause(body.channel, body.stage)}")
        if problem:
            await ctx.bus.log("sistema", problem, "aviso")
        return {"ok": True}

    # ---- files ------------------------------------------------------------------------------

    @app.get("/media/{video_id}/{name}")
    async def media(video_id: int, name: str):
        row = await must_get(video_id)
        path = {"final.mp4": row.caminho_final, "local.mp4": row.caminho_local, "origem.jpg": row.caminho_capa,
                "final.jpg": _final_thumb(ctx, video_id)}.get(name)
        if not path or not Path(path).is_file():
            raise HTTPException(404, "arquivo não encontrado")
        return FileResponse(path)

    @app.get("/fonte.ttf")
    async def font():
        return FileResponse(FONT, media_type="font/ttf")

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html", headers=NO_CACHE)

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        sub = ctx.bus.subscribe()  # before accept: no event is lost between the two

        async def forward():
            for item in await ctx.bus.recent_logs(200):
                await socket.send_json(item)
            async for event in sub:
                await socket.send_json(event)

        async def until_closed():
            while True:
                if (await socket.receive())["type"] == "websocket.disconnect":
                    return

        tasks: list[asyncio.Task] = []
        try:
            await socket.accept()
            tasks = [asyncio.create_task(forward()), asyncio.create_task(until_closed())]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            sub.close()

    app.mount("/static", _NoCacheStatic(directory=STATIC), name="static")
    app.add_middleware(LocalOnly, port=port)
    return app
