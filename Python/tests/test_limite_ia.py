"""Teto diário de leituras por IA por usuário (`services/limite_ia.py`).

O Claude é sempre substituído por um falso (`ClienteClaudeFalso` no `_client`
do `ocr_service` e do `fatura_ia_service`): nenhum teste faz chamada real. O
slowapi fica desligado porque o limite dele é por IP e tornaria a suíte
dependente do total de requisições.
"""

import base64
import importlib
import io
import logging
import sys
import threading
from datetime import date

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from reportlab.lib.pdfencrypt import StandardEncryption
from reportlab.pdfgen import canvas
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from claude_falso import (
    ClienteClaudeFalso,
    erro_api,
    erro_rede,
    erro_timeout,
    resposta_json,
)
from enums.categoria_enum import Categoria
from services import claude_client, fatura_ia_service, limite_ia, ocr_service
from services.fatura_ia_service import CompraExtraida, FaturaExtraida

USER_A = "user-a"
USER_B = "user-b"

# A fixture `claude` troca `extrair_gasto_da_imagem` por um dublê; os testes
# da devolução de cota restauram a função de verdade e trocam só o client.
_extrair_gasto_real = ocr_service.extrair_gasto_da_imagem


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


# PNG mínimo: o `filetype` só olha os bytes iniciais.
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 32


def _png_valido() -> bytes:
    """PNG de verdade: passa também pelo `_preprocessar_imagem` do OCR."""
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(buffer, format="PNG")
    return buffer.getvalue()

_OFX = """OFXHEADER:100
DATA:OFXSGML
VERSION:102
<OFX>
<SIGNONMSGSRSV1><SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS><DTSERVER>20261020<LANGUAGE>POR<FI><ORG>Banco Teste</FI></SONRS></SIGNONMSGSRSV1>
<CREDITCARDMSGSRSV1><CCSTMTTRNRS><CCSTMTRS><CURDEF>BRL<CCACCTFROM><ACCTID>1234</CCACCTFROM>
<BANKTRANLIST><DTSTART>20260911000000<DTEND>20261010000000
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261001000000<TRNAMT>-100.00<FITID>t1<MEMO>SUPERMERCADO X</STMTTRN>
</BANKTRANLIST>
<LEDGERBAL><BALAMT>-100.00<DTASOF>20261020000000</LEDGERBAL>
</CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1></OFX>
"""

_CSV = "Data;Descrição;Valor\n01/10/2026;Supermercado;100,00\n"


def _resposta_fatura():
    return resposta_json(
        FaturaExtraida(
            emissor="Banco Teste",
            final_cartao="1234 5678",
            fechamento="2026-10-10",
            vencimento="2026-10-20",
            total_fatura=100.0,
            compras=[
                CompraExtraida(data="2026-10-01", descricao="SUPERMERCADO", valor=100.0),
            ],
        )
    )


def _resposta_ocr():
    return resposta_json(
        ocr_service.GastoExtraido(
            titulo="Padaria", valor=10.0, categoria=Categoria.ALIMENTACAO
        )
    )


def _comprovante(client: TestClient, conteudo: bytes = _PNG):
    return client.post(
        "/gastos/extrair",
        files={"imagem": ("nota.png", conteudo, "image/png")},
    )


def _fatura(client: TestClient, conteudo: bytes, nome: str, content_type: str, **form):
    return client.post(
        "/api/faturas/ler",
        files={"arquivo": (nome, conteudo, content_type)},
        data={k: v for k, v in form.items() if v is not None},
    )


def _fatura_pdf(client: TestClient, conteudo: bytes | None = None):
    return _fatura(client, conteudo or _pdf(), "fatura.pdf", "application/pdf")


# ---------------------------------------------------------------- fixtures


def _contar(SessionLocal, user_id: str, tipo: str, hoje: date):
    with SessionLocal() as db:
        return limite_ia.contar(db, user_id, tipo, hoje=hoje)


def _devolver(SessionLocal, user_id: str, tipo: str, hoje: date):
    with SessionLocal() as db:
        limite_ia.devolver(db, user_id, tipo, hoje=hoje)


def _usado(SessionLocal, user_id: str, tipo: str, hoje: date) -> int:
    import models

    with SessionLocal() as db:
        uso = db.query(models.UsoIA).filter_by(
            usuario_id=user_id, tipo=tipo, dia=hoje
        ).one_or_none()
        return uso.n if uso is not None else 0


