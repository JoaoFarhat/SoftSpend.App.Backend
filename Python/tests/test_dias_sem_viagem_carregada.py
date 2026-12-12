"""Carga da viagem na conferência de dono/diária das rotas de dia.

A viagem tem gasto, vínculo e transação fora da página medida. A listagem usa
uma página vazia de propósito: sem dia na página, ela não precisa ler gasto
nenhum; qualquer SELECT nessas tabelas denuncia carga fora da página (a
conferência antiga do ciclo ou um join cego). As chamadas são medidas no
service, antes da serialização do FastAPI — uma página com dias precisa
devolver os gastos no corpo.
"""

from contextlib import contextmanager
from decimal import Decimal

from sqlalchemy import event

import models
from dtos.dia import DiaRequest
from services import dia_service
from test_core_api import (  # noqa: F401  (`ambiente` é o fixture do core)
    USER_A,
    _ciclo_payload,
    _dia_payload,
    _gasto_payload,
    ambiente,
)


def _viagem_com_gasto_e_match(ambiente) -> dict:  # noqa: F811
    client = ambiente.como(USER_A)
    resposta_ciclo = client.post("/ciclos", json=_ciclo_payload())
    assert resposta_ciclo.status_code == 200
    ciclo = resposta_ciclo.json()
    resposta_dia = client.post(
        f"/ciclos/{ciclo['id']}/dias", json=_dia_payload()
    )
    assert resposta_dia.status_code == 200
    dia = resposta_dia.json()
    resposta_gasto = client.post(
        f"/dias/{dia['id']}/gastos", json=_gasto_payload()
    )
    assert resposta_gasto.status_code == 200
    gasto = resposta_gasto.json()

    session = ambiente.session
    cartao = models.CreditCardAccount(
        user_id=USER_A, account_id="acc-dias-sem-carga", name="Cartão"
    )
    session.add(cartao)
    session.flush()
    transacao = models.CreditCardTransaction(
        cartao_id=cartao.id,
        user_id=USER_A,
        transaction_id="tx-dias-sem-carga",
        description="Almoço",
        amount=Decimal("25.50"),
    )
    session.add(transacao)
    session.flush()
    session.add(
        models.ExpenseTransactionMatch(
            gasto_id=gasto["id"],
            cartao_transacao_id=transacao.id,
            status="REVIEW",
            score=70,
            method="RULES",
        )
    )
    session.commit()
    return ciclo


@contextmanager
def _medir_selects(ambiente):  # noqa: F811
    selects = []

    def contar(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement.lower())

    engine = ambiente.session.get_bind()
    event.listen(engine, "before_cursor_execute", contar)
    try:
        yield selects
    finally:
        event.remove(engine, "before_cursor_execute", contar)


def _contar_tabela(selects, tabela: str) -> int:
    return sum(tabela in statement for statement in selects)


def _conferir_sem_carga_da_viagem(selects):
    assert selects
    assert _contar_tabela(selects, "gastos_dia") == 0
    assert _contar_tabela(selects, "expense_transaction_matches") == 0
    assert _contar_tabela(selects, "credit_card_transactions") == 0


def test_criar_e_listar_dias_nao_carregam_a_viagem_na_conferencia(
    ambiente,  # noqa: F811
):
    ciclo = _viagem_com_gasto_e_match(ambiente)

    db = ambiente.sessionmaker()
    try:
        with _medir_selects(ambiente) as selects_criar:
            criado = dia_service.criar_dia(
                db,
                ciclo["id"],
                DiaRequest(**_dia_payload("dia-medido", "2026-11-02T00:00:00Z")),
                USER_A,
            )
            assert criado.saldo == Decimal("100.00")
    finally:
        db.close()
    _conferir_sem_carga_da_viagem(selects_criar)

    db = ambiente.sessionmaker()
    try:
        with _medir_selects(ambiente) as selects_listar:
            dias = dia_service.listar_dias_por_ciclo(
                db, ciclo["id"], USER_A, skip=100, limit=20
            )
            assert dias == []
    finally:
        db.close()
    _conferir_sem_carga_da_viagem(selects_listar)
