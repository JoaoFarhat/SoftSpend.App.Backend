"""Convite e participantes da viagem (`docs/viagem-compartilhada.md` §8, regras 5 a 8).

Reaproveita o ambiente de `test_viagem_compartilhada.py` (SQLite com
`PRAGMA foreign_keys=ON`, uma sessão por requisição, `get_current_user_id`
trocado). Aqui ninguém é inserido direto em `ciclo_participantes`: todo
convidado entra pelo código.
"""

import importlib.util
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

from test_viagem_compartilhada import (  # noqa: F401 (fixture)
    CONVIDADO,
    DONO,
    ESTRANHO,
    _assert_contrato_membros,
    _gasto_payload,
    _viagem,
    ambiente,
)

EXTRAS = [f"user-extra-{i}" for i in range(1, 7)]
ALFABETO = set("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")


@pytest.fixture
def viagem(ambiente):
    import models

    with ambiente.sessao() as s:
        for user_id in EXTRAS:
            s.add(
                models.User(
                    id=user_id,
                    nome=user_id,
                    username=user_id.replace("-", "_"),
                    email=f"{user_id}@example.com",
                    senha_hash="hash",
                )
            )
        s.commit()
    return _viagem(ambiente)


def _gerar(ambiente, ciclo_id, user_id=DONO) -> str:
    resposta = ambiente.como(user_id).post(f"/ciclos/{ciclo_id}/convites")
    assert resposta.status_code == 201, resposta.text
    return resposta.json()["codigo"]


def _aceitar(ambiente, codigo, user_id=CONVIDADO):
    return ambiente.como(user_id).post("/convites/aceitar", json={"codigo": codigo})


def _participantes_no_banco(ambiente, ciclo_id) -> list[str]:
    import models

    with ambiente.sessao() as s:
        return sorted(
            p.user_id
            for p in s.query(models.CicloParticipante).filter_by(ciclo_id=ciclo_id)
        )


def _convites(ambiente, ciclo_id) -> list:
    import models

    with ambiente.sessao() as s:
        return [
            (c.usado_por, c.usado_em is not None, c.cancelado_em is not None)
            for c in s.query(models.CicloConvite)
            .filter_by(ciclo_id=ciclo_id)
            .order_by(models.CicloConvite.id)
        ]


def _vencer_todos(ambiente):
    import models

    with ambiente.sessao() as s:
        for convite in s.query(models.CicloConvite):
            convite.expires_at = datetime(2020, 1, 1)
        s.commit()


# --------------------------------------------------------- gerar e aceitar


def test_codigo_certo_entra_e_devolve_a_viagem(ambiente, viagem):
    v = viagem
    resposta = ambiente.como(DONO).post(f"/ciclos/{v['ciclo']}/convites")
    assert resposta.status_code == 201
    corpo = resposta.json()
    codigo = corpo["codigo"]
    assert len(codigo) == 8 and set(codigo) <= ALFABETO
    expira = datetime.fromisoformat(corpo["expira_em"])
    assert expira.tzinfo is not None
    agora = datetime.now(timezone.utc)
    assert timedelta(days=6, hours=23) < expira - agora <= timedelta(days=7)

    # Minúsculas e hífen digitados pelo usuário também valem.
    digitado = f"{codigo[:4].lower()}-{codigo[4:].lower()}"
    entrou = _aceitar(ambiente, digitado)

    assert entrou.status_code == 200, entrou.text
    viagem_json = entrou.json()
    assert viagem_json["id"] == v["ciclo"]
    assert viagem_json["papel"] == "convidado"
    _assert_contrato_membros(viagem_json)
    assert [(p["id"], p["papel"]) for p in viagem_json["membros"]] == [
        (DONO, "dono"),
        (CONVIDADO, "convidado"),
    ]
    assert [p["username"] for p in viagem_json["membros"]] == [
        "user_dono",
        "user_convidado",
    ]
    assert viagem_json["membros"][0]["entrou_em"] is None
    assert viagem_json["membros"][1]["entrou_em"] is not None
    assert viagem_json["dias"][0]["gastos"][0]["lancado_por"] == DONO
    assert _participantes_no_banco(ambiente, v["ciclo"]) == [CONVIDADO]
    assert _convites(ambiente, v["ciclo"]) == [(CONVIDADO, True, False)]

    # Já é participante: lê a viagem, lança gasto (com `lancado_por`).
    convidado = ambiente.como(CONVIDADO)
    lida_pelo_convidado = convidado.get(f"/ciclos/{v['ciclo']}")
    assert lida_pelo_convidado.status_code == 200, lida_pelo_convidado.text
    _assert_contrato_membros(lida_pelo_convidado.json())
    assert lida_pelo_convidado.json()["papel"] == "convidado"
    gasto = convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "10.00")
    )
    assert gasto.status_code == 200
    assert gasto.json()["lancado_por"] == CONVIDADO

    dono_ve = ambiente.como(DONO).get(f"/ciclos/{v['ciclo']}").json()
    assert dono_ve["papel"] == "dono"
    assert {g["client_id"]: g["lancado_por"] for g in dono_ve["dias"][0]["gastos"]} == {
        "viagem-1-g1": DONO,
        "do-convidado": CONVIDADO,
    }