def _preparar_banco(caminho, criar_usuarios: bool = True):
    """SQLite de arquivo com a tabela de cota e os dois usuários do teste."""
    from database import Base
    import models

    engine = create_engine(f"sqlite:///{caminho}")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    if criar_usuarios:
        with SessionLocal() as db:
            db.add_all(
                [
                    models.User(
                        id=USER_A, nome="A", username="a", email="a@e.com",
                        senha_hash="hash",
                    ),
                    models.User(
                        id=USER_B, nome="B", username="b", email="b@e.com",
                        senha_hash="hash",
                    ),
                ]
            )
            db.commit()
    return engine, SessionLocal


@pytest.fixture
def app_limite(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    monkeypatch.delenv("IA_LIMITE_DIARIO_COMPROVANTE", raising=False)
    monkeypatch.delenv("IA_LIMITE_DIARIO_FATURA", raising=False)
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app

    import limiter as limiter_module
    from database import get_db

    monkeypatch.setattr(limiter_module.limiter, "enabled", False)
    engine, SessionLocal = _preparar_banco(tmp_path / "limite_ia.db")

    def override_db():
        db = SessionLocal()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    from dependencies import get_current_user_id

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user_id] = lambda: USER_A
    app.SessionLocal = SessionLocal

    claude_client._ultimo_log.clear()
    try:
        yield app
    finally:
        claude_client._ultimo_log.clear()
        app.dependency_overrides.clear()
        engine.dispose()


@pytest.fixture
def db_sessionmaker(app_limite):
    return app_limite.SessionLocal


@pytest.fixture
def client(app_limite):
    return TestClient(app_limite)


@pytest.fixture
def claude(app_limite, monkeypatch):
    """Instala os dois Claudes falsos e devolve o contador de chamadas."""
    chamadas = {"comprovante": 0}
    falso_fatura = ClienteClaudeFalso(_resposta_fatura())

    def _extrair_falso(conteudo):
        chamadas["comprovante"] += 1
        return {"titulo": "Padaria", "valor": 10.0, "categoria": "ALIMENTACAO"}

    monkeypatch.setattr(ocr_service, "extrair_gasto_da_imagem", _extrair_falso)
    monkeypatch.setattr(fatura_ia_service, "_client", falso_fatura)
    return chamadas, falso_fatura


def _como(app_limite, user_id: str) -> TestClient:
    from dependencies import get_current_user_id

    app_limite.dependency_overrides[get_current_user_id] = lambda: user_id
    return TestClient(app_limite)


# ------------------------------------------------------------ comprovante


def test_comprovante_n_mais_um_do_dia_da_429(client, claude, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "2")
    chamadas, _ = claude

    assert _comprovante(client).status_code == 200
    assert _comprovante(client).status_code == 200

    resposta = _comprovante(client)
    assert resposta.status_code == 429
    corpo = resposta.json()
    assert corpo["error"] == "daily_ai_limit"
    assert corpo["request_id"]
    # O pedido recusado não chega à IA nem gasta cota.
    assert chamadas["comprovante"] == 2

    assert _comprovante(client).status_code == 429
    assert chamadas["comprovante"] == 2


def test_fatura_pdf_n_mais_um_do_dia_da_429(client, claude, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "2")
    _, falso_fatura = claude

    assert _fatura_pdf(client).status_code == 200
    assert _fatura_pdf(client).status_code == 200

    resposta = _fatura_pdf(client)
    assert resposta.status_code == 429
    corpo = resposta.json()
    assert corpo["error"] == "daily_ai_limit"
    assert corpo["request_id"]
    assert len(falso_fatura.chamadas) == 2


def test_outro_usuario_nao_e_afetado(app_limite, client, claude, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "1")

    assert _comprovante(client).status_code == 200
    assert _comprovante(client).status_code == 429
    # A cota é por (usuário, tipo): a de fatura continua intacta.
    assert _fatura_pdf(client).status_code == 200
    assert _fatura_pdf(client).status_code == 429

    outro = _como(app_limite, USER_B)
    assert _comprovante(outro).status_code == 200
    assert _fatura_pdf(outro).status_code == 200


def test_dia_seguinte_recomeca_a_contagem(db_sessionmaker, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "2")
    hoje = date(2026, 11, 15)
    amanha = date(2026, 11, 16)

    _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    with pytest.raises(HTTPException) as erro:
        _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    assert erro.value.status_code == 429

    # A virada da data UTC recomeça a contagem; a cota de outro tipo é
    # independente da de comprovante.
    _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, amanha)
    _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, amanha)
    _contar(db_sessionmaker, USER_A, limite_ia.FATURA, hoje)
    assert _usado(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje) == 2
    assert _usado(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, amanha) == 2


