"""Testes do POST /api/faturas/ler (tarefa S1 da spec cartao-sem-open-finance).

O Claude é substituído por um falso (`_client` do `fatura_ia_service`):
nenhum teste faz chamada real. O rate limit é desligado porque ele é por IP
e tornaria a suite dependente do total de requisições.
"""

import asyncio
import base64
import importlib
import io
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient
from reportlab.lib.pdfencrypt import StandardEncryption
from reportlab.pdfgen import canvas
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from claude_falso import ClienteClaudeFalso, resposta_json
from enums.categoria_enum import Categoria
from services import claude_client, fatura_ia_service
from services.fatura_arquivo_service import (
    TAMANHO_MAXIMO_PDF,
    ErroFatura,
    ler_upload,
)
from services.fatura_ia_service import CompraExtraida, FaturaExtraida


# ---------------------------------------------------------------- helpers


def _pdf(paginas: int = 1, texto: str = "FATURA") -> bytes:
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer)
    for _ in range(paginas):
        c.drawString(72, 720, texto)
        c.showPage()
    c.save()
    return buffer.getvalue()


def _pdf_com_senha(senha: str = "1234") -> bytes:
    buffer = io.BytesIO()
    cripto = StandardEncryption(userPassword=senha, ownerPassword=senha)
    c = canvas.Canvas(buffer, encrypt=cripto)
    c.drawString(72, 720, "FATURA SECRETA")
    c.showPage()
    c.save()
    return buffer.getvalue()


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


_OFX = """OFXHEADER:100
DATA:OFXSGML
VERSION:102
<OFX>
<SIGNONMSGSRSV1><SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS><DTSERVER>20261020<LANGUAGE>POR<FI><ORG>Banco Teste</FI></SONRS></SIGNONMSGSRSV1>
<CREDITCARDMSGSRSV1><CCSTMTTRNRS><CCSTMTRS><CURDEF>BRL<CCACCTFROM><ACCTID>1234</CCACCTFROM>
<BANKTRANLIST><DTSTART>20260911000000<DTEND>20261010000000
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261001000000<TRNAMT>-100.00<FITID>t1<MEMO>SUPERMERCADO X</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261002000000<TRNAMT>-32.40<FITID>t2<MEMO>UBER TRIP</STMTTRN>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261005000000<TRNAMT>10.00<FITID>t3<MEMO>ESTORNO LOJA</STMTTRN>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261010000000<TRNAMT>122.40<FITID>t4<MEMO>PAGAMENTO RECEBIDO</STMTTRN>
</BANKTRANLIST>
<LEDGERBAL><BALAMT>-122.40<DTASOF>20261020000000</LEDGERBAL>
</CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1></OFX>
"""

_CSV = "Data;Descrição;Valor\n01/10/2026;Supermercado;100,00\n02/10/2026;Uber;32,40\n"


def _resposta_claude(fatura: FaturaExtraida, stop_reason: str = "end_turn"):
    return resposta_json(fatura, stop_reason=stop_reason)


def _fatura_extraida(**kwargs) -> FaturaExtraida:
    dados = {
        "emissor": "Banco Teste",
        "final_cartao": "1234 5678",
        "fechamento": "2026-10-10",
        "vencimento": "2026-10-20",
        "total_fatura": 132.40,
        "compras": [
            CompraExtraida(
                data="2026-10-01",
                descricao="SUPERMERCADO",
                valor=100.0,
                categoria=Categoria.ALIMENTACAO,
            ),
            CompraExtraida(
                data="2026-10-02",
                descricao="UBER TRIP",
                valor=32.40,
                categoria=Categoria.TRANSPORTE,
            ),
        ],
    }
    dados.update(kwargs)
    return FaturaExtraida(**dados)


def _post(client: TestClient, conteudo: bytes, nome: str, content_type: str, **form):
    return client.post(
        "/api/faturas/ler",
        files={"arquivo": (nome, conteudo, content_type)},
        data={k: v for k, v in form.items() if v is not None},
    )


