"""Hora do lançamento do gasto e da viagem (`docs/hora-do-gasto.md`).

O aparelho manda `criado_em` no `POST`; o servidor confere o limite
(`services/hora_do_lancamento.py`), guarda em UTC sem fuso e sem fração e
devolve com `Z`. A regra corrige e nunca recusa. Reenvio por `client_id` e
`PUT` não trocam a hora; gasto e viagem de antes da coluna saem `null`.

Mesmo padrão de `test_quem_pagou.py`: SQLite em `tmp_path` e sessão nova por
requisição. O relógio do servidor é `hora_do_lancamento._agora_utc`, trocado
por `AGORA` fixo.
"""

import importlib
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

USER_A = "user-a"
AGORA = datetime(2026, 12, 27, 15, 0, 0)
AGORA_Z = "2026-12-27T15:00:00Z"

AUSENTE_NA_REQUISICAO = object()

# Tabela da §6 da spec original: (enviado, gravado/devolvido).
TABELA_SPEC_ORIGINAL = [
    pytest.param(
        "2026-12-27T14:00:00Z", "2026-12-27T14:00:00Z", id="spec-utc"
    ),
    pytest.param(
        "2026-12-27T15:04:59Z", "2026-12-27T15:04:59Z", id="spec-futuro-dentro"
    ),
    pytest.param("2026-12-27T15:05:01Z", AGORA_Z, id="spec-futuro-demais"),
    pytest.param(
        "2025-12-01T10:00:00Z", "2025-12-01T10:00:00Z", id="spec-passado-dentro"
    ),
    pytest.param("2025-11-01T10:00:00Z", AGORA_Z, id="spec-passado-demais"),
    pytest.param(
        "2026-12-27T11:00:00-03:00", "2026-12-27T14:00:00Z", id="spec-com-fuso"
    ),
    pytest.param(
        "2026-12-27T14:00:00.987Z", "2026-12-27T14:00:00Z", id="spec-com-fracao"
    ),
    pytest.param(AUSENTE_NA_REQUISICAO, AGORA_Z, id="spec-sem-chave"),
    pytest.param(None, AGORA_Z, id="spec-null"),
]

TABELA_EXTRAS_SERVIDOR = [
    # 1. App antigo, sem a chave: hora do servidor.
    pytest.param(AUSENTE_NA_REQUISICAO, AGORA_Z, id="sem-chave"),
    # 2. Hora plausível em UTC: fica, sem a fração de segundo.
    pytest.param("2026-12-27T14:30:00.789Z", "2026-12-27T14:30:00Z", id="utc-com-fracao"),
    # 3. Com fuso: convertida para UTC.
    pytest.param("2026-12-27T11:30:00-03:00", "2026-12-27T14:30:00Z", id="com-fuso"),
    # 4. Sem fuso: vale UTC.
    pytest.param("2026-12-27T14:30:00", "2026-12-27T14:30:00Z", id="sem-fuso"),
    # 5. Exatamente 5 min no futuro: ainda vale.
    pytest.param("2026-12-27T15:05:00Z", "2026-12-27T15:05:00Z", id="futuro-no-limite"),
    # 6. Mais de 5 min no futuro: hora do servidor.
    pytest.param("2026-12-27T15:05:01Z", AGORA_Z, id="futuro-demais"),
    # 7. Exatamente 400 dias antes: ainda vale.
    pytest.param("2025-11-22T15:00:00Z", "2025-11-22T15:00:00Z", id="passado-no-limite"),
    # 8. Mais de 400 dias antes: hora do servidor.
    pytest.param("2025-11-22T14:59:59Z", AGORA_Z, id="passado-demais"),
]

TABELA = TABELA_SPEC_ORIGINAL + TABELA_EXTRAS_SERVIDOR


@pytest.fixture
def ambiente(monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module
    import models
    from services import hora_do_lancamento

    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)
    monkeypatch.setattr(hora_do_lancamento, "_agora_utc", lambda: AGORA)

    engine = create_engine(f"sqlite:///{tmp_path}/hora-do-gasto.db")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            models.User(
                id=USER_A,
                nome="A",
                username="user_a",
                email="a@example.com",
                senha_hash="hash",
            )
        )
        session.commit()

    def override_db():
        db = Session(engine, expire_on_commit=False)
        try:
            yield db
        finally:
            db.close()

    from dependencies import get_current_user_id

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user_id] = lambda: USER_A
    try:
        yield TestClient(app), engine
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _ciclo_payload(client_id="ciclo-1", **kwargs):
    payload = {
        "client_id": client_id,
        "valor_total": "700.00",
        "periodo": "01/12/2026 a 07/12/2026",
        "diaria": "100.00",
        "titulo": "Viagem",
    }
    payload.update(kwargs)
    return payload


