"""Corridas de gastos, dias e saldos num MySQL de verdade.

Os casos usam a infraestrutura comum de `mysql_teste.py`: dois pedidos reais
pela API, em threads, alinhados na primeira trava da viagem. Nenhum 500 é
aceito e as contas da viagem fecham pela conferência de
`scripts/conferir_saldos.py`.
"""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import bindparam, text

from mysql_teste import (
    _Api,
    _Barreira,
    _ao_mesmo_tempo,
    _confere_contas,
    _convidar,
    _corpo_gasto,
    _gasto,
    _gastos,
    _viagem,
    api,  # noqa: F401 (fixture)
    mysql,  # noqa: F401 (fixture)
)


def _gastos_por_id(api: _Api, ciclo_id: int) -> dict:
    return {
        gasto_id: (dia_id, valor)
        for gasto_id, dia_id, _, valor in _gastos(api, ciclo_id)
    }


def _gasto_no_banco(api: _Api, gasto_id: int) -> tuple | None:
    """`(dia_id, valor)` do gasto, mesmo se o dia dele já tiver sumido."""
    with api.engine.connect() as conexao:
        linha = conexao.execute(
            text("SELECT dia_id, valor FROM gastos_dia WHERE id = :id"),
            {"id": gasto_id},
        ).first()
    return None if linha is None else tuple(linha)


@pytest.mark.parametrize("primeiro", ["apagar", "mover"])
def test_mover_gasto_enquanto_o_dia_de_origem_e_apagado(api, monkeypatch, primeiro):
    """(1) `PUT /gastos/{id}` de A para B junto com `DELETE /dias/{A}`.

    O convidado move o gasto e o dono apaga o dia (contas diferentes para a
    ordem ser fixada, uma rodada em cada ordem). Se o DELETE pega a viagem
    primeiro, o gasto some com A e o PUT recebe 404; se o PUT, o gasto já
    está em B quando o DELETE apaga A, e fica. Nos dois, nada de deadlock e
    as contas fecham.

    Com o PUT primeiro, a foto do REPEATABLE READ do DELETE ainda mostra o
    gasto em A; a cascata de `Dia.gastos` lia essa foto e apagava o gasto de
    B sem descontar nada. Agora ela recebe só os gastos lidos com trava
    (`dia_repository.remover_dia`).
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    cliente = api.como(dono)
    movido = _gasto(cliente, dia_a, "30.00")
    _gasto(cliente, dia_a, "10.00")
    fica = _gasto(cliente, dia_b, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=convidado if primeiro == "mover" else dono
    )

    mover, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).put(
            f"/gastos/{movido['id']}",
            json={
                "titulo": "Almoço",
                "valor": "30.00",
                "categoria": "ALIMENTACAO",
                "dia_id": dia_b,
            },
        ),
        lambda: api.como(dono).delete(f"/dias/{dia_a}"),
    )

    assert apagar.status_code == 204, apagar.text
    gastos = {gasto_id: dia for gasto_id, dia, _, _ in _gastos(api, v["ciclo"])}
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert list(saldos) == [dia_b]
    if primeiro == "mover":
        assert mover.status_code == 200, mover.text
        assert gastos == {movido["id"]: dia_b, fica["id"]: dia_b}
        assert gasto_total == Decimal("35.00")
    else:
        assert mover.status_code == 404, mover.text
        assert gastos == {fica["id"]: dia_b}
        assert gasto_total == Decimal("5.00")


@pytest.mark.parametrize("primeiro", ["apagar", "mover"])
def test_mover_gasto_enquanto_o_dia_de_destino_e_apagado(api, monkeypatch, primeiro):
    """`PUT /gastos/{id}` de A para B junto com `DELETE /dias/{B}`.

    O convidado move o gasto e o dono apaga o dia de destino (contas
    diferentes para a ordem ser fixada, uma rodada em cada ordem). Se o
    DELETE pega a viagem primeiro, B some antes do PUT travar os dias: o PUT
    recebe 404 "Dia não encontrado" e o gasto continua em A, sem desconto
    novo no saldo. Se o PUT pega a viagem primeiro, o gasto já está em B
    quando o DELETE lê os gastos com trava e sai junto com o dia. Nos dois,
    nada de deadlock e as contas fecham.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    cliente = api.como(dono)
    movido = _gasto(cliente, dia_a, "30.00")
    fica_a = _gasto(cliente, dia_a, "10.00")
    _gasto(cliente, dia_b, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=convidado if primeiro == "mover" else dono
    )

    mover, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).put(
            f"/gastos/{movido['id']}", json=_corpo_gasto("30.00", dia_b)
        ),
        lambda: api.como(dono).delete(f"/dias/{dia_b}"),
    )

    assert apagar.status_code == 204, apagar.text
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    if primeiro == "mover":
        assert mover.status_code == 200, mover.text
        assert _gasto_no_banco(api, movido["id"]) is None
        assert _gastos_por_id(api, v["ciclo"]) == {
            fica_a["id"]: (dia_a, Decimal("10.00"))
        }
        assert gasto_total == Decimal("10.00")
        assert saldos == {dia_a: Decimal("90.00")}
    else:
        assert mover.status_code == 404, mover.text
        assert mover.json()["error"] == "Dia não encontrado"
        assert _gasto_no_banco(api, movido["id"]) == (dia_a, Decimal("30.00"))
        assert _gastos_por_id(api, v["ciclo"]) == {
            movido["id"]: (dia_a, Decimal("30.00")),
            fica_a["id"]: (dia_a, Decimal("10.00")),
        }
        assert gasto_total == Decimal("40.00")
        assert saldos == {dia_a: Decimal("60.00")}


