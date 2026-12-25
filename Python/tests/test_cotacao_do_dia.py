"""GET /cotacao/{moeda}: fechamento PTAX do Banco Central (`docs/cotacao-do-dia.md`).

O Banco Central é trocado por um falso (`httpx.get` do serviço), que serve o
arquivo real de 17/12/2026 (`fechamento_20261217.csv`, baixado de
`https://www4.bcb.gov.br/Download/fechamento/20261217.csv`) com a data trocada
para o dia pedido. O relógio monotônico do serviço também é trocado quando o
teste precisa simular espera. Nenhum teste sai à rede. O banco é um SQLite em
`tmp_path` com as tabelas do `Base.metadata`.
"""

import importlib
import importlib.util
import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import sessionmaker

from models.cotacao import MARCA_SEM_BOLETIM, CotacaoDia
from services import cotacao_service

USER_A = "user-a"
_PASTA = Path(__file__).resolve().parent
_AMOSTRA = (_PASTA / "fechamento_20261217.csv").read_bytes()
_MIGRACAO = (
    _PASTA.parent / "alembic" / "versions" / "e5b9d3a7c1f4_add_cotacoes_dia.py"
)


def _arquivo(dia: date, sem: tuple[str, ...] = ()) -> bytes:
    """A amostra real com a data trocada para `dia` (e sem as moedas `sem`)."""
    texto = _AMOSTRA.decode("latin-1").replace(
        "17/12/2026", dia.strftime("%d/%m/%Y")
    )
    linhas = [
        linha
        for linha in texto.splitlines()
        if linha.split(";")[3] not in sem
    ]
    return ("\r\n".join(linhas) + "\r\n").encode("latin-1")


class RespostaFalsa:
    def __init__(self, status_code: int, content: bytes = b""):
        self.status_code = status_code
        self.content = content


class BancoCentralFalso:
    """Responde pelo `AAAAMMDD` da URL; dia sem arquivo cadastrado é 404."""

    def __init__(self):
        self.arquivos: dict[str, RespostaFalsa] = {}
        self.erro: Exception | None = None
        self.chamadas: list[tuple[str, dict]] = []
        self.ao_baixar = None

    def publicar(self, dia: date, conteudo: bytes | None = None, status=200):
        self.arquivos[dia.strftime("%Y%m%d")] = RespostaFalsa(
            status, _arquivo(dia) if conteudo is None else conteudo
        )

    def dias_chamados(self) -> list[str]:
        return [url.rsplit("/", 1)[1].removesuffix(".csv") for url, _ in self.chamadas]

    def __call__(self, url, **kwargs):
        self.chamadas.append((url, kwargs))
        if self.ao_baixar is not None:
            self.ao_baixar()
        if self.erro is not None:
            raise self.erro
        dia = url.rsplit("/", 1)[1].removesuffix(".csv")
        return self.arquivos.get(dia, RespostaFalsa(404, b"<html>404</html>"))


@pytest.fixture(autouse=True)
def cache_limpo():
    cotacao_service.limpar_cache()
    yield
    cotacao_service.limpar_cache()


@pytest.fixture
def bc(monkeypatch):
    falso = BancoCentralFalso()
    monkeypatch.setattr(cotacao_service.httpx, "get", falso)
    return falso


@pytest.fixture
def banco(tmp_path):
    from database import Base

    engine = create_engine(f"sqlite:///{tmp_path}/cotacao.db")
    Base.metadata.create_all(engine)
    Sessao = sessionmaker(bind=engine)
    yield Sessao
    engine.dispose()


@pytest.fixture
def sessoes():
    """Sessões abertas pelas requisições (para conferir a transação)."""
    return []


@pytest.fixture
def client(monkeypatch, banco, sessoes):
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
    from database import get_db
    from dependencies import get_current_user_id

    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    def override_db():
        db = banco()
        sessoes.append(db)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user_id] = lambda: USER_A
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _hoje(monkeypatch, ano, mes, dia):
    monkeypatch.setattr(cotacao_service, "_hoje", lambda: date(ano, mes, dia))


def _linhas(banco, dia: date | None = None):
    with banco() as db:
        consulta = select(CotacaoDia.data, CotacaoDia.moeda, CotacaoDia.venda)
        if dia is not None:
            consulta = consulta.where(CotacaoDia.data == dia)
        return db.execute(consulta).all()


