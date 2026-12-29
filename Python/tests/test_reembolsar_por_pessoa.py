"""Total "a reembolsar" de cada pessoa na viagem compartilhada.

Decisão de 29/12: dono e convidado veem só o que cada um lançou como
`PROPRIO` (do próprio bolso). Gasto antigo, sem `criado_por`, conta para o
dono. O relatório continua listando a viagem inteira; só a linha/quadro
"A reembolsar" é da conta que exportou.

Mesmo molde de `test_viagem_compartilhada.py`: SQLite em `tmp_path`, uma
sessão nova por requisição e `get_current_user_id` trocado.
"""

import csv
import importlib
import io
import re
import sys
import zipfile
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from dtos.ciclo.ciclo_response import CicloResponse

DONO = "user-dono"
CONVIDADO = "user-convidado"

TOTAL_DONO = Decimal("92.63")
TOTAL_CONVIDADO = Decimal("75.00")
TOTAL_PROPRIO_VIAGEM = "R$ 167,63"

CHAVES_CICLO = {
    "id",
    "client_id",
    "valor_total",
    "gasto_total",
    "diaria",
    "titulo",
    "periodo",
    "moeda",
    "dias",
    "papel",
    "membros",
    "a_reembolsar",
    "criado_em",
}


class _ClienteConta:
    """Cliente que fixa a conta em cada pedido.

    O `dependency_override` é global do app: guardar dois `TestClient`s e usar
    os dois intercalados faria o primeiro falar com a conta do segundo.
    """

    def __init__(self, app, user_id: str):
        self.app = app
        self.user_id = user_id
        self.cliente = TestClient(app)

    def request(self, method: str, url: str, **kwargs):
        from dependencies import get_current_user_id

        self.app.dependency_overrides[get_current_user_id] = lambda: self.user_id
        return self.cliente.request(method, url, **kwargs)

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs):
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs):
        return self.request("DELETE", url, **kwargs)


class _Ambiente:
    def __init__(self, app, engine):
        self.app = app
        self.engine = engine

    def como(self, user_id: str) -> _ClienteConta:
        return _ClienteConta(self.app, user_id)

    def sessao(self) -> Session:
        return Session(self.engine)


