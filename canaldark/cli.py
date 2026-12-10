"""Linha de comando do Canal Dark: run, auth e servico."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import os
import shutil
import signal
import socket
import sys
import threading
from pathlib import Path

import uvicorn

NAMES = {"youtube": "YouTube", "instagram": "Instagram", "facebook": "Facebook", "tiktok": "TikTok",
         "pexels": "Pexels", "pixabay": "Pixabay", "drive": "rclone"}
KEY_SERVICES = ("pexels", "pixabay")
ACCOUNT_HELP = "nome da conta, igual ao usado em `contas:` no YAML do canal"


@contextlib.contextmanager
def _signals(handler):
    """Troca o tratamento do Ctrl+C e do SIGTERM enquanto o bloco roda (só dá na thread principal)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {sig: signal.signal(sig, handler) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


class _Server(uvicorn.Server):
    """uvicorn.Server que, depois de desligar com Ctrl+C ou SIGTERM (o launchd), não relança o sinal.

    Relançado, o SIGINT cancelaria a limpeza do `run` e o SIGTERM mataria o processo antes de parar o pipeline e
    fechar o banco."""

    @contextlib.contextmanager
    def capture_signals(self):
        with _signals(self.handle_exit):
            yield


def _error(msg: str) -> int:
    print(f"erro: {msg}", file=sys.stderr)
    return 1


def _warn(msg: str) -> None:
    print(f"aviso: {msg}", file=sys.stderr, flush=True)


def _port(text: str) -> int:
    port = int(text) if text.isdigit() else 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"porta inválida: {text} (use um número de 1 a 65535)")
    return port


# ---- run ----------------------------------------------------------------------------------------


def _lock(data: Path):
    """Trava dados/plataforma.lock enquanto a plataforma roda; None se outro processo já a travou.

    Duas plataformas na mesma pasta brigariam pelos mesmos vídeos, e o recover da segunda devolveria à fila o
    trabalho em andamento da primeira."""
    handle = open(data / "plataforma.lock", "a")  # "a": abrir não esvazia um arquivo que outro processo travou
    try:
        if sys.platform == "win32":  # o Windows não tem fcntl: trava o primeiro byte, sem esperar
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # como o uvicorn: uma porta em TIME_WAIT serve
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


async def _run(args) -> int:
    root = Path(args.raiz).expanduser().resolve()
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        return _error(f"{' e '.join(missing)} não encontrado: instale com `brew install ffmpeg-full` (Mac) "
                      "ou `sudo apt install ffmpeg` (Linux)")
    from canaldark.drive import RCLONE_MISSING
    from canaldark.pipeline import Pipeline, build_ctx

    try:
        ctx = await build_ctx(root, dry_run=args.ensaio)
    except (ValueError, OSError) as e:
        return _error(f"não consegui carregar a configuração de {root}: {e}")
    pipeline = lock = None
    try:
        if ctx.plat.drive.tipo == "rclone" and shutil.which("rclone") is None:
            return _error(RCLONE_MISSING)  # sem ele, todo envio ao Drive falharia, vídeo por vídeo
        if not ctx.cfgs:
            return _error(f"nenhum canal em {root / 'canais'}/*.yaml")
        port = args.porta or ctx.plat.porta
        lock = _lock(ctx.data)
        if lock is None:
            return _error(f"a plataforma já está rodando nesta pasta ({root}); pare a outra antes "
                          "(se ela é o serviço do Mac, rode `canaldark servico remover`)")
        if _port_busy(port):
            return _error(f"a porta {port} já está em uso: feche o programa que a usa ou escolha outra com --porta")
        from canaldark.edit.render import has_filters
        from canaldark.edit.styles import TONEMAP_FILTERS
        from canaldark.web.app import create_app

        # o `ffmpeg` comum do Homebrew (por exemplo, num terminal sem o PATH do ffmpeg-full) vem sem os dois
        if not await has_filters("ass"):
            _warn("o FFmpeg deste computador não tem a libass: o karaokê sai sem legenda. Instale o ffmpeg-full "
                  "(veja o README)")
        if not await has_filters(*TONEMAP_FILTERS):
            _warn("o FFmpeg deste computador não tem os filtros zscale e tonemap: um vídeo HDR sai com as cores "
                  "lavadas. Instale o ffmpeg-full (veja o README)")
        pipeline = Pipeline(ctx)
        server = _Server(uvicorn.Config(create_app(pipeline, port), host="127.0.0.1", port=port,
                                        log_level="warning", timeout_graceful_shutdown=3))
        await pipeline.start()
        mode = " (ensaio: nada é publicado de verdade)" if args.ensaio else ""
        print(f"Canal Dark rodando: abra http://localhost:{port}{mode}", flush=True)
        await server.serve()
    finally:
        # A parada não é curta: um envio em andamento termina antes (até UPLOAD_GRACE, veja publish_stage._shielded),
        # e o banco precisa fechar. Outro Ctrl+C (ou SIGTERM) é ignorado até ela acabar, por isso o aviso no terminal.
        with _signals(signal.SIG_IGN):
            if pipeline is not None:
                from canaldark.publish.stage import UPLOAD_GRACE

                print(f"Parando a plataforma: se um vídeo estiver sendo enviado, espero até "
                      f"{max(1, round(UPLOAD_GRACE / 60))} min para o envio terminar.", flush=True)
                await pipeline.stop()
            await ctx.db.close()
        if lock is not None:
            lock.close()
    return 0