def _contar(banco) -> int:
    with banco() as db:
        return db.execute(select(func.count()).select_from(CotacaoDia)).scalar()


def _marcar_sem_boletim(banco, dia: date, criado_em: datetime) -> None:
    with banco() as db:
        db.add(
            CotacaoDia(
                data=dia,
                moeda=MARCA_SEM_BOLETIM,
                venda=None,
                criado_em=criado_em,
            )
        )
        db.commit()


def _criado_da_marca(banco, dia: date) -> datetime:
    with banco() as db:
        return db.execute(
            select(CotacaoDia.criado_em).where(
                CotacaoDia.data == dia,
                CotacaoDia.moeda == MARCA_SEM_BOLETIM,
            )
        ).scalar_one()


# ------------------------------------------------------------ arquivo


def test_amostra_real_tem_as_moedas_aceitas_e_a_venda_certa():
    vendas = cotacao_service.ler_fechamento(_AMOSTRA, date(2026, 12, 17))

    assert len(vendas) == 156
    assert vendas["USD"] == Decimal("5.72560000")
    assert vendas["EUR"] == Decimal("6.12700000")
    assert vendas["PYG"] == Decimal("0.00091830")
    aceitas = {"USD", "EUR", "GBP", "JPY", "ARS", "UYU", "PYG", "CLP", "COP",
               "MXN", "CAD", "AUD", "CHF", "CNY"}
    assert aceitas <= set(vendas)


@pytest.mark.parametrize(
    "conteudo",
    [
        b"<html><body>Erro</body></html>",
        b"",
        b"18/12/2026;220;A;USD;5,72500000;5,72560000;1,00000000;1,00000000\n",
        b"17/12/2026;220;A;USD;5,72500000;5,72560000;1,00000000\n",
        b"17/12/2026;220;A;USD;5,72500000;abc;1,00000000;1,00000000\n",
        b"17/12/2026;220;A;USD;5,72500000;0,00000000;1,00000000;1,00000000\n",
    ],
)
def test_arquivo_fora_do_formato_e_recusado(conteudo):
    with pytest.raises(ValueError):
        cotacao_service.ler_fechamento(conteudo, date(2026, 12, 17))


# ------------------------------------------------------------ regras


def test_sem_login_da_401_sem_ir_ao_banco_central(client, bc):
    client.app.dependency_overrides.pop(
        importlib.import_module("dependencies").get_current_user_id
    )

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 401
    assert bc.chamadas == []


def test_dia_util_devolve_a_venda_com_6_casas(client, bc, banco, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 17)  # quinta-feira
    bc.publicar(date(2026, 12, 17))

    resposta = client.get("/cotacao/usd")

    assert resposta.status_code == 200, resposta.text
    assert resposta.json() == {
        "moeda": "USD",
        "cotacao": "5.725600",
        "data_cotacao": "2026-12-17",
        "data_pedida": "2026-12-17",
        "data": "2026-12-17",
        "fonte": "PTAX",
    }
    url, kwargs = bc.chamadas[0]
    assert url == "https://www4.bcb.gov.br/Download/fechamento/20261217.csv"
    assert kwargs == {"timeout": 5.0, "follow_redirects": False}
    # O arquivo inteiro fica gravado, uma linha por moeda.
    assert len(_linhas(banco, date(2026, 12, 17))) == 156


def test_busca_no_banco_central_sem_transacao_aberta(
    client, bc, monkeypatch, sessoes
):
    _hoje(monkeypatch, 2026, 12, 17)
    bc.publicar(date(2026, 12, 17))
    abertas = []
    bc.ao_baixar = lambda: abertas.append(sessoes[-1].in_transaction())

    assert client.get("/cotacao/USD").status_code == 200
    assert abertas == [False]


def test_data_pedida_no_passado(client, bc, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 21)
    bc.publicar(date(2026, 12, 17))

    resposta = client.get("/cotacao/EUR", params={"data": "2026-12-17"})

    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert corpo["cotacao"] == "6.127000"
    assert corpo["data_cotacao"] == "2026-12-17"
    assert corpo["data_pedida"] == "2026-12-17"