def _usar_com_outro(ambiente, v):
    codigo = _gerar(ambiente, v["ciclo"])
    assert _aceitar(ambiente, codigo, EXTRAS[0]).status_code == 200
    return codigo


def _cancelar(ambiente, v):
    codigo = _gerar(ambiente, v["ciclo"])
    assert ambiente.como(DONO).delete(f"/ciclos/{v['ciclo']}/convites").status_code == 204
    return codigo


def _vencido(ambiente, v):
    codigo = _gerar(ambiente, v["ciclo"])
    _vencer_todos(ambiente)
    return codigo


def _errado(ambiente, v):
    codigo = _gerar(ambiente, v["ciclo"])
    # Mesmo formato, outro código.
    trocado = "A" if codigo[0] != "A" else "B"
    return trocado + codigo[1:]


def _anterior(ambiente, v):
    primeiro = _gerar(ambiente, v["ciclo"])
    _gerar(ambiente, v["ciclo"])
    return primeiro


@pytest.mark.parametrize(
    "preparar",
    [
        _errado,
        lambda ambiente, v: "123",
        lambda ambiente, v: "OOOOIIII",  # letras fora do alfabeto
        _vencido,
        _usar_com_outro,
        _cancelar,
        _anterior,
    ],
    ids=["errado", "curto", "fora_do_alfabeto", "vencido", "usado", "cancelado", "anterior"],
)
def test_codigo_invalido_vencido_usado_ou_cancelado_da_o_mesmo_400(
    ambiente, viagem, preparar
):
    v = viagem
    codigo = preparar(ambiente, v)
    antes = _participantes_no_banco(ambiente, v["ciclo"])

    resposta = _aceitar(ambiente, codigo)

    assert resposta.status_code == 400
    assert resposta.json()["error"] == "invalid_invite_code"
    assert set(resposta.json()) == {"error", "request_id"}
    assert _participantes_no_banco(ambiente, v["ciclo"]) == antes
    assert CONVIDADO not in antes
    assert ambiente.como(CONVIDADO).get(f"/ciclos/{v['ciclo']}").status_code == 404


def test_gerar_outro_invalida_o_anterior(ambiente, viagem):
    v = viagem
    primeiro = _gerar(ambiente, v["ciclo"])
    segundo = _gerar(ambiente, v["ciclo"])
    assert primeiro != segundo
    assert _convites(ambiente, v["ciclo"]) == [(None, False, True), (None, False, False)]

    assert _aceitar(ambiente, primeiro).status_code == 400
    assert _aceitar(ambiente, segundo).status_code == 200


