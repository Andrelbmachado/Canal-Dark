"""Linha de comando: run (porta, checagens, ciclo de vida), auth das redes e chaves, e o serviço do macOS."""
import asyncio
import fcntl
import getpass
import shutil
import socket
import sys
import types
from pathlib import Path

import keyring
import pytest
from keyring.backend import KeyringBackend

from canaldark import cli, service
from canaldark.capture import stage as capture_stage
from canaldark.db import get_video, insert_video, open_db
from canaldark.models import State
from canaldark.pipeline import load_keys
from canaldark.publish import facebook, instagram, tiktok, youtube
from canaldark.publish.base import AuthExpired

REPO = Path(__file__).resolve().parent.parent
CHANNEL = """\
id: teste
nome: Canal de teste
fontes: []
estilos:
  serio: {faixa_cima: 1.0}
  meme: {comentario: 1.0}
manchete_padrao: ["Olha isso"]
horarios: ["09:00"]
contas: {youtube: teste}
"""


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


@pytest.fixture(autouse=True)
def no_trends(monkeypatch):
    """O `run` liga a captação de verdade, que busca os termos em alta a cada ciclo: aqui, sem sair para a rede."""
    async def trending_terms(client, geo="BR", **kwargs):
        return []

    monkeypatch.setattr(capture_stage, "trending_terms", trending_terms)


@pytest.fixture(autouse=True)
def vault(monkeypatch):
    """Chaveiro em memória e sem as variáveis das chaves: nenhum teste toca o chaveiro de verdade."""
    monkeypatch.delenv("PEXELS_API_KEY", raising=False)
    monkeypatch.delenv("PIXABAY_API_KEY", raising=False)
    previous = keyring.get_keyring()
    memory = MemoryKeyring()
    keyring.set_keyring(memory)
    yield memory.data
    keyring.set_keyring(previous)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_root(tmp_path: Path, porta: int) -> Path:
    """Raiz com um canal sem fontes (a captação não sai para a rede) e a porta em plataforma.yaml."""
    root = tmp_path / "raiz"
    (root / "canais").mkdir(parents=True)
    (root / "canais" / "teste.yaml").write_text(CHANNEL, encoding="utf-8")
    shutil.copytree(REPO / "estilos", root / "estilos")
    (root / "plataforma.yaml").write_text(f"porta: {porta}\n", encoding="utf-8")
    return root


async def _seed(root: Path, state: State) -> int:
    db = await open_db(root / "dados" / "plataforma.db")
    try:
        return await insert_video(db, "teste", "https://youtu.be/x", "T", estado=state)
    finally:
        await db.close()


async def _state(root: Path, vid: int) -> State:
    db = await open_db(root / "dados" / "plataforma.db")
    try:
        return (await get_video(db, vid)).estado
    finally:
        await db.close()


@pytest.fixture
def fake_web(monkeypatch):
    """Painel e servidor falsos: o `run` monta tudo, mas nada escuta na porta e o canaldark.web.app real não é
    importado. O serve() falso volta na hora, como se o usuário tivesse apertado Ctrl+C."""
    seen: dict = {}

    def create_app(pipeline, port):
        seen["pipeline"], seen["app_port"] = pipeline, port
        return object()

    module = types.ModuleType("canaldark.web.app")
    module.create_app = create_app
    monkeypatch.setitem(sys.modules, "canaldark.web.app", module)

    class Server:
        def __init__(self, config):
            seen["config"] = config

        async def serve(self):
            ctx = seen["pipeline"].ctx
            seen["logs"] = [event["data"]["msg"] for event in await ctx.bus.recent_logs()]
            seen["stopped_while_serving"] = ctx.stop.is_set()

    monkeypatch.setattr(cli, "_Server", Server)
    return seen


# ---- run --------------------------------------------------------------------------------