@pytest.mark.parametrize("primeiro", ["apagar", "lancar"])
def test_lancar_gasto_enquanto_o_dia_dele_e_apagado(api, monkeypatch, primeiro):
    """`POST /dias/{X}/gastos` junto com `DELETE /dias/{X}`.

    O convidado lança e o dono apaga o próprio dia (contas diferentes para
    fixar a ordem, uma rodada em cada). Se o DELETE pega a viagem primeiro,
    o lançamento não acha mais o dia depois da trava, recebe 404 e não grava
    linha nenhuma. Se o lançamento pega a viagem primeiro, o gasto novo —
    fora da foto do REPEATABLE READ do DELETE — entra na soma lida com trava
    e sai junto com o dia; sem isso o MySQL recusaria apagar o dia com um
    gasto dentro (FK sem `ON DELETE CASCADE`, 500).
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_alvo, dia_outro = v["dias"]
    cliente = api.como(dono)
    _gasto(cliente, dia_alvo, "10.00")
    fica_outro = _gasto(cliente, dia_outro, "5.00")
    client_id_novo = f"gasto-{uuid.uuid4().hex[:12]}"
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "apagar" else convidado
    )

    lancar, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post(
            f"/dias/{dia_alvo}/gastos",
            json={
                "client_id": client_id_novo,
                "titulo": "Táxi",
                "valor": "20.00",
                "categoria": "TRANSPORTE",
            },
        ),
        lambda: api.como(dono).delete(f"/dias/{dia_alvo}"),
    )

    assert apagar.status_code == 204, apagar.text
    if primeiro == "lancar":
        assert lancar.status_code == 200, lancar.text
    else:
        assert lancar.status_code == 404, lancar.text
    with api.engine.connect() as conexao:
        dia_existe = conexao.execute(
            text("SELECT COUNT(*) FROM dias WHERE id = :id"), {"id": dia_alvo}
        ).scalar_one()
        gasto_novo_existe = conexao.execute(
            text("SELECT COUNT(*) FROM gastos_dia WHERE client_id = :client_id"),
            {"client_id": client_id_novo},
        ).scalar_one()
    assert (dia_existe, gasto_novo_existe) == (0, 0)
    assert _gastos_por_id(api, v["ciclo"]) == {
        fica_outro["id"]: (dia_outro, Decimal("5.00"))
    }
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("5.00")
    assert saldos == {dia_outro: Decimal("95.00")}


@pytest.mark.parametrize("primeiro", ["apagar", "lancar"])
def test_lancar_gasto_enquanto_a_viagem_e_apagada(api, monkeypatch, primeiro):
    """(5) `POST /dias/{id}/gastos` junto com `DELETE /ciclos/{id}`.

    O convidado lança e o dono apaga a viagem (contas diferentes para fixar a
    ordem, uma rodada em cada). Se o DELETE pega a viagem primeiro, o
    lançamento acha a viagem apagada e recebe 404; se o lançamento, o gasto
    novo — fora da foto do REPEATABLE READ do DELETE — sai junto com a
    viagem: sem ele a cascata tentaria apagar o dia com um gasto dentro e o
    MySQL recusaria (FK sem `ON DELETE CASCADE`, 500).
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    _gasto(api.como(dono), dia_a, "10.00")
    _gasto(api.como(dono), dia_b, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "apagar" else convidado
    )

    lancar, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post(
            f"/dias/{dia_a}/gastos",
            json={
                "client_id": f"gasto-{uuid.uuid4().hex[:12]}",
                "titulo": "Táxi",
                "valor": "20.00",
                "categoria": "TRANSPORTE",
            },
        ),
        lambda: api.como(dono).delete(f"/ciclos/{v['ciclo']}"),
    )

    assert apagar.status_code == 204, apagar.text
    if primeiro == "lancar":
        assert lancar.status_code == 200, lancar.text
    else:
        assert lancar.status_code == 404, lancar.text
    with api.engine.connect() as conexao:
        ciclos = conexao.execute(
            text("SELECT COUNT(*) FROM ciclos WHERE id = :id"), {"id": v["ciclo"]}
        ).scalar_one()
        dias = conexao.execute(
            text("SELECT COUNT(*) FROM dias WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": [dia_a, dia_b]},
        ).scalar_one()
        gastos = conexao.execute(
            text("SELECT COUNT(*) FROM gastos_dia WHERE dia_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": [dia_a, dia_b]},
        ).scalar_one()
    assert (ciclos, dias, gastos) == (0, 0, 0)