def test_gerar_apaga_vencidos_e_cancelados_ha_mais_de_30_dias(ambiente, viagem):
    """A limpeza é da viagem do convite novo e não toca no convite usado."""
    import models

    v = viagem
    outra = _viagem(ambiente, client_id="outra-viagem")["ciclo"]
    agora = datetime.now(timezone.utc).replace(tzinfo=None)

    def convite(nome, ciclo_id, **campos):
        base = {
            "ciclo_id": ciclo_id,
            "codigo_hmac": nome.ljust(64, "_"),
            "criado_em": agora - timedelta(days=60),
            "expires_at": agora + timedelta(days=1),
        }
        base.update(campos)
        return models.CicloConvite(**base)

    with ambiente.sessao() as s:
        s.add_all([
            convite(
                "vencido-antigo",
                v["ciclo"],
                expires_at=agora - timedelta(days=31),
            ),
            convite(
                "cancelado-antigo",
                v["ciclo"],
                cancelado_em=agora - timedelta(days=31),
            ),
            convite(
                "vencido-recente",
                v["ciclo"],
                expires_at=agora - timedelta(days=29),
            ),
            convite(
                "cancelado-recente",
                v["ciclo"],
                cancelado_em=agora - timedelta(days=29),
            ),
            convite(
                "cancelado-recente-vencido-antigo",
                v["ciclo"],
                expires_at=agora - timedelta(days=40),
                cancelado_em=agora - timedelta(days=1),
            ),
            convite(
                "usado-antigo",
                v["ciclo"],
                expires_at=agora - timedelta(days=53),
                usado_por=CONVIDADO,
                usado_em=agora - timedelta(days=55),
            ),
            convite(
                "vencido-de-outra-viagem",
                outra,
                expires_at=agora - timedelta(days=31),
            ),
        ])
        s.commit()

    _gerar(ambiente, v["ciclo"])

    with ambiente.sessao() as s:
        hmacs = {
            c.codigo_hmac
            for c in s.query(models.CicloConvite).filter_by(ciclo_id=v["ciclo"])
        }
        hmacs_outra = {
            c.codigo_hmac
            for c in s.query(models.CicloConvite).filter_by(ciclo_id=outra)
        }

    assert len(hmacs) == 5  # os 4 preservados + o código novo
    for nome in ("vencido-antigo", "cancelado-antigo"):
        assert not any(h.startswith(nome) for h in hmacs)
    for nome in (
        "vencido-recente",
        "cancelado-recente",
        "cancelado-recente-vencido-antigo",
        "usado-antigo",
    ):
        assert any(h.startswith(nome) for h in hmacs)
    assert hmacs_outra == {"vencido-de-outra-viagem".ljust(64, "_")}


def test_aceitar_duas_vezes_devolve_200_sem_duplicar(ambiente, viagem):
    v = viagem
    codigo = _gerar(ambiente, v["ciclo"])

    primeira = _aceitar(ambiente, codigo)
    segunda = _aceitar(ambiente, codigo)

    assert primeira.status_code == segunda.status_code == 200
    assert segunda.json()["id"] == v["ciclo"]
    assert segunda.json()["papel"] == "convidado"
    assert _participantes_no_banco(ambiente, v["ciclo"]) == [CONVIDADO]
    assert _convites(ambiente, v["ciclo"]) == [(CONVIDADO, True, False)]


def _corrida_no_aceite(ambiente, monkeypatch, quem_corre, codigo):
    """O pedido principal já conferiu o código (sem trava) quando o de
    `quem_corre` entra e faz commit por outra sessão — molde de
    `test_client_id_corrida.py`. No MySQL o segundo esperaria na trava da
    viagem; no SQLite o efeito é o mesmo: a releitura com trava vê o commit.
    """
    from repositories import ciclo_repository
    from services import convite_service

    original = ciclo_repository.travar_ciclo_por_id
    corrida = {"feita": False}

    def com_corrida(db, ciclo_id):
        if not corrida["feita"]:
            corrida["feita"] = True
            with ambiente.sessao() as outra:
                convite_service.aceitar(outra, codigo, quem_corre)
                outra.commit()
        return original(db, ciclo_id)

    monkeypatch.setattr(ciclo_repository, "travar_ciclo_por_id", com_corrida)
    return corrida