def test_run_port_defaults_from_platform_file(tmp_path, fake_web):
    port = free_port()
    root = make_root(tmp_path, port)
    asyncio.run(_seed(root, State.editando))
    assert cli.main(["run", "--raiz", str(root), "--ensaio"]) == 0
    config = fake_web["config"]
    assert (config.host, config.port, config.timeout_graceful_shutdown) == ("127.0.0.1", port, 3)
    assert fake_web["app_port"] == port
    ctx = fake_web["pipeline"].ctx
    assert ctx.root == root and ctx.dry_run
    # o pipeline ligou (o recover devolveu o vídeo à fila) antes do painel, e parou quando o painel saiu
    logs = fake_web["logs"]
    assert any("voltaram para a fila" in msg for msg in logs) and any("plataforma iniciada" in msg for msg in logs)
    assert not fake_web["stopped_while_serving"] and ctx.stop.is_set()


def test_run_port_flag_wins_over_platform_file(tmp_path, fake_web):
    root = make_root(tmp_path, 1)  # a porta 1 do arquivo nunca deve ser usada
    port = free_port()
    assert cli.main(["run", "--raiz", str(root), "--porta", str(port)]) == 0
    assert fake_web["config"].port == fake_web["app_port"] == port
    assert not fake_web["pipeline"].ctx.dry_run


def test_run_without_ffmpeg_exits_1(tmp_path, fake_web, monkeypatch, capsys):
    root = make_root(tmp_path, free_port())
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None)
    assert cli.main(["run", "--raiz", str(root)]) == 1
    assert "brew install ffmpeg-full" in capsys.readouterr().err
    assert "config" not in fake_web and not (root / "dados").exists()


@pytest.mark.parametrize("drive,code", [("{tipo: rclone, remote: 'gdrive:'}", 1), ("{tipo: pasta}", 0)],
                         ids=["rclone", "pasta"])
def test_run_with_the_rclone_drive_needs_rclone(tmp_path, fake_web, monkeypatch, capsys, drive, code):
    """Sem o rclone, o Drive no Google falharia em todo envio, vídeo por vídeo; o `run` para logo na partida."""
    port = free_port()
    root = make_root(tmp_path, port)
    (root / "plataforma.yaml").write_text(f"porta: {port}\ndrive: {drive}\n", encoding="utf-8")
    tools = {"ffmpeg": "/usr/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"}  # e nada de rclone
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: tools.get(name))
    assert cli.main(["run", "--raiz", str(root)]) == code
    err = capsys.readouterr().err
    if code:
        assert "erro: rclone não encontrado: instale com `brew install rclone`" in err
        assert "config" not in fake_web  # nem o painel nem o pipeline chegaram a ser montados
    else:
        assert "rclone" not in err  # o Drive numa pasta local não precisa do rclone


@pytest.mark.parametrize("file,text,expected", [
    ("canais/teste.yaml", CHANNEL.replace('"09:00"', '"25:00"'), "teste.yaml"),
    ("plataforma.yaml", "drive: {tipo: rclone, remote: gdrive}\n", "remote do rclone inválido"),
])
def test_run_config_errors_exit_1_with_message(tmp_path, fake_web, capsys, file, text, expected):
    root = make_root(tmp_path, free_port())
    (root / file).write_text(text, encoding="utf-8")
    assert cli.main(["run", "--raiz", str(root)]) == 1
    assert expected in capsys.readouterr().err
    assert "config" not in fake_web


def test_run_without_channels_exits_1(tmp_path, fake_web, capsys):
    root = make_root(tmp_path, free_port())
    (root / "canais" / "teste.yaml").unlink()
    assert cli.main(["run", "--raiz", str(root)]) == 1
    assert "nenhum canal" in capsys.readouterr().err


def test_run_refuses_a_second_platform_in_the_same_folder(tmp_path, fake_web, capsys):
    root = make_root(tmp_path, free_port())
    vid = asyncio.run(_seed(root, State.editando))
    with open(root / "dados" / "plataforma.lock", "w") as held:  # a outra plataforma, rodando nesta pasta
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cli.main(["run", "--raiz", str(root), "--porta", str(free_port())]) == 1
    assert "já está rodando" in capsys.readouterr().err
    assert asyncio.run(_state(root, vid)) == State.editando  # o recover não mexeu no trabalho da outra
    assert "config" not in fake_web