@pytest.fixture
def app_fatura(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app

    import limiter as limiter_module
    import models
    from database import Base, get_db

    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    engine = create_engine(f"sqlite:///{tmp_path}/fatura_limite.db")
    Base.metadata.create_all(engine)
    session = Session(engine)
    session.add(
        models.User(
            id="user-1", nome="A", username="a", email="a@e.com",
            senha_hash="hash",
        )
    )
    session.commit()

    def override_db():
        yield session

    from dependencies import get_current_user_id

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user_id] = lambda: "user-1"
    try:
        yield app
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


@pytest.fixture
def client(app_fatura):
    return TestClient(app_fatura)


@pytest.fixture
def claude(monkeypatch):
    """Instala um Claude falso e o devolve (guarda os pedidos em `chamadas`)."""
    falso = ClienteClaudeFalso(_resposta_claude(_fatura_extraida()))
    monkeypatch.setattr(fatura_ia_service, "_client", falso)
    return falso


# -------------------------------------------------------- ler_upload


def _upload_sem_size(conteudo: bytes) -> UploadFile:
    # `UploadFile` montado à mão tem `size` None (o tamanho só vem do
    # Content-Length do multipart), então o laço de chunks decide o limite.
    return UploadFile(file=io.BytesIO(conteudo))


def test_pdf_maior_que_64kb_sem_size_chega_inteiro_como_bytes():
    dados = b"%PDF-1.7\n" + b"0" * (70 * 1024)

    tipo, conteudo = asyncio.run(ler_upload(_upload_sem_size(dados)))

    assert tipo == "pdf"
    assert isinstance(conteudo, bytes)
    assert conteudo == dados


def test_arquivo_de_10mb_mais_1_byte_da_413():
    dados = b"0" * (TAMANHO_MAXIMO_PDF + 1)

    with pytest.raises(ErroFatura) as erro:
        asyncio.run(ler_upload(_upload_sem_size(dados)))
    assert erro.value.status_code == 413


# ------------------------------------------------------------------- PDF


def test_pdf_valido_devolve_compras(client, claude):
    resposta = _post(client, _pdf(), "fatura.pdf", "application/pdf")

    assert resposta.status_code == 200
    corpo = resposta.json()
    assert corpo["emissor"] == "Banco Teste"
    assert corpo["final_cartao"] == "5678"
    assert corpo["fechamento"] == "2026-10-10"
    assert corpo["vencimento"] == "2026-10-20"
    assert corpo["total_fatura"] == 132.40
    assert corpo["moeda"] == "BRL"
    assert corpo["soma_confere"] is True
    assert corpo["diferenca"] == 0
    assert len(corpo["compras"]) == 2
    compra = corpo["compras"][0]
    assert compra["indice"] == 0
    assert compra["descricao"] == "SUPERMERCADO"
    assert compra["valor"] == 100.0
    assert compra["tipo"] == "COMPRA"
    assert compra["categoria"] == "ALIMENTACAO"
    assert compra["dentro_da_viagem"] is False
    assert compra["dia_id"] is None
    assert compra["match"] is None


def test_pdf_11mb_da_413(client, claude):
    conteudo = b"%PDF-1.7\n" + b"9" * (11 * 1024 * 1024)
    resposta = _post(client, conteudo, "fatura.pdf", "application/pdf")
    assert resposta.status_code == 413


def test_pdf_mais_de_20_paginas_rejeitado(client, claude):
    resposta = _post(client, _pdf(paginas=21), "fatura.pdf", "application/pdf")
    assert resposta.status_code == 413


def test_arquivo_de_outro_tipo_da_400(client, claude):
    resposta = _post(client, _png(), "foto.png", "image/png")
    assert resposta.status_code == 400


def test_imagem_renomeada_como_pdf_da_400(client, claude):
    resposta = _post(client, _png(), "fatura.pdf", "application/pdf")
    assert resposta.status_code == 400