def test_zero_desliga(client, claude, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "0")
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "0")

    for _ in range(5):
        assert _comprovante(client).status_code == 200
        assert _fatura_pdf(client).status_code == 200


def test_ofx_e_csv_nao_contam(client, claude, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "1")

    for _ in range(3):
        assert (
            _fatura(client, _OFX.encode(), "fatura.ofx", "application/ofx").status_code
            == 200
        )
        assert (
            _fatura(client, _CSV.encode("utf-8"), "fatura.csv", "text/csv").status_code
            == 200
        )

    # A cota do tipo `fatura` continua intacta: 1 PDF passa, o 2º estoura.
    assert _fatura_pdf(client).status_code == 200
    assert _fatura_pdf(client).status_code == 429


def test_arquivo_recusado_na_validacao_nao_conta(client, claude, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "1")

    # Comprovante: arquivo que nem é imagem é recusado (400) antes do teto.
    assert (
        client.post(
            "/gastos/extrair",
            files={"imagem": ("nota.txt", b"texto", "text/plain")},
        ).status_code
        == 400
    )
    assert _comprovante(client).status_code == 200
    assert _comprovante(client).status_code == 429

    # Fatura: imagem recusada no `ler_upload` e PDF com senha errada no
    # `desproteger_pdf` não gastam cota.
    assert (
        _fatura(client, _PNG, "foto.png", "image/png").status_code == 400
    )
    assert (
        _fatura(
            client,
            _pdf_com_senha("1234"),
            "fatura.pdf",
            "application/pdf",
            senha="errada",
        ).status_code
        == 422
    )
    assert _fatura_pdf(client).status_code == 200
    assert _fatura_pdf(client).status_code == 429


# -------------------------------------------------------- devolução da cota

_SEM_CREDITO = (
    "Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits."
)

# Erros do Claude por tipo (`docs/leitura-por-claude.md` §4). Sem crédito,
# chave inválida/revogada, 429, 5xx/529 e rede/timeout: a leitura não
# aconteceu — a vaga do dia volta e a rota responde como "sem chave" (422 no
# comprovante, 503 na fatura). O 400 de pedido recusado (ex.: arquivo) é
# resposta: gasta a cota (senão dava para contornar o teto diário) e segue o
# 500 genérico de sempre.
_ERROS_CLAUDE = [
    pytest.param(
        lambda: erro_api(400, _SEM_CREDITO, "invalid_request_error"),
        True,
        id="sem-credito",
    ),
    pytest.param(
        lambda: erro_api(402, "billing problem", "billing_error"), True, id="402"
    ),
    pytest.param(
        lambda: erro_api(401, "invalid x-api-key", "authentication_error"),
        True,
        id="401",
    ),
    pytest.param(
        lambda: erro_api(403, "permission denied", "permission_error"),
        True,
        id="403",
    ),
    pytest.param(
        lambda: erro_api(429, "rate limited", "rate_limit_error"), True, id="429"
    ),
    pytest.param(lambda: erro_api(500, "boom", "api_error"), True, id="500"),
    pytest.param(
        lambda: erro_api(529, "overloaded", "overloaded_error"), True, id="529"
    ),
    pytest.param(erro_rede, True, id="rede"),
    pytest.param(erro_timeout, True, id="timeout"),
    pytest.param(
        lambda: erro_api(400, "pdf recusado", "invalid_request_error"),
        False,
        id="400-pedido",
    ),
]


@pytest.mark.parametrize("fabricar_erro, devolve_vaga", _ERROS_CLAUDE)
def test_erro_do_claude_e_a_vaga_comprovante(
    client, claude, monkeypatch, caplog, fabricar_erro, devolve_vaga
):
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    falso = ClienteClaudeFalso(_resposta_ocr(), erro=fabricar_erro(), falhas=1)
    monkeypatch.setattr(ocr_service, "_client", falso)
    monkeypatch.setattr(
        ocr_service, "extrair_gasto_da_imagem", _extrair_gasto_real
    )
    imagem = _png_valido()

    with caplog.at_level(logging.INFO):
        resposta = _comprovante(client, imagem)

    if devolve_vaga:
        assert resposta.status_code == 422
        assert resposta.json()["error"] == ocr_service.INDISPONIVEL
        assert _comprovante(client, imagem).status_code == 200
        assert _comprovante(client, imagem).status_code == 429
        assert len(falso.chamadas) == 2
        assert "Claude sem resposta:" in caplog.text
    else:
        assert resposta.status_code == 500
        assert _comprovante(client, imagem).status_code == 429
        assert len(falso.chamadas) == 1

    # Nada sensível no log: nem a mensagem da API, nem a imagem enviada.
    if devolve_vaga:
        assert _SEM_CREDITO not in caplog.text
        assert "invalid x-api-key" not in caplog.text
    enviada = falso.chamadas[0]["messages"][0]["content"][0]["source"]["data"]
    assert enviada[:40] not in caplog.text


