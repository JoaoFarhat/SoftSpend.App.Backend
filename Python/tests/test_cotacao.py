"""GET /cotacao/{moeda}: PTAX de venda com httpx falso.

O falso registra as chamadas e responde pelo par (moeda, data) embutido na
URL do Olinda. Nenhum teste sai à rede; o cache do serviço é limpo em
cada teste porque ele é memória de processo.
"""

import importlib
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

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


def _boletim(tipo, cotacao, hora="2026-12-08 13:09:20.232493"):
    return {
        "cotacaoVenda": cotacao,
        "dataHoraCotacao": hora,
        "tipoBoletim": tipo,
    }


def _corpo_ptax(fechamento, abertura=None, tipo_fechamento="Fechamento"):
    boletins = []
    if abertura is not None:
        boletins.append(
            _boletim("Abertura", abertura, "2026-12-08 10:11:13.637779")
        )
    boletins.append(_boletim(tipo_fechamento, fechamento))
    return {"value": boletins}


def _corpo_boletins_completos(fechamento, tipo_fechamento="Fechamento"):
    return {
        "value": [
            _boletim("Abertura", "5.1111", "2026-12-08 10:06:12.274423"),
            _boletim(
                "Intermediário", "5.2222", "2026-12-08 11:07:17.753642"
            ),
            _boletim(
                "Fechamento Interbancário",
                "5.3333",
                "2026-12-08 13:04:00.000000",
            ),
            _boletim(tipo_fechamento, fechamento),
        ]
    }


def test_sem_token_da_401_antes_de_consultar(client, httpx_falso):
    client.app.dependency_overrides.clear()

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 401
    assert httpx_falso.chamadas == []