def test_sabado_devolve_a_de_sexta(client, bc, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 19)  # sábado
    bc.publicar(date(2026, 12, 18))  # sexta-feira

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert corpo["data_cotacao"] == "2026-12-18"
    assert corpo["data_pedida"] == "2026-12-19"
    assert corpo["data"] == "2026-12-18"
    assert corpo["cotacao"] == "5.725600"
    # Fim de semana nem é pedido ao Banco Central.
    assert bc.dias_chamados() == ["20261218"]


def test_domingo_pedido_por_data_devolve_a_de_sexta(client, bc, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 22)
    bc.publicar(date(2026, 12, 18))

    resposta = client.get("/cotacao/USD", params={"data": "2026-12-20"})

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["data_cotacao"] == "2026-12-18"
    assert bc.dias_chamados() == ["20261218"]


def test_segundo_pedido_igual_nao_chama_o_banco_central(client, bc, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 19)
    bc.publicar(date(2026, 12, 18))

    primeira = client.get("/cotacao/USD")
    segunda = client.get("/cotacao/USD")
    # Outra moeda do mesmo dia já veio no mesmo arquivo.
    outra = client.get("/cotacao/GBP")

    assert primeira.status_code == segunda.status_code == outra.status_code == 200
    assert segunda.json() == primeira.json()
    assert outra.json()["cotacao"] == "7.301300"
    assert len(bc.chamadas) == 1


def test_hoje_sem_boletim_devolve_ontem_e_nao_marca_hoje(
    client, bc, banco, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 18)  # sexta, boletim ainda não saiu
    bc.publicar(date(2026, 12, 17))

    resposta = client.get("/cotacao/USD")

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["data_cotacao"] == "2026-12-17"
    assert resposta.json()["data_pedida"] == "2026-12-18"
    assert bc.dias_chamados() == ["20261218", "20261217"]
    assert _linhas(banco, date(2026, 12, 18)) == []

    # Logo depois, não pergunta de hoje de novo.
    assert client.get("/cotacao/USD").json()["data_cotacao"] == "2026-12-17"
    assert len(bc.chamadas) == 2

    # Passados os minutos de memória, o boletim de hoje saiu e é usado.
    cotacao_service.limpar_cache()
    bc.publicar(date(2026, 12, 18), _arquivo(date(2026, 12, 18)).replace(
        b"5,72560000", b"5,80000000"
    ))
    depois = client.get("/cotacao/USD")
    assert depois.json()["data_cotacao"] == "2026-12-18"
    assert depois.json()["cotacao"] == "5.800000"


def test_feriado_com_marca_definitiva_nao_volta_ao_banco_central(
    client, bc, banco, monkeypatch
):
    # Com o dia já 8 dias atrás, a marca nasce definitiva; mais nova, ela
    # seria tentada de novo no segundo pedido.
    _hoje(monkeypatch, 2027, 1, 2)
    agora = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(cotacao_service, "_agora", lambda: agora)
    bc.publicar(date(2026, 12, 24))  # 25/12 (sexta) é Natal

    primeira = client.get("/cotacao/USD", params={"data": "2026-12-25"})

    assert primeira.status_code == 200, primeira.text
    assert primeira.json()["data_cotacao"] == "2026-12-24"
    assert bc.dias_chamados() == ["20261225", "20261224"]
    assert _linhas(banco, date(2026, 12, 25)) == [
        (date(2026, 12, 25), MARCA_SEM_BOLETIM, None)
    ]

    segunda = client.get("/cotacao/USD", params={"data": "2026-12-25"})
    assert segunda.json() == primeira.json()
    assert len(bc.chamadas) == 2


def test_404_de_dia_recente_nao_vira_marca(client, bc, banco, monkeypatch):
    """Ontem com 404 (atraso ou falha passageira) não fica vazio para sempre."""
    _hoje(monkeypatch, 2026, 12, 18)
    bc.publicar(date(2026, 12, 18))
    bc.publicar(date(2026, 12, 16))
    # 17/12 ainda não respondeu.

    r = client.get("/cotacao/USD", params={"data": "2026-12-17"})

    assert r.status_code == 200, r.text
    assert r.json()["data_cotacao"] == "2026-12-16"
    assert _linhas(banco, date(2026, 12, 17)) == []

    # Passada a memória curta, o arquivo de 17/12 apareceu e é usado.
    cotacao_service.limpar_cache()
    bc.publicar(date(2026, 12, 17))
    depois = client.get("/cotacao/USD", params={"data": "2026-12-17"})
    assert depois.json()["data_cotacao"] == "2026-12-17"


