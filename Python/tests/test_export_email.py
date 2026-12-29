"""Relatório da viagem por e-mail (`POST /ciclos/{id}/export/email`).

Regras em `docs/relatorio-por-email.md`. O SES é trocado por um falso
(`_SESFalso`) no `email_service._cliente`, que guarda a mensagem `Raw`; o
bucket é o `_S3Falso` (miniatura + URL assinada), para provar que o PDF do
e-mail não leva link. Nada sai para a rede.

Mesmo padrão de `test_export_zip.py`: SQLite em `tmp_path` e
`dependency_overrides` para `get_db` e `get_current_user_id`.
"""

import email
import email.policy
import importlib
import io
import logging
import sys
from datetime import datetime, timezone, date
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

USER_A = "user-a"
USER_B = "user-b"
REMETENTE = "SoftSpend <nao-responda@softspend.com.br>"
DESTINO = "financeiro@empresa-exemplo.com"
URL_FALSA = "https://bucket.example/"


def _miniatura_jpeg() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (20, 30), "white").save(buffer, format="JPEG")
    return buffer.getvalue()


class _S3Falso:
    def __init__(self):
        self.miniatura = _miniatura_jpeg()
        self.urls_assinadas = 0

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.miniatura), "ContentLength": len(self.miniatura)}

    def generate_presigned_url(self, operacao, Params, ExpiresIn):
        self.urls_assinadas += 1
        return f"{URL_FALSA}{Params['Key']}?X-Amz-A=1"

    def put_object(self, **kwargs):
        pass


class _SESFalso:
    """Cliente SES v2: guarda cada `send_email` ou levanta o erro da vez."""

    def __init__(self):
        self.envios: list[dict] = []
        self.chamadas = 0
        self.erros: list[Exception] = []

    def send_email(self, **kwargs):
        self.chamadas += 1
        if self.erros:
            raise self.erros.pop(0)
        self.envios.append(kwargs)
        return {"MessageId": "falso"}

    def mensagem(self, indice: int = -1):
        dados = self.envios[indice]["Content"]["Raw"]["Data"]
        return email.message_from_bytes(dados, policy=email.policy.default), dados


class _Ambiente:
    def __init__(self, app, session, s3, ses):
        self.app = app
        self.session = session
        self.s3 = s3
        self.ses = ses

    def como(self, user_id: str, **kwargs) -> TestClient:
        from dependencies import get_current_user_id

        self.app.dependency_overrides[get_current_user_id] = lambda: user_id
        return TestClient(self.app, **kwargs)

    def viagem(self, titulo="Viagem", user_id=USER_A, com_nota=True) -> int:
        import models
        from enums.categoria_enum import Categoria

        ciclo = models.Ciclo(
            titulo=titulo,
            periodo="08/12/2026 a 10/12/2026",
            valor_total=Decimal("700.00"),
            gasto_total=Decimal("35.50"),
            diaria=Decimal("100.00"),
            id_usuario=user_id,
        )
        dia = models.Dia(
            data=datetime(2026, 12, 8, 3, tzinfo=timezone.utc),
            data_dia=date(2026, 12, 8),
            saldo=Decimal("64.50"),
            ciclo=ciclo,
        )
        models.Gasto(
            titulo="Almoço",
            valor=Decimal("25.50"),
            categoria=Categoria.ALIMENTACAO,
            comprovante_key=f"comprovantes/{user_id}/1.jpg" if com_nota else None,
            dia=dia,
        )
        models.Gasto(
            titulo="Táxi",
            valor=Decimal("10.00"),
            categoria=Categoria.TRANSPORTE,
            dia=dia,
        )
        self.session.add(ciclo)
        self.session.commit()
        return ciclo.id

    def uso(self, escopo: str) -> int:
        import models

        linha = self.session.query(models.UsoEmail).filter_by(escopo=escopo).first()
        return linha.n if linha else 0