def test_pdf_com_senha_certa(client, claude):
    resposta = _post(
        client, _pdf_com_senha("1234"), "fatura.pdf", "application/pdf", senha="1234"
    )
    assert resposta.status_code == 200
    assert len(resposta.json()["compras"]) == 2


def test_pdf_com_senha_errada_da_422(client, claude):
    resposta = _post(
        client, _pdf_com_senha("1234"), "fatura.pdf", "application/pdf", senha="9999"
    )
    assert resposta.status_code == 422


def test_pdf_com_senha_ausente_da_422(client, claude):
    resposta = _post(client, _pdf_com_senha(), "fatura.pdf", "application/pdf")
    assert resposta.status_code == 422


# ------------------------------------------------------------------- OFX


def test_ofx_com_sinais_invertidos(client):
    # TRNAMT negativo em DEBIT é comum: a compra vale positivo na prévia.
    resposta = _post(client, _OFX.encode(), "fatura.ofx", "application/ofx")

    assert resposta.status_code == 200
    corpo = resposta.json()
    assert corpo["emissor"] == "Banco Teste"
    assert corpo["total_fatura"] == 122.40
    assert corpo["soma_confere"] is True
    assert [(c["descricao"], c["valor"], c["tipo"]) for c in corpo["compras"]] == [
        ("SUPERMERCADO X", 100.0, "COMPRA"),
        ("UBER TRIP", 32.40, "COMPRA"),
        ("ESTORNO LOJA", 10.0, "ESTORNO"),
    ]


def test_ofx_sem_trntype_usa_sinal_da_maioria(client):
    # Sem TRNTYPE: a maioria negativa vira compra.
    ofx = _OFX.replace("<TRNTYPE>DEBIT", "<X>").replace("<TRNTYPE>CREDIT", "<X>")
    resposta = _post(client, ofx.encode(), "fatura.ofx", "application/ofx")

    assert resposta.status_code == 200
    compras = resposta.json()["compras"]
    assert [(c["descricao"], c["tipo"]) for c in compras] == [
        ("SUPERMERCADO X", "COMPRA"),
        ("UBER TRIP", "COMPRA"),
        ("ESTORNO LOJA", "ESTORNO"),
    ]


def test_ofx_pagamento_sai_da_lista(client):
    resposta = _post(client, _OFX.encode(), "fatura.ofx", "application/ofx")
    assert resposta.status_code == 200
    descricoes = [c["descricao"] for c in resposta.json()["compras"]]
    assert "PAGAMENTO RECEBIDO" not in descricoes


def test_ofx_datasof_antes_da_ultima_compra_nao_vira_vencimento(client):
    # DTASOF é a data do saldo, não do vencimento: um saldo de antes das
    # últimas compras não pode cortá-las da prévia nem ir como vencimento.
    ofx = _OFX.replace("<DTASOF>20261020000000", "<DTASOF>20261003000000")
    resposta = _post(client, ofx.encode(), "fatura.ofx", "application/ofx")

    assert resposta.status_code == 200
    corpo = resposta.json()
    assert corpo["vencimento"] is None
    assert [c["descricao"] for c in corpo["compras"]] == [
        "SUPERMERCADO X",
        "UBER TRIP",
        "ESTORNO LOJA",
    ]


def test_ofx_datasof_depois_da_ultima_compra_mantem_vencimento(client):
    resposta = _post(client, _OFX.encode(), "fatura.ofx", "application/ofx")

    assert resposta.status_code == 200
    assert resposta.json()["vencimento"] == "2026-10-20"


# ------------------------------------------------------------------- CSV


def test_csv_conhecido(client):
    resposta = _post(client, _CSV.encode("utf-8"), "fatura.csv", "text/csv")

    assert resposta.status_code == 200
    corpo = resposta.json()
    assert [(c["descricao"], c["valor"], c["tipo"]) for c in corpo["compras"]] == [
        ("Supermercado", 100.0, "COMPRA"),
        ("Uber", 32.40, "COMPRA"),
    ]
    assert corpo["soma_confere"] is None
    assert corpo["total_fatura"] is None


