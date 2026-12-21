"""Viagem com moeda e gasto com a cotação daquele gasto.

`ciclos.moeda` é informativa (padrão "BRL"). O gasto pode guardar
`moeda_original`, `valor_original` e `cotacao` (reais por 1 unidade), os três
juntos; `valor` continua em reais, tem de bater com `valor_original × cotacao`
(ROUND_HALF_UP, tolerância de R$ 0,01) e é o único que soma nos totais. No
PUT, qualquer chave presente regrava e `null` limpa; sem nenhuma (o app
antigo não manda os campos), o gravado fica só se o valor ainda bater com a
conversão.

Mesmo padrão de `test_titulo_gasto.py`: SQLite em `tmp_path`,
`app.dependency_overrides` para `get_db` e `get_current_user_id`.
"""

import csv
import importlib
import io
import logging
import sys
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

USER_A = "user-a"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app

    import limiter as limiter_module
    import models
    from database import Base, get_db
    from dependencies import get_current_user_id

    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    engine = create_engine(f"sqlite:///{tmp_path}/moeda.db")
    Base.metadata.create_all(engine)
    session = Session(engine)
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
        yield session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user_id] = lambda: USER_A
    try:
        test_client = TestClient(app)
        test_client.session = session
        yield test_client
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def _ciclo_payload(**kwargs):
    payload = {
        "client_id": "ciclo-client-1",
        "valor_total": "700.00",
        "periodo": "01/11/2026 a 07/11/2026",
        "diaria": "100.00",
        "titulo": "Lisboa",
    }
    payload.update(kwargs)
    return payload


def _euro(**kwargs):
    # 20,00 € × 6,123456 = 122,46912 → 122,47
    payload = {
        "client_id": "gasto-eur",
        "titulo": "Jantar",
        "valor": "122.47",
        "categoria": "ALIMENTACAO",
        "moeda_original": "EUR",
        "valor_original": "20.00",
        "cotacao": "6.123456",
    }
    payload.update(kwargs)
    return payload