@pytest.fixture
def ambiente(monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module
    import models
    from services import email_service, storage_service

    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv("REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!")
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    monkeypatch.delenv("ACESSO_LIBERADO_USUARIOS", raising=False)
    monkeypatch.delenv("EMAIL_RELATORIO_LIMITE_DIARIO", raising=False)
    monkeypatch.delenv("EMAIL_RELATORIO_LIMITE_GERAL", raising=False)
    monkeypatch.setenv("EMAIL_REMETENTE", REMETENTE)
    monkeypatch.setenv("EMAIL_RELATORIO_ENABLED", "true")
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    s3 = _S3Falso()
    monkeypatch.setattr(storage_service, "_client", s3)
    monkeypatch.setattr(storage_service, "S3_BUCKET", "bucket-teste")
    ses = _SESFalso()
    monkeypatch.setattr(email_service, "_cliente", lambda: ses)

    engine = create_engine(f"sqlite:///{tmp_path}/export_email.db")
    Base.metadata.create_all(engine)
    session = Session(engine)
    for user_id in (USER_A, USER_B):
        session.add(
            models.User(
                id=user_id,
                nome=f"Nome {user_id}",
                username=user_id.replace("-", "_"),
                email=f"{user_id}@example.com",
                senha_hash="hash",
            )
        )
    session.commit()

    def override_db():
        yield session

    app.dependency_overrides[get_db] = override_db
    try:
        yield _Ambiente(app, session, s3, ses)
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def _enviar(client, ciclo_id, email_destino=DESTINO, formato="pdf", **extra):
    corpo = {"email": email_destino, "formato": formato, **extra}
    return client.post(f"/ciclos/{ciclo_id}/export/email", json=corpo)


def _gravar_uso(ambiente, escopo: str, n: int) -> None:
    import models

    hoje = datetime.now(timezone.utc).date()
    linha = ambiente.session.query(models.UsoEmail).filter_by(escopo=escopo, dia=hoje).first()
    if linha:
        linha.n = n
    else:
        ambiente.session.add(models.UsoEmail(escopo=escopo, dia=hoje, n=n))
    ambiente.session.commit()


def _proibir_geracao_de_anexo(monkeypatch) -> None:
    from services import export_service

    def proibida(*args, **kwargs):
        raise AssertionError("o anexo não deveria ser montado")

    monkeypatch.setattr(export_service, "gerar_pdf", proibida)
    monkeypatch.setattr(export_service, "gerar_csv", proibida)


def _anexos(mensagem):
    return [parte for parte in mensagem.iter_attachments()]


def _abre_pdf(conteudo: bytes) -> int:
    import pypdfium2 as pdfium
    from services.pdfium_seguro import trava_pdfium

    with trava_pdfium:
        documento = pdfium.PdfDocument(conteudo)
        try:
            return len(documento)
        finally:
            documento.close()


# ---------------------------------------------------------------------------
# Anexo, destinatário, Reply-To e assunto
# ---------------------------------------------------------------------------


def test_csv_do_email_e_igual_ao_do_export_byte_a_byte(ambiente):
    ciclo_id = ambiente.viagem()
    client = ambiente.como(USER_A)

    resposta = _enviar(client, ciclo_id, formato="csv")
    assert resposta.status_code == 204, resposta.text

    export = client.get(f"/ciclos/{ciclo_id}/export", params={"formato": "csv"})
    assert export.status_code == 200

    mensagem, _ = ambiente.ses.mensagem()
    anexos = _anexos(mensagem)
    assert len(anexos) == 1
    assert anexos[0].get_content_type() == "text/csv"
    assert anexos[0].get_filename() == f"gastos-viagem-{ciclo_id}.csv"
    assert anexos[0].get_payload(decode=True) == export.content


def test_pdf_do_email_abre_e_nao_tem_link(ambiente):
    ciclo_id = ambiente.viagem()
    client = ambiente.como(USER_A)

    # Sanidade: o PDF do export normal tem o link "original" (URL assinada),
    # então a ausência abaixo é do modo sem link, não do teste.
    export = client.get(f"/ciclos/{ciclo_id}/export", params={"formato": "pdf"})
    assert b"/URI" in export.content
    assinadas_antes = ambiente.s3.urls_assinadas

    resposta = _enviar(client, ciclo_id)
    assert resposta.status_code == 204, resposta.text

    mensagem, _ = ambiente.ses.mensagem()
    anexos = _anexos(mensagem)
    assert len(anexos) == 1
    assert anexos[0].get_content_type() == "application/pdf"
    assert anexos[0].get_filename() == f"gastos-viagem-{ciclo_id}.pdf"
    pdf = anexos[0].get_payload(decode=True)
    assert pdf.startswith(b"%PDF")
    assert _abre_pdf(pdf) >= 1
    assert b"/URI" not in pdf
    assert b"/Link" not in pdf
    assert URL_FALSA.encode() not in pdf
    # Nenhuma URL assinada foi gerada para o e-mail.
    assert ambiente.s3.urls_assinadas == assinadas_antes


def test_gerar_pdf_sem_link_ainda_embute_a_miniatura(ambiente):
    from services import export_service
    import models

    ciclo_id = ambiente.viagem()
    ciclo = ambiente.session.get(models.Ciclo, ciclo_id)
    com_imagem = export_service.gerar_pdf(ciclo, links=False)
    sem_comprovante = export_service.gerar_pdf(ciclo, comprovantes="nenhum")
    assert b"/Subtype /Image" in com_imagem
    assert b"/Subtype /Image" not in sem_comprovante
    assert b"/URI" not in com_imagem


def test_destinatario_reply_to_e_assunto(ambiente):
    ciclo_id = ambiente.viagem(titulo="Congresso em Recife")
    resposta = _enviar(ambiente.como(USER_A), ciclo_id)
    assert resposta.status_code == 204, resposta.text

    envio = ambiente.ses.envios[0]
    assert envio["Destination"] == {"ToAddresses": [DESTINO]}
    assert envio["FromEmailAddress"] == REMETENTE

    mensagem, _ = ambiente.ses.mensagem()
    assert mensagem["To"] == DESTINO
    assert mensagem["From"] == REMETENTE
    assert mensagem["Reply-To"] == f"{USER_A}@example.com"
    assert mensagem["Subject"] == "Relatório da viagem Congresso em Recife"
    assert mensagem.get_all("Cc") is None
    assert mensagem.get_all("Bcc") is None

    corpo = mensagem.get_body(preferencelist=("plain",)).get_content()
    assert f"Nome {USER_A}" in corpo
    assert f"{USER_A}@example.com" in corpo


def test_nome_e_titulo_com_quebra_de_linha_e_html_nao_criam_cabecalho_nem_html(ambiente):
    import models

    usuario = ambiente.session.get(models.User, USER_A)
    usuario.nome = "Ana\r\nBcc: espiao@exemplo.com\n<b>negrito</b>"
    ambiente.session.commit()
    ciclo_id = ambiente.viagem(titulo="Viagem\r\nBcc: outro@exemplo.com <b>SP</b>")

    resposta = _enviar(ambiente.como(USER_A), ciclo_id)
    assert resposta.status_code == 204, resposta.text

    envio = ambiente.ses.envios[0]
    assert envio["Destination"] == {"ToAddresses": [DESTINO]}
    mensagem, bruto = ambiente.ses.mensagem()

    assert mensagem.get_all("Bcc") is None
    assert mensagem.get_all("Cc") is None
    assert set(mensagem.keys()) == {
        "From", "To", "Reply-To", "Subject", "MIME-Version", "Content-Type",
    }
    assunto = mensagem["Subject"]
    assert "\n" not in assunto and "\r" not in assunto
    assert assunto == "Relatório da viagem Viagem Bcc: outro@exemplo.com <b>SP</b>"
    assert b"\r\nBcc:" not in bruto and b"\nBcc:" not in bruto

    tipos = [parte.get_content_type() for parte in mensagem.walk()]
    assert "text/html" not in tipos
    corpo = mensagem.get_body(preferencelist=("plain",)).get_content()
    # O `<b>` chega como texto puro, numa linha só com o resto do nome.
    assert "Ana Bcc: espiao@exemplo.com <b>negrito</b> enviou" in corpo


# ---------------------------------------------------------------------------
# Dono, assinatura e validação
# ---------------------------------------------------------------------------


def test_ciclo_de_outro_usuario_da_404(ambiente):
    ciclo_id = ambiente.viagem(user_id=USER_A)
    resposta = _enviar(ambiente.como(USER_B), ciclo_id)
    assert resposta.status_code == 404
    assert ambiente.ses.chamadas == 0
    assert ambiente.uso(USER_B) == 0


def test_sem_assinatura_da_403(ambiente, monkeypatch):
    ciclo_id = ambiente.viagem()
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    resposta = _enviar(ambiente.como(USER_A), ciclo_id)
    assert resposta.status_code == 403
    assert resposta.json()["detail"] == "subscription_required"
    assert ambiente.ses.chamadas == 0


@pytest.mark.parametrize(
    "destino",
    [
        "nao-e-email",
        "",
        f"{DESTINO}, outro@exemplo.com",
        f"{DESTINO};outro@exemplo.com",
        f"{DESTINO} outro@exemplo.com",
        [DESTINO, "outro@exemplo.com"],
        f"{DESTINO}\r\nBcc: outro@exemplo.com",
        f"Fulano <{DESTINO}>",
        "joão@exemplo.com",
    ],
)
def test_email_invalido_ou_dois_destinatarios_da_422(ambiente, destino):
    ciclo_id = ambiente.viagem()
    resposta = _enviar(ambiente.como(USER_A), ciclo_id, email_destino=destino)
    assert resposta.status_code == 422
    assert ambiente.ses.chamadas == 0


def test_campo_extra_e_formato_zip_dao_422(ambiente):
    ciclo_id = ambiente.viagem()
    client = ambiente.como(USER_A)
    assert _enviar(client, ciclo_id, bcc="outro@exemplo.com").status_code == 422
    assert _enviar(client, ciclo_id, formato="zip").status_code == 422
    assert ambiente.ses.chamadas == 0


# ---------------------------------------------------------------------------
# Tetos
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("formato", ["pdf", "csv"])
def test_conta_no_teto_da_429_antes_de_montar_o_anexo(ambiente, monkeypatch, formato):
    _proibir_geracao_de_anexo(monkeypatch)
    ciclo_id = ambiente.viagem()
    _gravar_uso(ambiente, USER_A, 5)

    resposta = _enviar(ambiente.como(USER_A), ciclo_id, formato=formato)

    assert resposta.status_code == 429
    assert resposta.json()["error"] == "daily_email_limit"
    assert ambiente.ses.chamadas == 0
    assert ambiente.uso(USER_A) == 5
    assert ambiente.uso("geral") == 0


@pytest.mark.parametrize("formato", ["pdf", "csv"])
def test_geral_no_teto_da_429_antes_de_montar_o_anexo(ambiente, monkeypatch, formato):
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_GERAL", "1")
    _proibir_geracao_de_anexo(monkeypatch)
    ciclo_id = ambiente.viagem()
    _gravar_uso(ambiente, "geral", 1)

    resposta = _enviar(ambiente.como(USER_A), ciclo_id, formato=formato)

    assert resposta.status_code == 429
    assert resposta.json()["error"] == "global_email_limit"
    assert ambiente.ses.chamadas == 0
    assert ambiente.uso(USER_A) == 0
    assert ambiente.uso("geral") == 1


def test_envio_normal_continua_reservando_as_duas_vagas(ambiente, monkeypatch):
    from services import export_service

    monkeypatch.setattr(export_service, "gerar_csv", lambda ciclo, **kwargs: b"csv")
    ciclo_id = ambiente.viagem()

    resposta = _enviar(ambiente.como(USER_A), ciclo_id, formato="csv")

    assert resposta.status_code == 204, resposta.text
    assert ambiente.ses.chamadas == 1
    assert ambiente.uso(USER_A) == 1
    assert ambiente.uso("geral") == 1


def test_teto_zero_ignora_contador_antigo_e_nao_reserva(ambiente, monkeypatch):
    from services import export_service

    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_DIARIO", "0")
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_GERAL", "0")
    monkeypatch.setattr(export_service, "gerar_csv", lambda ciclo, **kwargs: b"csv")
    ciclo_id = ambiente.viagem()
    _gravar_uso(ambiente, USER_A, 99)
    _gravar_uso(ambiente, "geral", 99)

    resposta = _enviar(ambiente.como(USER_A), ciclo_id, formato="csv")

    assert resposta.status_code == 204, resposta.text
    assert ambiente.ses.chamadas == 1
    assert ambiente.uso(USER_A) == 99
    assert ambiente.uso("geral") == 99


def test_sexto_envio_do_dia_da_429_e_falha_do_ses_devolve_a_vaga(ambiente):
    ciclo_id = ambiente.viagem()
    client = ambiente.como(USER_A)

    # A falha do SES não gasta vaga: ainda cabem 5 envios depois dela.
    ambiente.ses.erros.append(
        ClientError({"Error": {"Code": "Throttling", "Message": "x"}}, "SendEmail")
    )
    falhou = _enviar(client, ciclo_id)
    assert falhou.status_code == 503
    assert ambiente.uso(USER_A) == 0
    assert ambiente.uso("geral") == 0

    for _ in range(5):
        assert _enviar(client, ciclo_id).status_code == 204

    resposta = _enviar(client, ciclo_id)
    assert resposta.status_code == 429
    assert resposta.json()["error"] == "daily_email_limit"
    assert len(ambiente.ses.envios) == 5
    assert ambiente.uso(USER_A) == 5
    assert ambiente.uso("geral") == 5


def test_teto_geral_da_429_sem_gastar_a_vaga_da_conta(ambiente, monkeypatch):
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_GERAL", "2")
    ciclo_a = ambiente.viagem(user_id=USER_A)
    ciclo_b = ambiente.viagem(user_id=USER_B)

    assert _enviar(ambiente.como(USER_A), ciclo_a).status_code == 204
    assert _enviar(ambiente.como(USER_A), ciclo_a).status_code == 204

    resposta = _enviar(ambiente.como(USER_B), ciclo_b)
    assert resposta.status_code == 429
    assert resposta.json()["error"] == "global_email_limit"
    assert len(ambiente.ses.envios) == 2
    assert ambiente.uso("geral") == 2
    # O rollback desfez também a reserva da conta B.
    assert ambiente.uso(USER_B) == 0


def test_teto_zero_desliga_a_contagem(ambiente, monkeypatch):
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_DIARIO", "0")
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_GERAL", "0")
    ciclo_id = ambiente.viagem()
    client = ambiente.como(USER_A)
    for _ in range(12):
        assert _enviar(client, ciclo_id).status_code == 204
    assert ambiente.uso(USER_A) == 0
    assert ambiente.uso("geral") == 0


def test_excluir_a_conta_apaga_o_contador_dela(ambiente):
    from repositories import auth_repository

    ciclo_id = ambiente.viagem()
    assert _enviar(ambiente.como(USER_A), ciclo_id).status_code == 204
    assert ambiente.uso(USER_A) == 1

    auth_repository.excluir_usuario_por_id(ambiente.session, USER_A)
    ambiente.session.commit()
    assert ambiente.uso(USER_A) == 0
    assert ambiente.uso("geral") == 1


# ---------------------------------------------------------------------------
# Falhas: SES, tamanho e chave desligada
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "erro",
    [
        ClientError(
            {"Error": {"Code": "MessageRejected", "Message": f"rejeitado {DESTINO}"}},
            "SendEmail",
        ),
        TimeoutError(f"sem resposta para {DESTINO}"),
    ],
)
def test_ses_com_erro_da_503_e_devolve_a_vaga(ambiente, erro):
    ciclo_id = ambiente.viagem()
    ambiente.ses.erros.append(erro)
    resposta = _enviar(ambiente.como(USER_A), ciclo_id)
    assert resposta.status_code == 503
    assert resposta.json()["error"] == "email_send_failed"
    assert ambiente.ses.chamadas == 1
    assert ambiente.uso(USER_A) == 0
    assert ambiente.uso("geral") == 0


