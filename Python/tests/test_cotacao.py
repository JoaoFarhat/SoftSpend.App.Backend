"""GET /cotacao/{moeda}: PTAX de venda com httpx falso.

O falso registra as chamadas e responde pelo par (moeda, data) embutido na
URL do Olinda. Nenhum teste sai à rede; o cache do serviço é limpo em
cada teste porque ele é memória de processo.
"""

import importlib
import re
import sys
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from services import cotacao_service

USER_A = "user-a"


class RespostaHttpxFalsa:
    def __init__(self, corpo, status_code=200):
        self._corpo = corpo
        self.status_code = status_code

    def json(self):
        return self._corpo


class HttpxFalso:
    def __init__(self):
        self.corpos = {}
        self.erro = None
        self.chamadas = []

    def __call__(self, url, **kwargs):
        self.chamadas.append((url, kwargs))
        if self.erro is not None:
            raise self.erro
        moeda = re.search(r"@moeda='([^']+)'", url).group(1)
        data = re.search(r"@dataCotacao='([^']+)'", url).group(1)
        corpo = self.corpos.get((moeda, data), {"value": []})
        return RespostaHttpxFalsa(corpo)


@pytest.fixture(autouse=True)
def cache_limpo():
    cotacao_service.limpar_cache()
    yield
    cotacao_service.limpar_cache()


@pytest.fixture
def httpx_falso(monkeypatch):
    falso = HttpxFalso()
    monkeypatch.setattr(cotacao_service.httpx, "get", falso)
    return falso


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    # Mesmo com a cobrança ligada, a cotação continua fora da assinatura.
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app

    import limiter as limiter_module
    from dependencies import get_current_user_id

    monkeypatch.setattr(limiter_module.limiter, "enabled", False)
    app.dependency_overrides[get_current_user_id] = lambda: USER_A
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _hoje(monkeypatch, ano, mes, dia):
    monkeypatch.setattr(cotacao_service, "_hoje", lambda: date(ano, mes, dia))


def _corpo_ptax(fechamento, abertura=None):
    boletins = []
    if abertura is not None:
        boletins.append(
            {
                "cotacaoVenda": abertura,
                "dataHoraCotacao": "2026-12-08 10:11:13.637779",
                "tipoBoletim": "Abertura",
            }
        )
    boletins.append(
        {
            "cotacaoVenda": fechamento,
            "dataHoraCotacao": "2026-12-08 13:09:20.232493",
            "tipoBoletim": "Fechamento PTAX",
        }
    )
    return {"value": boletins}


def test_sem_token_da_401_antes_de_consultar(client, httpx_falso):
    client.app.dependency_overrides.clear()

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 401
    assert httpx_falso.chamadas == []


def test_dia_util_devolve_fechamento_ptax_como_texto(
    client, httpx_falso, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 8)  # terça-feira
    httpx_falso.corpos[("USD", "12-08-2026")] = _corpo_ptax(
        "5.4321", abertura="5.1111"
    )

    resposta = client.get("/cotacao/usd")

    assert resposta.status_code == 200, resposta.text
    assert resposta.json() == {
        "moeda": "USD",
        "cotacao": "5.432100",
        "data": "2026-12-08",
        "fonte": "PTAX",
    }
    assert len(httpx_falso.chamadas) == 1
    url, kwargs = httpx_falso.chamadas[0]
    assert url.startswith(cotacao_service.HOST_BANCO_CENTRAL)
    assert "@dataCotacao='12-08-2026'" in url
    assert kwargs["timeout"] <= 5
    assert kwargs["follow_redirects"] is False


def test_fim_de_semana_volta_para_sexta(client, httpx_falso, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 13)  # domingo
    httpx_falso.corpos[("EUR", "12-11-2026")] = _corpo_ptax("6.123456")

    resposta = client.get("/cotacao/EUR")

    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert corpo["moeda"] == "EUR"
    assert corpo["cotacao"] == "6.123456"
    assert corpo["data"] == "2026-12-11"
    assert len(httpx_falso.chamadas) == 1
    assert "@dataCotacao='12-11-2026'" in httpx_falso.chamadas[0][0]


def test_recua_ate_a_data_de_sete_dias_atras(
    client, httpx_falso, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 8)  # terça; 7 dias antes também é terça
    httpx_falso.corpos[("USD", "12-01-2026")] = _corpo_ptax("5.2222")

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["data"] == "2026-12-01"
    assert "@dataCotacao='12-01-2026'" in httpx_falso.chamadas[-1][0]


def test_moeda_aceita_sem_ptax_da_404_sem_ir_a_rede(client, httpx_falso):
    resposta = client.get("/cotacao/ARS")

    assert resposta.status_code == 404
    assert resposta.json()["error"] == "cotacao_indisponivel"
    assert httpx_falso.chamadas == []


@pytest.mark.parametrize("moeda", ["BRL", "brl", "XYZ", "BTC", "EURO"])
def test_moeda_fora_da_lista_ou_brl_da_422(client, httpx_falso, moeda):
    resposta = client.get(f"/cotacao/{moeda}")

    assert resposta.status_code == 422
    assert resposta.json()["error"] == "moeda_invalida"
    assert httpx_falso.chamadas == []


def test_tempo_esgotado_sem_cache_da_503(client, httpx_falso, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 8)
    httpx_falso.erro = httpx.TimeoutException("tempo esgotado")

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 503
    assert resposta.json()["error"] == "banco_central_indisponivel"
    assert len(httpx_falso.chamadas) == 1


def test_segunda_chamada_na_mesma_hora_nao_vai_a_rede(
    client, httpx_falso, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 8)
    httpx_falso.corpos[("USD", "12-08-2026")] = _corpo_ptax("5.4321")

    primeira = client.get("/cotacao/USD")
    httpx_falso.erro = httpx.TimeoutException("não deveria ir à rede")
    segunda = client.get("/cotacao/USD")

    assert primeira.status_code == 200, primeira.text
    assert segunda.status_code == 200, segunda.text
    assert segunda.json() == primeira.json()
    assert len(httpx_falso.chamadas) == 1


def test_cache_vencido_volta_se_o_banco_central_estiver_fora(
    client, httpx_falso, monkeypatch
):
    agora = datetime.now(timezone.utc)
    monkeypatch.setattr(cotacao_service, "_agora", lambda: agora)
    _hoje(monkeypatch, 2026, 12, 8)
    httpx_falso.corpos[("USD", "12-08-2026")] = _corpo_ptax("5.4321")

    primeira = client.get("/cotacao/USD")
    assert primeira.status_code == 200, primeira.text

    vencido = agora + timedelta(hours=1, seconds=1)
    monkeypatch.setattr(cotacao_service, "_agora", lambda: vencido)
    httpx_falso.erro = httpx.TimeoutException("tempo esgotado")
    segunda = client.get("/cotacao/USD")

    assert segunda.status_code == 200, segunda.text
    assert segunda.json() == primeira.json()
    # A segunda tentou renovar o cache vencido e só então usou o fallback.
    assert len(httpx_falso.chamadas) == 2


def test_boletim_sem_tipo_usa_o_ultimo_valor_valido(
    client, httpx_falso, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 8)
    httpx_falso.corpos[("JPY", "12-08-2026")] = {
        "value": [
            {"cotacaoVenda": "0.039111"},
            {"cotacaoVenda": "0.039999"},
        ]
    }

    resposta = client.get("/cotacao/JPY")

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["cotacao"] == "0.039999"
