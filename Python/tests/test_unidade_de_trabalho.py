"""Unidade de trabalho dos casos de uso e o serviço único de leitura por IA.

Diferente dos outros arquivos, aqui o `get_db` é o de verdade (só o
`database.SessionLocal` aponta para um SQLite em `tmp_path`) e o modo
estrito (`EXIGIR_UNIDADE_DE_TRABALHO`, ligado no `conftest`) está valendo:
uma rota que deixe escrita fora de unidade de trabalho falha o teste.

O Claude nunca é chamado: os leitores do `ocr_service` e do
`fatura_ia_service` são trocados por dublês ou pelo `ClienteClaudeFalso`.
"""

import importlib
import io
import logging
import sys

import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from claude_falso import ClienteClaudeFalso, erro_rede

USER_A = "user-a"
SENHA = "Senha123!"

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

# PNG mínimo: o `filetype` só olha os bytes iniciais.
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 32


def _pdf() -> bytes:
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer)
    c.drawString(72, 720, "FATURA")
    c.showPage()
    c.save()
    return buffer.getvalue()


class _Ambiente:
    def __init__(self, app, fabrica, monkeypatch):
        self.app = app
        self.fabrica = fabrica
        self.monkeypatch = monkeypatch

    def como(self, user_id: str) -> TestClient:
        from dependencies import get_current_user_id

        self.app.dependency_overrides[get_current_user_id] = lambda: user_id
        return TestClient(self.app, raise_server_exceptions=False)

    def anonimo(self) -> TestClient:
        from dependencies import get_current_user_id

        self.app.dependency_overrides.pop(get_current_user_id, None)
        return TestClient(self.app, raise_server_exceptions=False)

    def contar(self, modelo, **filtros) -> int:
        db = self.fabrica()
        try:
            return db.query(modelo).filter_by(**filtros).count()
        finally:
            db.close()


@pytest.fixture
def ambiente(monkeypatch, tmp_path):
    import database
    import limiter as limiter_module
    import models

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
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    engine = create_engine(f"sqlite:///{tmp_path}/uow.db")

    # Receita do SQLAlchemy para SAVEPOINT no pysqlite: sem ela o driver não
    # abre a transação antes do SAVEPOINT e o RELEASE confirma tudo (o
    # rollback depois não desfaz nada), coisa que o MySQL não faz.
    @event.listens_for(engine, "connect")
    def _sem_begin_implicito(dbapi_conn, _registro):
        dbapi_conn.isolation_level = None

    @event.listens_for(engine, "begin")
    def _begin_explicito(conn):
        conn.exec_driver_sql("BEGIN")

    database.Base.metadata.create_all(engine)
    fabrica = sessionmaker(bind=engine)
    # O `get_db` de verdade, com a sessão no SQLite do teste.
    monkeypatch.setattr(database, "SessionLocal", fabrica)
    monkeypatch.setattr(database, "EXIGIR_UNIDADE_DE_TRABALHO", True)

    db = fabrica()
    db.add(
        models.User(
            id=USER_A, nome="A", username="user_a", email="a@e.com", senha_hash="h"
        )
    )
    db.commit()
    db.close()

    # A cota fica na tabela `uso_ia` deste SQLite (banco novo a cada teste).
    global _FABRICA_COTA
    _FABRICA_COTA = fabrica
    try:
        yield _Ambiente(app, fabrica, monkeypatch)
    finally:
        _FABRICA_COTA = None
        app.dependency_overrides.clear()
        engine.dispose()


# ------------------------------------------------- unidade de trabalho


@pytest.fixture
def fabrica(tmp_path):
    import database
    import models  # noqa: F401  (registra as tabelas no `Base`)

    engine = create_engine(f"sqlite:///{tmp_path}/unidade.db")
    database.Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()


def _usuario(user_id: str):
    import models

    return models.User(
        id=user_id, nome=user_id, username=user_id, email=f"{user_id}@e.com",
        senha_hash="h",
    )


def test_unidade_confirma_ao_sair_e_desfaz_na_excecao(fabrica):
    import models
    from database import unidade_de_trabalho

    db = fabrica()
    with unidade_de_trabalho(db):
        db.add(_usuario("u1"))
    with pytest.raises(RuntimeError):
        with unidade_de_trabalho(db):
            db.add(_usuario("u2"))
            db.flush()
            raise RuntimeError("falhou no meio")
    db.close()

    conferir = fabrica()
    assert [u.id for u in conferir.query(models.User).all()] == ["u1"]
    conferir.close()


