"""LaunchAgent do macOS: liga a plataforma junto com o Mac e a reinicia se ela cair."""
from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

LABEL = "com.canaldark.plataforma"
# o ffmpeg-full (com libass, para o karaokê) não entra no PATH do Homebrew, e o launchd não lê o PATH do terminal
PATH = "/opt/homebrew/opt/ffmpeg-full/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
# segundos entre o SIGTERM e o SIGKILL do launchd: a parada espera até 2 min (UPLOAD_GRACE da publicação) um envio em
# andamento terminar, porque um envio cortado pode virar post e sair de novo na volta
EXIT_TIMEOUT = 180
THROTTLE = 60  # quem cai ao subir (pasta ocupada, config quebrada) é religado a cada minuto, não a cada 10 s


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def plist_xml(repo: Path, executable: Path, port: int, ensaio: bool) -> str:
    """O plist do LaunchAgent: `canaldark run --porta N [--ensaio]` na pasta do repositório, sempre ligado."""
    args = [str(executable), "run", "--porta", str(port), *(["--ensaio"] if ensaio else [])]
    data = {
        "Label": LABEL,
        "ProgramArguments": args,
        "WorkingDirectory": str(repo),
        # o macOS esconde os .pth do .venv (flag hidden), então o pacote vem do PYTHONPATH
        "EnvironmentVariables": {"PATH": PATH, "PYTHONPATH": str(repo)},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ExitTimeOut": EXIT_TIMEOUT,
        "ThrottleInterval": THROTTLE,
        "StandardOutPath": str(repo / "dados" / "plataforma.log"),
        "StandardErrorPath": str(repo / "dados" / "plataforma.err"),
    }
    return plistlib.dumps(data, sort_keys=False).decode()


def _target() -> str:
    return f"gui/{os.getuid()}/{LABEL}"


def install(repo: Path, port: int, ensaio: bool, run=subprocess.run) -> Path:
    """Grava o plist e (re)carrega o serviço no launchd; devolve o caminho do plist."""
    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    (repo / "dados").mkdir(parents=True, exist_ok=True)  # o launchd abre os logs, mas não cria a pasta
    path.write_text(plist_xml(repo, repo / ".venv" / "bin" / "canaldark", port, ensaio), encoding="utf-8")
    stop(run)
    done = run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], capture_output=True, text=True)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip() or "sem detalhes"
        raise RuntimeError(f"o launchctl recusou o serviço (código {done.returncode}): {detail}; "
                           "tente de novo em alguns segundos")
    return path


def stop(run=subprocess.run) -> None:
    """Para o serviço (o launchd manda SIGTERM e espera até EXIT_TIMEOUT); o plist fica. Sem serviço carregado, o
    launchctl falha, e tudo bem."""
    run(["launchctl", "bootout", _target()], capture_output=True, text=True)


def running(run=subprocess.run) -> bool:
    """True enquanto o launchd tem o serviço carregado, inclusive enquanto ele termina de parar."""
    return run(["launchctl", "print", _target()], capture_output=True, text=True).returncode == 0


def remove(run=subprocess.run) -> None:
    """Para o serviço e apaga o plist; sem serviço instalado, não faz nada."""
    stop(run)
    plist_path().unlink(missing_ok=True)
