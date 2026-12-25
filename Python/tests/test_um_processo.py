"""A API precisa continuar rodando em um único processo.

`services/limite_login.py` (trava de senha por conta) e
`services/cotacao_service.py` (cache de 10 minutos de dia sem boletim)
guardam estado em memória. Com mais de um worker, cada processo teria uma
cópia própria desses contadores e a trava de login aceitaria mais tentativas
do que o teto da conta.
"""

import re
import shlex
from pathlib import Path

_RAIZ = Path(__file__).resolve().parents[2]
_SERVICE = _RAIZ / "deploy" / "ec2" / "softspend.service"
_PROCFILE = _RAIZ / "Python" / "Procfile"
_MOTIVO = (
    "A API precisa rodar em um processo só: services/limite_login.py "
    "(trava de senha por conta) e services/cotacao_service.py (cache de "
    "10 minutos de dia sem boletim) guardam estado em memória."
)


def _execstart() -> str:
    for linha in _SERVICE.read_text(encoding="utf-8").splitlines():
        if linha.startswith("ExecStart="):
            return linha.removeprefix("ExecStart=").strip()
    raise AssertionError(f"ExecStart ausente em {_SERVICE}")


def _comando_web_procfile() -> str:
    for linha in _PROCFILE.read_text(encoding="utf-8").splitlines():
        if linha.startswith("web:"):
            return linha.split(":", 1)[1].strip()
    raise AssertionError(f"processo web ausente em {_PROCFILE}")


def _tokens(comando: str) -> list[str]:
    return shlex.split(comando, posix=True)


def _tem_workers(tokens: list[str]) -> bool:
    return any(
        token == "--workers"
        or token.startswith("--workers=")
        or token == "-w"
        or re.fullmatch(r"-w\d+", token) is not None
        for token in tokens
    )


def _usa_gunicorn(tokens: list[str]) -> bool:
    return any(
        token == "gunicorn" or token.endswith("/gunicorn") for token in tokens
    ) or any(
        tokens[i] == "-m" and tokens[i + 1] == "gunicorn"
        for i in range(len(tokens) - 1)
    )


def test_execstart_nao_usa_gunicorn():
    tokens = _tokens(_execstart())
    assert not _usa_gunicorn(tokens), (
        f"deploy/ec2/softspend.service não pode usar gunicorn. {_MOTIVO}"
    )


def test_execstart_do_uvicorn_nao_tem_workers():
    tokens = _tokens(_execstart())
    assert not _tem_workers(tokens), (
        "deploy/ec2/softspend.service não pode passar --workers/-w ao "
        f"uvicorn. {_MOTIVO}"
    )


def test_procfile_do_uvicorn_nao_tem_workers():
    tokens = _tokens(_comando_web_procfile())
    assert not _tem_workers(tokens), (
        "Python/Procfile não pode passar --workers/-w ao uvicorn. "
        f"{_MOTIVO}"
    )