def _cmd_run(args) -> int:
    return asyncio.run(_run(args))


# ---- auth -----------------------------------------------------------------------------------------


def _secret(prompt: str, *, strip: bool = True) -> str:
    """Lê um token, uma chave ou uma senha sem mostrar na tela; `strip=False` guarda os espaços das pontas."""
    try:
        value = getpass.getpass(prompt)
    except EOFError:
        value = ""
    if not value.strip():
        raise ValueError("nada foi colado")
    return value.strip() if strip else value


def _auth_youtube(args) -> str:
    from canaldark.publish import youtube

    secret = Path(args.segredo).expanduser()
    if not secret.is_file():
        raise ValueError(f"o arquivo {secret} não existe: baixe o cliente OAuth (App para computador) no Google "
                         "Cloud e salve nesse caminho, ou indique outro com --segredo (veja docs/contas.md)")
    youtube.authorize(args.conta, secret)
    return f"YouTube conectado: conta {args.conta}"


def _auth_instagram(args) -> str:
    from canaldark.publish import instagram

    token = _secret("Cole o token de longa duração do Instagram (não aparece na tela): ")
    return f"Instagram conectado: @{instagram.authorize(args.conta, token, args.ig_user_id)} (conta {args.conta})"


def _auth_facebook(args) -> str:
    from canaldark.publish import facebook

    token = _secret("Cole o seu token de usuário do Facebook, de preferência o de longa duração "
                    "(não aparece na tela): ")
    return f"Facebook conectado: Página {facebook.authorize(args.conta, token, args.page_id)} (conta {args.conta})"


def _auth_tiktok(args) -> str:
    from canaldark.publish import tiktok

    # pedido sem aparecer na tela: na linha de comando, o segredo ficaria no histórico do terminal
    client_secret = args.client_secret or _secret("Cole o client secret do TikTok (não aparece na tela): ")
    tiktok.authorize(args.conta, args.client_key, client_secret, port=args.porta_retorno)
    return f"TikTok conectado: conta {args.conta}"


def _auth_key(args) -> str:
    from canaldark.pipeline import KEY_ENV, save_key

    service, name = args.plataforma, NAMES[args.plataforma]
    save_key(service, _secret(f"Cole a chave da API do {name} (não aparece na tela): "))
    msg = f"Chave do {name} guardada no chaveiro do sistema; a plataforma usa a chave na próxima captação."
    if os.environ.get(KEY_ENV[service], "").strip():
        msg += f"\nAtenção: a variável {KEY_ENV[service]} está definida e vale no lugar da chave guardada."
    return msg


def _auth_drive(args) -> str:
    from canaldark.drive import save_rclone_password

    # como foi digitada no `rclone config`: o rclone não tira os espaços das pontas
    save_rclone_password(_secret("Senha da configuração do rclone (não aparece na tela): ", strip=False))
    return ("Senha do rclone guardada no chaveiro do sistema: a plataforma a passa só a cada rclone que roda, e o "
            "rclone.conf criptografado abre sem pedir nada. Vale já na próxima chamada ao Drive.")