def _ciclo(client, **kwargs) -> dict:
    resposta = client.post("/ciclos", json=_ciclo_payload(**kwargs))
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _dia(client, ciclo_id: int) -> dict:
    resposta = client.post(
        f"/ciclos/{ciclo_id}/dias",
        json={"client_id": "dia-client-1", "data": "2026-11-01T00:00:00Z"},
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _ciclo_e_dia(client, **kwargs):
    ciclo = _ciclo(client, **kwargs)
    return ciclo, _dia(client, ciclo["id"])


# --- ciclo -------------------------------------------------------------------


def test_ciclo_criado_sem_moeda_volta_brl(client):
    ciclo = _ciclo(client)

    assert ciclo["moeda"] == "BRL"
    assert client.get(f"/ciclos/{ciclo['id']}").json()["moeda"] == "BRL"


def test_ciclo_criado_com_moeda_da_lista(client):
    ciclo = _ciclo(client, moeda="EUR")

    assert ciclo["moeda"] == "EUR"
    resumo = client.get("/usuario/ciclos/resumo").json()
    assert resumo[0]["moeda"] == "EUR"


@pytest.mark.parametrize("moeda", ["XYZ", "BTC", "EURO", "", 978])
def test_ciclo_com_moeda_fora_da_lista_da_422(client, moeda):
    resposta = client.post("/ciclos", json=_ciclo_payload(moeda=moeda))

    assert resposta.status_code == 422


def test_put_ciclo_sem_moeda_mantem(client):
    ciclo = _ciclo(client, moeda="USD")

    resposta = client.put(
        f"/ciclos/{ciclo['id']}", json=_ciclo_payload(titulo="Nova York")
    )

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["titulo"] == "Nova York"
    assert resposta.json()["moeda"] == "USD"


def test_put_ciclo_com_moeda_troca(client):
    ciclo = _ciclo(client, moeda="USD")

    resposta = client.put(f"/ciclos/{ciclo['id']}", json=_ciclo_payload(moeda="GBP"))

    assert resposta.json()["moeda"] == "GBP"


def test_put_ciclo_com_moeda_null_volta_brl(client):
    ciclo = _ciclo(client, moeda="USD")

    resposta = client.put(f"/ciclos/{ciclo['id']}", json=_ciclo_payload(moeda=None))

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["moeda"] == "BRL"


# --- gasto: criação ----------------------------------------------------------


def test_gasto_em_euro_com_valor_certo_e_aceito(client):
    _, dia = _ciclo_e_dia(client, moeda="EUR")

    resposta = client.post(f"/dias/{dia['id']}/gastos", json=_euro())

    assert resposta.status_code == 200, resposta.text
    gasto = resposta.json()
    assert gasto["valor"] == 122.47
    assert gasto["moeda_original"] == "EUR"
    assert gasto["valor_original"] == 20.0
    assert gasto["cotacao"] == "6.123456"


def test_gasto_aceita_diferenca_de_um_centavo(client):
    _, dia = _ciclo_e_dia(client)

    # Conta exata: 122,47; 122,46 e 122,48 ainda passam.
    for i, valor in enumerate(["122.46", "122.48"]):
        resposta = client.post(
            f"/dias/{dia['id']}/gastos",
            json=_euro(client_id=f"g-{i}", valor=valor),
        )
        assert resposta.status_code == 200, resposta.text


def test_gasto_arredonda_meio_centavo_para_cima(client):
    _, dia = _ciclo_e_dia(client)

    # 10,00 × 0,0005 = 0,005 → 0,01 (ROUND_HALF_UP); com tolerância de 0,01,
    # 0,02 passa e 0,03 não.
    ok = client.post(
        f"/dias/{dia['id']}/gastos",
        json=_euro(client_id="g-ok", moeda_original="JPY", valor_original="10.00",
                   cotacao="0.0005", valor="0.02"),
    )
    fora = client.post(
        f"/dias/{dia['id']}/gastos",
        json=_euro(client_id="g-fora", moeda_original="JPY",
                   valor_original="10.00", cotacao="0.0005", valor="0.03"),
    )

    assert ok.status_code == 200, ok.text
    assert fora.status_code == 422


def test_gasto_sem_moeda_continua_igual(client):
    _, dia = _ciclo_e_dia(client)

    resposta = client.post(
        f"/dias/{dia['id']}/gastos",
        json={"client_id": "g", "titulo": "Café", "valor": "8.50",
              "categoria": "ALIMENTACAO"},
    )

    assert resposta.status_code == 200, resposta.text
    gasto = resposta.json()
    assert gasto["moeda_original"] is None
    assert gasto["valor_original"] is None
    assert gasto["cotacao"] is None


@pytest.mark.parametrize(
    "faltando",
    [
        ("moeda_original",),
        ("valor_original",),
        ("cotacao",),
        ("moeda_original", "valor_original"),
        ("moeda_original", "cotacao"),
        ("valor_original", "cotacao"),
    ],
)
@pytest.mark.parametrize("como", ["ausente", "null"])
def test_gasto_com_so_parte_dos_campos_da_422(client, faltando, como):
    _, dia = _ciclo_e_dia(client)
    payload = _euro()
    for campo in faltando:
        if como == "ausente":
            del payload[campo]
        else:
            payload[campo] = None

    resposta = client.post(f"/dias/{dia['id']}/gastos", json=payload)

    assert resposta.status_code == 422


def test_gasto_com_moeda_original_brl_da_422(client):
    _, dia = _ciclo_e_dia(client)

    resposta = client.post(
        f"/dias/{dia['id']}/gastos",
        json=_euro(moeda_original="BRL", valor_original="122.47", cotacao="1"),
    )

    assert resposta.status_code == 422


@pytest.mark.parametrize("moeda", ["XYZ", "BTC", "brl", ""])
def test_gasto_com_moeda_fora_da_lista_da_422(client, moeda):
    _, dia = _ciclo_e_dia(client)

    resposta = client.post(
        f"/dias/{dia['id']}/gastos", json=_euro(moeda_original=moeda)
    )

    assert resposta.status_code == 422


@pytest.mark.parametrize("valor", ["122.45", "122.49", "20.00", "1000.00"])
def test_gasto_com_valor_fora_da_tolerancia_da_422(client, valor):
    _, dia = _ciclo_e_dia(client)

    resposta = client.post(f"/dias/{dia['id']}/gastos", json=_euro(valor=valor))

    assert resposta.status_code == 422


@pytest.mark.parametrize(
    "campo,valor",
    [
        ("valor_original", "0"),
        ("valor_original", "-5.00"),
        ("valor_original", "10000000000.00"),
        ("cotacao", "0"),
        ("cotacao", "-1"),
        ("cotacao", "123456789.000000"),
    ],
)
def test_gasto_com_original_ou_cotacao_invalidos_da_422(client, campo, valor):
    _, dia = _ciclo_e_dia(client)

    resposta = client.post(
        f"/dias/{dia['id']}/gastos", json=_euro(**{campo: valor})
    )

    assert resposta.status_code == 422


def test_gasto_total_soma_so_o_valor_em_reais(client):
    ciclo, dia = _ciclo_e_dia(client, moeda="EUR")

    client.post(f"/dias/{dia['id']}/gastos", json=_euro())
    client.post(
        f"/dias/{dia['id']}/gastos",
        json={"client_id": "g-brl", "titulo": "Café", "valor": "10.00",
              "categoria": "ALIMENTACAO"},
    )

    lido = client.get(f"/ciclos/{ciclo['id']}").json()
    assert lido["gasto_total"] == 132.47
    assert lido["dias"][0]["saldo"] == pytest.approx(100 - 132.47)


# --- gasto: edição -----------------------------------------------------------


def _gasto_em_euro(client):
    ciclo, dia = _ciclo_e_dia(client)
    gasto = client.post(f"/dias/{dia['id']}/gastos", json=_euro()).json()
    return ciclo, dia, gasto


def test_put_gasto_sem_as_chaves_mantem_a_cotacao(client):
    ciclo, _, gasto = _gasto_em_euro(client)

    # O app antigo não conhece os campos: manda só título, valor e categoria.
    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json={"titulo": "Jantar no Chiado", "valor": "122.47",
              "categoria": "ALIMENTACAO"},
    )

    assert resposta.status_code == 200, resposta.text
    editado = resposta.json()
    assert editado["titulo"] == "Jantar no Chiado"
    assert editado["moeda_original"] == "EUR"
    assert editado["valor_original"] == 20.0
    assert editado["cotacao"] == "6.123456"
    assert client.get(f"/ciclos/{ciclo['id']}").json()["gasto_total"] == 122.47


