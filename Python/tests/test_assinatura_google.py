"""Assinatura do Google Play (App Android, fase 7; `docs/assinatura.md` §9).

Nenhum teste usa a rede: `google_play_service.obter_cliente_google` vira o
`FakeGoogle` (o que a `subscriptionsv2.get` devolveria) e
`google_play_service._claims_do_token` devolve as claims do token OIDC do
Pub/Sub sem conferir assinatura — a regra de emissor, `aud` e e-mail segue
rodando de verdade em `verificar_pubsub`.
"""

import base64
import importlib
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from services import apple_service, assinatura_service
from services import google_play_service as gp
from services.apple_service import Transacao
from services.google_play_service import CompraGoogle

USER_A = "user-a"
USER_B = "user-b"
MENSAL = "br.com.softspend.app.assinatura.mensal"
ANUAL = "br.com.softspend.app.assinatura.anual"
PACOTE = "br.com.softspend.app"
TOKEN_A = "tokA-" + "x" * 120
TOKEN_B = "tokB-" + "y" * 120
AUD = "https://softspend.com.br/api/webhooks/google"
EMAIL_PUBSUB = "pubsub-push@softspend.iam.gserviceaccount.com"
AGORA = datetime(2026, 12, 12, 12, 0, 0)

MSG_IPHONE = "Sua assinatura é do iPhone: gerencie por lá."
MSG_ANDROID = "Sua assinatura é do Android: gerencie por lá."


def _agora_real():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _compra(token=TOKEN_A, conta=None, **campos) -> CompraGoogle:
    base = dict(
        purchase_token=token,
        pacote=PACOTE,
        produto=MENSAL,
        estado=gp.ESTADO_ATIVA,
        expira_em=_agora_real() + timedelta(days=30),
        order_id="GPA.1234-5678-9012-34567",
        conta_externa=conta,
        renovacao_automatica=True,
        confirmacao_pendente=True,
    )
    base.update(campos)
    return CompraGoogle(**base)


# ------------------------------------------------------------------ fakes


class FakeGoogle:
    def __init__(self):
        self.compras: dict[str, CompraGoogle] = {}
        self.fora_do_ar = False
        self.consultas: list[str] = []
        self.confirmadas: list[str] = []
        self.claims: dict[str, dict] = {}

    def cliente(self):
        gp.exigir_configuracao()
        return self

    def obter(self, purchase_token):
        self.consultas.append(purchase_token)
        if self.fora_do_ar:
            raise gp.GoogleIndisponivel("fora do ar")
        return self.compras.get(purchase_token)

    def confirmar(self, produto, purchase_token):
        self.confirmadas.append(purchase_token)

    def claims_do_token(self, token):
        if token not in self.claims:
            raise gp.TokenPubSubInvalido("assinatura")
        return self.claims[token]


class _Ambiente:
    def __init__(self, app, session, fake):
        self.app, self.session, self.fake = app, session, fake

    def como(self, user_id: str) -> TestClient:
        from dependencies import get_current_user_id

        self.app.dependency_overrides[get_current_user_id] = lambda: user_id
        return TestClient(self.app)

    def token(self, user_id: str) -> str:
        return self.como(user_id).get("/api/assinatura").json()["app_account_token"]

    def linha(self, user_id: str):
        import models

        self.session.expire_all()
        return self.session.query(models.Assinatura).filter_by(user_id=user_id).first()

    def notificacoes(self):
        import models

        self.session.expire_all()
        return self.session.query(models.GoogleNotificacao).all()

    def comprar(self, user_id=USER_A, token=TOKEN_A, produto=MENSAL, **campos):
        conta = campos.pop("conta", None) or self.token(user_id)
        self.fake.compras[token] = _compra(token=token, conta=conta, produto=produto, **campos)
        return self.como(user_id).post(
            "/api/assinatura/google", json={"purchase_token": token, "produto": produto}
        )

    def webhook(self, corpo, bearer="ok"):
        cabecalhos = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        return TestClient(self.app).post("/api/webhooks/google", json=corpo, headers=cabecalhos)


def _mensagem(message_id="m-1", token=TOKEN_A, tipo=2, pacote=PACOTE, dados=None):
    if dados is None:
        dados = {
            "version": "1.0",
            "packageName": pacote,
            "eventTimeMillis": "1765540800000",
            "subscriptionNotification": {
                "version": "1.0",
                "notificationType": tipo,
                "purchaseToken": token,
            },
        }
    return {
        "message": {
            "data": base64.b64encode(json.dumps(dados).encode()).decode(),
            "messageId": message_id,
            "publishTime": "2026-12-12T12:00:00Z",
        },
        "subscription": "projects/softspend/subscriptions/play-push",
    }


