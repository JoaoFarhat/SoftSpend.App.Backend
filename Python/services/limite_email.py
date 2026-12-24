"""Teto diário do relatório enviado por e-mail (`docs/relatorio-por-email.md`).

Mesmo molde de `limite_ia.py`: contador persistido (tabela `uso_email`, uma
linha por escopo e data UTC), reserva atômica por upsert, commit imediato
quando há vaga e `devolver` quando o envio não aconteceu. Dois escopos,
reservados na mesma transação:

- a conta (`users.id`): `EMAIL_RELATORIO_LIMITE_DIARIO`, padrão 5;
- o servidor inteiro (`geral`): `EMAIL_RELATORIO_LIMITE_GERAL`, padrão 200,
  que protege a cota diária e a reputação do remetente no SES.

`0` desliga o teto daquele escopo. A conta é sempre travada antes do `geral`
(mesma ordem em toda requisição, sem deadlock). Se o `geral` recusa, o
rollback desfaz também a reserva da conta: o pedido recusado não gasta nada.

Como no `limite_ia`, o commit/rollback encerra a transação em andamento: a
rota só chama `contar`/`devolver` sem escrita de domínio pendente (a de
envio é leitura até aqui).
"""

import os
from datetime import date, datetime, timezone

from fastapi import HTTPException
from sqlalchemy import Date, Integer, String, bindparam, text
from sqlalchemy.orm import Session

ESCOPO_GERAL = "geral"

ERRO_LIMITE_CONTA = "daily_email_limit"
ERRO_LIMITE_GERAL = "global_email_limit"

_LIMITE_CONTA = ("EMAIL_RELATORIO_LIMITE_DIARIO", 5)
_LIMITE_GERAL = ("EMAIL_RELATORIO_LIMITE_GERAL", 200)

_PARAMETROS = (
    bindparam("escopo", type_=String(36)),
    bindparam("dia", type_=Date),
    bindparam("teto", type_=Integer),
)

# MySQL: `teto + 1` como sentinela de recusa e releitura com `FOR UPDATE` na
# mesma transação, pelo mesmo motivo do `limite_ia` (CLIENT_FOUND_ROWS faz o
# `rowcount` contar a linha mesmo quando nada muda).
_RESERVA_MYSQL = text(
    """
    INSERT INTO uso_email (escopo, dia, n)
    VALUES (:escopo, :dia, 1)
    ON DUPLICATE KEY UPDATE n = IF(n < :teto, n + 1, :teto + 1)
    """
).bindparams(*_PARAMETROS)

_LEITURA_MYSQL = text(
    """
    SELECT n
    FROM uso_email
    WHERE escopo = :escopo
      AND dia = :dia
    FOR UPDATE
    """
).bindparams(*_PARAMETROS[:2])

_CONSULTA_SQL = text(
    """
    SELECT n
    FROM uso_email
    WHERE escopo = :escopo
      AND dia = :dia
    """
).bindparams(*_PARAMETROS[:2])

# SQLite/PostgreSQL: o teto no WHERE do conflito; `rowcount` 0 é recusa.
_RESERVA_ON_CONFLICT = text(
    """
    INSERT INTO uso_email (escopo, dia, n)
    VALUES (:escopo, :dia, 1)
    ON CONFLICT(escopo, dia)
    DO UPDATE SET n = n + 1
    WHERE n < :teto
    """
).bindparams(*_PARAMETROS)

_DEVOLVER_SQL = text(
    """
    UPDATE uso_email
    SET n = n - 1
    WHERE escopo = :escopo
      AND dia = :dia
      AND n > 0
    """
).bindparams(*_PARAMETROS[:2])


def _teto(variavel_padrao: tuple[str, int]) -> int:
    variavel, padrao = variavel_padrao
    try:
        return int(os.getenv(variavel, str(padrao)))
    except ValueError:
        return padrao


def _hoje() -> date:
    return datetime.now(timezone.utc).date()


def _escopos(user_id: str) -> list[tuple[str, int, str]]:
    """(escopo, teto, erro) na ordem de trava: conta, depois `geral`."""
    return [
        (user_id, _teto(_LIMITE_CONTA), ERRO_LIMITE_CONTA),
        (ESCOPO_GERAL, _teto(_LIMITE_GERAL), ERRO_LIMITE_GERAL),
    ]


def _reservar(db: Session, dialeto: str, escopo: str, dia: date, teto: int) -> bool:
    parametros = {"escopo": escopo, "dia": dia, "teto": teto}
    if dialeto == "mysql":
        db.execute(_RESERVA_MYSQL, parametros)
        return db.execute(_LEITURA_MYSQL, parametros).scalar_one() <= teto
    if dialeto in {"sqlite", "postgresql"}:
        return db.execute(_RESERVA_ON_CONFLICT, parametros).rowcount > 0
    raise RuntimeError(f"Teto de e-mail sem upsert para o banco {dialeto!r}")


def conferir_vaga(db: Session, user_id: str, hoje: date | None = None) -> None:
    """Recusa cedo quem já está no teto; a reserva de verdade é o `contar`."""
    dia = hoje or _hoje()
    for escopo, teto, erro in _escopos(user_id):
        if teto <= 0:
            continue
        n = db.execute(_CONSULTA_SQL, {"escopo": escopo, "dia": dia}).scalar()
        if n is not None and n >= teto:
            raise HTTPException(status_code=429, detail=erro)


def contar(db: Session, user_id: str, hoje: date | None = None) -> date:
    """Reserva um envio da conta e um do servidor; sem vaga, 429.

    Devolve a data UTC usada na chave, para o `devolver` cair no mesmo dia
    mesmo se a virada UTC acontecer durante o envio.
    """
    dia = hoje or _hoje()
    dialeto = db.get_bind().dialect.name
    for escopo, teto, erro in _escopos(user_id):
        if teto <= 0:
            continue
        if not _reservar(db, dialeto, escopo, dia, teto):
            # Desfaz a sentinela do MySQL e a reserva da conta já feita.
            db.rollback()
            raise HTTPException(status_code=429, detail=erro)
    # A vaga fica gravada mesmo se a rota levantar depois do envio.
    db.commit()
    return dia


def devolver(db: Session, user_id: str, hoje: date) -> None:
    """Devolve a reserva de um envio que o SES não aceitou."""
    for escopo, teto, _ in _escopos(user_id):
        if teto <= 0:
            continue
        db.execute(_DEVOLVER_SQL, {"escopo": escopo, "dia": hoje})
    # Sem commit próprio, o rollback do `get_db` no erro desfaria a devolução.
    db.commit()