@pytest.mark.parametrize("primeiro", ["apagar", "lancar"])
def test_lancar_gasto_enquanto_o_dono_apaga_a_conta(api, monkeypatch, primeiro):
    """(6) `POST /dias/{id}/gastos` do convidado junto com `DELETE /auth/conta` do dono.

    Mesmo defeito do caso 5, pela cascata de `User.ciclos`: o gasto lançado
    fora da foto do REPEATABLE READ do DELETE sobraria e o MySQL recusaria
    apagar o dia (500). O dono tem duas viagens; o convidado lança na
    primeira, que é a primeira trava do DELETE. Se o DELETE pega a viagem
    primeiro, o lançamento recebe 404; se o lançamento, o gasto sai junto.
    Nos dois, a conta, as viagens, os dias e os gastos somem.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v1 = _viagem(api, dono)
    v2 = _viagem(api, dono, dias=1)
    _convidar(api, v1["ciclo"], convidado)
    dia_a, dia_b = v1["dias"]
    _gasto(api.como(dono), dia_a, "10.00")
    _gasto(api.como(dono), dia_b, "5.00")
    _gasto(api.como(dono), v2["dias"][0], "7.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "apagar" else convidado
    )

    lancar, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post(
            f"/dias/{dia_a}/gastos",
            json={
                "client_id": f"gasto-{uuid.uuid4().hex[:12]}",
                "titulo": "Táxi",
                "valor": "20.00",
                "categoria": "TRANSPORTE",
            },
        ),
        lambda: api.como(dono).delete("/auth/conta"),
    )

    assert apagar.status_code == 204, apagar.text
    if primeiro == "lancar":
        assert lancar.status_code == 200, lancar.text
    else:
        assert lancar.status_code == 404, lancar.text
    ciclo_ids = [v1["ciclo"], v2["ciclo"]]
    dia_ids = v1["dias"] + v2["dias"]
    with api.engine.connect() as conexao:
        contas = conexao.execute(
            text("SELECT COUNT(*) FROM users WHERE id = :id"), {"id": dono}
        ).scalar_one()
        ciclos = conexao.execute(
            text("SELECT COUNT(*) FROM ciclos WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": ciclo_ids},
        ).scalar_one()
        dias = conexao.execute(
            text("SELECT COUNT(*) FROM dias WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": dia_ids},
        ).scalar_one()
        gastos = conexao.execute(
            text("SELECT COUNT(*) FROM gastos_dia WHERE dia_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": dia_ids},
        ).scalar_one()
        participantes = conexao.execute(
            text("SELECT COUNT(*) FROM ciclo_participantes WHERE user_id = :id"),
            {"id": convidado},
        ).scalar_one()
        convidado_existe = conexao.execute(
            text("SELECT COUNT(*) FROM users WHERE id = :id"), {"id": convidado}
        ).scalar_one()
    assert (contas, ciclos, dias, gastos, participantes) == (0, 0, 0, 0, 0)
    assert convidado_existe == 1


@pytest.mark.parametrize("primeiro", ["editar", "lancar"])
def test_editar_a_viagem_enquanto_um_gasto_e_lancado(api, monkeypatch, primeiro):
    """(4) `PUT /ciclos/{id}` (diária 100 → 150) junto com um gasto novo.

    O dono edita e o convidado lança (contas diferentes para fixar a ordem,
    uma rodada em cada). O PUT ajusta o saldo de todos os dias com UPDATE
    relativo e o gasto desconta com `saldo - valor`: em qualquer ordem, o
    saldo final é a diária nova menos os gastos.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    _gasto(api.como(dono), dia_a, "10.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "editar" else convidado
    )

    editar, lancar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).put(
            f"/ciclos/{v['ciclo']}",
            json={
                "valor_total": "1050.00",
                "periodo": "01/11/2026 a 07/11/2026",
                "diaria": "150.00",
                "titulo": "Viagem das travas",
            },
        ),
        lambda: api.como(convidado).post(
            f"/dias/{dia_a}/gastos",
            json={
                "client_id": f"gasto-{uuid.uuid4().hex[:12]}",
                "titulo": "Táxi",
                "valor": "20.00",
                "categoria": "TRANSPORTE",
            },
        ),
    )

    assert editar.status_code == 200, editar.text
    assert lancar.status_code == 200, lancar.text
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("30.00")
    assert saldos == {dia_a: Decimal("120.00"), dia_b: Decimal("150.00")}


