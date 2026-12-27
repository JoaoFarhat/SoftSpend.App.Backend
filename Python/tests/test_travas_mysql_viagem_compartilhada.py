"""Corridas da viagem compartilhada num MySQL de verdade.

Convite, remoção de convidado e comprovantes disputam a mesma trava da
viagem com lançamentos e edições. A infraestrutura da corrida fica em
`mysql_teste.py`.
"""

import threading
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from mysql_teste import (
    _Api,
    _Barreira,
    _ao_mesmo_tempo,
    _confere_contas,
    _convidar,
    _gasto,
    _gastos,
    _viagem,
    api,  # noqa: F401 (fixture)
    mysql,  # noqa: F401 (fixture)
)


def _participantes(api: _Api, ciclo_id: int) -> list[str]:
    with api.engine.connect() as conexao:
        return conexao.execute(
            text("SELECT user_id FROM ciclo_participantes WHERE ciclo_id = :id"),
            {"id": ciclo_id},
        ).scalars().all()


def _storage_falso(monkeypatch) -> list:
    """S3 falso: `salvar_comprovante` devolve uma key nova a cada subida.

    Devolve a lista das keys mandadas apagar (`remover_comprovantes`, chamado
    pelo `comprovante_cleanup` depois do commit ou do rollback).
    """
    from services import storage_service

    apagadas = []
    trava = threading.Lock()

    def _salvar(user_id, gasto_id, _conteudo, _content_type):
        return f"comprovantes/{user_id}/{gasto_id}-{uuid.uuid4().hex[:12]}.jpg"

    def _remover(keys):
        with trava:
            apagadas.extend(keys)

    monkeypatch.setattr(storage_service, "esta_configurado", lambda: True)
    monkeypatch.setattr(storage_service, "salvar_comprovante", _salvar)
    monkeypatch.setattr(storage_service, "remover_comprovantes", _remover)
    return apagadas


def _key_gravada(api: _Api, gasto_id: int, key: str | None = None) -> str | None:
    """Lê a `comprovante_key` do gasto; com `key`, grava antes direto no banco."""
    with api.engine.begin() as conexao:
        if key is not None:
            conexao.execute(
                text("UPDATE gastos_dia SET comprovante_key = :key WHERE id = :id"),
                {"key": key, "id": gasto_id},
            )
        return conexao.execute(
            text("SELECT comprovante_key FROM gastos_dia WHERE id = :id"),
            {"id": gasto_id},
        ).scalar_one()


def _jpeg() -> bytes:
    """JPEG pelos magic bytes: o `filetype` da rota só olha o começo."""
    return b"\xff\xd8\xff\xe0" + b"\x00" * 1020


def test_dois_aceites_do_mesmo_convite_por_contas_diferentes(api, monkeypatch):
    """(3) Dois `POST /convites/aceitar` com o mesmo código: um entra.

    Os dois leram o convite ainda aberto; o segundo, ao travar a viagem e
    reler o convite com `FOR UPDATE`, o vê usado e recebe
    `400 invalid_invite_code`.
    """
    dono = api.usuario("dono")
    primeiro = api.usuario("convidado1")
    segundo = api.usuario("convidado2")
    v = _viagem(api, dono, dias=1)
    _gasto(api.como(dono), v["dias"][0], "12.00")
    gerado = api.como(dono).post(f"/ciclos/{v['ciclo']}/convites")
    assert gerado.status_code == 201, gerado.text
    codigo = gerado.json()["codigo"]
    barreira = _Barreira(monkeypatch)

    respostas = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(primeiro).post("/convites/aceitar", json={"codigo": codigo}),
        lambda: api.como(segundo).post("/convites/aceitar", json={"codigo": codigo}),
    )

    assert sorted(r.status_code for r in respostas) == [200, 400], [
        r.text for r in respostas
    ]
    entrou = primeiro if respostas[0].status_code == 200 else segundo
    recusada = next(r for r in respostas if r.status_code == 400)
    assert recusada.json()["error"] == "invalid_invite_code"
    with api.engine.connect() as conexao:
        participantes = conexao.execute(
            text("SELECT user_id FROM ciclo_participantes WHERE ciclo_id = :id"),
            {"id": v["ciclo"]},
        ).scalars().all()
        usado_por = conexao.execute(
            text("SELECT usado_por FROM ciclo_convites WHERE ciclo_id = :id"),
            {"id": v["ciclo"]},
        ).scalar_one()
    assert participantes == [entrou]
    assert usado_por == entrou
    gasto_total, _ = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("12.00")