def test_anexo_acima_de_10_mb_da_413_sem_chamar_o_ses(ambiente, monkeypatch):
    from services import email_service, export_service

    assert email_service.RELATORIO_MAX_BYTES == 10 * 1024 * 1024
    monkeypatch.setattr(
        export_service,
        "gerar_csv",
        lambda ciclo, **kwargs: b"x" * (10 * 1024 * 1024 + 1),
    )
    ciclo_id = ambiente.viagem()
    resposta = _enviar(ambiente.como(USER_A), ciclo_id, formato="csv")
    assert resposta.status_code == 413
    assert resposta.json()["error"] == "anexo_grande_demais"
    assert ambiente.ses.chamadas == 0
    assert ambiente.uso(USER_A) == 0
    assert ambiente.uso("geral") == 0


def test_anexo_de_exatamente_10_mb_passa(ambiente, monkeypatch):
    from services import export_service

    monkeypatch.setattr(
        export_service, "gerar_csv", lambda ciclo, **kwargs: b"x" * (10 * 1024 * 1024)
    )
    ciclo_id = ambiente.viagem()
    assert _enviar(ambiente.como(USER_A), ciclo_id, formato="csv").status_code == 204


@pytest.mark.parametrize(
    "variaveis",
    [
        {"EMAIL_RELATORIO_ENABLED": None},
        {"EMAIL_RELATORIO_ENABLED": "false"},
        {"EMAIL_RELATORIO_ENABLED": "on"},
        {"EMAIL_REMETENTE": None},
    ],
)
def test_chave_desligada_da_503_e_aparece_em_features(ambiente, monkeypatch, variaveis):
    for nome, valor in variaveis.items():
        if valor is None:
            monkeypatch.delenv(nome, raising=False)
        else:
            monkeypatch.setenv(nome, valor)
    ciclo_id = ambiente.viagem()
    client = ambiente.como(USER_A)

    resposta = _enviar(client, ciclo_id)
    assert resposta.status_code == 503
    assert resposta.json()["error"] == "email_unavailable"
    assert ambiente.ses.chamadas == 0
    assert ambiente.uso(USER_A) == 0
    assert client.get("/api/features").json()["email_relatorio"] is False


