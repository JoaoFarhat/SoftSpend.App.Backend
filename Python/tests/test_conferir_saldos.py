"""Testes de `scripts/conferir_saldos.py`.

SQLite em `tmp_path`, no molde de `test_conferir_servidor.py`: o `main` do
script recebe a sessão de teste e a saída é lida pelo `capsys`. A viagem é
montada pelas rotas, com gasto movido, gasto apagado e diária editada.
"""

import re

from sqlalchemy import event, func, select, text

import models
from database import Base
from scripts import conferir_saldos as cs
from test_core_api import (  # noqa: F401  (`ambiente` é o fixture do core)
    USER_A,
    _ciclo_payload,
    _dia_payload,
    _gasto_payload,
    ambiente,
)

TITULO_SIGILO = "TITULO_SIGILO_CONFERIR_SALDOS"
EMAIL_USADO = "a@example.com"


def _viagem(client):
    response = client.post(
        "/ciclos",
        json=_ciclo_payload(
            client_id="conferir-saldos-ciclo",
            valor_total="900.00",
            diaria="100.00",
            titulo=TITULO_SIGILO,
        ),
    )
    assert response.status_code == 200
    ciclo = response.json()

    response = client.post(
        f"/ciclos/{ciclo['id']}/dias/lote",
        json=[
            _dia_payload("conferir-dia-1", "2026-11-01T00:00:00Z"),
            _dia_payload("conferir-dia-2", "2026-11-02T00:00:00Z"),
            _dia_payload("conferir-dia-3", "2026-11-03T00:00:00Z"),
        ],
    )
    assert response.status_code == 200
    return ciclo, response.json()


def _gasto(client, dia_id, client_id, valor):
    response = client.post(
        f"/dias/{dia_id}/gastos",
        json=_gasto_payload(client_id=client_id, valor=valor),
    )
    assert response.status_code == 200
    return response.json()


def _viagem_consistente(client):
    """Viagem mexida pelas rotas: move um gasto, apaga outro e edita a diária.

    Ao final há um gasto de 45 no segundo dia, diária 150 e `gasto_total` 45.
    """
    ciclo, dias = _viagem(client)
    movido = _gasto(client, dias[0]["id"], "conferir-gasto-movido", "30.00")
    apagado = _gasto(client, dias[0]["id"], "conferir-gasto-apagado", "20.00")

    response = client.put(
        f"/gastos/{movido['id']}",
        json=_gasto_payload(valor="45.00", dia_id=dias[1]["id"]),
    )
    assert response.status_code == 200

    response = client.delete(f"/gastos/{apagado['id']}")
    assert response.status_code == 204

    response = client.put(
        f"/ciclos/{ciclo['id']}",
        json=_ciclo_payload(
            client_id="conferir-saldos-ciclo",
            valor_total="900.00",
            diaria="150.00",
            titulo=TITULO_SIGILO,
        ),
    )
    assert response.status_code == 200

    corpo = client.get(f"/ciclos/{ciclo['id']}").json()
    saldos = {dia["id"]: dia["saldo"] for dia in corpo["dias"]}
    assert corpo["gasto_total"] == 45.00
    assert saldos[dias[0]["id"]] == 150.00
    assert saldos[dias[1]["id"]] == 105.00
    assert saldos[dias[2]["id"]] == 150.00
    return ciclo, dias


def _rodar(ambiente, argv=()) -> int:
    session = ambiente.sessionmaker()
    try:
        return cs.main(list(argv), sessao=session)
    finally:
        session.close()


def _linhas_divergencia(saida: str) -> list[str]:
    return [
        linha
        for linha in saida.splitlines()
        if linha.startswith(("viagem id=", "dia id="))
    ]


def _foto_dinheiro(ambiente):
    """Contagem de todas as tabelas e valores das três que a conferência lê."""
    session = ambiente.sessionmaker()
    try:
        contagens = {
            tabela.name: session.execute(
                select(func.count()).select_from(tabela)
            ).scalar_one()
            for tabela in Base.metadata.sorted_tables
        }
        ciclos = [
            (ciclo.id, ciclo.gasto_total)
            for ciclo in session.query(models.Ciclo).order_by(models.Ciclo.id)
        ]
        dias = [
            (dia.id, dia.saldo)
            for dia in session.query(models.Dia).order_by(models.Dia.id)
        ]
        gastos = [
            (gasto.id, gasto.dia_id, gasto.valor)
            for gasto in session.query(models.Gasto).order_by(models.Gasto.id)
        ]
        return {
            "contagens": contagens,
            "ciclos": ciclos,
            "dias": dias,
            "gastos": gastos,
        }
    finally:
        session.close()