def test_run_refuses_a_busy_port(tmp_path, fake_web, capsys):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        root = make_root(tmp_path, port)
        vid = asyncio.run(_seed(root, State.editando))
        assert cli.main(["run", "--raiz", str(root)]) == 1
    assert f"porta {port}" in capsys.readouterr().err
    assert asyncio.run(_state(root, vid)) == State.editando
    assert "config" not in fake_web


def test_run_options():
    parse = cli.build_parser().parse_args
    args = parse(["run"])
    assert (args.ensaio, args.porta, args.raiz) == (False, None, ".")
    for bad in ("0", "70000", "abc"):
        with pytest.raises(SystemExit):
            parse(["run", "--porta", bad])


# ---- auth ---------------------------------------------------------------------------------


def test_auth_subcommands_exist():
    parse = cli.build_parser().parse_args
    yt = parse(["auth", "youtube", "politica"])
    assert (yt.plataforma, yt.conta, yt.segredo) == ("youtube", "politica", "dados/client_secret.json")
    assert parse(["auth", "instagram", "politica", "--ig-user-id", "17841"]).ig_user_id == "17841"
    assert parse(["auth", "facebook", "politica", "--page-id", "123"]).page_id == "123"
    tk = parse(["auth", "tiktok", "politica", "--client-key", "K", "--client-secret", "S"])
    assert (tk.conta, tk.client_key, tk.client_secret, tk.porta_retorno) == ("politica", "K", "S", 8765)
    assert parse(["auth", "pexels"]).plataforma == "pexels"
    assert parse(["auth", "pixabay"]).plataforma == "pixabay"
    for incomplete in (["auth", "facebook", "politica"], ["auth", "instagram", "politica"],
                       ["auth", "tiktok", "politica", "--client-key", "K"], ["auth", "twitter", "x"]):
        with pytest.raises(SystemExit):
            parse(incomplete)


def test_auth_key_is_saved_where_load_keys_finds_it(monkeypatch, capsys):
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "  chave-123  ")
    assert cli.main(["auth", "pixabay"]) == 0
    assert load_keys() == {"pixabay": "chave-123"}
    assert "Pixabay" in capsys.readouterr().out


def test_auth_key_warns_when_env_var_wins(monkeypatch, capsys):
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "nova")
    monkeypatch.setenv("PEXELS_API_KEY", "antiga")
    assert cli.main(["auth", "pexels"]) == 0
    assert "PEXELS_API_KEY" in capsys.readouterr().out


def test_auth_key_rejects_empty_input(monkeypatch, capsys, vault):
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "   ")
    assert cli.main(["auth", "pexels"]) == 1
    assert capsys.readouterr().err and vault == {}


def test_auth_tiktok_uses_the_callback_port(monkeypatch, capsys):
    calls = []

    def authorize(account, client_key, client_secret, *, port=8765, **kwargs):
        calls.append((account, client_key, client_secret, port))
        return "open-id"

    monkeypatch.setattr(tiktok, "authorize", authorize)
    argv = ["auth", "tiktok", "jogos", "--client-key", "K", "--client-secret", "S", "--porta-retorno", "9001"]
    assert cli.main(argv) == 0
    assert calls == [("jogos", "K", "S", 9001)]
    assert "TikTok" in capsys.readouterr().out


def test_auth_facebook_asks_the_user_token_with_getpass(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "token-do-usuario\n")
    monkeypatch.setattr(facebook, "authorize",
                        lambda account, token, page_id, client=None: calls.append((account, token, page_id))
                        or "Jogos e GTA 6")
    assert cli.main(["auth", "facebook", "jogos", "--page-id", "123"]) == 0
    assert calls == [("jogos", "token-do-usuario", "123")]
    assert "Jogos e GTA 6" in capsys.readouterr().out


