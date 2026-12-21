"""Custo em consultas do `POST /ciclos/{id}/dias/lote`.

Uma viagem longa criada de uma vez manda até 100 dias. O `flush` já devolve
`id` aos objetos novos e o `saldo` nasceu no próprio pedido; reler um por um
transformava a criação em 100 SELECTs a mais dentro da transação do ciclo.
"""

from contextlib import contextmanager
from datetime import date, timedelta

from sqlalchemy import event

from test_core_api import (  # noqa: F401  (`ambiente` é o fixture do core)
    USER_A,
    _ciclo_payload,
    _dia_payload,
    ambiente,
)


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


def test_lote_de_100_dias_faz_no_maximo_3_selects(ambiente):  # noqa: F811
    client = ambiente.como(USER_A)
    ciclo = client.post("/ciclos", json=_ciclo_payload()).json()

    inicio = date(2026, 11, 1)
    pedidos = []
    for indice in range(100):
        data = inicio + timedelta(days=indice)
        pedidos.append(
            {
                **_dia_payload(f"dia-{indice}", f"{data}T00:00:00Z"),
                "data_local": data.isoformat(),
            }
        )

    with _medir_selects(ambiente) as selects:
        resposta = client.post(f"/ciclos/{ciclo['id']}/dias/lote", json=pedidos)

    assert resposta.status_code == 200
    corpo = resposta.json()
    assert len(corpo) == 100
    assert all(
        set(dia) == {"id", "client_id", "data", "data_local", "saldo", "gastos"}
        for dia in corpo
    )
    assert len({dia["id"] for dia in corpo}) == 100
    assert [dia["client_id"] for dia in corpo] == [
        f"dia-{indice}" for indice in range(100)
    ]
    assert [dia["data"] for dia in corpo] == [
        f"{inicio + timedelta(days=indice)}T00:00:00Z" for indice in range(100)
    ]
    assert [dia["data_local"] for dia in corpo] == [
        (inicio + timedelta(days=indice)).isoformat() for indice in range(100)
    ]
    assert all(dia["saldo"] == 100.00 for dia in corpo)
    assert all(dia["gastos"] == [] for dia in corpo)
    assert len(selects) <= 3, selects