def test_csv_maioria_negativa_vira_compra(client):
    # Como no OFX: a maioria negativa vira compra e o positivo, estorno.
    csv_negativo = (
        "Data;Descrição;Valor\n"
        "01/10/2026;Supermercado;-100,00\n"
        "02/10/2026;Uber;-32,40\n"
        "03/10/2026;Estorno loja;15,00\n"
    )
    resposta = _post(client, csv_negativo.encode("utf-8"), "fatura.csv", "text/csv")

    assert resposta.status_code == 200
    compras = resposta.json()["compras"]
    assert [(c["descricao"], c["valor"], c["tipo"]) for c in compras] == [
        ("Supermercado", 100.0, "COMPRA"),
        ("Uber", 32.40, "COMPRA"),
        ("Estorno loja", 15.0, "ESTORNO"),
    ]


def test_csv_maioria_negativa_com_cifrao_e_milhar(client):
    csv_negativo = (
        "Data;Descrição;Valor\n"
        "01/10/2026;Compra cara;R$ -1.234,56\n"
        "02/10/2026;Outra compra;-10,00\n"
    )
    resposta = _post(client, csv_negativo.encode("utf-8"), "fatura.csv", "text/csv")

    assert resposta.status_code == 200
    compras = resposta.json()["compras"]
    assert [(c["descricao"], c["valor"], c["tipo"]) for c in compras] == [
        ("Compra cara", 1234.56, "COMPRA"),
        ("Outra compra", 10.0, "COMPRA"),
    ]


def test_csv_empate_positivo_vira_compra(client):
    # Empate 1 negativo x 1 positivo: fica como antes — positivo é compra.
    csv_empate = (
        "Data;Descrição;Valor\n"
        "01/10/2026;Supermercado;100,00\n"
        "02/10/2026;Estorno loja;-15,00\n"
    )
    resposta = _post(client, csv_empate.encode("utf-8"), "fatura.csv", "text/csv")

    assert resposta.status_code == 200
    compras = resposta.json()["compras"]
    assert [(c["descricao"], c["valor"], c["tipo"]) for c in compras] == [
        ("Supermercado", 100.0, "COMPRA"),
        ("Estorno loja", 15.0, "ESTORNO"),
    ]


def test_csv_desconhecido_da_422(client):
    resposta = _post(
        client, b"foo,bar,baz\n1,2,3\n", "dados.csv", "text/csv"
    )
    assert resposta.status_code == 422


# ------------------------------------------- validação e soma da fatura


def test_resposta_cortada_por_max_tokens_da_422(client, monkeypatch):
    falso = ClienteClaudeFalso(
        _resposta_claude(_fatura_extraida(), stop_reason="max_tokens")
    )
    monkeypatch.setattr(fatura_ia_service, "_client", falso)

    resposta = _post(client, _pdf(), "fatura.pdf", "application/pdf")
    assert resposta.status_code == 422
    assert "OFX ou CSV" in resposta.json()["error"]


def test_json_incompativel_da_422_sem_detalhe_tecnico(client, monkeypatch):
    falso = ClienteClaudeFalso(resposta_json(None, texto='{"compras": "x"}'))
    monkeypatch.setattr(fatura_ia_service, "_client", falso)

    resposta = _post(client, _pdf(), "fatura.pdf", "application/pdf")
    assert resposta.status_code == 422
    erro = resposta.json()["error"]
    assert erro == "Não foi possível ler esta fatura; envie em OFX ou CSV"
    assert "validation error" not in erro