def test_servicos_aninhados_gravam_juntos_ou_nada(fabrica):
    """Dois serviços `@transacional` dentro de um caso de uso: o de dentro
    não confirma sozinho; a falha depois dele desfaz os dois."""
    import models
    from database import transacional, unidade_de_trabalho

    @transacional
    def criar(db, user_id):
        db.add(_usuario(user_id))
        db.flush()

    db = fabrica()
    with pytest.raises(RuntimeError):
        with unidade_de_trabalho(db):
            criar(db, "u1")
            # O primeiro serviço não confirmou: outra conexão não vê a linha.
            outra = fabrica()
            assert outra.query(models.User).count() == 0
            outra.close()
            criar(db, "u2")
            raise RuntimeError("terceiro passo falhou")
    db.close()

    conferir = fabrica()
    assert conferir.query(models.User).count() == 0
    conferir.close()


def test_get_db_recusa_escrita_fora_de_unidade_no_modo_estrito(fabrica, monkeypatch):
    import database
    import models

    monkeypatch.setattr(database, "SessionLocal", fabrica)
    monkeypatch.setattr(database, "EXIGIR_UNIDADE_DE_TRABALHO", True)

    gerador = database.get_db()
    db = next(gerador)
    db.add(_usuario("solto"))
    db.flush()
    with pytest.raises(database.EscritaForaDaUnidadeDeTrabalho):
        next(gerador)

    conferir = fabrica()
    assert conferir.query(models.User).count() == 0
    conferir.close()


def test_get_db_fora_do_modo_estrito_loga_e_grava(fabrica, monkeypatch, caplog):
    """Rede de segurança em produção: o dado do usuário não se perde, mas o
    defeito fica no log."""
    import database
    import models

    monkeypatch.setattr(database, "SessionLocal", fabrica)
    monkeypatch.setattr(database, "EXIGIR_UNIDADE_DE_TRABALHO", False)

    gerador = database.get_db()
    db = next(gerador)
    db.add(_usuario("solto"))
    with caplog.at_level(logging.ERROR, logger="database"):
        with pytest.raises(StopIteration):
            next(gerador)
    assert "fora de unidade de trabalho" in caplog.text

    conferir = fabrica()
    assert conferir.query(models.User).count() == 1
    conferir.close()


def test_get_db_sem_escrita_nao_reclama(fabrica, monkeypatch, caplog):
    import database
    import models

    monkeypatch.setattr(database, "SessionLocal", fabrica)
    monkeypatch.setattr(database, "EXIGIR_UNIDADE_DE_TRABALHO", True)

    gerador = database.get_db()
    db = next(gerador)
    db.query(models.User).all()
    with pytest.raises(StopIteration):
        next(gerador)


# ----------------------------------- rotas com o get_db de verdade (estrito)