AUTH = {"youtube": _auth_youtube, "instagram": _auth_instagram, "facebook": _auth_facebook, "tiktok": _auth_tiktok,
        "pexels": _auth_key, "pixabay": _auth_key, "drive": _auth_drive}


def _cmd_auth(args) -> int:
    import httpx
    from google.auth.exceptions import GoogleAuthError
    from keyring.errors import KeyringError
    from oauthlib.oauth2.rfc6749.errors import OAuth2Error

    from canaldark.publish.base import AuthExpired

    name = NAMES[args.plataforma]
    try:
        print(AUTH[args.plataforma](args))
    except (AuthExpired, RuntimeError, ValueError, OSError, httpx.HTTPError, KeyringError, GoogleAuthError,
            OAuth2Error) as e:  # os dois últimos: do login do Google, quando escapam do youtube.authorize
        if args.plataforma == "drive":
            what = "guardar a senha do rclone"
        elif args.plataforma in KEY_SERVICES:
            what = f"guardar a chave do {name}"
        else:
            what = f"conectar o {name} ({args.conta})"
        return _error(f"não consegui {what}: {e}")
    return 0


# ---- servico -----------------------------------------------------------------------------------------

SERVICE_POLL = 0.5  # segundos entre duas olhadas na trava enquanto o serviço antigo termina de parar


def _folder_free(data: Path) -> bool:
    """Para o serviço desta pasta, se houver um, e espera ele soltar dados/plataforma.lock (com um envio em
    andamento, a parada leva até 2 min). False se a trava continua com outro processo: um `canaldark run` no terminal.

    Ligado com a pasta ocupada, o serviço sairia na hora, e o launchd o religaria sem parar."""
    import time

    from canaldark import service

    data.mkdir(parents=True, exist_ok=True)
    installed = service.plist_path().exists()
    if installed:
        print("Parando o serviço atual (um envio em andamento pode levar até 2 min para terminar)…", flush=True)
        service.stop()
    deadline = time.monotonic() + service.EXIT_TIMEOUT + 10
    while True:
        stopping = installed and service.running()  # antes da trava: o serviço a solta ao sair
        lock = _lock(data)
        if lock is not None:
            lock.close()
            return True
        if not stopping or time.monotonic() >= deadline:
            return False
        time.sleep(SERVICE_POLL)


def _cmd_service(args) -> int:
    if sys.platform != "darwin":
        return _error("o serviço usa o launchd do macOS; em outro sistema, deixe `canaldark run` rodando de outro "
                      "jeito (no Windows, com o Agendador de Tarefas; no Linux, com o systemd)")
    from canaldark import service
    from canaldark.config import load_platform

    if args.acao == "remover":
        try:
            service.remove()
        except OSError as e:
            return _error(f"não consegui remover o serviço: {e}")
        print("Serviço removido: a plataforma não liga mais sozinha com o Mac.")
        return 0
    repo = Path.cwd()
    executable = repo / ".venv" / "bin" / "canaldark"
    if not executable.is_file():
        return _error(f"não achei {executable}: rode `canaldark servico instalar` na pasta do Canal Dark, depois de "
                      "criar o .venv e instalar o pacote nele (veja o README)")
    try:
        port = args.porta or load_platform(repo / "plataforma.yaml").porta
        if not _folder_free(repo / "dados"):
            return _error("a plataforma já está rodando nesta pasta: pare o `canaldark run` do terminal antes (Ctrl+C) "
                          "e rode `canaldark servico instalar` de novo")
        path = service.install(repo, port, args.ensaio)
    except (ValueError, RuntimeError, OSError) as e:
        return _error(f"não consegui instalar o serviço: {e}")
    mode = " (ensaio)" if args.ensaio else ""
    print(f"Serviço instalado em {path}: a plataforma liga com o Mac e volta sozinha se cair.\n"
          f"Painel: http://localhost:{port}{mode} · logs em {repo / 'dados' / 'plataforma.log'} e plataforma.err")
    return 0


# ---- argumentos ------------------------------------------------------------------------------------