@pytest.mark.parametrize("primeiro", ["remover", "lancar"])
def test_lancar_gasto_enquanto_o_convidado_e_removido(api, monkeypatch, primeiro):
    """(6) `POST /dias/{id}/gastos` do convidado junto com a remoção dele.

    O dono remove o convidado (`DELETE /ciclos/{id}/participantes/{user_id}`)
    enquanto ele lança. Se a remoção pega a viagem primeiro, o convidado
    recebe 404 e nada é gravado; se o lançamento, o gasto fica (regra 10) e
    a remoção passa.

    A participação da trava (`condicao_acesso`) é um `EXISTS`: o `FOR UPDATE`
    de fora não vale para ele, que lê a foto do REPEATABLE READ — de antes da
    remoção. Sem a releitura com trava em `get_user_ciclo_by_id`, o gasto
    entrava depois da remoção.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, _ = v["dias"]
    _gasto(api.como(dono), dia_a, "10.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "remover" else convidado
    )

    lancar, remover = _ao_mesmo_tempo(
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
        lambda: api.como(dono).delete(
            f"/ciclos/{v['ciclo']}/participantes/{convidado}"
        ),
    )

    assert remover.status_code == 204, remover.text
    assert _participantes(api, v["ciclo"]) == []
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    valores = [valor for _, _, _, valor in _gastos(api, v["ciclo"])]
    if primeiro == "lancar":
        assert lancar.status_code == 200, lancar.text
        assert valores == [Decimal("10.00"), Decimal("20.00")]
        assert gasto_total == Decimal("30.00")
        assert saldos[dia_a] == Decimal("70.00")
    else:
        assert lancar.status_code == 404, lancar.text
        assert valores == [Decimal("10.00")]
        assert gasto_total == Decimal("10.00")
        assert saldos[dia_a] == Decimal("90.00")


@pytest.mark.parametrize("primeiro", ["remover", "editar"])
def test_editar_gasto_enquanto_o_convidado_e_removido(api, monkeypatch, primeiro):
    """(7) `PUT /gastos/{id}` do convidado junto com a remoção dele.

    Mesmo caso do (6) na edição (30,00 → 45,00): remoção primeiro, 404 e o
    gasto continua como estava; edição primeiro, a edição fica e a remoção
    passa.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, _ = v["dias"]
    gasto = _gasto(api.como(convidado), dia_a, "30.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "remover" else convidado
    )

    editar, remover = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).put(
            f"/gastos/{gasto['id']}",
            json={"titulo": "Almoço", "valor": "45.00", "categoria": "ALIMENTACAO"},
        ),
        lambda: api.como(dono).delete(
            f"/ciclos/{v['ciclo']}/participantes/{convidado}"
        ),
    )

    assert remover.status_code == 204, remover.text
    assert _participantes(api, v["ciclo"]) == []
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    gastos = [(gasto_id, valor) for gasto_id, _, _, valor in _gastos(api, v["ciclo"])]
    if primeiro == "editar":
        assert editar.status_code == 200, editar.text
        assert gastos == [(gasto["id"], Decimal("45.00"))]
        assert gasto_total == Decimal("45.00")
        assert saldos[dia_a] == Decimal("55.00")
    else:
        assert editar.status_code == 404, editar.text
        assert gastos == [(gasto["id"], Decimal("30.00"))]
        assert gasto_total == Decimal("30.00")
        assert saldos[dia_a] == Decimal("70.00")