def test_rotas_de_viagem_e_fatura_gravam_na_propria_unidade(ambiente):
    """Cada rota que grava passa pela unidade de trabalho do seu serviço; se
    alguma deixasse escrita solta, o `get_db` estrito respondia 500."""
    import models

    client = ambiente.como(USER_A)

    ciclo = client.post(
        "/ciclos",
        json={
            "client_id": "c1",
            "valor_total": "700.00",
            "periodo": "01/10/2026 a 07/10/2026",
            "diaria": "100.00",
            "titulo": "Viagem",
        },
    )
    assert ciclo.status_code == 200, ciclo.text
    ciclo_id = ciclo.json()["id"]
    assert ambiente.contar(models.Ciclo) == 1

    editado = client.put(
        f"/ciclos/{ciclo_id}",
        json={
            "client_id": "c1",
            "valor_total": "800.00",
            "periodo": "01/10/2026 a 07/10/2026",
            "diaria": "100.00",
            "titulo": "Viagem editada",
        },
    )
    assert editado.status_code == 200, editado.text

    dia = client.post(
        f"/ciclos/{ciclo_id}/dias",
        json={"client_id": "d1", "data": "2026-10-01T03:00:00Z"},
    )
    assert dia.status_code == 200, dia.text
    dia_id = dia.json()["id"]
    lote = client.post(
        f"/ciclos/{ciclo_id}/dias/lote",
        json=[{"client_id": "d2", "data": "2026-10-02T03:00:00Z"}],
    )
    assert lote.status_code == 200, lote.text
    assert ambiente.contar(models.Dia) == 2

    gasto = client.post(
        f"/dias/{dia_id}/gastos",
        json={
            "client_id": "g1",
            "titulo": "Mercado",
            "valor": "100.00",
            "categoria": "ALIMENTACAO",
        },
    )
    assert gasto.status_code == 200, gasto.text
    gasto_id = gasto.json()["id"]
    alterado = client.put(
        f"/gastos/{gasto_id}",
        json={"titulo": "Supermercado X", "valor": "100.00", "categoria": "ALIMENTACAO"},
    )
    assert alterado.status_code == 200, alterado.text

    lida = client.post(
        "/api/faturas/ler",
        files={"arquivo": ("fatura.ofx", _OFX.encode(), "application/ofx")},
    )
    assert lida.status_code == 200, lida.text
    fatura = client.post("/api/faturas", json=lida.json())
    assert fatura.status_code == 200, fatura.text
    fatura_id = fatura.json()["id"]
    assert ambiente.contar(models.CreditCardBill) == 1
    assert client.post(f"/api/faturas/{fatura_id}/conciliar").status_code == 200

    match = ambiente.contar(models.ExpenseTransactionMatch)
    if match:
        db = ambiente.fabrica()
        match_id = db.query(models.ExpenseTransactionMatch).one().id
        db.close()
        assert client.post(f"/api/faturas/matches/{match_id}/confirm").status_code == 200
        assert client.delete(f"/api/faturas/matches/{match_id}").status_code == 200
        assert ambiente.contar(models.ExpenseTransactionMatch) == 0
    assert client.post("/api/faturas/matches/999/confirm").status_code == 404

    assert client.delete(f"/api/faturas/{fatura_id}").status_code == 200
    assert ambiente.contar(models.CreditCardBill) == 0

    assert client.get("/api/assinatura").status_code == 200
    assert ambiente.contar(models.Assinatura, user_id=USER_A) == 1

    assert client.delete(f"/gastos/{gasto_id}").status_code == 204
    assert ambiente.contar(models.Gasto) == 0
    assert client.delete(f"/dias/{dia_id}").status_code == 204
    assert client.delete(f"/ciclos/{ciclo_id}").status_code == 204
    assert ambiente.contar(models.Ciclo) == 0
    assert ambiente.contar(models.Dia) == 0


def test_rotas_de_conta_gravam_na_propria_unidade(ambiente, monkeypatch):
    import models
    from services import email_service

    monkeypatch.setenv("REFRESH_REUSE_GRACE_SECONDS", "0")
    monkeypatch.setenv("EMAIL_REMETENTE", "SoftSpend <nao-responda@softspend.com.br>")
    enviados = []
    monkeypatch.setattr(
        email_service,
        "enviar_codigo_redefinicao",
        lambda para, nome, codigo, minutos: enviados.append(codigo),
    )
    client = ambiente.anonimo()

    cadastro = client.post(
        "/auth/register",
        json={"nome": "Joao", "username": "joao_uow", "email": "j@e.com", "senha": SENHA},
    )
    assert cadastro.status_code == 200, cadastro.text
    assert ambiente.contar(models.User, email="j@e.com") == 1

    login = client.post("/auth/login", json={"email": "j@e.com", "senha": SENHA})
    assert login.status_code == 200, login.text
    refresh = login.json()["refresh_token"]

    rotacao = client.post("/auth/refresh", json={"refresh_token": refresh})
    assert rotacao.status_code == 200, rotacao.text
    # Reuso do token rotacionado: 401, e a revogação de todas as sessões
    # fica gravada mesmo com a rota respondendo erro.
    assert client.post("/auth/refresh", json={"refresh_token": refresh}).status_code == 401
    user_id = cadastro.json()["id"]
    assert ambiente.contar(models.RefreshToken, user_id=user_id, revoked_at=None) == 0

    novo = client.post("/auth/login", json={"email": "j@e.com", "senha": SENHA}).json()
    assert client.post("/auth/logout", json={"refresh_token": novo["refresh_token"]}).status_code == 204

    assert client.post("/auth/senha/esqueci", json={"email": "j@e.com"}).status_code == 202
    assert len(enviados) == 1
    errado = "000000" if enviados[0] != "000000" else "111111"
    assert (
        client.post(
            "/auth/senha/redefinir",
            json={"email": "j@e.com", "codigo": errado, "nova_senha": "Nova#Senha9"},
        ).status_code
        == 400
    )
    # A tentativa errada ficou contada, mesmo com o caso de uso desfeito.
    db = ambiente.fabrica()
    assert db.query(models.CodigoRedefinicaoSenha).one().tentativas == 1
    db.close()
    assert (
        client.post(
            "/auth/senha/redefinir",
            json={"email": "j@e.com", "codigo": enviados[0], "nova_senha": "Nova#Senha9"},
        ).status_code
        == 204
    )

    entrada = client.post(
        "/auth/login", json={"email": "j@e.com", "senha": "Nova#Senha9"}
    ).json()
    apagar = client.delete(
        "/auth/conta", headers={"Authorization": f"Bearer {entrada['access_token']}"}
    )
    assert apagar.status_code == 204
    assert ambiente.contar(models.User, email="j@e.com") == 0