def test_put_gasto_sem_as_chaves_com_valor_dentro_da_tolerancia_mantem_os_tres(client):
    _, _, gasto = _gasto_em_euro(client)

    # 20,00 € × 6,123456 = 122,47; a tolerância aceita um centavo.
    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json={"titulo": "Jantar", "valor": "122.48",
              "categoria": "ALIMENTACAO"},
    )

    assert resposta.status_code == 200, resposta.text
    editado = resposta.json()
    assert editado["valor"] == 122.48
    assert editado["moeda_original"] == "EUR"
    assert editado["valor_original"] == 20.0
    assert editado["cotacao"] == "6.123456"


def test_put_gasto_sem_as_chaves_com_valor_fora_da_tolerancia_limpa_os_tres(
    client, caplog
):
    ciclo, _, gasto = _gasto_em_euro(client)

    # O app antigo edita o valor em reais sem conhecer a cotação. Como 130,00
    # não bate com 20,00 € × 6,123456, o gasto passa a ser só em reais.
    with caplog.at_level(logging.INFO, logger="services.gasto_service"):
        resposta = client.put(
            f"/gastos/{gasto['id']}",
            json={"titulo": "Jantar em reais", "valor": "130.00",
                  "categoria": "ALIMENTACAO"},
        )

    assert resposta.status_code == 200, resposta.text
    editado = resposta.json()
    assert editado["valor"] == 130.0
    assert editado["moeda_original"] is None
    assert editado["valor_original"] is None
    assert editado["cotacao"] is None
    assert client.get(f"/ciclos/{ciclo['id']}").json()["gasto_total"] == 130.0

    registros = [r for r in caplog.records if r.name == "services.gasto_service"]
    assert len(registros) == 1
    texto_log = registros[0].getMessage()
    assert str(gasto["id"]) in texto_log
    for vazado in ("EUR", "20.00", "6.123456", "122.47", "130.00"):
        assert vazado not in texto_log

    resposta_csv = client.get(
        f"/ciclos/{ciclo['id']}/export", params={"formato": "csv"}
    )

    assert resposta_csv.status_code == 200, resposta_csv.text
    texto = resposta_csv.content.decode("utf-8-sig")
    linhas = list(csv.reader(io.StringIO(texto), delimiter=";"))
    linha = next(l for l in linhas if len(l) > 2 and l[2] == "Jantar em reais")
    assert linha[4] == "130,00"
    assert linha[-3:] == ["", "", ""]