def _gasto_payload(client_id="gasto-1", **kwargs):
    payload = {
        "client_id": client_id,
        "titulo": "Café",
        "valor": "10.00",
        "categoria": "ALIMENTACAO",
    }
    payload.update(kwargs)
    return payload


def _sem_ausente(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if v is not AUSENTE_NA_REQUISICAO}


def _criar_ciclo(client, **kwargs) -> dict:
    resposta = client.post("/ciclos", json=_sem_ausente(_ciclo_payload(**kwargs)))
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _criar_dia(client, ciclo_id: int) -> dict:
    resposta = client.post(
        f"/ciclos/{ciclo_id}/dias",
        json={"client_id": "dia-1", "data": "2026-12-27T03:00:00Z"},
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _criar_gasto(client, dia_id: int, **kwargs) -> dict:
    resposta = client.post(
        f"/dias/{dia_id}/gastos", json=_sem_ausente(_gasto_payload(**kwargs))
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _coluna(engine, tabela: str, linha_id: int):
    with engine.connect() as conexao:
        return conexao.execute(
            text(f"SELECT criado_em FROM {tabela} WHERE id = :id"), {"id": linha_id}
        ).scalar()


def _como_datetime(valor) -> datetime:
    # O SQLite devolve texto no `text()`; o MySQL, datetime.
    return valor if isinstance(valor, datetime) else datetime.fromisoformat(valor)


# --- A regra pura -----------------------------------------------------------


@pytest.mark.parametrize("enviado, esperado", TABELA)
def test_resolver_criado_em_segue_a_tabela(enviado, esperado):
    from pydantic import TypeAdapter

    from services.hora_do_lancamento import resolver_criado_em

    hora = (
        None
        if enviado is None or enviado is AUSENTE_NA_REQUISICAO
        else TypeAdapter(datetime).validate_python(enviado)
    )
    resultado = resolver_criado_em(hora, AGORA)
    assert resultado.tzinfo is None
    assert resultado.microsecond == 0
    assert resultado == datetime.fromisoformat(esperado.replace("Z", ""))


def test_constantes_do_limite():
    from services import hora_do_lancamento

    assert hora_do_lancamento.FOLGA_FUTURO == timedelta(minutes=5)
    assert hora_do_lancamento.LIMITE_PASSADO == timedelta(days=400)


def test_agora_com_fuso_e_fracao_e_normalizado():
    from services.hora_do_lancamento import resolver_criado_em

    agora = datetime(2026, 12, 27, 12, 0, 0, 500_000, tzinfo=timezone(timedelta(hours=-3)))
    assert resolver_criado_em(None, agora) == AGORA


def test_hora_que_nao_cabe_em_utc_vira_agora():
    from services.hora_do_lancamento import resolver_criado_em

    longe = datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=1)))
    assert resolver_criado_em(longe, AGORA) == AGORA


# --- Pelas rotas: a mesma tabela no gasto e na viagem -----------------------


@pytest.mark.parametrize("enviado, esperado", TABELA)
def test_post_do_gasto_segue_a_tabela(ambiente, enviado, esperado):
    client, engine = ambiente
    ciclo = _criar_ciclo(client)
    dia = _criar_dia(client, ciclo["id"])

    gasto = _criar_gasto(client, dia["id"], criado_em=enviado)

    assert gasto["criado_em"] == esperado
    gravado = _como_datetime(_coluna(engine, "gastos_dia", gasto["id"]))
    assert gravado == datetime.fromisoformat(esperado.replace("Z", ""))


@pytest.mark.parametrize("enviado, esperado", TABELA)
def test_post_da_viagem_segue_a_tabela(ambiente, enviado, esperado):
    client, engine = ambiente

    ciclo = _criar_ciclo(client, criado_em=enviado)

    assert ciclo["criado_em"] == esperado
    gravado = _como_datetime(_coluna(engine, "ciclos", ciclo["id"]))
    assert gravado == datetime.fromisoformat(esperado.replace("Z", ""))