def test_chave_ligada_aparece_em_features(ambiente):
    resposta = ambiente.como(USER_A).get("/api/features")
    assert resposta.json()["email_relatorio"] is True


# ---------------------------------------------------------------------------
# Log
# ---------------------------------------------------------------------------


def test_nenhuma_linha_de_log_tem_o_destinatario(ambiente, caplog):
    ciclo_id = ambiente.viagem(titulo="Titulo secreto")
    client = ambiente.como(USER_A)

    with caplog.at_level(logging.DEBUG):
        assert _enviar(client, ciclo_id).status_code == 204
        ambiente.ses.erros.append(
            ClientError(
                {"Error": {"Code": "MessageRejected", "Message": f"x {DESTINO}"}},
                "SendEmail",
            )
        )
        assert _enviar(client, ciclo_id).status_code == 503
        ambiente.ses.erros.append(RuntimeError(f"caiu {DESTINO}"))
        assert _enviar(client, ciclo_id).status_code == 503
        assert _enviar(client, ciclo_id, email_destino=f"{DESTINO},x@y.com").status_code == 422
        assert _enviar(ambiente.como(USER_B), ciclo_id).status_code == 404

    assert caplog.records, "o teste precisa ver algum log"
    assert any("Relatorio enviado por e-mail" in r.getMessage() for r in caplog.records)
    assert any("MessageRejected" in r.getMessage() for r in caplog.records)
    for registro in caplog.records:
        texto = registro.getMessage() + " " + repr(registro.__dict__)
        assert DESTINO not in texto
        assert "empresa-exemplo" not in texto
        assert f"{USER_A}@example.com" not in texto
        assert "Titulo secreto" not in texto