def test_compras_invalidas_descartadas_com_aviso(client, monkeypatch):
    falso = ClienteClaudeFalso(
        _resposta_claude(
            _fatura_extraida(
                total_fatura=100.0,
                compras=[
                    CompraExtraida(data="2026-10-01", descricao="OK", valor=100.0),
                    CompraExtraida(data="2026-10-01", descricao="ZERO", valor=0),
                    CompraExtraida(data="1990-01-01", descricao="ANTIGA", valor=50.0),
                    CompraExtraida(data="2026-10-03", descricao="  ", valor=20.0),
                    CompraExtraida(data="2026-10-04", descricao="CARA", valor=150000.0),
                ],
            )
        )
    )
    monkeypatch.setattr(fatura_ia_service, "_client", falso)

    resposta = _post(client, _pdf(), "fatura.pdf", "application/pdf")
    assert resposta.status_code == 200
    corpo = resposta.json()
    assert [c["descricao"] for c in corpo["compras"]] == ["OK"]
    assert len(corpo["avisos"]) == 4


def test_soma_confere_falso(client, monkeypatch):
    falso = ClienteClaudeFalso(
        _resposta_claude(_fatura_extraida(total_fatura=200.0))
    )
    monkeypatch.setattr(fatura_ia_service, "_client", falso)

    resposta = _post(client, _pdf(), "fatura.pdf", "application/pdf")
    corpo = resposta.json()
    assert corpo["soma_confere"] is False
    assert corpo["diferenca"] == -67.60
    assert any("soma" in a for a in corpo["avisos"])


def test_soma_confere_verdadeiro(client, claude):
    resposta = _post(client, _pdf(), "fatura.pdf", "application/pdf")
    assert resposta.json()["soma_confere"] is True


# -------------------------------------------------- configuração e rotas


def test_pedido_ao_claude_manda_pdf_nativo_sem_temperatura(client, claude, monkeypatch):
    """§2: bloco `document` base64 antes do texto, modelo da variável, 16.384
    tokens, `effort` baixo e saída estruturada; nada de `temperature`/`top_p`/`top_k`."""
    monkeypatch.delenv("CLAUDE_EFFORT", raising=False)
    pdf = _pdf()
    assert _post(client, pdf, "fatura.pdf", "application/pdf").status_code == 200

    [pedido] = claude.chamadas
    assert pedido["model"] == claude_client.MODELO
    assert pedido["max_tokens"] == 16384
    assert pedido["system"] == fatura_ia_service.PROMPT
    assert pedido["output_config"]["effort"] == "low"
    assert pedido["output_config"]["format"] == {
        "type": "json_schema",
        "schema": fatura_ia_service.SCHEMA,
    }
    for proibido in ("temperature", "top_p", "top_k"):
        assert proibido not in pedido
    [mensagem] = pedido["messages"]
    assert mensagem["role"] == "user"
    documento, texto = mensagem["content"]
    assert documento["type"] == "document"
    assert documento["source"]["media_type"] == "application/pdf"
    assert base64.standard_b64decode(documento["source"]["data"]) == pdf
    assert texto["type"] == "text"


def test_claude_effort_vem_da_variavel(client, claude, monkeypatch):
    monkeypatch.setenv("CLAUDE_EFFORT", "medium")
    assert _post(client, _pdf(), "fatura.pdf", "application/pdf").status_code == 200
    monkeypatch.setenv("CLAUDE_EFFORT", "turbo")
    assert _post(client, _pdf(), "fatura.pdf", "application/pdf").status_code == 200

    assert [c["output_config"]["effort"] for c in claude.chamadas] == ["medium", "low"]