def _command(sub, name: str, text: str) -> argparse.ArgumentParser:
    parser = sub.add_parser(name, help=text, description=text, add_help=False)
    parser.add_argument("-h", "--help", action="help", help="mostra esta ajuda e sai")
    return parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="canaldark", add_help=False,
                                description="Canal Dark: plataforma local que capta, edita e publica Shorts e Reels "
                                            "com crédito, só com scripts.")
    p.add_argument("-h", "--help", action="help", help="mostra esta ajuda e sai")
    sub = p.add_subparsers(dest="cmd", required=True, title="comandos")

    run = _command(sub, "run", "sobe a captação, a edição, a publicação e o painel")
    run.add_argument("--ensaio", action="store_true",
                     help="faz tudo, inclusive o ciclo do Drive, mas copia os vídeos para dados/ensaio em vez de "
                          "publicar")
    run.add_argument("--porta", type=_port, metavar="N", help="porta do painel (padrão: a de plataforma.yaml, 8001)")
    run.add_argument("--raiz", default=".", metavar="DIR",
                     help="pasta com plataforma.yaml, canais/, estilos/, memes/ e dados/ (padrão: a pasta atual)")
    run.set_defaults(handler=_cmd_run)

    auth = _command(sub, "auth", "conecta uma conta do YouTube, Instagram, Facebook ou TikTok, ou guarda a chave do "
                                 "Pexels ou do Pixabay ou a senha do rclone")
    nets = auth.add_subparsers(dest="plataforma", required=True, title="redes e chaves")
    yt = _command(nets, "youtube", "abre o navegador para autorizar o envio de vídeos ao YouTube")
    yt.add_argument("conta", help=ACCOUNT_HELP)
    yt.add_argument("--segredo", default="dados/client_secret.json", metavar="ARQUIVO",
                    help="cliente OAuth do Google Cloud, do tipo App para computador "
                         "(padrão: dados/client_secret.json)")
    ig = _command(nets, "instagram", "guarda o token de longa duração do Instagram (pedido sem aparecer na tela)")
    ig.add_argument("conta", help=ACCOUNT_HELP)
    ig.add_argument("--ig-user-id", required=True, metavar="ID", help="ID numérico da conta profissional do Instagram")
    fb = _command(nets, "facebook", "troca o seu token de usuário (pedido sem aparecer na tela) pelo token da Página "
                                    "e o guarda")
    fb.add_argument("conta", help=ACCOUNT_HELP)
    fb.add_argument("--page-id", required=True, metavar="ID", help="ID da Página do Facebook que publica os Reels")
    tk = _command(nets, "tiktok", "abre o navegador para autorizar o app do TikTok "
                                  "(retorno em http://localhost:N/callback)")
    tk.add_argument("conta", help=ACCOUNT_HELP)
    tk.add_argument("--client-key", required=True, metavar="K", help="client key do app no TikTok for Developers")
    tk.add_argument("--client-secret", metavar="S",
                    help="client secret do mesmo app; sem a opção, ele é pedido sem aparecer na tela, o que evita "
                         "deixá-lo no histórico do terminal")
    tk.add_argument("--porta-retorno", type=_port, default=8765, metavar="N",
                    help="porta do endereço de retorno registrado no app (padrão: 8765)")
    for service in KEY_SERVICES:
        _command(nets, service, f"guarda a chave da API do {NAMES[service]} no chaveiro do sistema "
                                "(pedida sem aparecer na tela)")
    _command(nets, "drive", "guarda no chaveiro do sistema a senha do rclone.conf criptografado (pedida sem aparecer "
                            "na tela); a plataforma a passa só a cada rclone que roda")
    auth.set_defaults(handler=_cmd_auth)

    svc = _command(sub, "servico", "liga a plataforma junto com o Mac (LaunchAgent do macOS)")
    actions = svc.add_subparsers(dest="acao", required=True, title="ações")
    install = _command(actions, "instalar", "grava o LaunchAgent desta pasta e liga a plataforma: ela passa a ligar "
                                            "com o Mac e volta sozinha se cair")
    install.add_argument("--porta", type=_port, metavar="N",
                         help="porta do painel (padrão: a de plataforma.yaml, 8001)")
    install.add_argument("--ensaio", action="store_true",
                         help="o serviço roda em ensaio: copia para dados/ensaio em vez de publicar")
    _command(actions, "remover", "desliga a plataforma e apaga o LaunchAgent")
    svc.set_defaults(handler=_cmd_service)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except KeyboardInterrupt:
        print("\ninterrompido", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