@pytest.mark.parametrize(
    "moeda,params",
    [
        ("XYZ", {}),
        ("BRL", {}),
        ("brl", {}),
        ("US", {}),
        ("USD", {"data": "2026-12-18"}),  # amanhã
        ("USD", {"data": "2020-01-02"}),  # mais de 5 anos
    ],
)
def test_pedido_invalido_da_422_sem_ir_ao_banco_central(
    client, bc, monkeypatch, moeda, params
):
    _hoje(monkeypatch, 2026, 12, 17)

    resposta = client.get(f"/cotacao/{moeda}", params=params)

    assert resposta.status_code == 422
    assert bc.chamadas == []


def test_422_diz_qual_campo(client, bc, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 17)

    assert client.get("/cotacao/BRL").json()["error"] == "moeda_invalida"
    futura = client.get("/cotacao/USD", params={"data": "2026-12-18"})
    assert futura.json()["error"] == "data_invalida"


@pytest.mark.parametrize(
    "erro,resposta",
    [
        (httpx.ConnectTimeout("lento"), None),
        (httpx.ConnectError("fora"), None),
        (None, RespostaFalsa(500, b"erro")),
        (None, RespostaFalsa(302, b"")),
        (None, RespostaFalsa(200, b"<html>manutencao</html>")),
    ],
)
def test_fonte_fora_do_ar_da_503_e_nada_e_gravado(
    client, bc, banco, monkeypatch, erro, resposta
):
    _hoje(monkeypatch, 2026, 12, 17)
    bc.erro = erro
    if resposta is not None:
        bc.arquivos["20261217"] = resposta

    r = client.get("/cotacao/USD")

    assert r.status_code == 503
    assert r.json()["error"] == "banco_central_indisponivel"
    assert _contar(banco) == 0


def test_feriado_seguido_de_falha_nao_grava_a_marca(client, bc, banco, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 28)
    # 25/12 responde 404 (feriado) e 24/12 falha: nem a marca do 25 fica.
    bc.arquivos["20261224"] = RespostaFalsa(500)

    r = client.get("/cotacao/USD", params={"data": "2026-12-25"})

    assert r.status_code == 503
    assert _contar(banco) == 0


def test_moeda_que_falta_no_arquivo_da_404(client, bc, banco, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 17)
    bc.publicar(date(2026, 12, 17), _arquivo(date(2026, 12, 17), sem=("CNY",)))

    r = client.get("/cotacao/CNY")

    assert r.status_code == 404
    assert r.json()["error"] == "cotacao_indisponivel"
    # O arquivo ficou gravado: a próxima moeda (ou a mesma) não baixa de novo.
    assert client.get("/cotacao/CNY").status_code == 404
    assert client.get("/cotacao/USD").status_code == 200
    assert len(bc.chamadas) == 1


def test_sem_boletim_em_7_dias_da_404(client, bc, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 17)

    r = client.get("/cotacao/USD")

    assert r.status_code == 404
    assert r.json()["error"] == "cotacao_indisponivel"
    # 17/12 até 10/12, sem sábado e domingo.
    assert bc.dias_chamados() == [
        "20261217", "20261216", "20261215", "20261214",
        "20261211", "20261210",
    ]


@pytest.mark.parametrize(
    "moeda,cotacao",
    [
        ("PYG", "0.000918"),
        ("JPY", "0.035440"),
        ("ARS", "0.003541"),
        ("COP", "0.001653"),
        ("CLP", "0.005635"),
    ],
)
def test_moeda_de_valor_pequeno_sai_com_6_casas(
    client, bc, monkeypatch, moeda, cotacao
):
    _hoje(monkeypatch, 2026, 12, 17)
    bc.publicar(date(2026, 12, 17))

    r = client.get(f"/cotacao/{moeda}")

    assert r.status_code == 200, r.text
    assert r.json()["cotacao"] == cotacao
    assert Decimal(r.json()["cotacao"]) > 0