@pytest.mark.parametrize("primeiro", ["para_b", "para_c"])
def test_dois_pedidos_movendo_o_mesmo_gasto(api, monkeypatch, primeiro):
    """(8) Dois `PUT /gastos/{id}` movendo o mesmo gasto: um para B, outro para C.

    O dono move de A para B (30,00 → 40,00) e o convidado de A para C
    (30,00 → 25,00) — contas diferentes para fixar a ordem, uma rodada em
    cada. Os dois leram o gasto em A; quem chega depois relê com trava, o
    acha no dia do primeiro e refaz a volta uma vez (agora saindo do dia do
    primeiro), gravando por cima: os dois 200 e o gasto no dia (e com o
    valor) do último. Um 409 no segundo também é aceito — aí vale o
    primeiro. Nos dois, cada dia desconta só o que tem.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono, dias=3)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b, dia_c = v["dias"]
    cliente = api.como(dono)
    movido = _gasto(cliente, dia_a, "30.00")
    fica_a = _gasto(cliente, dia_a, "10.00")
    fica_c = _gasto(cliente, dia_c, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "para_b" else convidado
    )

    para_b, para_c = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).put(
            f"/gastos/{movido['id']}", json=_corpo_gasto("40.00", dia_b)
        ),
        lambda: api.como(convidado).put(
            f"/gastos/{movido['id']}", json=_corpo_gasto("25.00", dia_c)
        ),
    )

    if primeiro == "para_b":
        primeira, segunda = para_b, para_c
    else:
        primeira, segunda = para_c, para_b
    assert primeira.status_code == 200, primeira.text
    assert segunda.status_code in (200, 409), segunda.text
    vale = segunda if segunda.status_code == 200 else primeira
    if vale is para_b:
        dia_final, valor_final = dia_b, Decimal("40.00")
    else:
        dia_final, valor_final = dia_c, Decimal("25.00")
    assert Decimal(str(vale.json()["valor"])) == valor_final

    assert _gastos_por_id(api, v["ciclo"]) == {
        movido["id"]: (dia_final, valor_final),
        fica_a["id"]: (dia_a, Decimal("10.00")),
        fica_c["id"]: (dia_c, Decimal("5.00")),
    }
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("15.00") + valor_final
    assert saldos[dia_a] == Decimal("90.00")


@pytest.mark.parametrize("primeiro", ["editar", "apagar"])
def test_editar_o_valor_enquanto_o_gasto_e_apagado(api, monkeypatch, primeiro):
    """(9) `PUT /gastos/{id}` (30,00 → 45,00) junto com `DELETE /gastos/{id}`.

    O convidado edita e o dono apaga (contas diferentes para fixar a ordem,
    uma rodada em cada). Com o PUT primeiro, o DELETE relê o gasto com trava
    e devolve ao dia e à viagem o valor novo (45,00), não o da foto antiga
    (30,00); com o DELETE primeiro, o PUT não acha o gasto e recebe 404.
    Nos dois o gasto some e as contas fecham.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    gasto = _gasto(api.como(dono), dia_a, "30.00")
    fica_a = _gasto(api.como(dono), dia_a, "10.00")
    fica_b = _gasto(api.como(dono), dia_b, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=convidado if primeiro == "editar" else dono
    )

    editar, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).put(
            f"/gastos/{gasto['id']}", json=_corpo_gasto("45.00")
        ),
        lambda: api.como(dono).delete(f"/gastos/{gasto['id']}"),
    )

    assert apagar.status_code == 204, apagar.text
    if primeiro == "editar":
        assert editar.status_code == 200, editar.text
        assert Decimal(str(editar.json()["valor"])) == Decimal("45.00")
    else:
        assert editar.status_code == 404, editar.text
    assert _gastos_por_id(api, v["ciclo"]) == {
        fica_a["id"]: (dia_a, Decimal("10.00")),
        fica_b["id"]: (dia_b, Decimal("5.00")),
    }
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("15.00")
    assert saldos == {dia_a: Decimal("90.00"), dia_b: Decimal("95.00")}