# ------------------------------------- caso de uso que falha no meio


def test_fatura_que_falha_na_conciliacao_nao_fica_gravada(ambiente, monkeypatch):
    """`POST /api/faturas` grava e concilia numa unidade só: com a
    conciliação quebrando depois da gravação, nada fica no banco."""
    import models
    from controllers import fatura_controller

    client = ambiente.como(USER_A)
    lida = client.post(
        "/api/faturas/ler",
        files={"arquivo": ("fatura.ofx", _OFX.encode(), "application/ofx")},
    ).json()

    def conciliacao_quebrada(db, user_id):
        raise RuntimeError("conciliação falhou")

    monkeypatch.setattr(
        fatura_controller.fatura_service.open_finance_reconciliation_service,
        "conciliar_usuario",
        conciliacao_quebrada,
    )
    assert client.post("/api/faturas", json=lida).status_code == 500

    assert ambiente.contar(models.CreditCardAccount) == 0
    assert ambiente.contar(models.CreditCardBill) == 0
    assert ambiente.contar(models.CreditCardTransaction) == 0


def test_cadastro_que_falha_ao_abrir_a_sessao_nao_deixa_conta(ambiente, monkeypatch):
    import models
    from controllers import auth_controller

    def sessao_quebrada(db, user_id):
        raise RuntimeError("falhou depois de gravar o usuário")

    monkeypatch.setattr(auth_controller.auth_service, "iniciar_sessao", sessao_quebrada)
    client = ambiente.anonimo()
    resposta = client.post(
        "/auth/register",
        json={"nome": "Joao", "username": "joao_meio", "email": "m@e.com", "senha": SENHA},
    )
    assert resposta.status_code == 500
    assert ambiente.contar(models.User, email="m@e.com") == 0


# ------------------------------------------------------- leitura por IA


def _comprovante(client):
    return client.post(
        "/gastos/extrair", files={"imagem": ("nota.png", _PNG, "image/png")}
    )


def _fatura_pdf(client):
    return client.post(
        "/api/faturas/ler",
        files={"arquivo": ("fatura.pdf", _pdf(), "application/pdf")},
    )


_FABRICA_COTA = None


def _usado(tipo: str) -> int:
    import models
    from services import limite_ia

    with _FABRICA_COTA() as db:
        uso = db.query(models.UsoIA).filter_by(
            usuario_id=USER_A, tipo=tipo, dia=limite_ia._hoje()
        ).one_or_none()
        return uso.n if uso is not None else 0


def _quebrar(monkeypatch, tipo: str, erro: Exception):
    from services import leitura_ia

    def leitor(_entrada):
        raise erro

    if tipo == leitura_ia.COMPROVANTE:
        monkeypatch.setattr(leitura_ia.ocr_service, "extrair_gasto_da_imagem", leitor)
    else:
        monkeypatch.setattr(leitura_ia.fatura_ia_service, "ler_fatura_pdf", leitor)