def test_dois_pedidos_ao_mesmo_tempo_gravam_uma_linha_so(
    client, bc, banco, monkeypatch
):
    """O outro pedido grava o mesmo arquivo enquanto este ainda baixa."""
    _hoje(monkeypatch, 2026, 12, 17)
    bc.publicar(date(2026, 12, 17))
    dia = date(2026, 12, 17)

    def outro_pedido_termina_antes():
        vendas = cotacao_service.ler_fechamento(_arquivo(dia), dia)
        with banco() as outra:
            outra.add_all(
                CotacaoDia(data=dia, moeda=sigla, venda=venda)
                for sigla, venda in vendas.items()
            )
            outra.commit()

    bc.ao_baixar = outro_pedido_termina_antes

    r = client.get("/cotacao/USD")

    assert r.status_code == 200, r.text
    assert r.json()["cotacao"] == "5.725600"
    usd = [linha for linha in _linhas(banco, dia) if linha.moeda == "USD"]
    assert len(usd) == 1
    assert len(_linhas(banco, dia)) == 156


def test_marca_de_feriado_ao_mesmo_tempo_fica_uma_so(
    client, bc, banco, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 28)
    bc.publicar(date(2026, 12, 24))
    natal = date(2026, 12, 25)

    def outro_pedido_marca_o_natal():
        if len(bc.chamadas) == 2:  # baixando o 24, o 25 já respondeu 404
            with banco() as outra:
                outra.add(CotacaoDia(data=natal, moeda=MARCA_SEM_BOLETIM))
                outra.commit()

    bc.ao_baixar = outro_pedido_marca_o_natal

    r = client.get("/cotacao/USD", params={"data": "2026-12-25"})

    assert r.status_code == 200, r.text
    assert len(_linhas(banco, natal)) == 1


# -------------------------------------------------- prazo e marca renovável


def test_fonte_lenta_estoura_o_prazo_total_sem_gravar_nada(
    client, bc, banco, monkeypatch
):
    """Cada 404 demora 4 s no relógio falso: o 3º arquivo fecha o prazo."""
    _hoje(monkeypatch, 2026, 12, 17)
    relogio = {"agora": 1_000.0}
    monkeypatch.setattr(cotacao_service, "_relogio", lambda: relogio["agora"])
    comeco = relogio["agora"]

    def demorar_quatro_segundos():
        relogio["agora"] += 4.0

    bc.ao_baixar = demorar_quatro_segundos

    r = client.get("/cotacao/USD")

    assert r.status_code == 503
    assert r.json()["error"] == "banco_central_indisponivel"
    decorrido = relogio["agora"] - comeco
    assert cotacao_service.PRAZO_TOTAL_SEGUNDOS <= decorrido < 13
    assert bc.dias_chamados() == ["20261217", "20261216", "20261215"]
    assert [kwargs["timeout"] for _, kwargs in bc.chamadas] == [5.0, 5.0, 4.0]
    assert _contar(banco) == 0


def test_marca_nova_e_tentada_de_novo_e_o_arquivo_apaga_a_marca(
    client, bc, banco, monkeypatch
):
    """A marca gravada no dia seguinte ao boletim ainda não é definitiva."""
    _hoje(monkeypatch, 2026, 12, 18)
    dia = date(2026, 12, 10)  # quinta-feira
    _marcar_sem_boletim(banco, dia, datetime(2026, 12, 11, 8, 0, 0))
    bc.publicar(dia)

    r = client.get("/cotacao/USD", params={"data": "2026-12-10"})

    assert r.status_code == 200, r.text
    assert r.json()["data_cotacao"] == "2026-12-10"
    assert bc.dias_chamados() == ["20261210"]
    linhas = _linhas(banco, dia)
    assert len(linhas) == 156
    assert (dia, MARCA_SEM_BOLETIM, None) not in linhas
    assert any(linha.moeda == "USD" for linha in linhas)

    # O arquivo gravado vale para o pedido seguinte.
    assert client.get("/cotacao/USD", params={"data": "2026-12-10"}).status_code == 200
    assert len(bc.chamadas) == 1