def test_dois_aceites_simultaneos_da_mesma_conta_nao_duplicam(
    ambiente, viagem, monkeypatch
):
    v = viagem
    codigo = _gerar(ambiente, v["ciclo"])
    corrida = _corrida_no_aceite(ambiente, monkeypatch, CONVIDADO, codigo)

    resposta = _aceitar(ambiente, codigo)

    assert corrida["feita"]
    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["papel"] == "convidado"
    assert _participantes_no_banco(ambiente, v["ciclo"]) == [CONVIDADO]
    assert _convites(ambiente, v["ciclo"]) == [(CONVIDADO, True, False)]


def test_dois_aceites_simultaneos_de_contas_diferentes_so_um_entra(
    ambiente, viagem, monkeypatch
):
    v = viagem
    codigo = _gerar(ambiente, v["ciclo"])
    _corrida_no_aceite(ambiente, monkeypatch, EXTRAS[0], codigo)

    resposta = _aceitar(ambiente, codigo)

    assert resposta.status_code == 400
    assert resposta.json()["error"] == "invalid_invite_code"
    assert _participantes_no_banco(ambiente, v["ciclo"]) == [EXTRAS[0]]


def test_sexto_convidado_recebe_409_sem_gastar_o_codigo(ambiente, viagem):
    v = viagem
    for user_id in EXTRAS[:5]:
        assert _aceitar(ambiente, _gerar(ambiente, v["ciclo"]), user_id).status_code == 200
    codigo = _gerar(ambiente, v["ciclo"])

    resposta = _aceitar(ambiente, codigo, EXTRAS[5])

    assert resposta.status_code == 409
    assert resposta.json()["error"] == "trip_full"
    assert len(_participantes_no_banco(ambiente, v["ciclo"])) == 5
    assert _convites(ambiente, v["ciclo"])[-1] == (None, False, False)

    # Saiu um: o mesmo código passa a valer.
    dono = ambiente.como(DONO)
    assert dono.delete(f"/ciclos/{v['ciclo']}/participantes/{EXTRAS[0]}").status_code == 204
    assert _aceitar(ambiente, codigo, EXTRAS[5]).status_code == 200
    assert len(_participantes_no_banco(ambiente, v["ciclo"])) == 5


def test_dono_aceitando_o_proprio_convite_nao_vira_participante(ambiente, viagem):
    v = viagem
    codigo = _gerar(ambiente, v["ciclo"])

    resposta = _aceitar(ambiente, codigo, DONO)

    assert resposta.status_code == 200
    assert resposta.json()["papel"] == "dono"
    assert _participantes_no_banco(ambiente, v["ciclo"]) == []
    # O código não foi gasto.
    assert _convites(ambiente, v["ciclo"]) == [(None, False, False)]
    assert _aceitar(ambiente, codigo).status_code == 200


def test_quem_ja_participa_nao_gasta_outro_codigo(ambiente, viagem):
    v = viagem
    assert _aceitar(ambiente, _gerar(ambiente, v["ciclo"])).status_code == 200
    outro = _gerar(ambiente, v["ciclo"])

    assert _aceitar(ambiente, outro).status_code == 200
    assert _convites(ambiente, v["ciclo"])[-1] == (None, False, False)
    assert _aceitar(ambiente, outro, EXTRAS[0]).status_code == 200


# --------------------------------------------------------------- assinatura