@pytest.mark.parametrize("ilegivel", ["ontem", "", 12.5e20, {"a": 1}])
def test_hora_ilegivel_nunca_da_422(ambiente, ilegivel):
    client, _ = ambiente
    resposta = client.post("/ciclos", json=_ciclo_payload(criado_em=ilegivel))
    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["criado_em"] == AGORA_Z
    dia = _criar_dia(client, resposta.json()["id"])
    resposta = client.post(
        f"/dias/{dia['id']}/gastos", json=_gasto_payload(criado_em=ilegivel)
    )
    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["criado_em"] == AGORA_Z


# --- Reenvio e PUT não trocam a hora ----------------------------------------


def test_reenvio_do_gasto_com_outra_hora_devolve_a_primeira(ambiente):
    client, engine = ambiente
    ciclo = _criar_ciclo(client)
    dia = _criar_dia(client, ciclo["id"])

    primeiro = _criar_gasto(client, dia["id"], criado_em="2026-12-27T10:00:00Z")
    segundo = _criar_gasto(client, dia["id"], criado_em="2026-12-27T12:00:00Z")

    assert segundo["id"] == primeiro["id"]
    assert segundo["criado_em"] == "2026-12-27T10:00:00Z"
    assert _como_datetime(_coluna(engine, "gastos_dia", primeiro["id"])) == datetime(
        2026, 12, 27, 10, 0, 0
    )


def test_reenvio_da_viagem_com_outra_hora_devolve_a_primeira(ambiente):
    client, engine = ambiente

    primeiro = _criar_ciclo(client, criado_em="2026-12-27T10:00:00Z")
    segundo = _criar_ciclo(client, criado_em="2026-12-27T12:00:00Z")

    assert segundo["id"] == primeiro["id"]
    assert segundo["criado_em"] == "2026-12-27T10:00:00Z"
    assert _como_datetime(_coluna(engine, "ciclos", primeiro["id"])) == datetime(
        2026, 12, 27, 10, 0, 0
    )


def test_put_do_gasto_com_criado_em_nao_troca_a_hora(ambiente):
    client, engine = ambiente
    ciclo = _criar_ciclo(client)
    dia = _criar_dia(client, ciclo["id"])
    gasto = _criar_gasto(client, dia["id"], criado_em="2026-12-27T10:00:00Z")

    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json=_gasto_payload(titulo="Almoço", criado_em="2026-12-27T14:00:00Z"),
    )

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["titulo"] == "Almoço"
    assert resposta.json()["criado_em"] == "2026-12-27T10:00:00Z"
    assert _como_datetime(_coluna(engine, "gastos_dia", gasto["id"])) == datetime(
        2026, 12, 27, 10, 0, 0
    )


def test_put_da_viagem_com_criado_em_nao_troca_a_hora(ambiente):
    client, engine = ambiente
    ciclo = _criar_ciclo(client, criado_em="2026-12-27T10:00:00Z")

    resposta = client.put(
        f"/ciclos/{ciclo['id']}",
        json=_ciclo_payload(titulo="Outra", criado_em="2026-12-27T14:00:00Z"),
    )

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["titulo"] == "Outra"
    assert resposta.json()["criado_em"] == "2026-12-27T10:00:00Z"
    assert _como_datetime(_coluna(engine, "ciclos", ciclo["id"])) == datetime(
        2026, 12, 27, 10, 0, 0
    )


def test_put_nao_preenche_a_hora_de_gasto_e_viagem_antigos(ambiente):
    client, engine = ambiente
    ciclo = _criar_ciclo(client)
    dia = _criar_dia(client, ciclo["id"])
    gasto = _criar_gasto(client, dia["id"])
    _apagar_horas(engine)

    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json=_gasto_payload(criado_em="2026-12-27T14:00:00Z"),
    )
    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["criado_em"] is None
    resposta = client.put(
        f"/ciclos/{ciclo['id']}", json=_ciclo_payload(criado_em="2026-12-27T14:00:00Z")
    )
    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["criado_em"] is None
    assert _coluna(engine, "gastos_dia", gasto["id"]) is None
    assert _coluna(engine, "ciclos", ciclo["id"]) is None


# --- Antigos saem null; novos saem com Z em toda rota -----------------------


def _apagar_horas(engine):
    """Simula linhas de antes da migration: a coluna fica vazia."""
    with engine.begin() as conexao:
        conexao.execute(text("UPDATE gastos_dia SET criado_em = NULL"))
        conexao.execute(text("UPDATE ciclos SET criado_em = NULL"))