def test_put_gasto_com_null_limpa_a_cotacao(client):
    _, _, gasto = _gasto_em_euro(client)

    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json={"titulo": "Jantar", "valor": "122.47", "categoria": "ALIMENTACAO",
              "moeda_original": None, "valor_original": None, "cotacao": None},
    )

    assert resposta.status_code == 200, resposta.text
    editado = resposta.json()
    assert editado["moeda_original"] is None
    assert editado["valor_original"] is None
    assert editado["cotacao"] is None


def test_put_gasto_com_so_uma_chave_null_limpa_os_tres(client):
    _, _, gasto = _gasto_em_euro(client)

    # Os três andam juntos: nunca sobra moeda sem cotação gravada.
    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json={"titulo": "Jantar", "valor": "122.47", "categoria": "ALIMENTACAO",
              "cotacao": None},
    )

    assert resposta.status_code == 200, resposta.text
    editado = resposta.json()
    assert editado["moeda_original"] is None
    assert editado["valor_original"] is None
    assert editado["cotacao"] is None


def test_put_gasto_com_nova_cotacao_troca_e_ajusta_total(client):
    ciclo, _, gasto = _gasto_em_euro(client)

    # 30,00 US$ × 5,5 = 165,00
    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json={"titulo": "Jantar", "valor": "165.00", "categoria": "ALIMENTACAO",
              "moeda_original": "USD", "valor_original": "30.00",
              "cotacao": "5.5"},
    )

    assert resposta.status_code == 200, resposta.text
    editado = resposta.json()
    assert editado["moeda_original"] == "USD"
    assert editado["valor_original"] == 30.0
    assert editado["cotacao"] == "5.500000"
    assert client.get(f"/ciclos/{ciclo['id']}").json()["gasto_total"] == 165.0


def test_put_gasto_com_parte_dos_campos_da_422_e_nao_muda(client):
    _, _, gasto = _gasto_em_euro(client)

    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json={"titulo": "Jantar", "valor": "122.47", "categoria": "ALIMENTACAO",
              "moeda_original": "USD"},
    )

    assert resposta.status_code == 422
    import models

    gravado = client.session.get(models.Gasto, gasto["id"])
    client.session.refresh(gravado)
    assert gravado.moeda_original == "EUR"
    assert gravado.cotacao == Decimal("6.123456")


def test_put_gasto_com_valor_fora_da_tolerancia_da_422(client):
    _, _, gasto = _gasto_em_euro(client)

    resposta = client.put(f"/gastos/{gasto['id']}", json=_euro(valor="130.00"))

    assert resposta.status_code == 422


# --- DTO direto --------------------------------------------------------------


def test_request_arredonda_cotacao_para_6_casas():
    from dtos.gasto.gasto_request import GastoRequest

    req = GastoRequest(
        titulo="x", valor="122.47", categoria="ALIMENTACAO",
        moeda_original="eur", valor_original=20, cotacao=6.1234564999,
    )

    assert req.moeda_original == "EUR"
    assert req.cotacao == Decimal("6.123456")
    assert req.valor_original == Decimal("20.00")