@pytest.mark.parametrize("fabricar_erro, devolve_vaga", _ERROS_CLAUDE)
def test_erro_do_claude_e_a_vaga_fatura(
    client, claude, monkeypatch, caplog, fabricar_erro, devolve_vaga
):
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "1")
    falso = ClienteClaudeFalso(_resposta_fatura(), erro=fabricar_erro(), falhas=1)
    monkeypatch.setattr(fatura_ia_service, "_client", falso)
    pdf = _pdf(texto="CARTAO 4111 1111 1111 1111")

    with caplog.at_level(logging.INFO):
        resposta = _fatura_pdf(client, pdf)

    if devolve_vaga:
        assert resposta.status_code == 503
        assert resposta.json()["error"] == fatura_ia_service.INDISPONIVEL
        assert _fatura_pdf(client, pdf).status_code == 200
        assert _fatura_pdf(client, pdf).status_code == 429
        assert len(falso.chamadas) == 2
        assert "Claude sem resposta:" in caplog.text
        assert _SEM_CREDITO not in caplog.text
    else:
        assert resposta.status_code == 500
        assert _fatura_pdf(client, pdf).status_code == 429
        assert len(falso.chamadas) == 1

    assert base64.standard_b64encode(pdf).decode()[:40] not in caplog.text
    assert "4111" not in caplog.text


def test_sem_credito_loga_uma_vez_por_hora(client, claude, monkeypatch, caplog):
    """Crédito acabado: cada pedido devolve a vaga e responde 422, mas o log
    de erro sai uma vez por hora, só com o motivo."""
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    falso = ClienteClaudeFalso(
        erro=erro_api(400, _SEM_CREDITO, "invalid_request_error")
    )
    monkeypatch.setattr(ocr_service, "_client", falso)
    monkeypatch.setattr(
        ocr_service, "extrair_gasto_da_imagem", _extrair_gasto_real
    )
    relogio = [1000.0]
    monkeypatch.setattr(claude_client, "_relogio", lambda: relogio[0])

    with caplog.at_level(logging.ERROR, logger="services.claude_client"):
        for _ in range(3):
            # O teto é 1, mas a vaga sempre volta: nunca vira 429.
            assert _comprovante(client, _png_valido()).status_code == 422
        relogio[0] += claude_client.INTERVALO_LOG_SEGUNDOS + 1
        assert _comprovante(client, _png_valido()).status_code == 422

    registros = [
        r.getMessage() for r in caplog.records if r.name == "services.claude_client"
    ]
    assert registros == ["Claude sem resposta: sem crédito"] * 2
    assert len(falso.chamadas) == 4


def test_devolucao_na_virada_utc_cai_no_dia_do_contar_comprovante(
    client, claude, monkeypatch
):
    """Virou meia-noite UTC entre o `contar` e o `devolver`: a vaga volta
    na chave do dia em que foi contada."""
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    hoje, amanha = date(2026, 11, 15), date(2026, 11, 16)
    falso = ClienteClaudeFalso(_resposta_ocr(), erro=erro_rede(), falhas=1)
    monkeypatch.setattr(ocr_service, "_client", falso)
    monkeypatch.setattr(
        ocr_service, "extrair_gasto_da_imagem", _extrair_gasto_real
    )

    # O `contar` vê o dia 15; se o `devolver` perguntasse a data de novo
    # veria o 16 e a devolução cairia no dia errado.
    datas = iter([hoje, amanha])
    monkeypatch.setattr(limite_ia, "_hoje", lambda: next(datas))
    assert _comprovante(client, _png_valido()).status_code == 422

    # A vaga voltou no dia 15: ainda cabe 1 leitura nele.
    monkeypatch.setattr(limite_ia, "_hoje", lambda: hoje)
    assert _comprovante(client, _png_valido()).status_code == 200
    assert _comprovante(client, _png_valido()).status_code == 429