def _gastos_de(ciclo_json: dict) -> list[dict]:
    return [g for dia in ciclo_json["dias"] for g in dia["gastos"]]


def _respostas_de_leitura(client, ciclo_id: int, gasto_id: int) -> dict:
    ciclo = client.get(f"/ciclos/{ciclo_id}")
    resumo = client.get("/usuario/ciclos/resumo")
    resumo_compartilhadas = client.get("/usuario/ciclos/resumo?compartilhadas=true")
    dias = client.get(f"/ciclos/{ciclo_id}/dias")
    detalhe = client.get(f"/gastos/{gasto_id}")
    for resposta in (ciclo, resumo, resumo_compartilhadas, dias, detalhe):
        assert resposta.status_code == 200, resposta.text
    return {
        "ciclo": ciclo.json(),
        "resumo": resumo.json()[0],
        "resumo_compartilhadas": resumo_compartilhadas.json()[0],
        "dias": dias.json(),
        "detalhe": detalhe.json(),
    }


def test_gasto_e_viagem_novos_saem_com_z_em_toda_rota(ambiente):
    client, _ = ambiente
    ciclo = _criar_ciclo(client, criado_em="2026-12-20T09:00:00-03:00")
    dia = _criar_dia(client, ciclo["id"])
    gasto = _criar_gasto(client, dia["id"], criado_em="2026-12-27T08:15:30+01:00")

    # POST
    assert ciclo["criado_em"] == "2026-12-20T12:00:00Z"
    assert gasto["criado_em"] == "2026-12-27T07:15:30Z"

    lidas = _respostas_de_leitura(client, ciclo["id"], gasto["id"])
    for nome in ("ciclo", "resumo", "resumo_compartilhadas"):
        assert lidas[nome]["criado_em"] == "2026-12-20T12:00:00Z", nome
        assert _gastos_de(lidas[nome])[0]["criado_em"] == "2026-12-27T07:15:30Z", nome
    assert lidas["dias"][0]["gastos"][0]["criado_em"] == "2026-12-27T07:15:30Z"
    assert lidas["detalhe"]["criado_em"] == "2026-12-27T07:15:30Z"


def test_gasto_e_viagem_de_antes_da_migration_saem_null(ambiente):
    client, engine = ambiente
    ciclo = _criar_ciclo(client)
    dia = _criar_dia(client, ciclo["id"])
    gasto = _criar_gasto(client, dia["id"])
    _apagar_horas(engine)

    lidas = _respostas_de_leitura(client, ciclo["id"], gasto["id"])
    for nome in ("ciclo", "resumo", "resumo_compartilhadas"):
        assert "criado_em" in lidas[nome] and lidas[nome]["criado_em"] is None, nome
        assert _gastos_de(lidas[nome])[0]["criado_em"] is None, nome
    assert lidas["dias"][0]["gastos"][0]["criado_em"] is None
    assert lidas["detalhe"]["criado_em"] is None

    # O reenvio de um antigo também não preenche a hora.
    reenvio = _criar_gasto(client, dia["id"], criado_em="2026-12-27T10:00:00Z")
    assert reenvio["id"] == gasto["id"]
    assert reenvio["criado_em"] is None
    assert _coluna(engine, "gastos_dia", gasto["id"]) is None


def test_lote_de_dias_nao_ganhou_criado_em(ambiente):
    """Fora do escopo: o dia não tem hora de lançamento."""
    client, _ = ambiente
    ciclo = _criar_ciclo(client)
    resposta = client.post(
        f"/ciclos/{ciclo['id']}/dias/lote",
        json=[{"client_id": "lote-1", "data": "2026-12-27T03:00:00Z"}],
    )
    assert resposta.status_code == 200, resposta.text
    assert "criado_em" not in resposta.json()[0]


def test_migration_nova_adiciona_as_duas_colunas_anulaveis_sem_default():
    from pathlib import Path

    arquivo = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "a8d2f4c6e0b3_add_criado_em_gasto_ciclo.py"
    )
    texto = arquivo.read_text(encoding="utf-8")
    assert "down_revision: Union[str, None] = 'e5b9d3a7c1f4'" in texto
    codigo = texto[texto.index("def upgrade"):]
    assert "server_default" not in codigo
    assert "CURRENT_TIMESTAMP" not in codigo.upper()
    assert "execute" not in codigo  # sem backfill
    assert codigo.count("nullable=True") == 2