def test_sem_assinatura_403_dos_dois_lados(ambiente, viagem, monkeypatch):
    v = viagem
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    monkeypatch.setenv("ACESSO_LIBERADO_USUARIOS", "")

    # Dono sem assinatura não gera.
    gerar = ambiente.como(DONO).post(f"/ciclos/{v['ciclo']}/convites")
    assert gerar.status_code == 403
    assert gerar.json()["detail"] == "subscription_required"
    assert _convites(ambiente, v["ciclo"]) == []

    # Dono com assinatura gera; convidado sem assinatura não entra.
    monkeypatch.setenv("ACESSO_LIBERADO_USUARIOS", DONO)
    codigo = _gerar(ambiente, v["ciclo"])
    entrar = _aceitar(ambiente, codigo)
    assert entrar.status_code == 403
    assert entrar.json()["detail"] == "subscription_required"
    assert _participantes_no_banco(ambiente, v["ciclo"]) == []
    assert _convites(ambiente, v["ciclo"]) == [(None, False, False)]

    # Cancelar não exige assinatura (é proteção contra código vazado).
    monkeypatch.setenv("ACESSO_LIBERADO_USUARIOS", "")
    assert ambiente.como(DONO).delete(f"/ciclos/{v['ciclo']}/convites").status_code == 204

    # Com as duas assinaturas, entra.
    monkeypatch.setenv("ACESSO_LIBERADO_USUARIOS", f"{DONO},{CONVIDADO}")
    assert _aceitar(ambiente, _gerar(ambiente, v["ciclo"])).status_code == 200

    # Dentro da viagem, lançar gasto à mão nunca bloqueia.
    monkeypatch.setenv("ACESSO_LIBERADO_USUARIOS", "")
    assert ambiente.como(CONVIDADO).post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("sem-assinatura", "5.00")
    ).status_code == 200


# ------------------------------------------------------ código fora do banco


def test_codigo_nunca_vai_para_log_nem_para_o_banco(ambiente, viagem, caplog, capsys):
    import models
    from database import Base
    from services import convite_service

    v = viagem
    caplog.set_level(logging.DEBUG)

    codigo = _gerar(ambiente, v["ciclo"])
    assert _aceitar(ambiente, codigo.lower()).status_code == 200
    # Erros também passam pelo log: código errado e reuso por outra conta.
    _aceitar(ambiente, codigo, EXTRAS[0])
    _aceitar(ambiente, "ZZZZZZZZ", EXTRAS[0])

    textos = [caplog.text, capsys.readouterr().out]
    for registro in caplog.records:
        textos.append(str(registro.__dict__))
    assert any("/convites/aceitar" in t for t in textos)  # o log foi capturado
    for t in textos:
        assert codigo not in t
        assert codigo.lower() not in t

    with ambiente.engine.connect() as conexao:
        for tabela in Base.metadata.sorted_tables:
            for linha in conexao.execute(tabela.select()):
                assert codigo not in str(tuple(linha)), tabela.name
                assert codigo.lower() not in str(tuple(linha)), tabela.name

    with ambiente.sessao() as s:
        convite = s.query(models.CicloConvite).one()
        assert convite.codigo_hmac == convite_service.hash_codigo(codigo)
        assert len(convite.codigo_hmac) == 64


# ------------------------------------------------------------------- resumo