@pytest.mark.parametrize("primeiro", ["remover", "anexar"])
def test_anexar_nota_enquanto_o_convidado_e_removido(api, monkeypatch, primeiro):
    """(7a) `POST /gastos/{id}/comprovante` do convidado junto com a remoção dele.

    A foto sobe (S3 falso) antes da trava; o convidado trava a viagem, relê a
    participação com trava e só então o gasto. Remoção primeiro: 404, a key
    gravada continua a antiga e a nota nova é mandada apagar (rollback).
    Nota primeiro: a nota nova fica, a antiga é mandada apagar e a remoção
    passa.
    """
    apagadas = _storage_falso(monkeypatch)
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, _ = v["dias"]
    gasto = _gasto(api.como(dono), dia_a, "30.00")
    antiga = f"comprovantes/{dono}/{gasto['id']}-antiga.jpg"
    _key_gravada(api, gasto["id"], antiga)
    barreira = _Barreira(
        monkeypatch,
        primeiro=dono if primeiro == "remover" else convidado,
        conta_por_id=convidado,
    )

    anexar, remover = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post(
            f"/gastos/{gasto['id']}/comprovante",
            files={"imagem": ("nota.jpg", _jpeg(), "image/jpeg")},
        ),
        lambda: api.como(dono).delete(
            f"/ciclos/{v['ciclo']}/participantes/{convidado}"
        ),
    )

    assert remover.status_code == 204, remover.text
    assert _participantes(api, v["ciclo"]) == []
    gravada = _key_gravada(api, gasto["id"])
    if primeiro == "anexar":
        assert anexar.status_code == 200, anexar.text
        assert anexar.json()["tem_comprovante"] is True
        assert gravada not in (None, antiga)
        assert gravada.startswith(f"comprovantes/{dono}/")
        assert apagadas == [antiga]
    else:
        assert anexar.status_code == 404, anexar.text
        assert gravada == antiga
        assert len(apagadas) == 1
        assert apagadas[0] != antiga
        assert apagadas[0].startswith(f"comprovantes/{dono}/{gasto['id']}-")
    _confere_contas(api, v["ciclo"])


@pytest.mark.parametrize("primeiro", ["remover", "tirar"])
def test_tirar_nota_enquanto_o_convidado_e_removido(api, monkeypatch, primeiro):
    """(7b) `DELETE /gastos/{id}/comprovante` do convidado junto com a remoção.

    Remoção primeiro: 404, a nota continua no gasto e nada é apagado do
    bucket. Nota primeiro: a nota sai (e é mandada apagar) e a remoção passa.
    """
    apagadas = _storage_falso(monkeypatch)
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, _ = v["dias"]
    gasto = _gasto(api.como(dono), dia_a, "30.00")
    antiga = f"comprovantes/{dono}/{gasto['id']}-antiga.jpg"
    _key_gravada(api, gasto["id"], antiga)
    barreira = _Barreira(
        monkeypatch,
        primeiro=dono if primeiro == "remover" else convidado,
        conta_por_id=convidado,
    )

    tirar, remover = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).delete(f"/gastos/{gasto['id']}/comprovante"),
        lambda: api.como(dono).delete(
            f"/ciclos/{v['ciclo']}/participantes/{convidado}"
        ),
    )

    assert remover.status_code == 204, remover.text
    assert _participantes(api, v["ciclo"]) == []
    gravada = _key_gravada(api, gasto["id"])
    if primeiro == "tirar":
        assert tirar.status_code == 200, tirar.text
        assert tirar.json()["tem_comprovante"] is False
        assert gravada is None
        assert apagadas == [antiga]
    else:
        assert tirar.status_code == 404, tirar.text
        assert gravada == antiga
        assert apagadas == []
    _confere_contas(api, v["ciclo"])


def _convites(api: _Api, ciclo_id: int) -> list[tuple]:
    with api.engine.connect() as conexao:
        return [
            tuple(linha)
            for linha in conexao.execute(
                text(
                    "SELECT usado_por, usado_em, cancelado_em FROM ciclo_convites "
                    "WHERE ciclo_id = :id ORDER BY id"
                ),
                {"id": ciclo_id},
            )
        ]