@pytest.mark.parametrize("tipo", ["comprovante", "fatura"])
@pytest.mark.parametrize(
    "erro",
    [
        pytest.param(lambda: RuntimeError("bug nosso antes da chamada"), id="generica"),
        pytest.param(lambda: MemoryError(), id="memoria"),
        pytest.param(lambda: KeyError("campo"), id="keyerror"),
    ],
)
def test_excecao_qualquer_sem_resposta_do_claude_devolve_a_vaga(
    ambiente, monkeypatch, tipo, erro
):
    """Antes, só `SemRespostaClaude`/`ErroFaturaSemResposta` devolviam a
    vaga: uma exceção genérica depois do `contar` a gastava sem leitura."""
    _quebrar(monkeypatch, tipo, erro())
    client = ambiente.como(USER_A)

    resposta = _comprovante(client) if tipo == "comprovante" else _fatura_pdf(client)

    assert resposta.status_code == 500
    assert _usado(tipo) == 0


@pytest.mark.parametrize("tipo", ["comprovante", "fatura"])
def test_claude_fora_do_ar_devolve_a_vaga_nas_duas_rotas(ambiente, monkeypatch, tipo):
    from services import leitura_ia

    falso = ClienteClaudeFalso(erro=erro_rede())
    modulo = leitura_ia.ocr_service if tipo == "comprovante" else leitura_ia.fatura_ia_service
    monkeypatch.setattr(modulo, "_client", falso)
    client = ambiente.como(USER_A)

    if tipo == "comprovante":
        # PNG de verdade: passa pelo pré-processamento e chega ao Claude.
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), "white").save(buffer, format="PNG")
        resposta = client.post(
            "/gastos/extrair",
            files={"imagem": ("nota.png", buffer.getvalue(), "image/png")},
        )
        assert resposta.status_code == 422
    else:
        assert _fatura_pdf(client).status_code == 503

    assert len(falso.chamadas) >= 1
    assert _usado(tipo) == 0


@pytest.mark.parametrize("tipo", ["comprovante", "fatura"])
def test_resposta_do_claude_gasta_a_vaga_mesmo_com_erro_depois(
    ambiente, monkeypatch, tipo
):
    """O Claude atendeu (resposta inútil, recusa): a vaga fica gasta, senão
    dava para contornar o teto diário."""
    from services import claude_client, leitura_ia

    def leitor(_entrada):
        claude_client._anotar_resposta()
        raise ValueError("Não foi possível ler")

    if tipo == "comprovante":
        monkeypatch.setattr(leitura_ia.ocr_service, "extrair_gasto_da_imagem", leitor)
    else:
        monkeypatch.setattr(leitura_ia.fatura_ia_service, "ler_fatura_pdf", leitor)

    db = ambiente.fabrica()
    try:
        with pytest.raises(ValueError):
            leitura_ia.ler(db, USER_A, tipo, b"entrada")
    finally:
        db.close()
    assert _usado(tipo) == 1


@pytest.mark.parametrize("tipo", ["comprovante", "fatura"])
def test_sem_assinatura_nao_reserva_a_vaga_nem_chama_o_claude(
    ambiente, monkeypatch, tipo
):
    from services import leitura_ia
    from services.assinatura_service import AssinaturaNecessaria

    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    monkeypatch.delenv("ACESSO_LIBERADO_USUARIOS", raising=False)
    chamadas = []

    def leitor(entrada):
        chamadas.append(entrada)
        return {}

    if tipo == "comprovante":
        monkeypatch.setattr(leitura_ia.ocr_service, "extrair_gasto_da_imagem", leitor)
    else:
        monkeypatch.setattr(leitura_ia.fatura_ia_service, "ler_fatura_pdf", leitor)

    db = ambiente.fabrica()
    try:
        with pytest.raises(AssinaturaNecessaria):
            leitura_ia.ler(db, USER_A, tipo, b"entrada")
    finally:
        db.close()
    assert chamadas == []
    assert _usado(tipo) == 0


def test_leitura_bem_sucedida_gasta_a_vaga(ambiente, monkeypatch):
    from services import leitura_ia

    monkeypatch.setattr(
        leitura_ia.ocr_service,
        "extrair_gasto_da_imagem",
        lambda _entrada: {"titulo": "Padaria", "valor": 10.0, "categoria": "ALIMENTACAO"},
    )
    client = ambiente.como(USER_A)
    assert _comprovante(client).status_code == 200
    assert _usado("comprovante") == 1