def test_esquema_da_fatura_segue_as_regras_da_saida_estruturada():
    """Todo objeto do esquema fecha `additionalProperties` e exige todas as
    chaves (regra do `output_config.format`)."""

    def _objetos(no):
        if isinstance(no, dict):
            if no.get("type") == "object":
                yield no
            for valor in no.values():
                yield from _objetos(valor)
        elif isinstance(no, list):
            for valor in no:
                yield from _objetos(valor)

    objetos = list(_objetos(fatura_ia_service.SCHEMA))
    assert len(objetos) == 2
    for objeto in objetos:
        assert objeto["additionalProperties"] is False
        assert set(objeto["required"]) == set(objeto["properties"])
    assert set(fatura_ia_service.SCHEMA["properties"]) == set(FaturaExtraida.model_fields)
    compra = fatura_ia_service.SCHEMA["properties"]["compras"]["items"]
    assert set(compra["properties"]) == set(CompraExtraida.model_fields)


def test_sem_chave_anthropic_pdf_da_503_mas_ofx_e_csv_funcionam(client, monkeypatch):
    monkeypatch.setattr(fatura_ia_service, "_client", None)

    resposta = _post(client, _pdf(), "fatura.pdf", "application/pdf")
    assert resposta.status_code == 503
    assert resposta.json()["error"] == fatura_ia_service.INDISPONIVEL
    assert _post(client, _OFX.encode(), "fatura.ofx", "application/ofx").status_code == 200
    assert (
        _post(client, _CSV.encode(), "fatura.csv", "text/csv").status_code == 200
    )


def test_rota_sempre_registrada_sem_open_finance_nem_pluggy(client):
    # OPEN_FINANCE_ENABLED está off e nenhuma variável PLUGGY_* existe:
    # a rota responde (não 404), /api/open-finance/* segue fora do ar e
    # /api/features não muda.
    resposta = _post(client, _OFX.encode(), "fatura.ofx", "application/ofx")
    assert resposta.status_code == 200

    assert client.get("/api/open-finance/cards").status_code == 404
    assert client.get("/api/features").json() == {"open_finance": False}


def test_sem_token_da_401(app_fatura):
    from dependencies import get_current_user_id

    app_fatura.dependency_overrides.pop(get_current_user_id, None)
    client = TestClient(app_fatura)
    resposta = client.post(
        "/api/faturas/ler",
        files={"arquivo": ("fatura.ofx", _OFX.encode(), "application/ofx")},
    )
    assert resposta.status_code == 401


# ------------------------------------------------- efeitos colaterais


def test_nada_e_gravado_e_storage_nunca_chamado(client, claude, tmp_path):
    from database import Base, get_db
    import models  # noqa: F401  (registra as tabelas no metadata)

    engine = create_engine(f"sqlite:///{tmp_path}/fatura.db")
    Base.metadata.create_all(engine)
    session = Session(engine)
    session.add(
        models.User(
            id="user-1", nome="A", username="a", email="a@e.com",
            senha_hash="hash",
        )
    )
    session.commit()

    def _contagens():
        # `uso_ia` é a única escrita esperada: é a cota diária persistente,
        # não um dado da fatura nem um ciclo/gasto criado pela prévia.
        return {
            t: session.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
            for t in Base.metadata.tables
            if t != "uso_ia"
        }

    def override_db():
        yield session

    app = client.app
    app.dependency_overrides[get_db] = override_db
    try:
        antes = _contagens()
        with patch(
            "services.storage_service.salvar_comprovante"
        ) as salvar, patch(
            "services.storage_service.remover_comprovante"
        ) as remover:
            resposta = _post(client, _pdf(), "fatura.pdf", "application/pdf")
        assert resposta.status_code == 200
        assert _contagens() == antes
        assert session.execute(text("SELECT n FROM uso_ia")).scalar() == 1
        salvar.assert_not_called()
        remover.assert_not_called()
    finally:
        session.close()
        engine.dispose()


