"""LaunchAgent do macOS: o plist gerado e os comandos do launchctl (com um `run` falso; roda no macOS e no Linux, não no Windows, que não tem os.getuid)."""
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from canaldark.service import LABEL, install, plist_path, plist_xml, remove

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="o serviço usa o launchd, que só existe no macOS")


class FakeRun:
    """subprocess.run falso: grava cada argv e devolve o código escolhido para o subcomando do launchctl."""

    def __init__(self, codes: dict[str, int] | None = None):
        self.calls: list[list[str]] = []
        self.codes = codes or {}

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        code = self.codes.get(argv[1], 0)
        return subprocess.CompletedProcess(argv, code, "", "Bootstrap failed: 5: Input/output error" if code else "")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def _plist(repo: Path, port: int, ensaio: bool) -> dict:
    return plistlib.loads(plist_xml(repo, repo / ".venv" / "bin" / "canaldark", port, ensaio).encode())


def test_plist_has_keepalive_path_and_pythonpath(tmp_path):
    repo = tmp_path / "Canal Dark & Cia"  # espaço e & no caminho: o XML precisa escapar
    data = _plist(repo, 8123, True)
    assert data["Label"] == "com.canaldark.plataforma"
    assert data["ProgramArguments"] == [str(repo / ".venv/bin/canaldark"), "run", "--porta", "8123", "--ensaio"]
    assert data["WorkingDirectory"] == str(repo)
    assert data["RunAtLoad"] is True and data["KeepAlive"] is True
    env = data["EnvironmentVariables"]
    path = env["PATH"].split(":")
    assert path[0] == "/opt/homebrew/opt/ffmpeg-full/bin"  # o ffmpeg com libass ganha do ffmpeg comum
    assert {"/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"} <= set(path)
    assert env["PYTHONPATH"] == str(repo)  # o macOS esconde os .pth do .venv
    assert data["StandardOutPath"] == str(repo / "dados" / "plataforma.log")
    assert data["StandardErrorPath"] == str(repo / "dados" / "plataforma.err")


def test_plist_without_ensaio_publishes_for_real(tmp_path):
    assert _plist(tmp_path, 8001, False)["ProgramArguments"][1:] == ["run", "--porta", "8001"]


def test_plist_lets_a_stop_finish_the_upload_under_way(tmp_path):
    # o launchd mata o processo ExitTimeOut segundos depois do SIGTERM: a parada espera até UPLOAD_GRACE um envio em
    # andamento terminar (cortado, ele sairia de novo na volta); e uma plataforma que não sobe é religada a cada minuto
    from canaldark.pipeline import STOP_TIMEOUT
    from canaldark.publish.stage import UPLOAD_GRACE

    data = _plist(tmp_path, 8001, False)
    assert (data["ExitTimeOut"], data["ThrottleInterval"]) == (180, 60)
    assert data["ExitTimeOut"] > STOP_TIMEOUT + UPLOAD_GRACE + 30


def test_stop_and_running_ask_launchctl():
    from canaldark import service

    target = f"gui/{os.getuid()}/com.canaldark.plataforma"
    run = FakeRun({"print": 113})  # "Could not find service"
    assert service.running(run=run) is False
    assert service.running(run=FakeRun()) is True
    assert run.calls == [["launchctl", "print", target]]
    run = FakeRun({"bootout": 3})
    service.stop(run=run)  # sem serviço carregado: não falha
    assert run.calls == [["launchctl", "bootout", target]]


def test_plist_path_is_the_user_launch_agent(home):
    assert plist_path() == home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def test_install_writes_and_bootstraps(tmp_path, home):
    repo, run = tmp_path / "repo", FakeRun()
    path = install(repo, 8001, False, run=run)
    assert path == home / "Library/LaunchAgents/com.canaldark.plataforma.plist"
    assert plistlib.loads(path.read_bytes())["ProgramArguments"][1:] == ["run", "--porta", "8001"]
    assert (repo / "dados").is_dir()  # o launchd não cria a pasta dos logs
    uid = os.getuid()
    assert run.calls[0] == ["launchctl", "bootout", f"gui/{uid}/com.canaldark.plataforma"]
    assert run.calls[-1] == ["launchctl", "bootstrap", f"gui/{uid}", str(path)]


def test_install_ignores_bootout_of_a_service_not_loaded(tmp_path, home):
    run = FakeRun({"bootout": 3})  # "No such process": o serviço ainda não estava carregado
    assert install(tmp_path / "repo", 8001, True, run=run).is_file()
    assert run.calls[-1][:2] == ["launchctl", "bootstrap"]


def test_install_reports_bootstrap_failure(tmp_path, home):
    with pytest.raises(RuntimeError, match="Input/output error"):
        install(tmp_path / "repo", 8001, False, run=FakeRun({"bootstrap": 5}))


def test_remove_boots_out_and_deletes_plist(tmp_path, home):
    install(tmp_path / "repo", 8001, False, run=FakeRun())
    run = FakeRun({"bootout": 3})
    remove(run=run)
    assert not plist_path().exists()
    assert run.calls == [["launchctl", "bootout", f"gui/{os.getuid()}/com.canaldark.plataforma"]]
    remove(run=FakeRun())  # de novo, sem plist: não falha