@pytest.mark.parametrize("tipo_fechamento", ["Fechamento", "Fechamento PTAX"])
def test_dia_util_devolve_fechamento_ptax_como_texto(
    client, httpx_falso, monkeypatch, tipo_fechamento
):
    _hoje(monkeypatch, 2026, 12, 8)  # terça-feira
    httpx_falso.corpos[("USD", "12-08-2026")] = _corpo_boletins_completos(
        "5.4321", tipo_fechamento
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


def test_dia_sem_fechamento_recua_para_o_dia_util_anterior(
    client, httpx_falso, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 8)  # terça-feira
    httpx_falso.corpos[("USD", "12-08-2026")] = {
        "value": [
            _boletim("Abertura", "5.1111", "2026-12-08 10:06:12.274423"),
            _boletim(
                "Intermediário", "5.2222", "2026-12-08 11:07:17.753642"
            ),
        ]
    }
    httpx_falso.corpos[("USD", "12-07-2026")] = _corpo_ptax("5.2222")

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["data"] == "2026-12-07"
    assert len(httpx_falso.chamadas) == 2
    assert "@dataCotacao='12-08-2026'" in httpx_falso.chamadas[0][0]
    assert "@dataCotacao='12-07-2026'" in httpx_falso.chamadas[1][0]


def test_fechamento_interbancario_nao_conta_como_ptax(
    client, httpx_falso, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 8)  # terça-feira
    httpx_falso.corpos[("USD", "12-08-2026")] = {
        "value": [
            _boletim("Abertura", "5.1111", "2026-12-08 10:06:12.274423"),
            _boletim(
                "Intermediário", "5.2222", "2026-12-08 11:07:17.753642"
            ),
            _boletim(
                "Fechamento Interbancário",
                "5.9999",
                "2026-12-08 13:04:00.000000",
            ),
        ]
    }
    httpx_falso.corpos[("USD", "12-07-2026")] = _corpo_ptax("5.2222")

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["cotacao"] == "5.222200"
    assert resposta.json()["data"] == "2026-12-07"
    assert len(httpx_falso.chamadas) == 2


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


def test_sem_ptax_na_janela_fica_em_cache_por_uma_hora(
    client, httpx_falso, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 8)  # terça-feira

    primeira = client.get("/cotacao/USD")

    assert primeira.status_code == 404
    assert primeira.json()["error"] == "cotacao_indisponivel"
    # 8, 7, 4, 3, 2 e 1 de dezembro: os dias úteis da janela de 8 dias.
    assert len(httpx_falso.chamadas) == 6

    httpx_falso.erro = httpx.TimeoutException("não deveria ir à rede")
    segunda = client.get("/cotacao/USD")

    assert segunda.status_code == 404
    assert segunda.json()["error"] == "cotacao_indisponivel"
    assert len(httpx_falso.chamadas) == 6


def test_cache_negativo_vencido_nao_esconde_falha_do_banco_central(
    client, httpx_falso, monkeypatch
):
    relogio = [datetime.now(timezone.utc)]
    monkeypatch.setattr(cotacao_service, "_agora", lambda: relogio[0])
    _hoje(monkeypatch, 2026, 12, 8)

    primeira = client.get("/cotacao/USD")
    assert primeira.status_code == 404

    relogio[0] += timedelta(hours=1, seconds=1)
    httpx_falso.erro = httpx.TimeoutException("tempo esgotado")
    segunda = client.get("/cotacao/USD")

    assert segunda.status_code == 503
    assert segunda.json()["error"] == "banco_central_indisponivel"


def test_pedidos_simultaneos_com_cache_vencido_fazem_uma_busca_so(
    httpx_falso, monkeypatch
):
    relogio = [datetime.now(timezone.utc)]
    monkeypatch.setattr(cotacao_service, "_agora", lambda: relogio[0])
    _hoje(monkeypatch, 2026, 12, 8)
    httpx_falso.corpos[("USD", "12-08-2026")] = _corpo_ptax("5.1111")

    inicial = cotacao_service.buscar_cotacao("USD")
    assert inicial.cotacao == Decimal("5.111100")
    relogio[0] += timedelta(hours=1, seconds=1)

    comecou_rede = threading.Event()
    liberar_rede = threading.Event()
    chamadas_rede = [0]

    def get_lento(url, **kwargs):
        chamadas_rede[0] += 1
        comecou_rede.set()
        liberar_rede.wait(2)
        return RespostaHttpxFalsa(_corpo_ptax("5.5555"))

    monkeypatch.setattr(cotacao_service.httpx, "get", get_lento)

    trava_original = cotacao_service._trava_da_moeda
    entradas_na_trava = []
    entradas_lock = threading.Lock()
    segunda_na_trava = threading.Event()

    class TravaObservada:
        def __init__(self, trava):
            self._trava = trava

        def __enter__(self):
            with entradas_lock:
                entradas_na_trava.append(threading.get_ident())
                if len(entradas_na_trava) == 2:
                    segunda_na_trava.set()
            return self._trava.__enter__()

        def __exit__(self, *args):
            return self._trava.__exit__(*args)

    def trava_observada(moeda):
        return TravaObservada(trava_original(moeda))

    monkeypatch.setattr(cotacao_service, "_trava_da_moeda", trava_observada)

    with ThreadPoolExecutor(max_workers=2) as pool:
        primeiro = pool.submit(cotacao_service.buscar_cotacao, "USD")
        assert comecou_rede.wait(2)
        segundo = pool.submit(cotacao_service.buscar_cotacao, "USD")
        assert segunda_na_trava.wait(2)
        liberar_rede.set()

        resultado_primeiro = primeiro.result(timeout=2)
        resultado_segundo = segundo.result(timeout=2)

    assert chamadas_rede[0] == 1
    assert resultado_primeiro.cotacao == Decimal("5.555500")
    assert resultado_segundo.cotacao == Decimal("5.555500")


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


def test_busca_respeita_teto_total_de_quinze_segundos(client, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 8)
    relogio = [0.0]
    timeouts = []

    def get_lento_vazio(url, **kwargs):
        timeouts.append(kwargs["timeout"])
        # Resposta vazia que chega quase no limite de cada chamada: sem o
        # teto total, os dias úteis da janela prenderiam a thread em fila.
        relogio[0] += 4.9
        return RespostaHttpxFalsa({"value": []})

    monkeypatch.setattr(cotacao_service, "_monotonico", lambda: relogio[0])
    monkeypatch.setattr(cotacao_service.httpx, "get", get_lento_vazio)

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 503
    assert resposta.json()["error"] == "banco_central_indisponivel"
    assert len(timeouts) == 4
    assert timeouts[:3] == [5.0, 5.0, 5.0]
    assert timeouts[3] == pytest.approx(0.3)


def test_boletim_sem_tipo_nao_conta_como_ptax(
    client, httpx_falso, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 8)
    httpx_falso.corpos[("JPY", "12-08-2026")] = {
        "value": [
            {"cotacaoVenda": "0.039111"},
            {"cotacaoVenda": "0.039999"},
        ]
    }
    httpx_falso.corpos[("JPY", "12-07-2026")] = _corpo_ptax("0.039222")

    resposta = client.get("/cotacao/JPY")

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["cotacao"] == "0.039222"
    assert resposta.json()["data"] == "2026-12-07"
    assert len(httpx_falso.chamadas) == 2
