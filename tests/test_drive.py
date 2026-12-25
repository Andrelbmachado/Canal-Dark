"""Testes das implementações do Drive: pasta local, rclone (com runner falso, sem rede) e make_drive."""
import asyncio
import logging
import os
import sys
import time

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import NoKeyringError

from canaldark import drive as drive_mod
from canaldark.drive import Drive, DriveError, DriveUsage, PastaDrive, RcloneDrive, make_drive, run_process
from canaldark.models import DriveConfig

# Em toda chamada: nunca pedir senha no terminal, e só as nossas novas tentativas (as do rclone multiplicariam)
FLAGS = ["--ask-password=false", "--retries", "1"]
PASSWORD = "s3nha do rclone.conf"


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
    """Chaveiro em memória, vazio, e nenhuma senha do rclone herdada do terminal: nada toca o chaveiro de verdade."""
    monkeypatch.delenv("RCLONE_CONFIG_PASS", raising=False)
    previous = keyring.get_keyring()
    memory = MemoryKeyring()
    keyring.set_keyring(memory)
    yield memory.data
    keyring.set_keyring(previous)


class FakeRunner:
    """Runner falso do rclone: grava cada argv e devolve os resultados em ordem (o último se repete)."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls: list[list[str]] = []

    async def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        self.calls.append(argv)
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, BaseException):
            raise result
        return result


def rclone(run, delays=(0, 0, 0)) -> RcloneDrive:
    return RcloneDrive("gdrive:", "CanalDark", runner=run, delays=delays)


# ---- PastaDrive ---------------------------------------------------------------


async def test_pasta_drive_roundtrip(tmp_path):
    d = PastaDrive(tmp_path / "drive")
    assert isinstance(d, Drive)
    f = tmp_path / "1.mp4"
    f.write_bytes(b"x")
    r = await d.enviar(f, "politica/1-captados")
    assert r == "politica/1-captados/1.mp4" and not f.exists()
    assert (tmp_path / "drive/politica/1-captados/1.mp4").read_bytes() == b"x"
    r2 = await d.mover(r, "politica/2-em-edicao")
    assert r2 == "politica/2-em-edicao/1.mp4" and not (tmp_path / "drive/politica/1-captados/1.mp4").exists()
    local = await d.baixar(r2, tmp_path / "pack")
    assert local == tmp_path / "pack/1.mp4" and local.read_bytes() == b"x"
    assert (tmp_path / "drive/politica/2-em-edicao/1.mp4").exists()  # baixar copia, não move
    assert await d.uso() == DriveUsage(1, None)  # a pasta local não tem total
    await d.apagar(r2)
    await d.apagar(r2)  # segunda vez não falha
    assert not (tmp_path / "drive/politica/2-em-edicao/1.mp4").exists()
    assert (await d.uso()).usado == 0


async def test_pasta_drive_enviar_overwrites_existing_remote(tmp_path):
    d = PastaDrive(tmp_path / "drive")
    old = tmp_path / "drive/teste/3-publicados/2026-10-17/5.mp4"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"velho")
    f = tmp_path / "5.mp4"
    f.write_bytes(b"novo")
    assert await d.enviar(f, "teste/3-publicados/2026-10-17/") == "teste/3-publicados/2026-10-17/5.mp4"
    assert old.read_bytes() == b"novo" and not f.exists()
    assert [p.name for p in old.parent.iterdir()] == ["5.mp4"]  # nada duplicado nem arquivo temporário


async def test_pasta_drive_baixar_overwrites_partial_local_copy(tmp_path):
    d = PastaDrive(tmp_path / "drive")
    remote = tmp_path / "drive/teste/2-em-edicao/5.mp4"
    remote.parent.mkdir(parents=True)
    remote.write_bytes(b"inteiro")
    partial = tmp_path / "pacote/5.mp4"  # sobra de uma descida interrompida por uma queda
    partial.parent.mkdir()
    partial.write_bytes(b"pe")
    assert (await d.baixar("teste/2-em-edicao/5.mp4", tmp_path / "pacote")).read_bytes() == b"inteiro"


async def test_pasta_drive_missing_files_raise_drive_error(tmp_path):
    d = PastaDrive(tmp_path / "drive")
    assert await d.uso() == DriveUsage(0, None)  # a pasta ainda nem existe
    with pytest.raises(DriveError, match="não encontrado"):
        await d.enviar(tmp_path / "nao.mp4", "teste/1-captados")
    with pytest.raises(DriveError, match="teste/1-captados/nao.mp4"):
        await d.baixar("teste/1-captados/nao.mp4", tmp_path / "pacote")
    with pytest.raises(DriveError, match="teste/1-captados/nao.mp4"):
        await d.mover("teste/1-captados/nao.mp4", "teste/2-em-edicao")
    assert not (tmp_path / "pacote").exists()


# ---- RcloneDrive --------------------------------------------------------------


async def test_rclone_commands(tmp_path):
    run = FakeRunner((0, "", ""))
    d = rclone(run)
    assert isinstance(d, Drive)
    f = tmp_path / "1.mp4"
    f.write_bytes(b"x")
    assert await d.enviar(f, "politica/1-captados") == "politica/1-captados/1.mp4"
    assert await d.baixar("politica/2-em-edicao/1.mp4", tmp_path / "pack") == tmp_path / "pack/1.mp4"
    assert await d.mover("politica/1-captados/1.mp4", "politica/2-em-edicao/") == "politica/2-em-edicao/1.mp4"
    await d.apagar("politica/2-em-edicao/1.mp4")
    assert run.calls == [
        ["rclone", "moveto", str(f), "gdrive:CanalDark/politica/1-captados/1.mp4", *FLAGS],
        ["rclone", "copyto", "gdrive:CanalDark/politica/2-em-edicao/1.mp4", str(tmp_path / "pack/1.mp4"), *FLAGS],
        ["rclone", "moveto", "gdrive:CanalDark/politica/1-captados/1.mp4",
         "gdrive:CanalDark/politica/2-em-edicao/1.mp4", *FLAGS],
        # sem a flag, o arquivo iria para a lixeira do Drive, que continua contando nos 15 GB por 30 dias
        ["rclone", "deletefile", "--drive-use-trash=false", "gdrive:CanalDark/politica/2-em-edicao/1.mp4", *FLAGS],
    ]


async def test_rclone_retries_then_fails():
    run = FakeRunner((1, "", "x" * 500 + "boom"))
    d = rclone(run, delays=(0, 0, 30))  # depois da última tentativa não espera: falha na hora
    with pytest.raises(DriveError, match="boom") as exc:
        await asyncio.wait_for(d.mover("a/1-captados/1.mp4", "a/2-em-edicao"), 5)
    assert len(run.calls) == 3
    assert "x" * 296 + "boom" in str(exc.value) and "x" * 297 not in str(exc.value)  # só as últimas 300 letras


async def test_rclone_waits_between_attempts_and_recovers():
    run = FakeRunner((1, "", "rede"), (1, "", "rede"), (0, "", ""))
    d = rclone(run, delays=(0.05, 0.1, 30))
    start = time.monotonic()
    await asyncio.wait_for(d.apagar("a/1.mp4"), 5)
    assert len(run.calls) == 3 and time.monotonic() - start >= 0.14


@pytest.mark.parametrize("code", [3, 4])
async def test_rclone_apagar_ignores_missing(code):
    run = FakeRunner((code, "", "not found"))
    await rclone(run).apagar("a/1.mp4")
    assert len(run.calls) == 1
    with pytest.raises(DriveError):  # nos outros comandos, "não encontrado" continua sendo erro
        await rclone(FakeRunner((code, "", "not found"))).mover("a/1.mp4", "b")


async def test_rclone_uso_parses_json():
    run = FakeRunner((0, '{"total": 100, "used": 25, "free": 75}', ""))
    assert (await rclone(run).uso()).fracao == 0.25
    assert run.calls == [["rclone", "about", "gdrive:", "--json", *FLAGS]]


async def test_rclone_uso_counts_gmail_and_photos_in_the_quota():
    # Os 15 GB do Google são divididos com o Gmail e o Fotos ("other"): conta o que não está livre.
    run = FakeRunner((0, '{"total": 100, "used": 25, "trashed": 0, "other": 60, "free": 15}', ""))
    assert await rclone(run).uso() == DriveUsage(85, 100)
    assert await rclone(FakeRunner((0, '{"used": 25}', ""))).uso() == DriveUsage(25, None)
    with pytest.raises(DriveError, match="rclone about"):
        await rclone(FakeRunner((0, "isto não é json", ""))).uso()


async def test_rclone_missing_binary():
    run = FakeRunner(FileNotFoundError("rclone"))
    with pytest.raises(DriveError, match="brew install rclone"):
        await rclone(run).uso()
    assert len(run.calls) == 1


async def test_rclone_enviar_without_local_file_fails_before_running(tmp_path):
    run = FakeRunner((0, "", ""))
    with pytest.raises(DriveError, match="não encontrado"):
        await rclone(run).enviar(tmp_path / "nao.mp4", "a/1-captados")
    assert run.calls == []


async def test_rclone_runs_with_stdin_closed(monkeypatch):
    """Com o rclone.conf criptografado, um pedido de senha no terminal travaria a chamada para sempre: o stdin vem
    fechado e o --ask-password=false faz o rclone falhar na hora."""
    seen = []

    class Proc:
        returncode = 0

        async def communicate(self):
            return b'{"total": 100, "free": 40}', b""

    async def fake_exec(*argv, **kwargs):
        seen.append((argv, kwargs))
        return Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert await RcloneDrive("gdrive:", "CanalDark").uso() == DriveUsage(60, 100)  # com o runner padrão
    (argv, kwargs), = seen
    assert list(argv) == ["rclone", "about", "gdrive:", "--json", *FLAGS]
    assert kwargs["stdin"] == asyncio.subprocess.DEVNULL


class Hanging:
    """Runner que nunca termina (um rclone travado); conta as chamadas."""

    def __init__(self):
        self.calls: list[list[str]] = []

    async def __call__(self, argv):
        self.calls.append(argv)
        await asyncio.Event().wait()


async def test_rclone_call_that_never_ends_times_out_and_is_retried(monkeypatch):
    monkeypatch.setattr(drive_mod, "CALL_TIMEOUT", 0.05, raising=False)
    run = Hanging()
    with pytest.raises(DriveError, match=r"rclone about falhou \(não terminou em 0.05 s\) depois de 3 tentativa"):
        await asyncio.wait_for(rclone(run).uso(), 3)
    assert len(run.calls) == 3  # cada tentativa tem o seu limite; as novas tentativas continuam sendo as nossas


async def test_transfers_get_a_longer_limit_than_small_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(drive_mod, "CALL_TIMEOUT", 0.05, raising=False)
    monkeypatch.setattr(drive_mod, "TRANSFER_TIMEOUT", 5, raising=False)

    async def slow(argv):  # 0,2 s: passa do limite das chamadas pequenas, não do limite de um vídeo
        await asyncio.sleep(0.2)
        return 0, '{"total": 100, "free": 40}', ""

    d = rclone(slow, delays=(0,))
    f = tmp_path / "1.mp4"
    f.write_bytes(b"x")
    assert await asyncio.wait_for(d.enviar(f, "a/1-captados"), 3) == "a/1-captados/1.mp4"
    assert await asyncio.wait_for(d.baixar("a/2-em-edicao/1.mp4", tmp_path), 3) == tmp_path / "1.mp4"
    assert await asyncio.wait_for(d.mover("a/1-captados/1.mp4", "a/2-em-edicao"), 3) == "a/2-em-edicao/1.mp4"
    for small in (d.uso, lambda: d.apagar("a/1.mp4")):
        with pytest.raises(DriveError, match="não terminou"):
            await asyncio.wait_for(small(), 3)


async def test_rclone_that_hangs_is_killed_at_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(drive_mod, "CALL_TIMEOUT", 1.0, raising=False)
    pid_file = tmp_path / "pid"
    code = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(30)"

    async def runner(argv):  # o runner padrão rodando um "rclone" que trava
        return await run_process([sys.executable, "-c", code, str(pid_file)])

    with pytest.raises(DriveError, match="não terminou"):
        await asyncio.wait_for(rclone(runner, delays=(0,)).apagar("a/1.mp4"), 10)
    with pytest.raises(ProcessLookupError):  # nenhum rclone fica para trás mexendo no Drive
        os.kill(int(pid_file.read_text()), 0)


class EnvRunner(FakeRunner):
    """Runner falso que também grava o ambiente que cada chamada daria ao processo do rclone."""

    def __init__(self, *results):
        super().__init__(*results)
        self.envs: list[dict | None] = []

    async def __call__(self, argv, env=None):
        self.envs.append(env)
        return await super().__call__(argv)


async def test_rclone_gets_the_stored_password_only_in_its_own_environment(vault, caplog):
    # com o rclone.conf criptografado, a senha vai do chaveiro para o ambiente de cada processo do rclone, e só dele
    caplog.set_level(logging.DEBUG)
    vault[("canaldark", "rclone:senha")] = PASSWORD
    run = EnvRunner((1, "", "boom"), (0, '{"total": 100, "free": 40}', ""))
    d = rclone(run, delays=(0, 0))
    assert await d.uso() == DriveUsage(60, 100)
    assert len(run.envs) == 2
    for env, argv in zip(run.envs, run.calls):
        assert env["RCLONE_CONFIG_PASS"] == PASSWORD
        assert env["PATH"] == os.environ["PATH"]  # o resto do ambiente continua o da plataforma
        assert PASSWORD not in " ".join(argv)  # nem na linha de comando, que o `ps` mostra
    assert "RCLONE_CONFIG_PASS" not in os.environ  # o ambiente da própria plataforma não ganha a senha
    with pytest.raises(DriveError) as failed:
        await rclone(EnvRunner((1, "", "Couldn't decrypt configuration")), delays=(0,)).uso()
    assert PASSWORD not in str(failed.value) and PASSWORD not in caplog.text  # e nada a registra


async def test_rclone_without_a_stored_password_runs_as_before(vault):
    run = FakeRunner((0, '{"total": 100, "free": 40}', ""))  # o runner de sempre, que só recebe o argv
    assert await rclone(run).uso() == DriveUsage(60, 100)
    assert run.calls == [["rclone", "about", "gdrive:", "--json", *FLAGS]]
    keyring.set_keyring(BrokenKeyring())  # sem chaveiro (ou com ele trancado): também como antes, sem a senha
    assert await rclone(run).uso() == DriveUsage(60, 100)


@pytest.mark.skipif(sys.platform == "win32", reason="o rclone falso é um script com shebang, que o Windows não executa")
async def test_real_rclone_process_receives_the_password(tmp_path, monkeypatch, vault):
    # o runner padrão, rodando um "rclone" de mentira que anota o RCLONE_CONFIG_PASS que recebeu
    bin_dir, seen = tmp_path / "bin", tmp_path / "visto.txt"
    bin_dir.mkdir()
    fake = bin_dir / "rclone"
    fake.write_text(f"#!{sys.executable}\nimport os, pathlib\n"
                    f"pathlib.Path({str(seen)!r}).write_text(os.environ.get('RCLONE_CONFIG_PASS', '(nenhuma)'))\n"
                    "print('{\"total\": 100, \"free\": 40}')\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    d = RcloneDrive("gdrive:", "CanalDark")
    assert await d.uso() == DriveUsage(60, 100)
    assert seen.read_text() == "(nenhuma)"  # sem a senha no chaveiro, nada muda
    vault[("canaldark", "rclone:senha")] = PASSWORD
    assert await d.uso() == DriveUsage(60, 100)
    assert seen.read_text() == PASSWORD
    assert "RCLONE_CONFIG_PASS" not in os.environ


def test_rclone_remote_needs_the_colon():
    with pytest.raises(ValueError, match="gdrive:"):
        RcloneDrive("gdrive", "CanalDark")  # sem os dois-pontos o rclone gravaria numa pasta local


async def test_run_process_returns_code_and_output():
    code = "import sys; print('saida'); print('falha', file=sys.stderr); sys.exit(3)"
    assert await run_process([sys.executable, "-c", code]) == (3, "saida\n", "falha\n")


async def test_run_process_kills_the_child_when_cancelled(tmp_path):
    pid_file = tmp_path / "pid"
    code = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(30)"
    task = asyncio.create_task(run_process([sys.executable, "-c", code, str(pid_file)]))
    deadline = time.monotonic() + 5
    while not (pid_file.exists() and pid_file.read_text()):
        assert time.monotonic() < deadline and not task.done(), "o processo filho não começou"
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    with pytest.raises(ProcessLookupError):  # parar a plataforma não deixa um rclone órfão mexendo no Drive
        os.kill(int(pid_file.read_text()), 0)


# ---- make_drive -----------------------------------------------------------------


def test_make_drive_by_type(tmp_path, monkeypatch):
    d = make_drive(DriveConfig(), tmp_path)
    assert isinstance(d, PastaDrive) and d.root == tmp_path / "dados/drive/CanalDark"
    r = make_drive(DriveConfig(tipo="rclone", remote="meu:", pasta="Canal"), tmp_path)
    assert isinstance(r, RcloneDrive) and (r.remote, r.base) == ("meu:", "Canal")
    monkeypatch.setenv("HOME", str(tmp_path / "casa"))
    assert make_drive(DriveConfig(pasta_local="~/Drive"), tmp_path).root == tmp_path / "casa/Drive/CanalDark"