@pytest.fixture
def ambiente(monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module
    import models
    from services import export_service, storage_service

    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    monkeypatch.setenv("EMAIL_RELATORIO_ENABLED", "true")
    monkeypatch.setenv("EMAIL_REMETENTE", "SoftSpend <nao-responda@example.com>")
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    engine = create_engine(f"sqlite:///{tmp_path}/reembolsar-por-pessoa.db")

    @event.listens_for(engine, "connect")
    def _liga_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for user_id in (DONO, CONVIDADO):
            session.add(
                models.User(
                    id=user_id,
                    nome=user_id,
                    username=user_id.replace("-", "_"),
                    email=f"{user_id}@example.com",
                    senha_hash="hash",
                )
            )
        session.commit()

    fabrica = sessionmaker(bind=engine)

    def override_db():
        db = fabrica()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db

    # Sem notas nestes testes; a configuração só deixa o pacote ZIP ser montado.
    monkeypatch.setattr(storage_service, "esta_configurado", lambda: True)
    monkeypatch.setattr(export_service, "ZIP_PASTA", str(tmp_path / "pacotes"))

    env = _Ambiente(app, engine)
    try:
        yield env
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _ciclo_payload(**kwargs):
    payload = {
        "client_id": "viagem-compartilhada",
        "valor_total": "1000.00",
        "periodo": "01/11/2026 a 07/11/2026",
        "diaria": "200.00",
        "titulo": "Viagem em dupla",
    }
    payload.update(kwargs)
    return payload


def _gasto_payload(client_id, valor, **kwargs):
    payload = {
        "client_id": client_id,
        "titulo": client_id,
        "valor": valor,
        "categoria": "ALIMENTACAO",
    }
    payload.update(kwargs)
    return payload


def _postar_gasto(client, dia_id, client_id, valor, **kwargs):
    resposta = client.post(
        f"/dias/{dia_id}/gastos", json=_gasto_payload(client_id, valor, **kwargs)
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _viagem_com_gastos(ambiente):
    """Viagem compartilhada com marcas dos dois lados e um gasto antigo.

    Totais `PROPRIO` esperados: dono 10,00 + 77,63 (euro já convertido) +
    5,00 do gasto sem `criado_por` = 92,63; convidado 20,00 + 55,00 (dólar
    já convertido) = 75,00. `EMPRESA` e `ADIANTAMENTO` nunca entram.
    """
    dono = ambiente.como(DONO)
    convidado = ambiente.como(CONVIDADO)

    resposta = dono.post("/ciclos", json=_ciclo_payload())
    assert resposta.status_code == 200, resposta.text
    ciclo = resposta.json()
    dias = dono.post(
        f"/ciclos/{ciclo['id']}/dias/lote",
        json=[
            {"client_id": "dia-1", "data": "2026-11-01T03:00:00Z"},
            {"client_id": "dia-2", "data": "2026-11-02T03:00:00Z"},
        ],
    )
    assert dias.status_code == 200, dias.text
    dia_1, dia_2 = [dia["id"] for dia in dias.json()]

    convite = dono.post(f"/ciclos/{ciclo['id']}/convites")
    assert convite.status_code == 201, convite.text
    codigo = convite.json()["codigo"]
    aceite = convidado.post("/convites/aceitar", json={"codigo": codigo})
    assert aceite.status_code == 200, aceite.text

    _postar_gasto(dono, dia_1, "dono-proprio", "10.00", pago_por="PROPRIO")
    _postar_gasto(dono, dia_1, "dono-empresa", "30.00", pago_por="EMPRESA")
    _postar_gasto(
        dono,
        dia_2,
        "dono-euro",
        "77.63",
        moeda_original="EUR",
        valor_original="12.50",
        cotacao="6.21",
        pago_por="PROPRIO",
    )
    antigo = _postar_gasto(dono, dia_2, "dono-antigo", "5.00", pago_por="PROPRIO")

    _postar_gasto(convidado, dia_1, "convidado-proprio", "20.00", pago_por="PROPRIO")
    _postar_gasto(convidado, dia_1, "convidado-empresa", "40.00", pago_por="EMPRESA")
    _postar_gasto(
        convidado,
        dia_1,
        "convidado-adiantamento",
        "60.00",
        pago_por="ADIANTAMENTO",
    )
    _postar_gasto(
        convidado,
        dia_2,
        "convidado-dolar",
        "55.00",
        moeda_original="USD",
        valor_original="10.00",
        cotacao="5.50",
        pago_por="PROPRIO",
    )

    # Gasto de antes da coluna (ou de conta apagada): vale como lançado pelo
    # dono. Sem ele o esperado do dono seria 87,63, então o teste o cobra.
    import models

    with ambiente.sessao() as session:
        gasto = session.get(models.Gasto, antigo["id"])
        gasto.criado_por = None
        session.commit()

    return {"ciclo": ciclo["id"], "codigo": codigo}


def _total(corpo: dict) -> Decimal:
    return Decimal(str(corpo["a_reembolsar"]))


def _assert_contrato_ciclo(corpo: dict):
    assert "a_reembolsar" in corpo
    assert set(corpo) == CHAVES_CICLO
    assert "quem_pediu" not in corpo
    assert "dono" not in corpo


def _assert_total_ciclo(corpo: dict, esperado: Decimal):
    _assert_contrato_ciclo(corpo)
    assert _total(corpo) == esperado


def _linhas_csv(conteudo: bytes):
    return list(
        csv.reader(io.StringIO(conteudo.decode("utf-8-sig")), delimiter=";")
    )


def _assert_total_csv(conteudo: bytes, esperado: str):
    linhas = _linhas_csv(conteudo)
    assert ["A reembolsar", esperado] in linhas


def _texto_pdf(conteudo: bytes) -> str:
    import pypdfium2 as pdfium
    from services.pdfium_seguro import trava_pdfium

    with trava_pdfium:
        documento = pdfium.PdfDocument(conteudo)
        try:
            return "".join(
                documento[i].get_textpage().get_text_bounded()
                for i in range(len(documento))
            )
        finally:
            documento.close()


def _texto_pdf_normalizado(conteudo: bytes) -> str:
    return re.sub(r"\s+", " ", _texto_pdf(conteudo))


def _assert_total_pdf(conteudo: bytes, esperado: str, total_errado: str):
    texto = _texto_pdf_normalizado(conteudo)
    quadro = re.search(r"A reembolsar\s+(R\$ [\d.,]+)", texto)
    assert quadro, texto
    assert quadro.group(1) == esperado
    assert total_errado not in texto

    # O restante do relatório segue com a viagem inteira: as linhas de quem
    # pagou somam o `PROPRIO` das duas contas, não só o de quem exportou.
    assert "Total por quem pagou" in texto
    assert TOTAL_PROPRIO_VIAGEM in texto


def test_cada_um_ve_so_o_seu_total_nas_cinco_rotas_da_viagem(ambiente):
    v = _viagem_com_gastos(ambiente)
    ciclo_id = v["ciclo"]
    dono = ambiente.como(DONO)
    convidado = ambiente.como(CONVIDADO)

    # As anotações internas não viram contrato nem no OpenAPI da aplicação.
    schema_ciclo = ambiente.app.openapi()["components"]["schemas"]["CicloResponse"]
    assert set(schema_ciclo["properties"]) == CHAVES_CICLO

    # `POST /ciclos`: o reenvio com o mesmo `client_id` devolve a viagem já
    # com gastos (é assim que o app recupera uma resposta perdida).
    reenvio = dono.post("/ciclos", json=_ciclo_payload())
    assert reenvio.status_code == 200, reenvio.text
    assert reenvio.json()["id"] == ciclo_id
    _assert_total_ciclo(reenvio.json(), TOTAL_DONO)

    # Resumo de sempre: só as viagens próprias. O dono vê o total dele; a
    # compartilhada não entra na lista do convidado (regra 7).
    resumo_dono = dono.get("/usuario/ciclos/resumo")
    assert resumo_dono.status_code == 200, resumo_dono.text
    ciclo_resumo = next(c for c in resumo_dono.json() if c["id"] == ciclo_id)
    _assert_total_ciclo(ciclo_resumo, TOTAL_DONO)
    resumo_convidado = convidado.get("/usuario/ciclos/resumo")
    assert resumo_convidado.status_code == 200, resumo_convidado.text
    assert all(c["id"] != ciclo_id for c in resumo_convidado.json())

    # Com `compartilhadas=true`, os dois recebem a mesma viagem, cada um com
    # o próprio reembolso.
    for client, esperado in ((dono, TOTAL_DONO), (convidado, TOTAL_CONVIDADO)):
        resumo = client.get(
            "/usuario/ciclos/resumo", params={"compartilhadas": "true"}
        )
        assert resumo.status_code == 200, resumo.text
        ciclo_resumo = next(c for c in resumo.json() if c["id"] == ciclo_id)
        _assert_total_ciclo(ciclo_resumo, esperado)

    # `GET /ciclos/{id}`.
    for client, esperado in ((dono, TOTAL_DONO), (convidado, TOTAL_CONVIDADO)):
        leitura = client.get(f"/ciclos/{ciclo_id}")
        assert leitura.status_code == 200, leitura.text
        _assert_total_ciclo(leitura.json(), esperado)

    # `PUT /ciclos/{id}` é só do dono; a resposta não mistura o convidado.
    edicao = dono.put(f"/ciclos/{ciclo_id}", json=_ciclo_payload(client_id=None))
    assert edicao.status_code == 200, edicao.text
    _assert_total_ciclo(edicao.json(), TOTAL_DONO)

    # `POST /convites/aceitar`: repetir o código usado pela mesma conta é o
    # reenvio suportado e devolve a viagem já com os gastos do convidado.
    aceite = convidado.post("/convites/aceitar", json={"codigo": v["codigo"]})
    assert aceite.status_code == 200, aceite.text
    _assert_total_ciclo(aceite.json(), TOTAL_CONVIDADO)


def test_csv_e_pdf_do_export_usam_o_total_de_quem_exportou(ambiente):
    v = _viagem_com_gastos(ambiente)
    ciclo_id = v["ciclo"]

    for user_id, valor_csv, valor_pdf, errado in (
        (DONO, "92,63", "R$ 92,63", "R$ 75,00"),
        (CONVIDADO, "75,00", "R$ 75,00", "R$ 92,63"),
    ):
        client = ambiente.como(user_id)

        resposta_csv = client.get(
            f"/ciclos/{ciclo_id}/export", params={"formato": "csv"}
        )
        assert resposta_csv.status_code == 200, resposta_csv.text
        _assert_total_csv(resposta_csv.content, valor_csv)
        texto_csv = resposta_csv.content.decode("utf-8-sig")
        # A listagem não é filtrada: os gastos das duas contas continuam no
        # relatório, inclusive com a coluna "Pago por" da viagem inteira.
        for titulo in ("dono-proprio", "convidado-proprio", "dono-euro", "convidado-dolar"):
            assert titulo in texto_csv
        assert "Pago por" in texto_csv

        resposta_pdf = client.get(
            f"/ciclos/{ciclo_id}/export",
            params={"formato": "pdf", "comprovantes": "nenhum"},
        )
        assert resposta_pdf.status_code == 200, resposta_pdf.text
        _assert_total_pdf(resposta_pdf.content, valor_pdf, errado)


def test_sem_quem_pediu_o_total_volta_para_o_dono(ambiente):
    """Montagem interna sem `quem_pediu` usa o dono no DTO e nos relatórios."""
    v = _viagem_com_gastos(ambiente)
    ciclo_id = v["ciclo"]

    leitura = ambiente.como(DONO).get(f"/ciclos/{ciclo_id}")
    assert leitura.status_code == 200, leitura.text
    corpo = leitura.json()
    # O validator recalcula; sem tirar o valor da API ele mascararia o teste.
    corpo.pop("a_reembolsar")
    corpo["dono"] = DONO
    sem_quem_pediu = CicloResponse.model_validate(corpo)
    assert sem_quem_pediu.a_reembolsar == TOTAL_DONO

    # Chamadas internas antigas de `gerar_csv`/`gerar_pdf`, sem o argumento
    # novo, seguem o mesmo fallback: o total é o do dono da viagem.
    import models
    from services import export_service

    with ambiente.sessao() as session:
        ciclo_db = session.get(models.Ciclo, ciclo_id)
        _assert_total_csv(export_service.gerar_csv(ciclo_db), "92,63")
        _assert_total_pdf(
            export_service.gerar_pdf(ciclo_db, comprovantes="nenhum"),
            "R$ 92,63",
            "R$ 75,00",
        )


def test_zip_usa_o_total_de_quem_exportou_no_csv_e_no_pdf(ambiente):
    v = _viagem_com_gastos(ambiente)
    ciclo_id = v["ciclo"]

    for user_id, valor_csv, valor_pdf, errado in (
        (DONO, "92,63", "R$ 92,63", "R$ 75,00"),
        (CONVIDADO, "75,00", "R$ 75,00", "R$ 92,63"),
    ):
        resposta = ambiente.como(user_id).get(
            f"/ciclos/{ciclo_id}/export", params={"formato": "zip"}
        )
        assert resposta.status_code == 200, resposta.text
        with zipfile.ZipFile(io.BytesIO(resposta.content)) as pacote:
            assert pacote.testzip() is None
            _assert_total_csv(pacote.read("relatorio.csv"), valor_csv)
            _assert_total_pdf(pacote.read("relatorio.pdf"), valor_pdf, errado)


def test_relatorio_por_email_usa_o_total_de_quem_pediu(ambiente, monkeypatch):
    from services import email_service

    v = _viagem_com_gastos(ambiente)
    ciclo_id = v["ciclo"]
    envios = []
    monkeypatch.setattr(
        email_service, "enviar_relatorio", lambda **dados: envios.append(dados)
    )

    for user_id, valor_csv, valor_pdf, errado in (
        (DONO, "92,63", "R$ 92,63", "R$ 75,00"),
        (CONVIDADO, "75,00", "R$ 75,00", "R$ 92,63"),
    ):
        client = ambiente.como(user_id)
        for formato in ("csv", "pdf"):
            resposta = client.post(
                f"/ciclos/{ciclo_id}/export/email",
                json={"email": "financeiro@example.com", "formato": formato},
            )
            assert resposta.status_code == 204, resposta.text
            anexo = envios[-1]["anexo"]
            if formato == "csv":
                _assert_total_csv(anexo, valor_csv)
            else:
                _assert_total_pdf(anexo, valor_pdf, errado)

    assert len(envios) == 4