def test_log_nao_contem_descricao_valor_nem_senha(client, monkeypatch, caplog):
    falso = ClienteClaudeFalso(
        _resposta_claude(
            _fatura_extraida(
                compras=[
                    CompraExtraida(
                        data="2026-10-01",
                        descricao="COMPRA-SECRETA-XYZ",
                        valor=4242.42,
                    )
                ],
                total_fatura=4242.42,
            )
        )
    )
    monkeypatch.setattr(fatura_ia_service, "_client", falso)
    caplog.set_level(logging.INFO)

    resposta = _post(
        client,
        _pdf_com_senha("senha-ultra-secreta-777"),
        "fatura.pdf",
        "application/pdf",
        senha="senha-ultra-secreta-777",
    )
    assert resposta.status_code == 200
    assert "COMPRA-SECRETA-XYZ" not in caplog.text
    assert "4242.42" not in caplog.text
    assert "senha-ultra-secreta-777" not in caplog.text


# ---------------------------------------------------- custo do detalhe


def test_detalhe_com_50_compras_vinculadas_faz_no_maximo_3_selects(
    client, tmp_path
):
    """`GET /api/faturas/{id}` não faz um SELECT de vínculo por compra."""
    from database import Base, get_db
    import models

    engine = create_engine(f"sqlite:///{tmp_path}/fatura_detalhe_selects.db")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            models.User(
                id="user-1", nome="A", username="a", email="a@e.com",
                senha_hash="hash",
            )
        )
        ciclo = models.Ciclo(id_usuario="user-1", titulo="Viagem")
        dia = models.Dia(
            ciclo=ciclo,
            data=datetime(2026, 10, 1, tzinfo=timezone.utc),
            data_dia=date(2026, 10, 1),
            saldo=Decimal("5000.00"),
        )
        cartao = models.CreditCardAccount(
            user_id="user-1",
            origem="FATURA",
            account_id="fatura:conta-detalhe-selects",
            name="Cartão importado",
        )
        fatura = models.CreditCardBill(
            cartao=cartao,
            user_id="user-1",
            bill_id="fatura:bill-detalhe-selects",
            due_date=datetime(2026, 10, 20, tzinfo=timezone.utc),
            closing_date=datetime(2026, 10, 10, tzinfo=timezone.utc),
            total_amount=Decimal("500.00"),
            currency_code="BRL",
        )
        session.add_all([ciclo, cartao])
        for indice in range(50):
            gasto = models.Gasto(
                dia=dia,
                titulo=f"Compra {indice}",
                valor=Decimal("10.00"),
                categoria="ALIMENTACAO",
            )
            transacao = models.CreditCardTransaction(
                cartao=cartao,
                fatura=fatura,
                user_id="user-1",
                transaction_id=f"fatura:tx-detalhe-{indice}",
                description=f"COMPRA {indice}",
                amount=Decimal("10.00"),
                currency_code="BRL",
                date=datetime(2026, 10, 1, tzinfo=timezone.utc)
                + timedelta(minutes=indice),
                status="POSTED",
                type="DEBIT",
            )
            session.add_all(
                [
                    gasto,
                    transacao,
                    models.ExpenseTransactionMatch(
                        gasto=gasto,
                        transacao=transacao,
                        status="AUTO_MATCHED",
                        score=100,
                        method="RULES",
                    ),
                ]
            )
        session.flush()
        fatura_id = fatura.id
        session.commit()

    def override_db():
        db = Session(engine)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    client.app.dependency_overrides[get_db] = override_db
    try:
        referencia = client.get(f"/api/faturas/{fatura_id}")
        assert referencia.status_code == 200, referencia.text
        assert len(referencia.json()["transacoes"]) == 50
        assert all(
            transacao["open_finance_match"] is not None
            and transacao["open_finance_match"]["provider_transaction_id"]
            == transacao["transaction_id"]
            for transacao in referencia.json()["transacoes"]
        )

        selects = []

        def contar(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                selects.append(statement)

        event.listen(engine, "before_cursor_execute", contar)
        try:
            resposta = client.get(f"/api/faturas/{fatura_id}")
        finally:
            event.remove(engine, "before_cursor_execute", contar)

        assert resposta.status_code == 200, resposta.text
        assert resposta.json() == referencia.json()
        assert len(selects) <= 3, selects
    finally:
        engine.dispose()