def _corromper_total_e_saldo(ambiente, ciclo_id: int, dia_id: int) -> None:
    session = ambiente.sessionmaker()
    try:
        session.execute(
            text(
                "UPDATE ciclos SET gasto_total = gasto_total + 7.25 "
                "WHERE id = :id"
            ),
            {"id": ciclo_id},
        )
        session.execute(
            text("UPDATE dias SET saldo = saldo - 3.50 WHERE id = :id"),
            {"id": dia_id},
        )
        session.commit()
    finally:
        session.close()


def test_viagem_consistente_sai_0_sem_linhas_de_divergencia(ambiente, capsys):  # noqa: F811
    client = ambiente.como(USER_A)
    _viagem_consistente(client)

    assert _rodar(ambiente) == 0

    saida = capsys.readouterr().out
    assert _linhas_divergencia(saida) == []
    assert "viagens conferidas=1 divergentes=0" in saida
    assert "dias conferidos=3 divergentes=0" in saida


def test_conferencia_usa_uma_consulta_agregada_por_regra(ambiente, capsys):  # noqa: F811
    client = ambiente.como(USER_A)
    _viagem_consistente(client)
    engine = ambiente.session.get_bind()
    statements = []

    def _capturar(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _capturar)
    try:
        assert _rodar(ambiente) == 0
    finally:
        event.remove(engine, "before_cursor_execute", _capturar)

    capsys.readouterr()
    assert len(statements) == 2
    consultas = [statement.upper() for statement in statements]
    assert sum("FROM CICLOS" in consulta for consulta in consultas) == 1
    assert sum("FROM DIAS" in consulta for consulta in consultas) == 1
    for consulta in consultas:
        assert consulta.lstrip().startswith("SELECT")
        assert "GROUP BY" in consulta
        assert "FOR UPDATE" not in consulta


def test_update_direto_sai_1_com_exatamente_os_dois_ids(ambiente, capsys):  # noqa: F811
    client = ambiente.como(USER_A)
    ciclo, dias = _viagem_consistente(client)

    _corromper_total_e_saldo(ambiente, ciclo["id"], dias[0]["id"])

    assert _rodar(ambiente) == 1

    saida = capsys.readouterr().out
    assert saida.splitlines() == [
        f"viagem id={ciclo['id']} "
        "gravado=52.25 esperado=45.00 diferenca=7.25",
        f"dia id={dias[0]['id']} "
        "gravado=146.50 esperado=150.00 diferenca=-3.50",
        "viagens conferidas=1 divergentes=1",
        "dias conferidos=3 divergentes=1",
    ]

    # A saída identifica só a linha divergente; nada de dados da conta ou da viagem.
    assert TITULO_SIGILO not in saida
    assert EMAIL_USADO not in saida
    assert USER_A not in saida


def test_resumo_update_direto_sai_1_com_os_dois_ids_sem_valores(ambiente, capsys):  # noqa: F811
    client = ambiente.como(USER_A)
    ciclo, dias = _viagem_consistente(client)

    _corromper_total_e_saldo(ambiente, ciclo["id"], dias[0]["id"])

    assert _rodar(ambiente, argv=["--resumo"]) == 1

    saida = capsys.readouterr().out
    assert saida.splitlines() == [
        f"viagem id={ciclo['id']}",
        f"dia id={dias[0]['id']}",
        "viagens conferidas=1 divergentes=1",
        "dias conferidos=3 divergentes=1",
    ]
    assert not re.search(r"\d+\.\d{2}", saida)
    assert "gravado=" not in saida
    assert "esperado=" not in saida
    assert "diferenca=" not in saida


def test_conferencia_nao_muda_contagem_nem_valores_do_banco(ambiente, capsys):  # noqa: F811
    client = ambiente.como(USER_A)
    ciclo, dias = _viagem_consistente(client)
    _corromper_total_e_saldo(ambiente, ciclo["id"], dias[0]["id"])
    antes = _foto_dinheiro(ambiente)

    assert _rodar(ambiente) == 1

    capsys.readouterr()
    assert _foto_dinheiro(ambiente) == antes