@pytest.mark.parametrize("primeiro", ["gasto", "dia"])
def test_apagar_o_gasto_enquanto_o_dia_dele_e_apagado(api, monkeypatch, primeiro):
    """(10) `DELETE /gastos/{id}` junto com `DELETE /dias/{dia do gasto}`.

    O convidado apaga o gasto e o dono apaga o dia (só o dono apaga dia;
    contas diferentes fixam a ordem, uma rodada em cada). Com o gasto
    primeiro, o `remover_dia` lê com trava os gastos que sobraram e desconta
    só eles (o apagado já foi devolvido); com o dia primeiro, o DELETE do
    gasto não acha mais o gasto e recebe 404. Nos dois o valor sai da
    viagem uma vez só.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    gasto = _gasto(api.como(dono), dia_a, "30.00")
    _gasto(api.como(dono), dia_a, "10.00")
    fica_b = _gasto(api.como(dono), dia_b, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=convidado if primeiro == "gasto" else dono
    )

    apagar_gasto, apagar_dia = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).delete(f"/gastos/{gasto['id']}"),
        lambda: api.como(dono).delete(f"/dias/{dia_a}"),
    )

    assert apagar_dia.status_code == 204, apagar_dia.text
    if primeiro == "gasto":
        assert apagar_gasto.status_code == 204, apagar_gasto.text
    else:
        assert apagar_gasto.status_code == 404, apagar_gasto.text
    assert _gastos_por_id(api, v["ciclo"]) == {fica_b["id"]: (dia_b, Decimal("5.00"))}
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("5.00")
    assert saldos == {dia_b: Decimal("95.00")}


def _operacao_da_trava_da_viagem(_user_id, kwargs):
    """PUT da viagem = `editar`; criação de dias = `criar`."""
    return "criar" if kwargs.get("carregar_viagem") is False else "editar"


def _corpo_viagem_com_diaria_150() -> dict:
    return {
        "valor_total": "1050.00",
        "periodo": "01/11/2026 a 07/11/2026",
        "diaria": "150.00",
        "titulo": "Viagem das travas",
    }


@pytest.mark.parametrize("primeiro", ["editar", "criar"])
def test_editar_a_diaria_enquanto_um_dia_e_criado(api, monkeypatch, primeiro):
    """`PUT /ciclos/{id}` (diária 100 → 150) junto com `POST .../dias`.

    Os dois pedidos são só do dono, então a mesma conta faz os dois e a
    barreira distingue as operações pelo `carregar_viagem` da trava. Se o
    POST entra primeiro, o dia novo nasce com saldo 100 e o PUT o ajusta
    para 150; se o PUT entra primeiro, a leitura com trava já vê a diária
    nova e o dia nasce com 150. No fim, o dia antigo e o novo têm o saldo
    da diária nova.
    """
    dono = api.usuario("dono")
    v = _viagem(api, dono, dias=1)
    dia_velho = v["dias"][0]
    corpo_dia = {
        "client_id": f"dia-{uuid.uuid4().hex[:12]}",
        "data": "2026-11-02T03:00:00Z",
    }
    barreira = _Barreira(
        monkeypatch,
        primeiro=primeiro,
        rotulo=_operacao_da_trava_da_viagem,
    )

    editar, criar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).put(
            f"/ciclos/{v['ciclo']}", json=_corpo_viagem_com_diaria_150()
        ),
        lambda: api.como(dono).post(
            f"/ciclos/{v['ciclo']}/dias", json=corpo_dia
        ),
    )

    assert editar.status_code == 200, editar.text
    assert criar.status_code == 200, criar.text
    criado = criar.json()
    saldo_na_criacao = (
        Decimal("100.00") if primeiro == "criar" else Decimal("150.00")
    )
    assert Decimal(str(criado["saldo"])) == saldo_na_criacao
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("0.00")
    assert saldos == {
        dia_velho: Decimal("150.00"),
        criado["id"]: Decimal("150.00"),
    }


@pytest.mark.parametrize("primeiro", ["editar", "criar"])
def test_editar_a_diaria_enquanto_dois_dias_sao_criados_em_lote(
    api, monkeypatch, primeiro
):
    """`PUT /ciclos/{id}` (diária 100 → 150) junto com `POST .../dias/lote`.

    Mesma corrida do dia único, com dois dias no lote. Cada um nasce com a
    diária que valia na criação (100 se o lote entra primeiro, 150 se vem
    depois do PUT) e é ajustado quando o PUT vem depois: no fim, os três
    dias têm o saldo da diária nova.
    """
    dono = api.usuario("dono")
    v = _viagem(api, dono, dias=1)
    dia_velho = v["dias"][0]
    corpo_lote = [
        {
            "client_id": f"dia-{uuid.uuid4().hex[:12]}",
            "data": "2026-11-02T03:00:00Z",
        },
        {
            "client_id": f"dia-{uuid.uuid4().hex[:12]}",
            "data": "2026-11-03T03:00:00Z",
        },
    ]
    barreira = _Barreira(
        monkeypatch,
        primeiro=primeiro,
        rotulo=_operacao_da_trava_da_viagem,
    )

    editar, criar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).put(
            f"/ciclos/{v['ciclo']}", json=_corpo_viagem_com_diaria_150()
        ),
        lambda: api.como(dono).post(
            f"/ciclos/{v['ciclo']}/dias/lote", json=corpo_lote
        ),
    )

    assert editar.status_code == 200, editar.text
    assert criar.status_code == 200, criar.text
    criados = criar.json()
    assert len(criados) == 2
    saldo_na_criacao = (
        Decimal("100.00") if primeiro == "criar" else Decimal("150.00")
    )
    assert [Decimal(str(dia["saldo"])) for dia in criados] == [
        saldo_na_criacao,
        saldo_na_criacao,
    ]
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("0.00")
    assert saldos == {
        dia_velho: Decimal("150.00"),
        criados[0]["id"]: Decimal("150.00"),
        criados[1]["id"]: Decimal("150.00"),
    }