def test_devolucao_na_virada_utc_cai_no_dia_do_contar_fatura(
    client, claude, monkeypatch
):
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "1")
    hoje, amanha = date(2026, 11, 15), date(2026, 11, 16)
    falso = ClienteClaudeFalso(_resposta_fatura(), erro=erro_rede(), falhas=1)
    monkeypatch.setattr(fatura_ia_service, "_client", falso)

    datas = iter([hoje, amanha])
    monkeypatch.setattr(limite_ia, "_hoje", lambda: next(datas))
    assert _fatura_pdf(client).status_code == 503

    monkeypatch.setattr(limite_ia, "_hoje", lambda: hoje)
    assert _fatura_pdf(client).status_code == 200
    assert _fatura_pdf(client).status_code == 429


def test_sem_chave_nao_conta(client, claude, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "1")
    monkeypatch.setattr(ocr_service, "_client", None)
    monkeypatch.setattr(fatura_ia_service, "_client", None)
    monkeypatch.setattr(
        ocr_service, "extrair_gasto_da_imagem", _extrair_gasto_real
    )

    # Mesmos status de antes (422 no comprovante, 503 na fatura), sem gastar vaga.
    assert _comprovante(client, _png_valido()).status_code == 422
    assert _fatura_pdf(client).status_code == 503

    monkeypatch.setattr(ocr_service, "_client", ClienteClaudeFalso(_resposta_ocr()))
    monkeypatch.setattr(
        fatura_ia_service, "_client", ClienteClaudeFalso(_resposta_fatura())
    )
    assert _comprovante(client, _png_valido()).status_code == 200
    assert _fatura_pdf(client).status_code == 200
    assert _comprovante(client, _png_valido()).status_code == 429
    assert _fatura_pdf(client).status_code == 429


def test_resposta_inesperada_conta(client, claude, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "1")
    monkeypatch.setattr(
        ocr_service, "extrair_gasto_da_imagem", _extrair_gasto_real
    )
    lixo = resposta_json(None, texto="isto nao e json")
    monkeypatch.setattr(ocr_service, "_client", ClienteClaudeFalso(lixo))
    monkeypatch.setattr(fatura_ia_service, "_client", ClienteClaudeFalso(lixo))

    # O Claude respondeu (mesmo que mal): a cota ficou gasta.
    assert _comprovante(client, _png_valido()).status_code == 422
    assert _fatura_pdf(client).status_code == 422
    assert _comprovante(client, _png_valido()).status_code == 429
    assert _fatura_pdf(client).status_code == 429


def test_recusa_do_modelo_conta(client, claude, monkeypatch):
    """`stop_reason == "refusal"`: resposta inesperada, 422, a vaga fica gasta."""
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    monkeypatch.setenv("IA_LIMITE_DIARIO_FATURA", "1")
    monkeypatch.setattr(
        ocr_service, "extrair_gasto_da_imagem", _extrair_gasto_real
    )
    monkeypatch.setattr(
        ocr_service,
        "_client",
        ClienteClaudeFalso(resposta_json(None, texto="", stop_reason="refusal")),
    )
    monkeypatch.setattr(
        fatura_ia_service,
        "_client",
        ClienteClaudeFalso(resposta_json(None, texto="", stop_reason="refusal")),
    )

    resposta = _comprovante(client, _png_valido())
    assert resposta.status_code == 422
    assert resposta.json()["error"] == ocr_service.NAO_LEU
    resposta = _fatura_pdf(client)
    assert resposta.status_code == 422
    assert "Não foi possível ler esta fatura" in resposta.json()["error"]
    assert _comprovante(client, _png_valido()).status_code == 429
    assert _fatura_pdf(client).status_code == 429