def test_marca_nova_com_404_de_novo_e_regravada_com_criado_em_novo(
    client, bc, banco, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 18)
    dia = date(2026, 12, 10)
    anterior = datetime(2026, 12, 11, 8, 0, 0)
    agora = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    _marcar_sem_boletim(banco, dia, anterior)
    monkeypatch.setattr(cotacao_service, "_agora", lambda: agora)
    bc.publicar(date(2026, 12, 9))

    r = client.get("/cotacao/USD", params={"data": "2026-12-10"})

    assert r.status_code == 200, r.text
    assert r.json()["data_cotacao"] == "2026-12-09"
    assert bc.dias_chamados() == ["20261210", "20261209"]
    assert _criado_da_marca(banco, dia) == datetime(2026, 12, 18, 12, 0, 0)
    marcas = [
        linha for linha in _linhas(banco, dia) if linha.moeda == MARCA_SEM_BOLETIM
    ]
    assert len(marcas) == 1


def test_marca_nova_com_falha_depois_do_404_nao_e_regravada(
    client, bc, banco, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 18)
    dia = date(2026, 12, 10)
    anterior = datetime(2026, 12, 11, 8, 0, 0)
    _marcar_sem_boletim(banco, dia, anterior)
    bc.arquivos["20261209"] = RespostaFalsa(500)

    r = client.get("/cotacao/USD", params={"data": "2026-12-10"})

    assert r.status_code == 503
    assert r.json()["error"] == "banco_central_indisponivel"
    assert bc.dias_chamados() == ["20261210", "20261209"]
    assert _criado_da_marca(banco, dia) == anterior
    assert _contar(banco) == 1


def test_prazo_estourado_nao_regrava_marca_nova(
    client, bc, banco, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 18)
    dia = date(2026, 12, 10)
    anterior = datetime(2026, 12, 11, 8, 0, 0)
    _marcar_sem_boletim(banco, dia, anterior)
    relogio = {"agora": 1_000.0}
    monkeypatch.setattr(cotacao_service, "_relogio", lambda: relogio["agora"])

    def demorar_quatro_segundos():
        relogio["agora"] += 4.0

    bc.ao_baixar = demorar_quatro_segundos

    r = client.get("/cotacao/USD", params={"data": "2026-12-10"})

    assert r.status_code == 503
    assert bc.dias_chamados() == ["20261210", "20261209", "20261208"]
    assert _criado_da_marca(banco, dia) == anterior
    assert _contar(banco) == 1


def test_marca_com_7_dias_ou_mais_nao_chama_o_banco_central(
    client, bc, banco, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 18)
    dia = date(2026, 12, 10)
    anterior = date(2026, 12, 9)
    # Exatamente 7 dias depois da meia-noite do boletim: já é definitiva.
    _marcar_sem_boletim(banco, dia, datetime(2026, 12, 17, 0, 0, 0))
    with banco() as db:
        db.add(
            CotacaoDia(
                data=anterior,
                moeda="USD",
                venda=Decimal("5.40000000"),
            )
        )
        db.commit()

    r = client.get("/cotacao/USD", params={"data": "2026-12-10"})

    assert r.status_code == 200, r.text
    assert r.json()["data_cotacao"] == "2026-12-09"
    assert r.json()["cotacao"] == "5.400000"
    assert bc.chamadas == []


# ------------------------------------------------------------ migration


def _executar_migracao(engine, funcao: str):
    spec = importlib.util.spec_from_file_location("e5b9d3a7c1f4_migracao", _MIGRACAO)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    assert modulo.down_revision == "a3c5e7b9d1f4"
    with engine.connect() as conexao:
        contexto = MigrationContext.configure(conexao)
        with Operations.context(contexto):
            getattr(modulo, funcao)()
        conexao.commit()


def test_migration_sobe_e_desce(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/migracao.db")

    _executar_migracao(engine, "upgrade")
    tabela = inspect(engine)
    assert "cotacoes_dia" in tabela.get_table_names()
    colunas = {c["name"]: c for c in tabela.get_columns("cotacoes_dia")}
    assert set(colunas) == {"id", "data", "moeda", "venda", "criado_em"}
    assert colunas["venda"]["nullable"]
    unicos = {u["name"]: u["column_names"] for u in tabela.get_unique_constraints("cotacoes_dia")}
    assert unicos["uix_cotacao_dia_data_moeda"] == ["data", "moeda"]

    _executar_migracao(engine, "downgrade")
    assert "cotacoes_dia" not in inspect(engine).get_table_names()
    engine.dispose()
