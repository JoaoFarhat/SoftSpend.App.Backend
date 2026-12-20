"""`client_id` repetido dentro do mesmo `POST /ciclos/{id}/dias/lote`.

Antes, dois itens novos com o mesmo `client_id` esbarravam no unique
`uix_dia_client_id_ciclo` na gravação: o savepoint desfazia os dois, a
releitura não achava nada e o erro virava 500 — e um único item repetido
fazia o app marcar a viagem inteira como falha, com espera. Agora o item
repetido reusa o dia montado para o primeiro e a resposta mantém a ordem
pedida, com o mesmo dia nas duas posições.
"""

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import event

import models
from test_core_api import (  # noqa: F401  (`ambiente` é o fixture do core)
    USER_A,
    _ciclo_payload,
    _dia_payload,
    ambiente,
)


def _criar_ciclo(client) -> dict:
    resposta = client.post("/ciclos", json=_ciclo_payload())
    assert resposta.status_code == 200
    return resposta.json()


def test_lote_com_client_id_repetido_cria_um_dia_so(ambiente):  # noqa: F811
    """Lote `[X, Y, X]` novo: 3 itens na resposta, o 1º e o 3º com o mesmo
    `id`, e só 2 dias no banco."""
    client = ambiente.como(USER_A)
    ciclo = _criar_ciclo(client)

    resposta = client.post(
        f"/ciclos/{ciclo['id']}/dias/lote",
        json=[
            _dia_payload("dia-x", "2026-11-01T00:00:00Z"),
            _dia_payload("dia-y", "2026-11-02T00:00:00Z"),
            _dia_payload("dia-x", "2026-11-03T00:00:00Z"),
        ],
    )

    assert resposta.status_code == 200
    corpo = resposta.json()
    assert len(corpo) == 3
    assert corpo[0]["id"] == corpo[2]["id"]
    assert corpo[0]["id"] != corpo[1]["id"]

    dias = ambiente.session.query(models.Dia).all()
    assert len(dias) == 2
    assert all(dia.saldo == Decimal("100.00") for dia in dias)


def test_reenvio_do_lote_com_repetido_devolve_os_mesmos_dias(ambiente):  # noqa: F811
    client = ambiente.como(USER_A)
    ciclo = _criar_ciclo(client)
    lote = [
        _dia_payload("dia-x", "2026-11-01T00:00:00Z"),
        _dia_payload("dia-y", "2026-11-02T00:00:00Z"),
        _dia_payload("dia-x", "2026-11-03T00:00:00Z"),
    ]

    ids = [d["id"] for d in client.post(
        f"/ciclos/{ciclo['id']}/dias/lote", json=lote
    ).json()]

    resposta = client.post(f"/ciclos/{ciclo['id']}/dias/lote", json=lote)

    assert resposta.status_code == 200
    assert [d["id"] for d in resposta.json()] == ids
    assert ambiente.session.query(models.Dia).count() == 2


def test_lote_repete_client_id_ja_gravado_devolve_o_existente(ambiente):  # noqa: F811
    """`X` já gravado antes e repetido duas vezes no lote: o dia existente
    volta nas duas posições."""
    client = ambiente.como(USER_A)
    ciclo = _criar_ciclo(client)
    dia = client.post(
        f"/ciclos/{ciclo['id']}/dias",
        json=_dia_payload("dia-x", "2026-11-01T00:00:00Z"),
    ).json()

    resposta = client.post(
        f"/ciclos/{ciclo['id']}/dias/lote",
        json=[
            _dia_payload("dia-x", "2026-11-01T00:00:00Z"),
            _dia_payload("dia-x", "2026-11-02T00:00:00Z"),
        ],
    )

    assert resposta.status_code == 200
    assert [d["id"] for d in resposta.json()] == [dia["id"], dia["id"]]
    assert ambiente.session.query(models.Dia).count() == 1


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


def _lote_100_dias(inicio: date):
    return [
        {
            **_dia_payload(
                f"dia-{indice}",
                f"{inicio + timedelta(days=indice)}T00:00:00Z",
            ),
            "data_local": (inicio + timedelta(days=indice)).isoformat(),
        }
        for indice in range(100)
    ]


def _gravar_2_gastos_por_dia(ambiente, ciclo_id: int, dias: list[dict], inicio: date):
    sessao = ambiente.session
    ciclo = sessao.get(models.Ciclo, ciclo_id)
    ciclo.gasto_total = Decimal("2000.00")

    gastos_para_match = []
    for indice, dia in enumerate(dias):
        gastos = [
            models.Gasto(
                client_id=f"gasto-{indice}-{numero}",
                dia_id=dia["id"],
                titulo=f"Gasto {indice}-{numero}",
                valor=Decimal("10.00"),
                categoria="ALIMENTACAO",
            )
            for numero in (1, 2)
        ]
        if indice == 0:
            gastos_para_match = gastos
        sessao.add_all(gastos)
    sessao.query(models.Dia).filter(
        models.Dia.id.in_([dia["id"] for dia in dias])
    ).update(
        {models.Dia.saldo: models.Dia.saldo - Decimal("20.00")},
        synchronize_session=False,
    )
    sessao.flush()

    cartao = models.CreditCardAccount(
        user_id=USER_A, account_id="acc-lote-repetido", name="Cartão"
    )
    sessao.add(cartao)
    sessao.flush()
    for numero, gasto in enumerate(gastos_para_match, start=1):
        transacao = models.CreditCardTransaction(
            cartao_id=cartao.id,
            user_id=USER_A,
            transaction_id=f"tx-lote-repetido-{numero}",
            description=f"Gasto 0-{numero}",
            amount=Decimal("10.00"),
            date=datetime.combine(inicio, time.min, tzinfo=timezone.utc),
        )
        sessao.add(transacao)
        sessao.flush()
        sessao.add(
            models.ExpenseTransactionMatch(
                gasto_id=gasto.id,
                cartao_transacao_id=transacao.id,
                status="REVIEW",
                score=70,
                method="RULES",
            )
        )
    sessao.commit()


def test_reenvio_de_100_dias_com_gastos_faz_no_maximo_6_selects(ambiente):  # noqa: F811
    client = ambiente.como(USER_A)
    ciclo = client.post("/ciclos", json=_ciclo_payload()).json()
    inicio = date(2026, 11, 1)
    lote = _lote_100_dias(inicio)

    primeiro = client.post(f"/ciclos/{ciclo['id']}/dias/lote", json=lote)
    assert primeiro.status_code == 200
    assert len(primeiro.json()) == 100
    assert all(dia["gastos"] == [] for dia in primeiro.json())

    _gravar_2_gastos_por_dia(ambiente, ciclo["id"], primeiro.json(), inicio)

    referencia = client.get(f"/ciclos/{ciclo['id']}/dias", params={"limit": 100})
    assert referencia.status_code == 200
    assert len(referencia.json()) == 100

    with _medir_selects(ambiente) as selects:
        segundo = client.post(f"/ciclos/{ciclo['id']}/dias/lote", json=lote)

    assert segundo.status_code == 200
    assert len(segundo.json()) == 100
    assert all(len(dia["gastos"]) == 2 for dia in segundo.json())
    assert all(
        gasto["open_finance_match"] is not None
        for gasto in segundo.json()[0]["gastos"]
    )
    assert segundo.json() == referencia.json()
    assert len(selects) <= 6, selects