def test_auth_instagram_asks_the_token_with_getpass(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "token-ig")
    monkeypatch.setattr(instagram, "authorize",
                        lambda account, token, ig_user_id: calls.append((account, token, ig_user_id)) or "canal_ig")
    assert cli.main(["auth", "instagram", "jogos", "--ig-user-id", "17841"]) == 0
    assert calls == [("jogos", "token-ig", "17841")]
    assert "@canal_ig" in capsys.readouterr().out


@pytest.mark.parametrize("argv,module,error", [
    (["auth", "facebook", "a", "--page-id", "1"], facebook, AuthExpired("o Facebook recusou o token")),
    (["auth", "tiktok", "a", "--client-key", "K", "--client-secret", "S"], tiktok,
     TimeoutError("o TikTok não voltou para http://localhost:8765/callback a tempo")),
    (["auth", "tiktok", "a", "--client-key", "K", "--client-secret", "S"], tiktok,
     RuntimeError("o TikTok não autorizou: access_denied")),
    (["auth", "instagram", "a", "--ig-user-id", "1"], instagram, ValueError("resposta inesperada")),
])
def test_auth_failures_print_the_reason_and_exit_1(monkeypatch, capsys, argv, module, error):
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "token")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(module, "authorize", fail)
    assert cli.main(argv) == 1
    assert str(error) in capsys.readouterr().err


def test_auth_youtube_needs_the_client_secret_file(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(youtube, "authorize", lambda account, secret: calls.append((account, secret)))
    missing = tmp_path / "nao.json"
    assert cli.main(["auth", "youtube", "a", "--segredo", str(missing)]) == 1
    assert "nao.json" in capsys.readouterr().err and calls == []
    secret = tmp_path / "client_secret.json"
    secret.write_text("{}", encoding="utf-8")
    assert cli.main(["auth", "youtube", "a", "--segredo", str(secret)]) == 0
    assert calls == [("a", secret)]


# ---- servico ------------------------------------------------------------------------------


def test_servico_only_on_macos(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(service, "install", lambda *a, **k: pytest.fail("não deveria instalar"))
    monkeypatch.setattr(service, "remove", lambda *a, **k: pytest.fail("não deveria remover"))
    assert cli.main(["servico", "instalar"]) == 1
    assert cli.main(["servico", "remover"]) == 1
    assert "macOS" in capsys.readouterr().err


def test_servico_instalar_uses_this_folder_and_the_platform_port(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    repo = tmp_path / "repo"
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "bin" / "canaldark").write_text("", encoding="utf-8")
    (repo / "plataforma.yaml").write_text("porta: 8123\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    calls = []
    monkeypatch.setattr(service, "install",
                        lambda r, port, ensaio, **k: calls.append((r, port, ensaio)) or tmp_path / "x.plist")
    assert cli.main(["servico", "instalar", "--ensaio"]) == 0
    assert calls == [(repo, 8123, True)]
    assert "http://localhost:8123" in capsys.readouterr().out
    assert cli.main(["servico", "instalar", "--porta", "9000"]) == 0
    assert calls[-1] == (repo, 9000, False)


def test_servico_instalar_needs_the_venv(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(service, "install", lambda *a, **k: pytest.fail("não deveria instalar"))
    assert cli.main(["servico", "instalar"]) == 1
    assert ".venv/bin/canaldark" in capsys.readouterr().err


def test_servico_instalar_reports_launchctl_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "canaldark").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    def install(*args, **kwargs):
        raise RuntimeError("o launchctl recusou o serviço (código 5)")

    monkeypatch.setattr(service, "install", install)
    assert cli.main(["servico", "instalar"]) == 1
    assert "código 5" in capsys.readouterr().err


def test_servico_remover(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []
    monkeypatch.setattr(service, "remove", lambda **k: calls.append(1))
    assert cli.main(["servico", "remover"]) == 0
    assert calls == [1] and capsys.readouterr().out