def test_resumo_sem_parametro_so_as_proprias_e_com_ele_as_duas_paginadas(
    ambiente, viagem
):
    v = viagem
    propria_antiga = _viagem(ambiente, CONVIDADO, client_id="c-antiga")["ciclo"]
    compartilhada = _viagem(ambiente, DONO, client_id="d-compartilhada")["ciclo"]
    propria_nova = _viagem(ambiente, CONVIDADO, client_id="c-nova")["ciclo"]
    _viagem(ambiente, ESTRANHO, client_id="e-alheia")
    for ciclo_id in (compartilhada, v["ciclo"]):
        assert _aceitar(ambiente, _gerar(ambiente, ciclo_id)).status_code == 200

    convidado = ambiente.como(CONVIDADO)
    sem = convidado.get("/usuario/ciclos/resumo")
    assert [c["id"] for c in sem.json()] == [propria_nova, propria_antiga]
    assert {c["papel"] for c in sem.json()} == {"dono"}
    for ciclo in sem.json():
        _assert_contrato_membros(ciclo)
        assert ciclo["membros"] is None

    esperado = sorted([propria_antiga, compartilhada, propria_nova, v["ciclo"]], reverse=True)
    com = convidado.get("/usuario/ciclos/resumo", params={"compartilhadas": "true"})
    assert [c["id"] for c in com.json()] == esperado
    assert "X-Proximo-Antes-De" not in com.headers
    papeis = {c["id"]: c["papel"] for c in com.json()}
    assert papeis == {
        propria_antiga: "dono",
        propria_nova: "dono",
        compartilhada: "convidado",
        v["ciclo"]: "convidado",
    }
    for ciclo in com.json():
        _assert_contrato_membros(ciclo)
    por_id = {c["id"]: c for c in com.json()}
    assert [p["id"] for p in por_id[compartilhada]["membros"]] == [DONO, CONVIDADO]
    assert [p["id"] for p in por_id[propria_nova]["membros"]] == [CONVIDADO]

    # Página de 1 em 1 pelo cursor: a mesma ordem, sem repetir nem pular.
    vistos, antes_de = [], None
    while True:
        params = {"compartilhadas": "true", "limit": 1}
        if antes_de is not None:
            params["antes_de"] = antes_de
        pagina = convidado.get("/usuario/ciclos/resumo", params=params)
        assert pagina.status_code == 200
        vistos += [c["id"] for c in pagina.json()]
        antes_de = pagina.headers.get("X-Proximo-Antes-De")
        if antes_de is None:
            break
    assert vistos == esperado

    # Sem o parâmetro, o cursor anda só nas próprias.
    primeira = convidado.get("/usuario/ciclos/resumo", params={"limit": 1})
    assert [c["id"] for c in primeira.json()] == [propria_nova]
    segunda = convidado.get(
        "/usuario/ciclos/resumo",
        params={"limit": 1, "antes_de": primeira.headers["X-Proximo-Antes-De"]},
    )
    assert [c["id"] for c in segunda.json()] == [propria_antiga]
    assert "X-Proximo-Antes-De" not in segunda.headers


# ------------------------------------------------------------ sem e-mail


def test_nenhuma_resposta_traz_email(ambiente, viagem):
    v = viagem
    respostas = []
    gerar = ambiente.como(DONO).post(f"/ciclos/{v['ciclo']}/convites")
    respostas.append(gerar)
    respostas.append(_aceitar(ambiente, gerar.json()["codigo"]))
    for user_id in (DONO, CONVIDADO):
        cliente = ambiente.como(user_id)
        respostas += [
            cliente.get(f"/ciclos/{v['ciclo']}"),
            cliente.get(f"/ciclos/{v['ciclo']}/participantes"),
            cliente.get("/usuario/ciclos/resumo", params={"compartilhadas": "true"}),
            cliente.get("/usuario/ciclos/resumo"),
            cliente.get(f"/ciclos/{v['ciclo']}/dias"),
            cliente.get(f"/gastos/{v['gasto']}"),
        ]
    respostas.append(
        ambiente.como(DONO).put(
            f"/ciclos/{v['ciclo']}",
            json={
                "valor_total": "700.00",
                "periodo": "01/11/2026 a 07/11/2026",
                "diaria": "100.00",
                "titulo": "Viagem em dupla",
            },
        )
    )

    for resposta in respostas:
        assert resposta.status_code in (200, 201), resposta.text
        assert "@" not in resposta.text
        assert "email" not in resposta.text


def test_listar_participantes(ambiente, viagem):
    v = viagem
    assert _aceitar(ambiente, _gerar(ambiente, v["ciclo"])).status_code == 200

    for user_id in (DONO, CONVIDADO):
        lista = ambiente.como(user_id).get(f"/ciclos/{v['ciclo']}/participantes")
        assert lista.status_code == 200
        assert [(p["id"], p["username"], p["papel"]) for p in lista.json()] == [
            (DONO, "user_dono", "dono"),
            (CONVIDADO, "user_convidado", "convidado"),
        ]
        assert set(lista.json()[0]) == {"id", "username", "papel", "entrou_em"}


# ---------------------------------------------------- remover e sair (regra 10)