def test_devolver_nao_fica_negativo(db_sessionmaker, monkeypatch):
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "2")
    hoje = date(2026, 11, 16)

    # Sem ter contado, não cria linha nem desce.
    _devolver(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    assert _usado(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje) == 0

    _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    _devolver(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    _devolver(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    assert _usado(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje) == 0

    # O par (contar, devolver) não comeu o teto: ainda cabem 2 no dia.
    _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    with pytest.raises(HTTPException) as erro:
        _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    assert erro.value.status_code == 429
    assert _usado(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje) == 2

    # Com o teto desligado o `contar` não conta: `devolver` é no-op.
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "0")
    _devolver(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    assert _usado(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje) == 2


# ------------------------------------------------- persistência e corrida


def test_contar_usa_a_propria_conexao_mesmo_com_pool_de_uma(
    tmp_path, monkeypatch
):
    """Com pool de 1 conexão, a reserva não espera por uma 2ª conexão.

    A sessão da requisição já segurou a única conexão com um `SELECT`; o
    upsert usa essa mesma conexão e o commit imediato a devolve ao pool.
    """
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    hoje = date(2026, 11, 16)
    from database import Base
    import models

    engine = create_engine(
        f"sqlite:///{tmp_path / 'pool.db'}",
        pool_size=1,
        max_overflow=0,
        pool_timeout=1,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    with SessionLocal() as db:
        db.add(
            models.User(
                id=USER_A, nome="A", username="a", email="a@e.com",
                senha_hash="hash",
            )
        )
        db.commit()

    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        assert engine.pool.checkedout() == 1
        limite_ia.contar(db, USER_A, limite_ia.COMPROVANTE, hoje=hoje)
        assert engine.pool.checkedout() == 0
    finally:
        db.close()
        engine.dispose()

    engine_consulta, SessionLocalConsulta = _preparar_banco(
        tmp_path / "pool.db", criar_usuarios=False
    )
    try:
        assert _usado(SessionLocalConsulta, USER_A, limite_ia.COMPROVANTE, hoje) == 1
    finally:
        engine_consulta.dispose()


def test_reinicio_nao_zera_a_cota(tmp_path, monkeypatch):
    """Fechado o processo (engine e sessões), a contagem continua no banco."""
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    hoje = date(2026, 11, 16)
    caminho = tmp_path / "cota.db"

    engine, SessionLocal = _preparar_banco(caminho)
    _contar(SessionLocal, USER_A, limite_ia.COMPROVANTE, hoje)
    engine.dispose()  # simula o deploy/restart: nada além do arquivo sobrevive

    engine_novo, SessionLocalNovo = _preparar_banco(caminho, criar_usuarios=False)
    try:
        with pytest.raises(HTTPException) as erro:
            _contar(SessionLocalNovo, USER_A, limite_ia.COMPROVANTE, hoje)
        assert erro.value.status_code == 429
        assert _usado(SessionLocalNovo, USER_A, limite_ia.COMPROVANTE, hoje) == 1
    finally:
        engine_novo.dispose()


def test_duas_reservas_simultaneas_no_limite_deixam_so_uma_passar(
    tmp_path, monkeypatch
):
    """Duas threads disputam a última vaga: o upsert só deixa uma incrementar."""
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    hoje = date(2026, 11, 16)
    engine, SessionLocal = _preparar_banco(tmp_path / "corrida.db")
    portao = threading.Barrier(3)
    resultados = []
    erros = []

    def reservar():
        try:
            with SessionLocal() as db:
                portao.wait(timeout=5)
                limite_ia.contar(db, USER_A, limite_ia.COMPROVANTE, hoje=hoje)
                resultados.append("passou")
        except HTTPException as exc:
            if exc.status_code == 429:
                resultados.append("429")
            else:
                erros.append(exc)
        except Exception as exc:  # noqa: BLE001 - repassa qualquer falha da thread
            erros.append(exc)

    threads = [threading.Thread(target=reservar) for _ in range(2)]
    for thread in threads:
        thread.start()
    try:
        portao.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=10)
    finally:
        engine.dispose()

    assert not any(thread.is_alive() for thread in threads)
    assert erros == []
    assert sorted(resultados) == ["429", "passou"]

    engine_consulta, SessionLocalConsulta = _preparar_banco(
        tmp_path / "corrida.db", criar_usuarios=False
    )
    try:
        assert _usado(SessionLocalConsulta, USER_A, limite_ia.COMPROVANTE, hoje) == 1
    finally:
        engine_consulta.dispose()


def test_devolver_depois_de_erro_libera_a_vaga(db_sessionmaker, monkeypatch):
    """Se a chamada à IA falha sem resposta, o `devolver` reabre a única vaga."""
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "1")
    hoje = date(2026, 11, 16)

    _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    with pytest.raises(HTTPException) as erro:
        _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    assert erro.value.status_code == 429

    _devolver(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    _contar(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje)
    assert _usado(db_sessionmaker, USER_A, limite_ia.COMPROVANTE, hoje) == 1