@pytest.fixture
def ambiente(monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module
    import models

    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv("REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!")
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    monkeypatch.delenv("ACESSO_LIBERADO_USUARIOS", raising=False)
    monkeypatch.delenv("GOOGLE_PLAY_PACOTE", raising=False)
    credenciais = tmp_path / "conta-servico.json"
    credenciais.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_PLAY_CREDENCIAIS", str(credenciais))
    monkeypatch.setenv("GOOGLE_PUBSUB_AUDIENCE", AUD)
    monkeypatch.setenv("GOOGLE_PUBSUB_EMAIL", EMAIL_PUBSUB)
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    fake = FakeGoogle()
    fake.claims["ok"] = {
        "iss": "https://accounts.google.com",
        "aud": AUD,
        "email": EMAIL_PUBSUB,
        "email_verified": True,
        "exp": 4_000_000_000,
        "iat": 1_700_000_000,
    }
    monkeypatch.setattr(gp, "obter_cliente_google", fake.cliente)
    monkeypatch.setattr(gp, "_claims_do_token", fake.claims_do_token)

    engine = create_engine(f"sqlite:///{tmp_path}/google.db")
    Base.metadata.create_all(engine)
    session = Session(engine)
    session.add_all(
        [
            models.User(id=USER_A, nome="A", username="a", email="a@e.com", senha_hash="h"),
            models.User(id=USER_B, nome="B", username="b", email="b@e.com", senha_hash="h"),
        ]
    )
    session.commit()

    def override_db():
        yield session
        session.commit()

    app.dependency_overrides[get_db] = override_db
    try:
        yield _Ambiente(app, session, fake)
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


# ================================================= 1. compra pela rota


def test_compra_valida_libera_o_acesso(ambiente, monkeypatch):
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    antes = ambiente.como(USER_A).get("/api/assinatura").json()
    assert antes["tem_acesso"] is False
    assert antes["loja"] is None

    resposta = ambiente.comprar()
    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert corpo["status"] == "active"
    assert corpo["tem_acesso"] is True
    assert corpo["loja"] == "google"
    assert corpo["produto"] == MENSAL
    assert corpo["expira_em"] is not None

    linha = ambiente.linha(USER_A)
    assert linha.google_purchase_token == TOKEN_A
    assert linha.google_order_id == "GPA.1234-5678-9012-34567"
    assert linha.google_status == "active"
    assert linha.status == "none"  # a parte da Apple não muda
    assert assinatura_service.tem_acesso(ambiente.session, USER_A) is True
    # Compra nova é confirmada (acknowledge) uma vez.
    assert ambiente.fake.confirmadas == [TOKEN_A]


def test_compra_ja_confirmada_nao_chama_acknowledge(ambiente):
    resposta = ambiente.comprar(confirmacao_pendente=False)
    assert resposta.status_code == 200
    assert ambiente.fake.confirmadas == []


def test_reenviar_a_mesma_compra_nao_duplica(ambiente):
    primeira = ambiente.comprar()
    segunda = ambiente.como(USER_A).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert segunda.status_code == 200
    assert primeira.json() == segunda.json()


def test_conta_externa_de_outro_usuario_403_sem_gravar(ambiente):
    token_b = ambiente.token(USER_B)
    ambiente.token(USER_A)
    resposta = ambiente.comprar(USER_A, conta=token_b)
    assert resposta.status_code == 403
    assert resposta.json()["error"] == "Esta compra foi feita em outra conta do SoftSpend."
    linha = ambiente.linha(USER_A)
    assert linha.google_purchase_token is None
    assert linha.google_status == "none"
    assert ambiente.fake.confirmadas == []


def test_compra_sem_conta_externa_403(ambiente):
    ambiente.token(USER_A)
    ambiente.fake.compras[TOKEN_A] = _compra(conta=None)
    resposta = ambiente.como(USER_A).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert resposta.status_code == 403
    assert ambiente.linha(USER_A).google_purchase_token is None


def test_usuario_sem_linha_403_sem_criar(ambiente):
    ambiente.fake.compras[TOKEN_A] = _compra(conta=ambiente.token(USER_B))
    resposta = ambiente.como(USER_A).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert resposta.status_code == 403
    assert ambiente.linha(USER_A) is None


def _apagar_conta(amb, user_id):
    resposta = amb.como(user_id).delete("/auth/conta")
    assert resposta.status_code == 204, resposta.text
    assert amb.linha(user_id) is None


def test_conta_apagada_restaura_na_conta_nova(ambiente, monkeypatch, caplog):
    """§9.3.1: A compra, apaga a conta; B manda a mesma compra (com o
    `obfuscatedExternalAccountId` de A) e ganha o acesso. O aviso seguinte
    da compra atualiza a linha de B."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    token_a = ambiente.token(USER_A)
    assert ambiente.comprar(USER_A).status_code == 200
    _apagar_conta(ambiente, USER_A)

    resposta = ambiente.como(USER_B).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert (corpo["status"], corpo["tem_acesso"], corpo["loja"]) == ("active", True, "google")
    linha_b = ambiente.linha(USER_B)
    assert linha_b.google_purchase_token == TOKEN_A
    assert linha_b.app_account_token.lower() != token_a.lower()

    # Reenviar pela conta B continua passando.
    de_novo = ambiente.como(USER_B).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert de_novo.status_code == 200, de_novo.text

    # O aviso seguinte (renovação) atualiza a linha de B.
    novo_vencimento = _agora_real() + timedelta(days=60)
    ambiente.fake.compras[TOKEN_A].expira_em = novo_vencimento
    assert ambiente.webhook(_mensagem("m-b", tipo=2)).status_code == 200
    linha_b = ambiente.linha(USER_B)
    assert abs(linha_b.google_expira_em - novo_vencimento) < timedelta(seconds=1)

    textos = _textos_de_log(caplog)
    assert any("Compra do Google com token de conta apagada" in t for t in textos)
    assert not [t for t in textos if token_a.lower() in t.lower() or TOKEN_A in t]


def test_conta_apagada_conta_nova_sem_linha_cria_a_linha(ambiente):
    """B nunca chamou o GET: a linha é criada ao aceitar a compra."""
    assert ambiente.comprar(USER_A).status_code == 200
    _apagar_conta(ambiente, USER_A)
    resposta = ambiente.como(USER_B).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert resposta.status_code == 200, resposta.text
    assert ambiente.linha(USER_B).google_purchase_token == TOKEN_A


def test_token_de_conta_que_existe_continua_403(ambiente):
    """Mesmo cenário, mas A não foi apagada e a compra ainda não está ligada:
    B recebe 403 e nada muda."""
    ambiente.token(USER_B)
    ambiente.fake.compras[TOKEN_A] = _compra(conta=ambiente.token(USER_A))
    resposta = ambiente.como(USER_B).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert resposta.status_code == 403
    assert ambiente.linha(USER_B).google_purchase_token is None
    assert ambiente.linha(USER_A).google_purchase_token is None
    assert ambiente.fake.confirmadas == []


def test_token_ja_de_outro_usuario_409(ambiente):
    assert ambiente.comprar(USER_A).status_code == 200
    resposta = ambiente.comprar(USER_B, token=TOKEN_A)
    assert resposta.status_code == 409
    assert resposta.json()["error"] == "Esta assinatura pertence a outra conta do SoftSpend."
    assert ambiente.linha(USER_B).google_purchase_token is None
    assert ambiente.linha(USER_A).google_purchase_token == TOKEN_A


@pytest.mark.parametrize(
    "campos",
    [
        {"produto": "outro.produto"},
    ],
)
def test_produto_desconhecido_400(ambiente, campos):
    ambiente.token(USER_A)
    resposta = ambiente.como(USER_A).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, **campos}
    )
    assert resposta.status_code == 400
    assert ambiente.fake.consultas == []


def test_produto_diferente_do_pedido_400(ambiente):
    ambiente.fake.compras[TOKEN_A] = _compra(conta=ambiente.token(USER_A), produto=ANUAL)
    resposta = ambiente.como(USER_A).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert resposta.status_code == 400
    assert ambiente.linha(USER_A).google_purchase_token is None


def test_compra_que_o_google_nao_conhece_400(ambiente):
    ambiente.token(USER_A)
    resposta = ambiente.como(USER_A).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert resposta.status_code == 400


def test_google_fora_do_ar_503_sem_gravar(ambiente):
    ambiente.fake.fora_do_ar = True
    resposta = ambiente.comprar()
    assert resposta.status_code == 503
    assert ambiente.linha(USER_A).google_purchase_token is None


def test_compra_exige_login(ambiente):
    ambiente.app.dependency_overrides.pop(
        __import__("dependencies").get_current_user_id, None
    )
    resposta = TestClient(ambiente.app).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert resposta.status_code == 401


# ====================================== 2. uma loja por vez e a melhor vale


def _apple_ativa(ambiente, user_id=USER_A, expira_em=None, status="active"):
    ambiente.token(user_id)
    linha = ambiente.linha(user_id)
    linha.original_transaction_id = f"otid-{user_id}"
    linha.produto = MENSAL
    linha.status = status
    linha.expira_em = expira_em or (_agora_real() + timedelta(days=10))
    linha.loja = "apple"
    ambiente.session.commit()


def test_apple_ativa_recusa_compra_do_google_409(ambiente):
    _apple_ativa(ambiente)
    resposta = ambiente.comprar()
    assert resposta.status_code == 409
    assert resposta.json()["error"] == MSG_IPHONE
    assert ambiente.linha(USER_A).google_purchase_token is None
    assert ambiente.fake.consultas == []  # nem chega a consultar o Google


def test_google_ativo_recusa_compra_nova_da_apple_409(ambiente, monkeypatch):
    assert ambiente.comprar().status_code == 200
    token = ambiente.token(USER_A)
    transacao = Transacao(
        original_transaction_id="otid-nova",
        transaction_id="t-1",
        bundle_id="br.com.softspend.app",
        produto=MENSAL,
        tipo=apple_service.TIPO_ASSINATURA,
        app_account_token=token,
        expira_em=_agora_real() + timedelta(days=30),
        ambiente="Production",
    )
    monkeypatch.setattr(
        apple_service, "verificar_transacao", lambda jws: (transacao, "Production")
    )

    def nao_chamar(_ambiente):
        raise AssertionError("não deveria consultar a Apple")

    monkeypatch.setattr(apple_service, "obter_cliente_apple", nao_chamar)
    resposta = ambiente.como(USER_A).post("/api/assinatura/transacoes", json={"jws": "jws"})
    assert resposta.status_code == 409
    assert resposta.json()["error"] == MSG_ANDROID
    assert ambiente.linha(USER_A).original_transaction_id is None


def test_apple_expirada_e_google_ativo_da_acesso(ambiente, monkeypatch):
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    _apple_ativa(ambiente, expira_em=_agora_real() - timedelta(days=3))
    assert ambiente.como(USER_A).get("/api/assinatura").json()["tem_acesso"] is False

    resposta = ambiente.comprar()
    assert resposta.status_code == 200
    corpo = resposta.json()
    assert corpo["tem_acesso"] is True
    assert corpo["loja"] == "google"
    assert corpo["status"] == "active"
    assert assinatura_service.tem_acesso(ambiente.session, USER_A) is True


def test_get_de_quem_so_tem_apple_diz_loja_apple(ambiente):
    _apple_ativa(ambiente)
    corpo = ambiente.como(USER_A).get("/api/assinatura").json()
    assert corpo["loja"] == "apple"
    assert corpo["status"] == "active"
    assert corpo["produto"] == MENSAL
    assert set(corpo) == {
        "status", "tem_acesso", "expira_em", "produto", "app_account_token", "loja"
    }


def test_liberado_por_id_continua_valendo(ambiente, monkeypatch):
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    monkeypatch.setenv("ACESSO_LIBERADO_USUARIOS", USER_A)
    corpo = ambiente.como(USER_A).get("/api/assinatura").json()
    assert corpo["tem_acesso"] is True
    assert corpo["status"] == "none"
    assert corpo["loja"] is None


def _linha(**campos):
    from types import SimpleNamespace

    base = dict(
        status="none", expira_em=None, carencia_ate=None, loja="apple",
        google_status="none", google_expira_em=None,
    )
    base.update(campos)
    return SimpleNamespace(**base)


FUTURO = AGORA + timedelta(days=5)
PASSADO = AGORA - timedelta(days=5)


@pytest.mark.parametrize(
    "campos, esperado",
    [
        ({}, ("none", False, None)),
        ({"status": "active", "expira_em": FUTURO}, ("active", True, "apple")),
        ({"status": "active", "expira_em": PASSADO}, ("expired", False, "apple")),
        (
            {"status": "expired", "google_status": "active", "google_expira_em": FUTURO},
            ("active", True, "google"),
        ),
        (
            {"loja": "google", "status": "active", "expira_em": FUTURO,
             "google_status": "expired"},
            ("active", True, "apple"),
        ),
        (
            {"loja": "google", "google_status": "grace", "google_expira_em": FUTURO},
            ("grace", True, "google"),
        ),
        (
            {"loja": "google", "google_status": "billing_retry", "google_expira_em": FUTURO},
            ("billing_retry", False, "google"),
        ),
        (
            {"loja": "google", "google_status": "trial", "google_expira_em": FUTURO},
            ("trial", True, "google"),
        ),
        (
            {"loja": "google", "google_status": "revoked", "google_expira_em": FUTURO},
            ("revoked", False, "google"),
        ),
    ],
)
def test_calcular_melhor(campos, esperado):
    assert assinatura_service.calcular_melhor(_linha(**campos), AGORA) == esperado


def test_calcular_melhor_so_apple_e_o_calcular_acesso_de_antes():
    for status in assinatura_service.ESTADOS:
        for expira in (None, PASSADO, FUTURO):
            linha = _linha(status=status, expira_em=expira, google_status="none")
            antes = assinatura_service.calcular_acesso(linha, AGORA)
            depois = assinatura_service.calcular_melhor(linha, AGORA)
            assert depois[:2] == antes


# ================================================ 3. subscriptionState


@pytest.mark.parametrize(
    "estado, campos, revogada, esperado",
    [
        (gp.ESTADO_ATIVA, {}, False, "active"),
        (gp.ESTADO_ATIVA, {"fase_gratis": True}, False, "trial"),
        (gp.ESTADO_CANCELADA, {"expira_em": FUTURO}, False, "active"),
        (gp.ESTADO_CANCELADA, {"expira_em": PASSADO}, False, "expired"),
        (gp.ESTADO_CARENCIA, {}, False, "grace"),
        (gp.ESTADO_SUSPENSA, {}, False, "billing_retry"),
        (gp.ESTADO_PAUSADA, {}, False, "expired"),
        (gp.ESTADO_EXPIRADA, {}, False, "expired"),
        (gp.ESTADO_EXPIRADA, {}, True, "revoked"),
        (gp.ESTADO_PENDENTE_CANCELADA, {}, False, "expired"),
        (gp.ESTADO_PENDENTE, {}, False, "none"),
        ("SUBSCRIPTION_STATE_NOVO", {"expira_em": FUTURO}, False, "active"),
        ("SUBSCRIPTION_STATE_NOVO", {"expira_em": PASSADO}, False, "expired"),
        (gp.ESTADO_ATIVA, {}, True, "active"),  # reativada depois do aviso
    ],
)
def test_subscription_state_vira_o_estado_certo(estado, campos, revogada, esperado):
    base = {"expira_em": FUTURO}
    base.update(campos)
    compra = _compra(estado=estado, **base)
    assert assinatura_service.traduzir_estado_google(compra, AGORA, revogada) == esperado


@pytest.mark.parametrize(
    "estado, acesso",
    [
        (gp.ESTADO_ATIVA, True),
        (gp.ESTADO_CARENCIA, True),
        (gp.ESTADO_SUSPENSA, False),
        (gp.ESTADO_PAUSADA, False),
        (gp.ESTADO_EXPIRADA, False),
    ],
)
def test_estado_gravado_da_o_acesso_certo(ambiente, monkeypatch, estado, acesso):
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    resposta = ambiente.comprar(estado=estado)
    assert resposta.status_code == 200
    assert resposta.json()["tem_acesso"] is acesso


def test_compra_da_resposta_le_os_campos():
    corpo = {
        "kind": "androidpublisher#subscriptionPurchaseV2",
        "subscriptionState": "SUBSCRIPTION_STATE_ACTIVE",
        "latestOrderId": "GPA.velho",
        "acknowledgementState": "ACKNOWLEDGEMENT_STATE_PENDING",
        "linkedPurchaseToken": "anterior",
        "externalAccountIdentifiers": {"obfuscatedExternalAccountId": "ABC-Def"},
        "testPurchase": {},
        "lineItems": [
            {
                "productId": MENSAL,
                "expiryTime": "2026-12-26T12:00:00.123456789Z",
                "autoRenewingPlan": {"autoRenewEnabled": True},
                "offerPhase": {"freeTrial": {}},
                "latestSuccessfulOrderId": "GPA.novo",
            }
        ],
    }
    compra = gp.compra_da_resposta("tok", corpo, PACOTE)
    assert compra.produto == MENSAL
    assert compra.estado == gp.ESTADO_ATIVA
    assert compra.expira_em == datetime(2026, 12, 26, 12, 0, 0, 123456)
    assert compra.order_id == "GPA.novo"
    assert compra.conta_externa == "abc-def"
    assert compra.renovacao_automatica is True
    assert compra.fase_gratis is True
    assert compra.confirmacao_pendente is True
    assert compra.token_anterior == "anterior"
    assert compra.teste is True


def test_fase_com_preco_zero_e_teste_gratis():
    item = {"offerPhaseDetails": {"basePrice": {"currencyCode": "BRL", "units": "0"}}}
    assert gp._fase_gratis(item) is True
    item = {"offerPhaseDetails": {"basePrice": {"currencyCode": "BRL", "units": "19", "nanos": 900000000}}}
    assert gp._fase_gratis(item) is False
    assert gp._fase_gratis({"offerPhase": {"basePrice": {}}}) is False


# ===================================================== 4. webhook (RTDN)


def test_webhook_sem_token_401(ambiente):
    resposta = ambiente.webhook(_mensagem(), bearer=None)
    assert resposta.status_code == 401
    assert ambiente.notificacoes() == []


def test_webhook_token_mal_assinado_401(ambiente):
    resposta = ambiente.webhook(_mensagem(), bearer="falsificado")
    assert resposta.status_code == 401
    assert ambiente.notificacoes() == []


def test_webhook_aud_errado_401(ambiente):
    ambiente.fake.claims["aud-errado"] = {**ambiente.fake.claims["ok"], "aud": "https://outro"}
    resposta = ambiente.webhook(_mensagem(), bearer="aud-errado")
    assert resposta.status_code == 401
    assert ambiente.notificacoes() == []


def test_webhook_emissor_errado_401(ambiente):
    ambiente.fake.claims["iss"] = {**ambiente.fake.claims["ok"], "iss": "https://evil.example"}
    assert ambiente.webhook(_mensagem(), bearer="iss").status_code == 401


def test_webhook_email_errado_403(ambiente):
    ambiente.fake.claims["outro"] = {
        **ambiente.fake.claims["ok"], "email": "outra@evil.iam.gserviceaccount.com"
    }
    resposta = ambiente.webhook(_mensagem(), bearer="outro")
    assert resposta.status_code == 403
    assert ambiente.notificacoes() == []


def test_webhook_email_nao_verificado_403(ambiente):
    ambiente.fake.claims["nv"] = {**ambiente.fake.claims["ok"], "email_verified": False}
    assert ambiente.webhook(_mensagem(), bearer="nv").status_code == 403


def test_webhook_corpo_acima_de_256kb_413_sem_verificar(ambiente, monkeypatch):
    verificacoes = []

    def claims_do_token(token):
        verificacoes.append(token)
        return ambiente.fake.claims["ok"]

    monkeypatch.setattr(gp, "_claims_do_token", claims_do_token)
    corpo = {
        "message": {
            "data": "x" * (300 * 1024),
            "messageId": "m-grande",
        },
        "subscription": "projects/softspend/subscriptions/play-push",
    }
    resposta = ambiente.webhook(corpo)
    assert resposta.status_code == 413
    assert verificacoes == []
    assert ambiente.notificacoes() == []


def test_webhook_reconcilia_buscando_de_novo_no_google(ambiente):
    assert ambiente.comprar().status_code == 200
    # Renovou: o Google diz que vence daqui a 60 dias. O corpo do aviso não
    # traz estado nenhum — só o token.
    novo_vencimento = _agora_real() + timedelta(days=60)
    ambiente.fake.compras[TOKEN_A].expira_em = novo_vencimento
    ambiente.fake.consultas.clear()

    resposta = ambiente.webhook(_mensagem(tipo=2))
    assert resposta.status_code == 200
    assert ambiente.fake.consultas == [TOKEN_A]
    linha = ambiente.linha(USER_A)
    assert abs(linha.google_expira_em - novo_vencimento) < timedelta(seconds=1)
    assert [n.tipo for n in ambiente.notificacoes()] == ["SUBSCRIPTION_RENEWED"]


def test_webhook_message_id_repetido_nao_processa_de_novo(ambiente):
    assert ambiente.comprar().status_code == 200
    ambiente.fake.consultas.clear()
    assert ambiente.webhook(_mensagem("m-rep")).status_code == 200
    assert ambiente.webhook(_mensagem("m-rep")).status_code == 200
    assert ambiente.fake.consultas == [TOKEN_A]
    assert len(ambiente.notificacoes()) == 1


def test_webhook_revogada_vira_revoked(ambiente, monkeypatch):
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    assert ambiente.comprar().status_code == 200
    ambiente.fake.compras[TOKEN_A].estado = gp.ESTADO_EXPIRADA
    assert ambiente.webhook(_mensagem("m-rev", tipo=12)).status_code == 200
    assert ambiente.linha(USER_A).google_status == "revoked"
    assert assinatura_service.tem_acesso(ambiente.session, USER_A) is False


def test_webhook_compra_anulada_vira_revoked(ambiente):
    assert ambiente.comprar().status_code == 200
    ambiente.fake.compras[TOKEN_A].estado = gp.ESTADO_EXPIRADA
    dados = {
        "packageName": PACOTE,
        "voidedPurchaseNotification": {"purchaseToken": TOKEN_A, "orderId": "GPA.1", "productType": 1},
    }
    assert ambiente.webhook(_mensagem("m-void", dados=dados)).status_code == 200
    assert ambiente.linha(USER_A).google_status == "revoked"


def test_webhook_google_fora_do_ar_503_e_message_id_nao_gravado(ambiente):
    assert ambiente.comprar().status_code == 200
    ambiente.fake.fora_do_ar = True
    assert ambiente.webhook(_mensagem("m-fora")).status_code == 503
    assert ambiente.notificacoes() == []
    ambiente.fake.fora_do_ar = False
    assert ambiente.webhook(_mensagem("m-fora")).status_code == 200
    assert [n.message_id for n in ambiente.notificacoes()] == ["m-fora"]


def test_webhook_troca_de_plano_pelo_linked_purchase_token(ambiente):
    assert ambiente.comprar().status_code == 200
    token = ambiente.token(USER_A)
    ambiente.fake.compras[TOKEN_B] = _compra(
        token=TOKEN_B, conta=token, produto=ANUAL, token_anterior=TOKEN_A
    )
    ambiente.fake.compras[TOKEN_A].estado = gp.ESTADO_EXPIRADA
    assert ambiente.webhook(_mensagem("m-up", token=TOKEN_B, tipo=4)).status_code == 200
    linha = ambiente.linha(USER_A)
    assert linha.google_purchase_token == TOKEN_B
    assert linha.google_produto == ANUAL
    assert TOKEN_B in ambiente.fake.confirmadas

    # O aviso atrasado da compra antiga (vencida) não desfaz a nova.
    assert ambiente.webhook(_mensagem("m-velho", token=TOKEN_A, tipo=13)).status_code == 200
    linha = ambiente.linha(USER_A)
    assert linha.google_purchase_token == TOKEN_B
    assert linha.google_status == "active"


def test_webhook_compra_desconhecida_200_e_registrada(ambiente):
    ambiente.fake.compras[TOKEN_A] = _compra(conta="ninguem")
    assert ambiente.webhook(_mensagem("m-x")).status_code == 200
    assert [n.message_id for n in ambiente.notificacoes()] == ["m-x"]


@pytest.mark.parametrize(
    "dados",
    [
        {"packageName": "com.outro.app", "subscriptionNotification": {"notificationType": 2, "purchaseToken": TOKEN_A}},
        {"packageName": PACOTE, "testNotification": {"version": "1.0"}},
    ],
)
def test_webhook_outro_pacote_ou_teste_so_registra(ambiente, dados):
    assert ambiente.webhook(_mensagem("m-t", dados=dados)).status_code == 200
    assert ambiente.fake.consultas == []
    assert len(ambiente.notificacoes()) == 1


def test_webhook_sem_message_id_400(ambiente):
    corpo = _mensagem()
    del corpo["message"]["messageId"]
    assert ambiente.webhook(corpo).status_code == 400


def test_webhook_com_apple_ativa_tambem_grava(ambiente):
    """Webhook nunca bloqueia: só a rota de compra recusa a outra loja."""
    _apple_ativa(ambiente)
    ambiente.fake.compras[TOKEN_A] = _compra(conta=ambiente.token(USER_A))
    assert ambiente.webhook(_mensagem("m-ap")).status_code == 200
    assert ambiente.linha(USER_A).google_purchase_token == TOKEN_A


# ============================================== 5. sem configuração: 503


def test_sem_credenciais_as_rotas_novas_dao_503(ambiente, monkeypatch):
    monkeypatch.delenv("GOOGLE_PLAY_CREDENCIAIS")
    ambiente.token(USER_A)
    resposta = ambiente.como(USER_A).post(
        "/api/assinatura/google", json={"purchase_token": TOKEN_A, "produto": MENSAL}
    )
    assert resposta.status_code == 503
    assert ambiente.webhook(_mensagem()).status_code == 503
    assert ambiente.notificacoes() == []
    assert ambiente.fake.consultas == []
    # GET e a Apple seguem iguais.
    corpo = ambiente.como(USER_A).get("/api/assinatura")
    assert corpo.status_code == 200
    assert corpo.json()["loja"] is None


def test_sem_audiencia_do_pubsub_webhook_503(ambiente, monkeypatch):
    monkeypatch.delenv("GOOGLE_PUBSUB_AUDIENCE")
    assert ambiente.webhook(_mensagem()).status_code == 503


def test_rotas_novas_registradas(ambiente):
    caminhos = {getattr(rota, "path", None) for rota in ambiente.app.routes}
    assert {"/api/assinatura/google", "/api/webhooks/google"} <= caminhos


# ======================================================= 6. nada em log


def _textos_de_log(caplog) -> list[str]:
    textos = []
    for registro in caplog.records:
        textos.append(registro.getMessage())
        textos.append(json.dumps(registro.__dict__, default=str))
    return textos


def test_log_nunca_tem_o_purchase_token_inteiro(ambiente, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    ambiente.comprar()
    ambiente.comprar(USER_B, token=TOKEN_A)  # 409
    ambiente.webhook(_mensagem("m-log"))
    ambiente.fake.compras[TOKEN_A].estado = "SUBSCRIPTION_STATE_NOVO"
    ambiente.webhook(_mensagem("m-log2"))

    def ack_falha(produto, token):
        raise gp.GoogleIndisponivel("HTTP 500")

    monkeypatch.setattr(ambiente.fake, "confirmar", ack_falha)
    ambiente.fake.compras[TOKEN_B] = _compra(token=TOKEN_B, conta=ambiente.token(USER_A))
    ambiente.webhook(_mensagem("m-log3", token=TOKEN_B))
    textos = _textos_de_log(caplog)
    assert textos, "esperava algum log"
    assert not [t for t in textos if TOKEN_A in t or TOKEN_B in t]


def _chave_rsa() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    chave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return chave.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def test_cliente_real_sem_rede_nao_loga_token_nem_credenciais(monkeypatch, tmp_path, caplog):
    """O `ClienteGoogle` de verdade, com o HTTP trocado: nada sensível em log."""
    caplog.set_level(logging.DEBUG)
    chave = _chave_rsa()
    credenciais = {
        "type": "service_account",
        "client_email": "play@softspend.iam.gserviceaccount.com",
        "private_key": chave,
        "private_key_id": "kid-secreto-123",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    caminho = tmp_path / "conta.json"
    caminho.write_text(json.dumps(credenciais), encoding="utf-8")
    monkeypatch.setenv("GOOGLE_PLAY_CREDENCIAIS", str(caminho))
    monkeypatch.setattr(gp.ClienteGoogle, "_cache", {})

    chamadas = []
    respostas = {
        "token": (200, json.dumps({"access_token": "ya29.SEGREDO", "expires_in": 3600}).encode()),
        "get": (500, b"erro"),
    }

    def http_falso(metodo, url, corpo, cabecalhos):
        chamadas.append((metodo, url))
        if url.endswith("/token"):
            return respostas["token"]
        if url.endswith(":acknowledge"):
            return (200, b"{}")
        return respostas["get"]

    monkeypatch.setattr(gp, "_http", http_falso)
    cliente = gp.obter_cliente_google()
    with pytest.raises(gp.GoogleIndisponivel):
        cliente.obter(TOKEN_A)

    respostas["get"] = (
        200,
        json.dumps(
            {
                "subscriptionState": "SUBSCRIPTION_STATE_ACTIVE",
                "externalAccountIdentifiers": {"obfuscatedExternalAccountId": "abc"},
                "lineItems": [{"productId": MENSAL, "expiryTime": "2027-01-01T00:00:00Z"}],
            }
        ).encode(),
    )
    compra = cliente.obter(TOKEN_A)
    assert compra.produto == MENSAL and compra.conta_externa == "abc"
    cliente.confirmar(MENSAL, TOKEN_A)
    assert any(url.endswith(":acknowledge") for _, url in chamadas)
    assert any("subscriptionsv2/tokens/" in url for _, url in chamadas)

    respostas["get"] = (404, b"{}")
    assert cliente.obter(TOKEN_A) is None

    textos = _textos_de_log(caplog)
    linha_da_chave = chave.splitlines()[1]
    for proibido in (TOKEN_A, linha_da_chave, "ya29.SEGREDO", "kid-secreto-123"):
        assert not [t for t in textos if proibido in t], proibido


def test_credenciais_quebradas_nao_vazam_no_erro(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    caminho = tmp_path / "conta.json"
    caminho.write_text('{"private_key": "SEGREDO-DA-CHAVE", ', encoding="utf-8")
    monkeypatch.setenv("GOOGLE_PLAY_CREDENCIAIS", str(caminho))
    with pytest.raises(gp.GoogleNaoConfigurado) as erro:
        gp.ClienteGoogle()
    assert "SEGREDO" not in str(erro.value)
    assert erro.value.__cause__ is None
    assert not [t for t in _textos_de_log(caplog) if "SEGREDO" in t]


def test_token_curto():
    assert gp.token_curto(TOKEN_A) == TOKEN_A[:8] + "…"
    assert gp.token_curto(None) == "-"


# ================================================ 8. conciliação diária
#
# `services/assinatura_job.executar_google` (`docs/assinatura.md` §9.6): rede
# de segurança para aviso do Pub/Sub perdido.


def _tok(nome: str) -> str:
    return f"tok-{nome}-" + "z" * 100


def _semear_google(session, linhas: dict) -> None:
    import models

    for nome, campos in linhas.items():
        campos = dict(campos)
        token = campos.pop("token", _tok(nome))
        session.add(models.User(
            id=f"g-{nome}", nome=nome, username=f"g-{nome}", email=f"g-{nome}@e.com", senha_hash="h",
        ))
        session.add(models.Assinatura(
            user_id=f"g-{nome}", loja="google", google_purchase_token=token,
            google_produto=MENSAL, **campos,
        ))
    session.commit()


def _executar_job(session, **kwargs):
    from services import assinatura_job

    kwargs.setdefault("pausa", 0)
    return assinatura_job.executar_google(session, **kwargs)


def test_job_google_renovacao_sem_aviso_devolve_o_acesso(ambiente, monkeypatch):
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    agora = _agora_real()
    _semear_google(ambiente.session, {
        "renovou": dict(google_status="active", google_expira_em=agora - timedelta(hours=2),
                        google_renovacao_automatica=True),
    })
    assert assinatura_service.tem_acesso(ambiente.session, "g-renovou") is False
    nova_data = agora + timedelta(days=30)
    ambiente.fake.compras[_tok("renovou")] = _compra(
        token=_tok("renovou"), expira_em=nova_data, confirmacao_pendente=False,
        order_id="GPA.1234-5678-9012-34567..0",
    )

    contagem = _executar_job(ambiente.session)

    assert contagem["reconciliadas"] == 1 and contagem["falhas"] == 0
    linha = ambiente.linha("g-renovou")
    assert linha.google_status == "active"
    assert linha.google_expira_em == nova_data
    assert linha.google_order_id == "GPA.1234-5678-9012-34567..0"
    assert assinatura_service.tem_acesso(ambiente.session, "g-renovou") is True


def test_job_google_cancelamento_sem_aviso_tira_a_renovacao(ambiente):
    agora = _agora_real()
    fim = agora + timedelta(days=10)
    _semear_google(ambiente.session, {
        "cancelou": dict(google_status="active", google_expira_em=fim, google_renovacao_automatica=True),
    })
    ambiente.fake.compras[_tok("cancelou")] = _compra(
        token=_tok("cancelou"), estado=gp.ESTADO_CANCELADA, expira_em=fim,
        renovacao_automatica=False, confirmacao_pendente=False,
    )

    _executar_job(ambiente.session)

    linha = ambiente.linha("g-cancelou")
    assert linha.google_renovacao_automatica is False
    # Ainda no período pago: segue com acesso até a data, e não depois dela.
    assert linha.google_status == "active"
    assert assinatura_service.calcular_melhor(linha, fim + timedelta(seconds=1))[1] is False


def test_job_google_so_consulta_as_linhas_certas(ambiente):
    agora = _agora_real()
    _semear_google(ambiente.session, {
        "ativa": dict(google_status="active", google_expira_em=agora + timedelta(days=5)),
        "carencia": dict(google_status="grace", google_expira_em=agora + timedelta(days=2)),
        "suspensa": dict(google_status="billing_retry", google_expira_em=agora - timedelta(days=20)),
        "expirou_3_dias": dict(google_status="expired", google_expira_em=agora - timedelta(days=3)),
        "expirou_30_dias": dict(google_status="expired", google_expira_em=agora - timedelta(days=30)),
        "revogada_recente": dict(google_status="revoked", google_expira_em=agora - timedelta(days=1)),
        "revogada_vigente": dict(google_status="revoked", google_expira_em=agora + timedelta(days=20)),
    })
    import models

    # Linha só da Apple (sem token do Google) também fica de fora.
    ambiente.session.add(models.Assinatura(user_id=USER_A, status="active"))
    ambiente.session.commit()
    for nome in ("ativa", "carencia", "suspensa", "expirou_3_dias", "expirou_30_dias",
                 "revogada_recente", "revogada_vigente"):
        # Se fosse consultada, a compra devolveria o acesso.
        ambiente.fake.compras[_tok(nome)] = _compra(token=_tok(nome), confirmacao_pendente=False)

    pausas = []
    contagem = _executar_job(ambiente.session, pausa=0.5, dormir=pausas.append)

    assert sorted(ambiente.fake.consultas) == sorted(
        _tok(n) for n in ("ativa", "carencia", "suspensa", "expirou_3_dias")
    )
    assert contagem["total"] == 4 and contagem["reconciliadas"] == 4
    assert pausas == [0.5, 0.5, 0.5]
    assert ambiente.linha("g-expirou_30_dias").google_status == "expired"
    assert ambiente.linha("g-revogada_recente").google_status == "revoked"
    assert ambiente.linha("g-revogada_vigente").google_status == "revoked"
    assert ambiente.linha(USER_A).google_status == "none"


def test_job_google_falha_de_uma_linha_nao_para_a_seguinte(ambiente, monkeypatch):
    agora = _agora_real()
    expirada = agora - timedelta(hours=1)
    _semear_google(ambiente.session, {
        "a_falha": dict(google_status="active", google_expira_em=expirada),
        "b_ok": dict(google_status="active", google_expira_em=expirada),
        "c_some": dict(google_status="active", google_expira_em=expirada),
    })
    for nome in ("a_falha", "b_ok"):
        ambiente.fake.compras[_tok(nome)] = _compra(token=_tok(nome), confirmacao_pendente=False)
    # "c_some": o Google não acha a compra (`obter` devolve None).
    obter = ambiente.fake.obter

    def obter_com_falha(token):
        if token == _tok("a_falha"):
            obter(token)
            raise gp.GoogleIndisponivel("HTTP 500")
        return obter(token)

    monkeypatch.setattr(ambiente.fake, "obter", obter_com_falha)

    contagem = _executar_job(ambiente.session)

    assert contagem == {
        "total": 3, "reconciliadas": 1, "sem_estado": 1, "falhas": 1,
        "confirmadas": 0, "confirmacoes_falhas": 0,
    }
    assert ambiente.linha("g-a_falha").google_expira_em == expirada  # intocada
    assert ambiente.linha("g-b_ok").google_expira_em > agora
    sem_estado = ambiente.linha("g-c_some")
    assert sem_estado.google_status == "active"  # sem estado não muda a linha
    assert sem_estado.google_expira_em == expirada
    assert sem_estado.google_atualizado_em is None


def test_job_google_confirma_compra_pendente(ambiente, monkeypatch):
    agora = _agora_real()
    _semear_google(ambiente.session, {
        "pendente": dict(google_status="active", google_expira_em=agora + timedelta(days=30)),
        "confirmada": dict(google_status="active", google_expira_em=agora + timedelta(days=30)),
        "sem_acesso": dict(google_status="active", google_expira_em=agora + timedelta(days=30)),
    })
    ambiente.fake.compras[_tok("pendente")] = _compra(token=_tok("pendente"), confirmacao_pendente=True)
    ambiente.fake.compras[_tok("confirmada")] = _compra(token=_tok("confirmada"), confirmacao_pendente=False)
    # Pagamento pendente (`none`): não se confirma compra sem acesso.
    ambiente.fake.compras[_tok("sem_acesso")] = _compra(
        token=_tok("sem_acesso"), estado=gp.ESTADO_PENDENTE, confirmacao_pendente=True,
    )

    contagem = _executar_job(ambiente.session)

    assert ambiente.fake.confirmadas == [_tok("pendente")]
    assert contagem["confirmadas"] == 1 and contagem["confirmacoes_falhas"] == 0


def test_job_google_acknowledge_que_falha_conta_e_nao_desfaz(ambiente, monkeypatch):
    agora = _agora_real()
    _semear_google(ambiente.session, {
        "pendente": dict(google_status="active", google_expira_em=agora - timedelta(hours=1)),
    })
    ambiente.fake.compras[_tok("pendente")] = _compra(token=_tok("pendente"), confirmacao_pendente=True)

    def ack_falha(produto, token):
        raise gp.GoogleIndisponivel("acknowledge HTTP 500")

    monkeypatch.setattr(ambiente.fake, "confirmar", ack_falha)

    contagem = _executar_job(ambiente.session)

    assert contagem["reconciliadas"] == 1 and contagem["confirmacoes_falhas"] == 1
    assert ambiente.linha("g-pendente").google_expira_em > agora  # gravado mesmo assim


def test_job_google_main_sai_com_1_se_uma_linha_falha(ambiente, monkeypatch):
    import database
    from services import assinatura_job

    monkeypatch.setattr(apple_service, "configurada", lambda: False)
    monkeypatch.setattr("logging_config.setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(database, "SessionLocal", lambda: ambiente.session)
    agora = _agora_real()
    _semear_google(ambiente.session, {
        "ativa": dict(google_status="active", google_expira_em=agora + timedelta(days=5)),
    })
    ambiente.fake.compras[_tok("ativa")] = _compra(token=_tok("ativa"), confirmacao_pendente=False)
    assert assinatura_job.main() == 0

    ambiente.fake.fora_do_ar = True
    assert assinatura_job.main() == 1


def test_job_google_log_sem_token_nem_id(ambiente, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    agora = _agora_real()
    _semear_google(ambiente.session, {
        "ok": dict(google_status="active", google_expira_em=agora - timedelta(hours=1)),
        "falha": dict(google_status="active", google_expira_em=agora - timedelta(hours=1)),
        "estranha": dict(google_status="active", google_expira_em=agora - timedelta(hours=1)),
        "some": dict(google_status="active", google_expira_em=agora - timedelta(hours=1)),
    })
    ambiente.fake.compras[_tok("ok")] = _compra(token=_tok("ok"), confirmacao_pendente=True)
    ambiente.fake.compras[_tok("estranha")] = _compra(
        token=_tok("estranha"), estado="SUBSCRIPTION_STATE_NOVO", confirmacao_pendente=True,
    )
    obter = ambiente.fake.obter

    def obter_com_falha(token):
        if token == _tok("falha"):
            raise gp.GoogleIndisponivel("HTTP 503")
        return obter(token)

    def ack_falha(produto, token):
        raise gp.GoogleIndisponivel("acknowledge HTTP 500")

    monkeypatch.setattr(ambiente.fake, "obter", obter_com_falha)
    monkeypatch.setattr(ambiente.fake, "confirmar", ack_falha)

    contagem = _executar_job(ambiente.session)
    assert contagem["falhas"] == 1 and contagem["confirmacoes_falhas"] == 2

    textos = _textos_de_log(caplog)
    assert any("Conciliação diária (Google)" in t for t in textos)
    proibidos = []
    for nome in ("ok", "falha", "estranha", "some"):
        proibidos += [_tok(nome), _tok(nome)[:8], f"g-{nome}"]
    assert not [t for t in textos for p in proibidos if p in t]


# ============================================================ 7. migration


_MIGRACOES = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _executar(engine, arquivo: str, funcao: str):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = importlib.util.spec_from_file_location(arquivo[:-3], _MIGRACOES / arquivo)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    with engine.connect() as conexao:
        contexto = MigrationContext.configure(conexao)
        with Operations.context(contexto):
            getattr(modulo, funcao)()
        conexao.commit()
    return modulo


def test_migration_sobe_e_desce(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/migr.db")
    with engine.begin() as conexao:
        conexao.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY)"))
        conexao.execute(text("INSERT INTO users (id) VALUES ('u1')"))
    _executar(engine, "a7c3e9f1b5d2_add_assinaturas.py", "upgrade")
    with engine.begin() as conexao:
        conexao.execute(
            text(
                "INSERT INTO assinaturas (user_id, app_account_token, status, atualizado_em) "
                "VALUES ('u1', 'tok-u1', 'active', '2026-12-01 00:00:00')"
            )
        )

    modulo = _executar(engine, "d3f7b1c5e9a2_assinatura_google.py", "upgrade")
    assert modulo.down_revision == "c1e5a7b3d9f2"
    inspetor = inspect(engine)
    colunas = {c["name"] for c in inspetor.get_columns("assinaturas")}
    assert {
        "loja", "google_purchase_token", "google_order_id", "google_produto",
        "google_status", "google_expira_em", "google_renovacao_automatica",
        "google_atualizado_em",
    } <= colunas
    unicos = {i["name"] for i in inspetor.get_indexes("assinaturas") if i.get("unique")}
    assert "uix_assinatura_google_purchase_token" in unicos
    assert "google_notificacoes" in inspetor.get_table_names()
    with engine.connect() as conexao:
        assert conexao.execute(
            text("SELECT loja, google_status, status FROM assinaturas")
        ).one() == ("apple", "none", "active")

    _executar(engine, "d3f7b1c5e9a2_assinatura_google.py", "downgrade")
    inspetor = inspect(engine)
    colunas = {c["name"] for c in inspetor.get_columns("assinaturas")}
    assert not {c for c in colunas if c == "loja" or c.startswith("google_")}
    assert "google_notificacoes" not in inspetor.get_table_names()
    with engine.connect() as conexao:
        assert conexao.execute(text("SELECT status FROM assinaturas")).scalar() == "active"