def test_removido_recebe_404_em_seguida_e_os_gastos_ficam(ambiente, viagem):
    v = viagem
    codigo = _gerar(ambiente, v["ciclo"])
    assert _aceitar(ambiente, codigo).status_code == 200
    convidado = ambiente.como(CONVIDADO)
    gasto = convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "10.00")
    ).json()["id"]

    # `como` troca o usuário do app inteiro: cada cliente é pego na hora.
    assert ambiente.como(DONO).delete(
        f"/ciclos/{v['ciclo']}/participantes/{CONVIDADO}"
    ).status_code == 204

    convidado = ambiente.como(CONVIDADO)
    assert convidado.get(f"/ciclos/{v['ciclo']}").status_code == 404
    assert convidado.get(f"/ciclos/{v['ciclo']}/participantes").status_code == 404
    assert convidado.get(f"/gastos/{gasto}").status_code == 404
    assert convidado.get(
        "/usuario/ciclos/resumo", params={"compartilhadas": "true"}
    ).json() == []
    # O código já usado não serve para voltar.
    assert _aceitar(ambiente, codigo).status_code == 400
    # O gasto dele fica na viagem.
    dono = ambiente.como(DONO)
    gasto_dono = dono.get(f"/gastos/{gasto}")
    assert gasto_dono.status_code == 200
    assert gasto_dono.json()["lancado_por"] == CONVIDADO
    assert [p["id"] for p in dono.get(f"/ciclos/{v['ciclo']}").json()["membros"]] == [DONO]


def test_convidado_sai_sozinho_e_so_remove_a_si(ambiente, viagem):
    v = viagem
    assert _aceitar(ambiente, _gerar(ambiente, v["ciclo"])).status_code == 200
    assert _aceitar(ambiente, _gerar(ambiente, v["ciclo"]), EXTRAS[0]).status_code == 200
    convidado = ambiente.como(CONVIDADO)

    for alvo in (EXTRAS[0], DONO):
        resposta = convidado.delete(f"/ciclos/{v['ciclo']}/participantes/{alvo}")
        assert resposta.status_code == 403
        assert resposta.json()["error"] == "Só quem criou a viagem pode fazer isso"
    assert _participantes_no_banco(ambiente, v["ciclo"]) == sorted([CONVIDADO, EXTRAS[0]])

    assert convidado.delete(f"/ciclos/{v['ciclo']}/participantes/{CONVIDADO}").status_code == 204
    assert convidado.get(f"/ciclos/{v['ciclo']}").status_code == 404
    assert _participantes_no_banco(ambiente, v["ciclo"]) == [EXTRAS[0]]


def test_dono_nao_sai_e_remover_quem_nao_participa_da_404(ambiente, viagem):
    v = viagem
    dono = ambiente.como(DONO)

    sair = dono.delete(f"/ciclos/{v['ciclo']}/participantes/{DONO}")
    assert sair.status_code == 400
    assert sair.json()["error"] == "owner_cannot_leave"

    ninguem = dono.delete(f"/ciclos/{v['ciclo']}/participantes/{ESTRANHO}")
    assert ninguem.status_code == 404


@pytest.mark.parametrize("metodo", ["POST", "DELETE"])
def test_convidado_nao_gera_nem_cancela_convite(ambiente, viagem, metodo):
    v = viagem
    codigo = _gerar(ambiente, v["ciclo"])
    assert _aceitar(ambiente, codigo).status_code == 200
    aberto = _gerar(ambiente, v["ciclo"])

    resposta = ambiente.como(CONVIDADO).request(metodo, f"/ciclos/{v['ciclo']}/convites")

    assert resposta.status_code == 403
    assert resposta.json()["error"] == "Só quem criou a viagem pode fazer isso"
    assert _convites(ambiente, v["ciclo"])[-1] == (None, False, False)
    assert _aceitar(ambiente, aberto, EXTRAS[0]).status_code == 200


