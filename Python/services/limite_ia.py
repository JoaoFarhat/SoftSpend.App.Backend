"""Teto diário de leituras por IA por usuário (`docs/publicacao.md` §3).

Contador persistido na tabela `uso_ia`, uma linha por (usuário, tipo, data
UTC). Como fica no MySQL, deploy/restart não zera a cota e o mesmo teto vale
para todos os workers/processos. Cobre só as rotas que chamam o Claude:
`POST /gastos/extrair` (tipo `comprovante`) e `POST /api/faturas/ler` com PDF
(tipo `fatura`; OFX e CSV não passam por IA e não contam).

A reserva é um upsert dentro de uma transação curta: o contador final só sobe
enquanto há vaga, então duas requisições simultâneas não leem o mesmo número e
passam juntas do teto. Havendo vaga, o `contar` commita na hora: um erro
depois da chamada à IA (422/500 com a IA já respondida) faz o `get_db`
desfazer a transação da requisição, mas não a cota gasta. Esse commit encerra
a transação em andamento; por isso, as rotas só podem chamar
`contar`/`devolver` enquanto não tiverem escrita de domínio pendente — hoje
as duas são leituras até esse ponto.

`devolver` desfaz uma contagem quando a leitura não aconteceu (sem chave,
sem crédito, chave inválida, 429, fora do ar, rede, ou qualquer erro antes
de o Claude atender): a vaga do dia só fica gasta quando a IA respondeu.
Quem chama `contar` e `devolver` é só o `services/leitura_ia.py`; as rotas
não mexem na cota.
"""

import os
from datetime import date, datetime, timezone

from fastapi import HTTPException
from sqlalchemy import Date, Integer, String, bindparam, text
from sqlalchemy.orm import Session

COMPROVANTE = "comprovante"
FATURA = "fatura"

_TETOS = {
    COMPROVANTE: ("IA_LIMITE_DIARIO_COMPROVANTE", 60),
    FATURA: ("IA_LIMITE_DIARIO_FATURA", 10),
}

_PARAMETROS = (
    bindparam("usuario_id", type_=String(36)),
    bindparam("tipo", type_=String(20)),
    bindparam("dia", type_=Date),
    bindparam("teto", type_=Integer),
)

# MySQL: um único comando cria a linha ou incrementa o contador existente. A
# decisão não pode sair do `rowcount`: o SQLAlchemy liga CLIENT_FOUND_ROWS no
# PyMySQL e, com essa flag, uma linha encontrada conta como 1 mesmo quando o
# UPDATE não muda valor nenhum. Por isso a recusa usa `teto + 1` como sentinela
# temporária e o valor é relido na mesma transação. A vaga que chega exatamente
# ao teto termina com `n == teto` e passa; sem vaga, `n > teto` e o rollback do
# `contar` desfaz a sentinela antes do 429. O lock da linha, segurado até o
# commit/rollback, impede que outra requisição mude o contador entre o
# incremento e a leitura.
_RESERVA_MYSQL = text(
    """
    INSERT INTO uso_ia (usuario_id, tipo, dia, n)
    VALUES (:usuario_id, :tipo, :dia, 1)
    ON DUPLICATE KEY UPDATE n = IF(n < :teto, n + 1, :teto + 1)
    """
).bindparams(*_PARAMETROS)

_LEITURA_MYSQL = text(
    """
    SELECT n
    FROM uso_ia
    WHERE usuario_id = :usuario_id
      AND tipo = :tipo
      AND dia = :dia
    FOR UPDATE
    """
).bindparams(*_PARAMETROS[:3])

# SQLite/PostgreSQL: o mesmo upsert, com o teto no WHERE do conflito. Nele o
# `rowcount` é 0 quando a condição não deixa o incremento acontecer, inclusive
# no SQLite — por isso a forma é diferente da do MySQL, mas a garantia é a
# mesma: ou a vaga é reservada atomicamente, ou nada muda.
_RESERVA_ON_CONFLICT = text(
    """
    INSERT INTO uso_ia (usuario_id, tipo, dia, n)
    VALUES (:usuario_id, :tipo, :dia, 1)
    ON CONFLICT(usuario_id, tipo, dia)
    DO UPDATE SET n = n + 1
    WHERE n < :teto
    """
).bindparams(*_PARAMETROS)

_DEVOLVER_SQL = text(
    """
    UPDATE uso_ia
    SET n = n - 1
    WHERE usuario_id = :usuario_id
      AND tipo = :tipo
      AND dia = :dia
      AND n > 0
    """
).bindparams(*_PARAMETROS[:3])


def _teto(tipo: str) -> int:
    """Teto do tipo, lido da variável a cada chamada. `0` desliga."""
    variavel, padrao = _TETOS[tipo]
    try:
        return int(os.getenv(variavel, str(padrao)))
    except ValueError:
        return padrao


def _hoje() -> date:
    return datetime.now(timezone.utc).date()


def _reserva_sql(dialeto: str):
    if dialeto == "mysql":
        return _RESERVA_MYSQL
    if dialeto in {"sqlite", "postgresql"}:
        return _RESERVA_ON_CONFLICT
    raise RuntimeError(f"Teto diário de IA sem upsert para o banco {dialeto!r}")


def contar(db: Session, user_id: str, tipo: str, hoje: date | None = None) -> date:
    """Conta uma leitura de IA do usuário; estourado, responde 429.

    O pedido recusado não gasta cota: o contador só sobe quando ainda há
    vaga. `hoje` existe para o teste injetar outra data UTC.

    Devolve a data UTC usada na chave: quem chama `devolver` repassa essa
    data para a devolução cair no mesmo dia mesmo se a virada UTC
    acontecer no meio da chamada.
    """
    dia = hoje or _hoje()
    teto = _teto(tipo)
    if teto <= 0:
        return dia

    parametros = {
        "usuario_id": user_id,
        "tipo": tipo,
        "dia": dia,
        "teto": teto,
    }
    dialeto = db.get_bind().dialect.name
    resultado = db.execute(_reserva_sql(dialeto), parametros)
    if dialeto == "mysql":
        n = db.execute(_LEITURA_MYSQL, parametros).scalar_one()
        if n > teto:
            # O rollback precisa acontecer aqui, e não só no `get_db`: sem ele
            # uma sessão usada fora da FastAPI poderia commitar a sentinela
            # `teto + 1` junto com outra escrita.
            db.rollback()
            raise HTTPException(status_code=429, detail="daily_ai_limit")
    elif resultado.rowcount == 0:
        raise HTTPException(status_code=429, detail="daily_ai_limit")
    # A vaga precisa ficar gravada mesmo se a rota levantar depois (422/500
    # com a IA já respondida): como em `redefinicao_senha_service`, o commit
    # é aqui porque o `get_db` desfaria a contagem junto com o erro.
    db.commit()
    return dia


def devolver(db: Session, user_id: str, tipo: str, hoje: date | None = None) -> None:
    """Devolve uma leitura cuja chamada à IA não teve resposta.

    Desce 1 na mesma chave do dia usada pelo `contar`, nunca abaixo de 0.
    Com o teto desligado (`0`) o `contar` não contou nada, então não há o
    que devolver.
    """
    if _teto(tipo) <= 0:
        return

    parametros = {
        "usuario_id": user_id,
        "tipo": tipo,
        "dia": hoje or _hoje(),
    }
    db.execute(_DEVOLVER_SQL, parametros)
    # A devolução também acontece numa rota que está levantando erro; sem
    # commit próprio o rollback do `get_db` a desfaria e a vaga ficaria presa.
    db.commit()
