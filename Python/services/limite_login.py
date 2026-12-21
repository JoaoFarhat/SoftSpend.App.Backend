"""Limite de erros de senha por conta no login.

Contador em memória de propósito: a API roda em um único processo na EC2.
Restart/deploy zera a contagem e, se um dia houver mais de um processo atendendo
login, este contador precisa sair da memória para um armazenamento comum.

A chave é o SHA-256 do e-mail validado e posto inteiro em minúsculas — espaços
aparados e domínio canonicalizado antes — para que variações de maiúsculas da
mesma conta compartilhem a contagem. O endereço nunca é gravado nem vai para o
log. Cada chave guarda só os instantes das senhas erradas dos últimos 15
minutos; com 10, a tentativa seguinte de login é bloqueada antes de conferir a
senha. O mapa tem no máximo 50 mil chaves e descarta as mais velhas.
"""

import hashlib
import math
import threading
import time
from collections import OrderedDict, deque

from email_validator import EmailNotValidError, validate_email

MAX_ERROS = 10
JANELA_SEGUNDOS = 15 * 60
MAX_CHAVES = 50_000

_lock = threading.Lock()
_tentativas: OrderedDict[str, deque[float]] = OrderedDict()


def _agora() -> float:
    return time.monotonic()


def _normalizar_email(email: str) -> str:
    """E-mail validado e posto inteiro em minúsculas para a chave da conta."""
    try:
        return validate_email(
            email.strip(), check_deliverability=False
        ).normalized.lower()
    except EmailNotValidError:
        return email.strip().lower()


def _chave_email(email: str) -> str:
    return hashlib.sha256(_normalizar_email(email).encode("utf-8")).hexdigest()


def _podar(tentativas: deque[float], agora: float) -> None:
    corte = agora - JANELA_SEGUNDOS
    while tentativas and tentativas[0] <= corte:
        tentativas.popleft()


def espera_bloqueio(email: str) -> int | None:
    """Segundos até destravar a conta, ou `None` quando pode tentar.

    A consulta não conta como erro nem renova a janela: um atacante que insiste
    durante o bloqueio não adia a liberação.
    """
    agora = _agora()
    chave = _chave_email(email)
    with _lock:
        tentativas = _tentativas.get(chave)
        if tentativas is None:
            return None
        _podar(tentativas, agora)
        if not tentativas:
            del _tentativas[chave]
            return None
        if len(tentativas) < MAX_ERROS:
            return None
        indice_liberacao = len(tentativas) - MAX_ERROS
        faltam = tentativas[indice_liberacao] + JANELA_SEGUNDOS - agora
        return max(1, math.ceil(faltam))


def registrar_erro(email: str) -> None:
    """Conta uma senha errada do e-mail, exista conta ou não."""
    agora = _agora()
    chave = _chave_email(email)
    with _lock:
        tentativas = _tentativas.get(chave)
        if tentativas is None:
            tentativas = deque()
            _tentativas[chave] = tentativas
        else:
            _podar(tentativas, agora)
        tentativas.append(agora)
        while len(_tentativas) > MAX_CHAVES:
            _tentativas.popitem(last=False)


def zerar(email: str) -> None:
    """Zera a contagem depois de login certo ou senha redefinida com sucesso."""
    chave = _chave_email(email)
    with _lock:
        _tentativas.pop(chave, None)


def limpar() -> None:
    """Esvazia o contador; existe para isolar testes."""
    with _lock:
        _tentativas.clear()