@pytest.mark.parametrize("primeiro", ["cancelar", "aceitar"])
def test_cancelar_o_convite_enquanto_alguem_entra_com_ele(api, monkeypatch, primeiro):
    """`DELETE /ciclos/{id}/convites` junto com o aceite do código aberto.

    O dono cancela e o convidado entra pelo código (contas diferentes para
    fixar a ordem, uma rodada em cada). Os dois leem o que precisam antes da
    trava da viagem. Se o cancelamento a pega primeiro, o aceite relê o
    convite com `FOR UPDATE`, vê o cancelamento e recebe
    `400 invalid_invite_code`, sem linha em `ciclo_participantes`; se o
    aceite a pega primeiro, ele entra, o convite fica usado e o cancelamento
    passa sem mexer nesse uso. Nas duas ordens, nenhum 500 nem deadlock.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono, dias=0)
    gerado = api.como(dono).post(f"/ciclos/{v['ciclo']}/convites")
    assert gerado.status_code == 201, gerado.text
    codigo = gerado.json()["codigo"]
    barreira = _Barreira(
        monkeypatch,
        primeiro=dono if primeiro == "cancelar" else convidado,
        conta_por_id=convidado,
    )

    aceitar, cancelar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post("/convites/aceitar", json={"codigo": codigo}),
        lambda: api.como(dono).delete(f"/ciclos/{v['ciclo']}/convites"),
    )

    assert cancelar.status_code == 204, cancelar.text
    (usado_por, usado_em, cancelado_em), = _convites(api, v["ciclo"])
    if primeiro == "aceitar":
        assert aceitar.status_code == 200, aceitar.text
        assert _participantes(api, v["ciclo"]) == [convidado]
        assert usado_por == convidado
        assert usado_em is not None
        assert cancelado_em is None
    else:
        assert aceitar.status_code == 400, aceitar.text
        assert aceitar.json()["error"] == "invalid_invite_code"
        assert _participantes(api, v["ciclo"]) == []
        assert usado_por is None
        assert usado_em is None
        assert cancelado_em is not None


@pytest.mark.parametrize("primeiro", ["gerar", "aceitar"])
def test_gerar_um_convite_novo_enquanto_alguem_entra_com_o_anterior(
    api, monkeypatch, primeiro
):
    """`POST /ciclos/{id}/convites` junto com o aceite do código anterior.

    Gerar um código novo cancela os abertos. Se a geração pega a viagem
    primeiro, o aceite relê o código anterior já cancelado e recebe
    `400 invalid_invite_code`, sem linha em `ciclo_participantes`; se o
    aceite pega primeiro, ele entra, o código anterior fica usado e a geração
    passa. Nas duas ordens sobra o código novo aberto, sem 500 nem deadlock.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono, dias=0)
    gerado = api.como(dono).post(f"/ciclos/{v['ciclo']}/convites")
    assert gerado.status_code == 201, gerado.text
    codigo = gerado.json()["codigo"]
    barreira = _Barreira(
        monkeypatch,
        primeiro=dono if primeiro == "gerar" else convidado,
        conta_por_id=convidado,
    )

    aceitar, gerar_novo = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post("/convites/aceitar", json={"codigo": codigo}),
        lambda: api.como(dono).post(f"/ciclos/{v['ciclo']}/convites"),
    )

    assert gerar_novo.status_code == 201, gerar_novo.text
    assert gerar_novo.json()["codigo"] != codigo
    (antigo_usado_por, antigo_usado_em, antigo_cancelado_em), (
        novo_usado_por,
        novo_usado_em,
        novo_cancelado_em,
    ) = _convites(api, v["ciclo"])
    assert novo_usado_por is None
    assert novo_usado_em is None
    assert novo_cancelado_em is None
    if primeiro == "aceitar":
        assert aceitar.status_code == 200, aceitar.text
        assert _participantes(api, v["ciclo"]) == [convidado]
        assert antigo_usado_por == convidado
        assert antigo_usado_em is not None
        assert antigo_cancelado_em is None
    else:
        assert aceitar.status_code == 400, aceitar.text
        assert aceitar.json()["error"] == "invalid_invite_code"
        assert _participantes(api, v["ciclo"]) == []
        assert antigo_usado_por is None
        assert antigo_usado_em is None
        assert antigo_cancelado_em is not None
