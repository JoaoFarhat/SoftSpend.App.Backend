"""Custo em consultas da conciliação em lote do Open Finance.

A importação de uma fatura chama `conciliar_usuario` com todo o histórico de
gastos ainda sem vínculo. Consultar o dia, o vínculo e as compras candidatas
de cada gasto transformava uma fatura em centenas de SELECTs.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

USER_A = "user-1"
DIA = date(2026, 10, 1)


def _meia_noite(d: date) -> datetime:
    return datetime.combine(d, time.min, tzinfo=timezone.utc)


def _base(session):
    import models

    session.add(
        models.User(
            id=USER_A,
            nome="A",
            username="a",
            email="a@e.com",
            senha_hash="hash",
        )
    )
    ciclo = models.Ciclo(id_usuario=USER_A, titulo="Viagem")
    dia = models.Dia(
        ciclo=ciclo,
        data=_meia_noite(DIA),
        data_dia=DIA,
        saldo=Decimal("100.00"),
    )
    cartao = models.CreditCardAccount(
        user_id=USER_A, origem="FATURA", account_id="fatura:conta"
    )
    session.add_all([ciclo, cartao])
    session.flush()
    return dia, cartao


def _gasto(dia, titulo, valor):
    import models

    return models.Gasto(
        dia=dia,
        titulo=titulo,
        valor=Decimal(str(valor)),
        categoria="ALIMENTACAO",
    )


def _transacao(
    cartao, transaction_id, descricao, valor, quando=None, tipo="DEBIT"
):
    import models

    return models.CreditCardTransaction(
        cartao=cartao,
        user_id=USER_A,
        transaction_id=transaction_id,
        description=descricao,
        amount=Decimal(str(valor)),
        date=quando or _meia_noite(DIA),
        type=tipo,
    )


def test_conciliar_100_gastos_le_as_transacoes_uma_vez():
    import models
    from database import Base
    from services import open_finance_reconciliation_service

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        dia, cartao = _base(session)
        gasto_auto = _gasto(dia, "LOJA UNICA", "30.00")
        gasto_empate = _gasto(dia, "LOJA EMPATE", "40.00")
        gastos_sem_candidato = [
            _gasto(dia, f"GASTO {indice}", f"{1000 + indice}.00")
            for indice in range(98)
        ]
        transacao_auto = _transacao(
            cartao, "tx-auto", "LOJA UNICA", "30.00"
        )
        transacao_empate_a = _transacao(
            cartao, "tx-empate-a", "LOJA EMPATE", "40.00"
        )
        transacao_empate_b = _transacao(
            cartao, "tx-empate-b", "LOJA EMPATE", "40.00"
        )
        session.add_all(
            [
                gasto_auto,
                gasto_empate,
                transacao_auto,
                transacao_empate_a,
                transacao_empate_b,
            ]
            + gastos_sem_candidato
        )
        session.flush()
        transacao_auto_id = transacao_auto.id
        transacoes_empate_ids = {
            transacao_empate_a.id,
            transacao_empate_b.id,
        }
        session.commit()

        consultas = []

        def contar(conn, cursor, statement, parameters, context, executemany):
            consultas.append(statement)

        event.listen(engine, "before_cursor_execute", contar)
        try:
            total = open_finance_reconciliation_service.conciliar_usuario(
                session, USER_A
            )
        finally:
            event.remove(engine, "before_cursor_execute", contar)

        assert total == 2
        assert len(consultas) <= 10, consultas
        assert gasto_auto.open_finance_status == "AUTO_MATCHED"
        assert (
            gasto_auto.open_finance_match.cartao_transacao_id
            == transacao_auto_id
        )
        assert gasto_empate.open_finance_status == "REVIEW"
        assert gasto_empate.open_finance_match.score == 100

        escolhida = gasto_empate.open_finance_match.cartao_transacao_id
        assert escolhida in transacoes_empate_ids
        restante = (transacoes_empate_ids - {escolhida}).pop()
        assert (
            session.get(models.CreditCardTransaction, restante)
            .open_finance_match
            is None
        )


def test_transacao_vinculada_sai_dos_candidatos_do_proximo_gasto():
    from database import Base
    from services import open_finance_reconciliation_service

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        dia, cartao = _base(session)
        gastos = [
            _gasto(dia, "LOJA EMPATE", "40.00"),
            _gasto(dia, "LOJA EMPATE", "40.00"),
        ]
        transacoes = [
            _transacao(cartao, "tx-empate-a", "LOJA EMPATE", "40.00"),
            _transacao(cartao, "tx-empate-b", "LOJA EMPATE", "40.00"),
        ]
        session.add_all(gastos + transacoes)
        session.commit()

        total = open_finance_reconciliation_service.conciliar_usuario(
            session, USER_A
        )

        assert total == 2
        assert sorted(g.open_finance_status for g in gastos) == [
            "AUTO_MATCHED",
            "REVIEW",
        ]
        assert {g.open_finance_match.score for g in gastos} == {100}
        assert {
            g.open_finance_match.cartao_transacao_id for g in gastos
        } == {t.id for t in transacoes}


def test_indice_em_memoria_tem_os_candidatos_e_a_ordem_da_consulta():
    from database import Base
    from repositories import open_finance_repository
    from services import open_finance_reconciliation_service as servico

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        dia, cartao = _base(session)
        gasto = _gasto(dia, "LOJA", "50.00")

        def em(deslocamento, hora=0):
            return datetime.combine(
                DIA + timedelta(days=deslocamento),
                time(hora),
                tzinfo=timezone.utc,
            )

        transacoes = [
            _transacao(cartao, "antes-fora", "LOJA", "50.00", em(-2, 23)),
            _transacao(cartao, "antes-no-limite", "LOJA", "50.00", em(-1)),
            _transacao(cartao, "mesmo-dia", "LOJA", "50.00", em(0, 12)),
            _transacao(cartao, "depois-no-limite", "LOJA", "50.00", em(5, 23)),
            _transacao(cartao, "depois-fora", "LOJA", "50.00", em(6)),
            _transacao(cartao, "tipo-nulo", "LOJA", "50.00", em(0), tipo=None),
            _transacao(cartao, "credito", "LOJA", "50.00", em(0), tipo="CREDIT"),
            _transacao(cartao, "valor-diferente", "LOJA", "51.00", em(0)),
        ]
        session.add_all([gasto] + transacoes)
        session.commit()

        esperado = servico._candidatos(session, gasto, USER_A)
        indice = servico._TransacoesSemMatch(
            open_finance_repository.listar_transacoes_sem_match(
                session, USER_A
            )
        )
        assert [t.id for t in indice.para_gasto(gasto)] == [
            t.id for t in esperado
        ]
        assert [t.transaction_id for t in indice.para_gasto(gasto)] == [
            "antes-no-limite",
            "tipo-nulo",
            "mesmo-dia",
            "depois-no-limite",
        ]


def test_vinculo_invalido_e_desfeito_e_compra_volta_para_o_indice():
    import models
    from database import Base
    from services import open_finance_reconciliation_service

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        dia, cartao = _base(session)
        gasto_errado = _gasto(dia, "LOJA", "50.00")
        gasto_certo = _gasto(dia, "LOJA", "30.00")
        transacao = _transacao(cartao, "tx", "LOJA", "30.00")
        session.add_all([gasto_errado, gasto_certo, transacao])
        session.flush()
        session.add(
            models.ExpenseTransactionMatch(
                gasto_id=gasto_errado.id,
                cartao_transacao_id=transacao.id,
                status="AUTO_MATCHED",
                score=100,
                method="RULES",
            )
        )
        session.commit()

        total = open_finance_reconciliation_service.conciliar_usuario(
            session, USER_A
        )

        assert total == 1
        assert gasto_errado.open_finance_match is None
        assert gasto_certo.open_finance_status == "AUTO_MATCHED"
        assert (
            gasto_certo.open_finance_match.cartao_transacao_id == transacao.id
        )
        assert session.query(models.ExpenseTransactionMatch).count() == 1