def test_apagar_a_viagem_leva_os_convites(ambiente, viagem):
    import models

    v = viagem
    _gerar(ambiente, v["ciclo"])
    assert ambiente.como(DONO).delete(f"/ciclos/{v['ciclo']}").status_code == 204
    with ambiente.sessao() as s:
        assert s.query(models.CicloConvite).count() == 0


def test_conta_apagada_deixa_o_codigo_usado(ambiente, viagem):
    import models

    v = viagem
    codigo = _gerar(ambiente, v["ciclo"])
    assert _aceitar(ambiente, codigo).status_code == 200
    assert ambiente.como(CONVIDADO).delete("/auth/conta").status_code == 204

    with ambiente.sessao() as s:
        convite = s.query(models.CicloConvite).one()
        assert convite.usado_por is None and convite.usado_em is not None
    assert _aceitar(ambiente, codigo, EXTRAS[0]).status_code == 400


# ------------------------------------------------------------- migration


_VERSOES = Path(__file__).resolve().parents[1] / "alembic" / "versions"
_ARQUIVO = "a3c5e7b9d1f4_ciclo_convites.py"


def _modulo():
    spec = importlib.util.spec_from_file_location(_ARQUIVO[:-3], _VERSOES / _ARQUIVO)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def _executar(engine, funcao: str):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    modulo = _modulo()
    with engine.connect() as conexao:
        contexto = MigrationContext.configure(conexao)
        with Operations.context(contexto):
            getattr(modulo, funcao)()
        conexao.commit()
    return modulo


def _sql_mysql(funcao: str) -> str:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    modulo = _modulo()
    buffer = io.StringIO()
    contexto = MigrationContext.configure(
        dialect_name="mysql", opts={"as_sql": True, "output_buffer": buffer}
    )
    with Operations.context(contexto):
        getattr(modulo, funcao)()
    return buffer.getvalue()


def test_migration_gera_sql_mysql_nos_dois_sentidos():
    sobe = _sql_mysql("upgrade")
    assert "CREATE TABLE ciclo_convites" in sobe
    assert "codigo_hmac VARCHAR(64) NOT NULL" in sobe
    assert "CONSTRAINT uix_ciclo_convite_codigo_hmac UNIQUE (codigo_hmac)" in sobe
    assert "FOREIGN KEY(ciclo_id) REFERENCES ciclos (id) ON DELETE CASCADE" in sobe
    assert "FOREIGN KEY(usado_por) REFERENCES users (id) ON DELETE SET NULL" in sobe
    assert "expires_at DATETIME NOT NULL" in sobe

    desce = _sql_mysql("downgrade")
    assert "DROP TABLE ciclo_convites" in desce


def test_migration_desce_e_sobe(tmp_path):
    import models
    from database import Base

    engine = create_engine(f"sqlite:///{tmp_path}/migr.db")
    Base.metadata.create_all(engine)

    modulo = _executar(engine, "downgrade")
    assert modulo.down_revision == "f4b8d2a6c0e3"
    assert "ciclo_convites" not in inspect(engine).get_table_names()
    assert "ciclo_participantes" in inspect(engine).get_table_names()

    _executar(engine, "upgrade")
    inspetor = inspect(engine)
    colunas = {c["name"] for c in inspetor.get_columns("ciclo_convites")}
    assert colunas == set(models.CicloConvite.__table__.columns.keys())
    unicos = {u["name"] for u in inspetor.get_unique_constraints("ciclo_convites")}
    assert "uix_ciclo_convite_codigo_hmac" in unicos
    fks = {
        (fk["referred_table"], fk["options"].get("ondelete"))
        for fk in inspetor.get_foreign_keys("ciclo_convites")
    }
    assert fks == {("ciclos", "CASCADE"), ("users", "SET NULL")}
    indices = {i["name"] for i in inspetor.get_indexes("ciclo_convites")}
    assert {"ix_ciclo_convites_ciclo_id", "ix_ciclo_convites_usado_por"} <= indices
    with engine.connect() as conexao:
        assert conexao.execute(text("SELECT COUNT(*) FROM ciclo_convites")).scalar() == 0
    engine.dispose()
