"""Regra da assinatura (AS1, `docs/publicacao.md` §1.4).

`calcular_acesso` é o único caminho que decide o acesso: função pura, sem
banco e sem relógio, coberta por teste de tabela. A AS2 (JWS, webhook e App
Store Server API) só atualiza os campos da linha; quem decide é esta função.

`BILLING_ENFORCEMENT` é lido do ambiente do processo (padrão `off`): na EC2
o systemd só lê o `.env` ao iniciar, então mudar exige `sudo systemctl
restart softspend`. Com `off`, todo mundo tem acesso e nada bloqueia.

`ACESSO_LIBERADO_USUARIOS` (ids de `users.id` separados por vírgula, lida do
ambiente do processo como `BILLING_ENFORCEMENT`, padrão vazia) libera o
acesso de contas específicas — a conta
de demonstração da revisão da Apple (`scripts/criar_conta_demo.py`). O id
liberado não muda `calcular_acesso` nem grava nada na tabela `assinaturas`:
o `status` do `GET /api/assinatura` continua o real, só `tem_acesso` sobe.
"""

import logging
import os
from datetime import datetime, timezone

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models
from database import transacional, unidade_de_trabalho

logger = logging.getLogger(__name__)

NONE = "none"
TRIAL = "trial"
ACTIVE = "active"
GRACE = "grace"
BILLING_RETRY = "billing_retry"
EXPIRED = "expired"
REVOKED = "revoked"

ESTADOS = (NONE, TRIAL, ACTIVE, GRACE, BILLING_RETRY, EXPIRED, REVOKED)

ERRO_SEM_ASSINATURA = "subscription_required"


class AssinaturaNecessaria(Exception):
    """Vira `403 {"detail": "subscription_required"}` (handler em `middlewares`).

    Não é `HTTPException` de propósito: o handler genérico da API troca
    `detail` por `error`, e o app precisa de `detail` para reconhecer o caso.
    """


def _utc_naive(momento: datetime | None) -> datetime | None:
    """O banco guarda UTC sem fuso; uma data com fuso é convertida."""
    if momento is None or momento.tzinfo is None:
        return momento
    return momento.astimezone(timezone.utc).replace(tzinfo=None)


def calcular_acesso(assinatura, agora: datetime) -> tuple[str, bool]:
    """Devolve `(status, tem_acesso)` da assinatura no instante `agora`.

    - Sem linha, ou linha sem compra (`status` `none`): `none`, sem acesso.
    - `revoked` (reembolso ou família removida) e `expired` gravados pela
      Apple valem como estão, sem acesso.
    - Antes de `expira_em` (estrito): `trial` se o período é o grátis, senão
      `active`; com acesso.
    - Depois de `expira_em` e antes de `carencia_ate` (estrito): `grace`, com
      acesso (a Apple ainda tenta cobrar).
    - Depois disso: `billing_retry` se a cobrança estava falhando (`grace` ou
      `billing_retry` gravados), senão `expired`; sem acesso.
    """
    if assinatura is None:
        return NONE, False

    gravado = assinatura.status or NONE
    if gravado == NONE:
        return NONE, False
    if gravado in (REVOKED, EXPIRED):
        return gravado, False

    agora = _utc_naive(agora)
    expira_em = _utc_naive(assinatura.expira_em)
    carencia_ate = _utc_naive(assinatura.carencia_ate)

    if expira_em is not None and agora < expira_em:
        return (TRIAL if gravado == TRIAL else ACTIVE), True
    if carencia_ate is not None and agora < carencia_ate:
        return GRACE, True
    if gravado in (GRACE, BILLING_RETRY):
        return BILLING_RETRY, False
    return EXPIRED, False


def cobranca_ligada() -> bool:
    """`BILLING_ENFORCEMENT=on` liga o bloqueio. Lido do ambiente do
    processo; na EC2 o systemd só lê o `.env` ao iniciar, então mudar exige
    `sudo systemctl restart softspend`."""
    return os.getenv("BILLING_ENFORCEMENT", "off").strip().lower() == "on"


def usuarios_liberados() -> frozenset:
    """Ids com acesso liberado por `ACESSO_LIBERADO_USUARIOS` (conta demo).

    Lida do ambiente do processo; na EC2 o systemd só lê o `.env` ao iniciar,
    então mudar exige `sudo systemctl restart softspend`. Sem diferenciação
    de maiúsculas, para um UUID colado em outra forma funcionar.
    """
    bruto = os.getenv("ACESSO_LIBERADO_USUARIOS", "")
    return frozenset(
        parte.strip().lower() for parte in bruto.split(",") if parte.strip()
    )


def _liberado(user_id: str) -> bool:
    return user_id.lower() in usuarios_liberados()


def agora_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def buscar(
    db: Session, user_id: str, para_atualizar: bool = False
) -> models.Assinatura | None:
    # `para_atualizar`: leitura com bloqueio (SELECT ... FOR UPDATE), que no
    # MySQL (REPEATABLE READ) enxerga a linha que outro pedido acabou de
    # gravar; a leitura comum devolveria a foto tirada no início da transação.
    query = db.query(models.Assinatura).filter(models.Assinatura.user_id == user_id)
    if para_atualizar:
        query = query.with_for_update()
    return query.first()


def obter_ou_criar(db: Session, user_id: str) -> models.Assinatura:
    """Linha do usuário, criada com um `app_account_token` novo se faltar.

    Duas primeiras chamadas ao mesmo tempo esbarram no unique de `user_id`;
    a que perde desfaz só o savepoint e lê a linha da outra com bloqueio —
    sem `FOR UPDATE`, o REPEATABLE READ do MySQL não a enxergaria.
    """
    assinatura = buscar(db, user_id)
    if assinatura is not None:
        return assinatura
    try:
        with db.begin_nested():
            assinatura = models.Assinatura(user_id=user_id, status=NONE)
            db.add(assinatura)
    except IntegrityError:
        assinatura = buscar(db, user_id, para_atualizar=True)
        if assinatura is None:
            raise
    return assinatura


# ================================================== duas lojas (fase 7)
#
# `docs/assinatura.md` §9. A assinatura é da conta: a mesma linha guarda a
# compra da Apple (colunas sem prefixo) e a do Google (`google_*`). Cada loja
# passa pelo mesmo `calcular_acesso`; vale a melhor das duas.

APPLE = "apple"
GOOGLE = "google"
LOJAS = (APPLE, GOOGLE)
ESTADOS_COM_ACESSO = (TRIAL, ACTIVE, GRACE)


class _Visao:
    """O que `calcular_acesso` lê (`status`, `expira_em`, `carencia_ate`)."""

    def __init__(self, status, expira_em, carencia_ate):
        self.status = status
        self.expira_em = expira_em
        self.carencia_ate = carencia_ate


def visao_google(assinatura) -> _Visao | None:
    """Os campos `google_*` no formato que `calcular_acesso` entende.

    O Google não manda data de carência separada: na carência
    (`IN_GRACE_PERIOD`) o `expiryTime` já é o fim dela, então vira
    `carencia_ate`. Em `billing_retry` (`ON_HOLD`) não há data que dê acesso.
    """
    if assinatura is None:
        return None
    status = getattr(assinatura, "google_status", None) or NONE
    expira_em = getattr(assinatura, "google_expira_em", None)
    if status == GRACE:
        return _Visao(GRACE, None, expira_em)
    if status == BILLING_RETRY:
        return _Visao(BILLING_RETRY, None, None)
    return _Visao(status, expira_em, None)


def acesso_por_loja(assinatura, agora: datetime) -> dict:
    """`{"apple": (status, acesso), "google": (status, acesso)}`."""
    return {
        APPLE: calcular_acesso(assinatura, agora),
        GOOGLE: calcular_acesso(visao_google(assinatura), agora),
    }


def calcular_melhor(assinatura, agora: datetime) -> tuple[str, bool, str | None]:
    """`(status, tem_acesso, loja)` pela melhor das duas lojas.

    Com acesso vence sem acesso; empate fica com a `loja` gravada (a da
    compra registrada por último). Sem acesso em nenhuma, vale o estado da
    loja gravada se ela tiver compra, senão o da outra. Sem compra em
    nenhuma: `("none", False, None)`. Para quem só tem Apple, o resultado
    é exatamente o `calcular_acesso` de antes.
    """
    if assinatura is None:
        return NONE, False, None
    por_loja = acesso_por_loja(assinatura, agora)
    preferida = getattr(assinatura, "loja", None) or APPLE
    if preferida not in LOJAS:
        preferida = APPLE
    ordem = (preferida, GOOGLE if preferida == APPLE else APPLE)
    for loja in ordem:
        status, acesso = por_loja[loja]
        if acesso:
            return status, True, loja
    for loja in ordem:
        status, _ = por_loja[loja]
        if status != NONE:
            return status, False, loja
    return NONE, False, None


def tem_acesso(db: Session, user_id: str, agora: datetime | None = None) -> bool:
    """Acesso efetivo: `True` com o interruptor desligado ou id liberado."""
    if not cobranca_ligada() or _liberado(user_id):
        return True
    _, acesso, _ = calcular_melhor(buscar(db, user_id), agora or agora_utc())
    return acesso


def exigir_acesso(db: Session, user_id: str) -> None:
    """Único portão da assinatura: `AssinaturaNecessaria` (403) sem acesso.

    Usado pela dependência `exigir_assinatura` das rotas, pelo
    `ciclo_service.criar_ciclo` (depois da busca por `client_id`) e pela
    `leitura_ia.ler` (antes de reservar a vaga do dia).
    """
    if not tem_acesso(db, user_id):
        raise AssinaturaNecessaria()


@transacional
def estado(db: Session, user_id: str, agora: datetime | None = None) -> dict:
    """Corpo do `GET /api/assinatura` (cria a linha na primeira vez)."""
    assinatura = obter_ou_criar(db, user_id)
    status, acesso, loja = calcular_melhor(assinatura, agora or agora_utc())
    if loja == GOOGLE:
        expira_em, produto = assinatura.google_expira_em, assinatura.google_produto
    else:
        expira_em, produto = assinatura.expira_em, assinatura.produto
    return {
        "status": status,
        "tem_acesso": acesso or not cobranca_ligada() or _liberado(user_id),
        "expira_em": expira_em,
        "produto": produto,
        "app_account_token": assinatura.app_account_token,
        "loja": loja,
    }


class AssinaturaEmOutraLoja(Exception):
    """`409`: a conta já tem assinatura ativa na outra loja."""

    def __init__(self, loja: str):
        super().__init__(loja)
        self.loja = loja


def _ativa_na_loja(assinatura, loja: str, agora: datetime) -> bool:
    if assinatura is None:
        return False
    return acesso_por_loja(assinatura, agora)[loja][1]


# ============================================================ AS2: Apple
#
# `docs/assinatura.md` §2. `reconciliar` é o único caminho que grava o estado
# vindo da Apple; `/transacoes`, o webhook e o job diário só a chamam.


class AssinaturaDeOutraConta(Exception):
    """`409`: o token ou a compra pertence a outro usuário do SoftSpend."""


# Notificações que só ficam registradas (§2.4: "sem mudança").
SO_REGISTRA = frozenset(
    {
        "TEST",
        "REFUND_DECLINED",
        "PRICE_INCREASE",
        "CONSUMPTION_REQUEST",
        "ONE_TIME_CHARGE",
        "EXTERNAL_PURCHASE_TOKEN",
    }
)

BUNDLE_PADRAO = "br.com.softspend.app"
OFERTA_INTRODUTORIA = 1
TESTE_GRATIS = "FREE_TRIAL"


def _eh_teste_gratis(transacao) -> bool:
    """§2.6: o trial é a oferta introdutória grátis da Apple, nada mais."""
    return (
        transacao is not None
        and transacao.offer_type is not None
        and int(transacao.offer_type) == OFERTA_INTRODUTORIA
        and str(transacao.offer_discount_type or "").upper() == TESTE_GRATIS
    )


def traduzir_status(status_apple, transacao, renovacao, agora: datetime) -> str:
    """Estado do SoftSpend a partir do estado da Apple.

    Com o código de `Get All Subscription Statuses` (§2.4): 1 ativa, 2
    expirada, 3 nova tentativa de cobrança, 4 carência, 5 revogada. Sem o
    código (Apple fora do ar, só a notificação) ou com um código novo que
    ainda não conhecemos, deriva das datas — um `ValueError` aqui virava
    500 no webhook (a Apple repetia por dias) e falha diária no job.
    """
    agora = _utc_naive(agora)
    if status_apple is not None:
        try:
            codigo = int(status_apple)
        except (TypeError, ValueError):
            codigo = None
        if codigo == 1:
            return TRIAL if _eh_teste_gratis(transacao) else ACTIVE
        if codigo == 2:
            return EXPIRED
        if codigo == 3:
            return BILLING_RETRY
        if codigo == 4:
            return GRACE
        if codigo == 5:
            return REVOKED
        logger.warning(
            "Status da Apple desconhecido (%s) em %s; derivando pelas datas",
            status_apple,
            transacao.original_transaction_id,
        )

    if transacao.revogada_em is not None:
        return REVOKED
    expira_em = _utc_naive(transacao.expira_em)
    if expira_em is not None and agora < expira_em:
        return TRIAL if _eh_teste_gratis(transacao) else ACTIVE
    carencia = _utc_naive(renovacao.carencia_ate) if renovacao else None
    if carencia is not None and agora < carencia:
        return GRACE
    if renovacao is not None and renovacao.em_nova_tentativa:
        return BILLING_RETRY
    return EXPIRED


def reconciliar(
    db: Session,
    assinatura: models.Assinatura,
    transacao,
    renovacao,
    agora: datetime,
    status_apple: int | None = None,
    ambiente: str | None = None,
) -> models.Assinatura:
    """Grava na linha o estado que a Apple descreve (§2.5).

    Não consulta a Apple nem decide o acesso: só copia os campos e traduz o
    status. O acesso continua saindo de `calcular_acesso`, que olha as datas
    (um `active` com `expira_em` no passado já vale `expired`).
    """
    agora = _utc_naive(agora)
    assinatura.original_transaction_id = transacao.original_transaction_id
    assinatura.produto = transacao.produto
    if ambiente or transacao.ambiente:
        assinatura.ambiente = ambiente or transacao.ambiente
    assinatura.expira_em = _utc_naive(transacao.expira_em)
    assinatura.carencia_ate = _utc_naive(renovacao.carencia_ate) if renovacao else None
    if renovacao is not None and renovacao.renovacao_automatica is not None:
        assinatura.renovacao_automatica = renovacao.renovacao_automatica
    assinatura.status = traduzir_status(status_apple, transacao, renovacao, agora)
    assinatura.atualizado_em = agora
    # A loja gravada só passa para a Apple se esta compra dá acesso ou se não
    # há compra do Google: um aviso velho da Apple não "rouba" a loja.
    if (
        assinatura.status in ESTADOS_COM_ACESSO
        or (getattr(assinatura, "google_status", None) or NONE) == NONE
    ):
        assinatura.loja = APPLE
    db.add(assinatura)
    return assinatura


def _por_transacao_original(db: Session, original_transaction_id: str):
    return (
        db.query(models.Assinatura)
        .filter(models.Assinatura.original_transaction_id == original_transaction_id)
        .first()
    )


def _por_token(db: Session, token: str):
    return (
        db.query(models.Assinatura)
        .filter(func.lower(models.Assinatura.app_account_token) == token.lower())
        .first()
    )


def _token_da_conta(assinatura, token: str) -> bool:
    return assinatura is not None and (
        assinatura.app_account_token.lower() == token.lower()
    )


def _por_uuid_notificacao(db: Session, notification_uuid: str):
    return (
        db.query(models.AppleNotificacao)
        .filter(models.AppleNotificacao.notification_uuid == notification_uuid)
        .first()
    )


def registrar_transacao(
    db: Session, user_id: str, jws: str, agora: datetime | None = None
) -> dict:
    """`POST /api/assinatura/transacoes` (§2.3). Devolve o corpo do GET.

    Lança `ComprovanteInvalido` (400), `AssinaturaDeOutraConta` (409),
    `AppleIndisponivel`/`AppleNaoConfigurada` (503). Nada é gravado antes
    da resposta da Apple; qualquer erro desfaz a unidade de trabalho.
    """
    agora = agora or agora_utc()
    try:
        with unidade_de_trabalho(db):
            _registrar_transacao(db, user_id, jws, agora)
    except IntegrityError:
        # Outra conta ligou a mesma compra no mesmo instante.
        raise AssinaturaDeOutraConta() from None
    return estado(db, user_id, agora)


def _registrar_transacao(
    db: Session, user_id: str, jws: str, agora: datetime
) -> None:
    from services import apple_service

    transacao, ambiente = apple_service.verificar_transacao(jws)

    bundle = os.getenv("APPLE_BUNDLE_ID", BUNDLE_PADRAO).strip() or BUNDLE_PADRAO
    if transacao.bundle_id != bundle:
        raise apple_service.ComprovanteInvalido("bundle")
    if transacao.tipo != apple_service.TIPO_ASSINATURA:
        raise apple_service.ComprovanteInvalido("tipo")
    if transacao.produto not in apple_service.PRODUTOS:
        raise apple_service.ComprovanteInvalido("produto")
    original = transacao.original_transaction_id
    if not original:
        raise apple_service.ComprovanteInvalido("sem originalTransactionId")

    assinatura = buscar(db, user_id)
    if transacao.app_account_token:
        if not _token_da_conta(assinatura, transacao.app_account_token):
            # Token de outra conta que existe: 409. Sem nenhuma linha com ele
            # (conta apagada), segue como compra sem token (§2.3.1): quem
            # apagou a conta restaura numa conta nova. A compra ligada a outra
            # conta dá 409 logo abaixo; o reenvio pela conta nova passa.
            if _por_token(db, transacao.app_account_token) is not None:
                raise AssinaturaDeOutraConta()
            logger.info("Transação da Apple com token de conta apagada")
    else:
        # Restaurar compras de antes do token, ou canal externo (§2.3).
        logger.info("Transação sem appAccountToken recebida em /transacoes")

    dono = _por_transacao_original(db, original)
    if dono is not None and dono.user_id != user_id:
        raise AssinaturaDeOutraConta()
    # Compra nova da Apple com o Google ativo: gerencia pelo Android (§9.3).
    # Reenviar a compra da Apple que já está ligada a esta conta passa.
    if dono is None and _ativa_na_loja(assinatura, GOOGLE, agora):
        raise AssinaturaEmOutraLoja(GOOGLE)

    estado_apple = apple_service.obter_cliente_apple(ambiente).status(original)

    if assinatura is None:
        assinatura = obter_ou_criar(db, user_id)
    if estado_apple is not None:
        reconciliar(
            db, assinatura, estado_apple.transacao, estado_apple.renovacao, agora,
            status_apple=estado_apple.status, ambiente=ambiente,
        )
    else:
        reconciliar(db, assinatura, transacao, None, agora, ambiente=ambiente)
    # O único de `original_transaction_id` aparece aqui (ou no commit).
    db.flush()


def processar_notificacao(
    db: Session, signed_payload: str, agora: datetime | None = None
) -> str:
    """`POST /api/webhooks/apple` (§2.3). Devolve o que foi feito, para log.

    A notificação é só gatilho: o estado vem de `Get All Subscription
    Statuses`. Com a Apple fora do ar, usa a própria notificação só se for
    mais nova que `atualizado_em`. O `notificationUUID` só é gravado junto
    com o resultado (no mesmo commit); falha interna não o deixa gravado.
    """
    from services import apple_service

    agora = agora or agora_utc()
    notificacao, ambiente = apple_service.verificar_notificacao(signed_payload)
    if not notificacao.uuid or not notificacao.tipo:
        raise apple_service.ComprovanteInvalido("notificação sem uuid ou tipo")

    try:
        with unidade_de_trabalho(db):
            return _aplicar_notificacao(db, notificacao, ambiente, agora)
    except IntegrityError:
        if _por_uuid_notificacao(db, notificacao.uuid) is not None:
            # A mesma notificação chegou duas vezes ao mesmo tempo.
            return "repetida"
        # Conflito em outra linha (ex.: o único de
        # `assinaturas.original_transaction_id` numa corrida com /transacoes)
        # não é reenvio: relança para a rota responder 500 e a Apple repetir,
        # senão a renovação, o reembolso ou o cancelamento deste aviso some.
        logger.error(
            "Webhook da Apple recusado pelo banco (%s)", notificacao.tipo
        )
        raise


def _aplicar_notificacao(db: Session, notificacao, ambiente, agora: datetime) -> str:
    from services import apple_service

    if _por_uuid_notificacao(db, notificacao.uuid) is not None:
        return "repetida"

    transacao = notificacao.transacao
    original = transacao.original_transaction_id if transacao else None
    registro = models.AppleNotificacao(
        notification_uuid=notificacao.uuid,
        tipo=notificacao.tipo,
        subtipo=notificacao.subtipo,
        original_transaction_id=original or None,
        recebida_em=agora,
    )

    resultado = "registrada"
    assinatura = None
    if notificacao.tipo not in SO_REGISTRA and transacao is not None:
        if original:
            assinatura = _por_transacao_original(db, original)
        if assinatura is None and transacao.app_account_token:
            assinatura = _por_token(db, transacao.app_account_token)
        if assinatura is None:
            resultado = "desconhecida"

    if assinatura is not None:
        try:
            estado_apple = apple_service.obter_cliente_apple(ambiente).status(original)
        except apple_service.AppleIndisponivel:
            estado_apple = None
            assinada = _utc_naive(notificacao.assinada_em)
            ultima = _utc_naive(assinatura.atualizado_em)
            if assinada is not None and (ultima is None or assinada > ultima):
                reconciliar(
                    db, assinatura, transacao, notificacao.renovacao, agora,
                    status_apple=notificacao.status, ambiente=ambiente,
                )
                resultado = "reconciliada_pela_notificacao"
            else:
                resultado = "antiga_ignorada"
        else:
            if estado_apple is not None:
                reconciliar(
                    db, assinatura, estado_apple.transacao, estado_apple.renovacao,
                    agora, status_apple=estado_apple.status, ambiente=ambiente,
                )
                resultado = "reconciliada"
            else:
                resultado = "sem_estado_na_apple"

    # O UUID entra no mesmo commit do resultado (o da unidade de trabalho).
    db.add(registro)
    return resultado


# ========================================================= fase 7: Google
#
# `docs/assinatura.md` §9. `reconciliar_google` é o único caminho que grava o
# estado vindo do Google; a rota e o webhook só a chamam, sempre com a compra
# buscada de novo na Play Developer API (o corpo do aviso é só gatilho).


class CompraDeOutraConta(Exception):
    """`403`: o `obfuscatedExternalAccountId` não é o token deste usuário."""


def traduzir_estado_google(compra, agora: datetime, revogada: bool = False) -> str:
    """`subscriptionState` → estado do SoftSpend.

    - `ACTIVE` → `trial` na fase de preço zero, senão `active`;
    - `CANCELED` (renovação desligada, ainda no período pago) → igual a
      `ACTIVE` até `expira_em`, depois `expired`;
    - `IN_GRACE_PERIOD` → `grace`; `ON_HOLD` → `billing_retry`;
    - `PAUSED`, `EXPIRED` e `PENDING_PURCHASE_CANCELED` → `expired`;
    - `PENDING` (pagamento ainda pendente) → `none`;
    - reembolso/revogação (aviso `SUBSCRIPTION_REVOKED` ou compra anulada),
      com a compra já sem acesso no Google → `revoked`;
    - estado desconhecido → pelas datas.
    """
    from services import google_play_service as gp

    agora = _utc_naive(agora)
    estado_google = compra.estado
    expira_em = _utc_naive(compra.expira_em)
    vigente = expira_em is not None and agora < expira_em
    em_dia = TRIAL if compra.fase_gratis else ACTIVE

    if revogada and estado_google not in (gp.ESTADO_ATIVA, gp.ESTADO_CARENCIA):
        return REVOKED
    if estado_google == gp.ESTADO_ATIVA:
        return em_dia
    if estado_google == gp.ESTADO_CANCELADA:
        return em_dia if vigente else EXPIRED
    if estado_google == gp.ESTADO_CARENCIA:
        return GRACE
    if estado_google == gp.ESTADO_SUSPENSA:
        return BILLING_RETRY
    if estado_google in (gp.ESTADO_PAUSADA, gp.ESTADO_EXPIRADA, gp.ESTADO_PENDENTE_CANCELADA):
        return EXPIRED
    if estado_google == gp.ESTADO_PENDENTE:
        return NONE
    logger.warning(
        "Estado do Google desconhecido (%s); derivando pelas datas", estado_google
    )
    return em_dia if vigente else EXPIRED


def reconciliar_google(
    db, assinatura, compra, agora: datetime, revogada: bool = False
):
    """Grava na linha o estado que o Google descreve. Não decide o acesso."""
    agora = _utc_naive(agora)
    assinatura.google_purchase_token = compra.purchase_token
    if compra.order_id:
        assinatura.google_order_id = compra.order_id
    assinatura.google_produto = compra.produto
    assinatura.google_expira_em = _utc_naive(compra.expira_em)
    if compra.renovacao_automatica is not None:
        assinatura.google_renovacao_automatica = compra.renovacao_automatica
    assinatura.google_status = traduzir_estado_google(compra, agora, revogada)
    assinatura.google_atualizado_em = agora
    if assinatura.google_status in ESTADOS_COM_ACESSO or (assinatura.status or NONE) == NONE:
        assinatura.loja = GOOGLE
    db.add(assinatura)
    return assinatura


def _por_purchase_token(db: Session, purchase_token: str):
    return (
        db.query(models.Assinatura)
        .filter(models.Assinatura.google_purchase_token == purchase_token)
        .first()
    )


def _pode_trocar_token(assinatura, compra, agora: datetime) -> bool:
    """Um token novo só substitui o gravado se não tirar um acesso que existe.

    Evita que a compra antiga (já vencida) de uma troca de plano, reenviada
    pelo app ou avisada fora de ordem, apague a compra nova ativa.
    """
    atual = assinatura.google_purchase_token
    if not atual or atual == compra.purchase_token:
        return True
    if not _ativa_na_loja(assinatura, GOOGLE, agora):
        return True
    return traduzir_estado_google(compra, agora) in ESTADOS_COM_ACESSO


def _confirmar_se_pendente(cliente, compra, status: str, com_token: bool = True) -> None:
    """`acknowledge` da compra nova (sem ele o Google estorna em 3 dias).

    Falha aqui não desfaz a gravação: o próximo aviso do Pub/Sub, o app
    mandando de novo ou a conciliação diária tentam de novo. O job diário
    passa `com_token=False` (o log dele não leva nem o `token_curto`).
    """
    from services import google_play_service as gp

    if not compra.confirmacao_pendente or status not in ESTADOS_COM_ACESSO:
        return
    try:
        cliente.confirmar(compra.produto, compra.purchase_token)
    except gp.GoogleIndisponivel as exc:
        if com_token:
            logger.warning(
                "acknowledge da compra %s falhou (%s); fica para o próximo aviso",
                gp.token_curto(compra.purchase_token), exc,
            )
        else:
            logger.warning("acknowledge de uma compra falhou (%s)", exc)
    else:
        compra.confirmacao_pendente = False


def registrar_google(
    db: Session,
    user_id: str,
    purchase_token: str,
    produto: str,
    agora: datetime | None = None,
) -> dict:
    """`POST /api/assinatura/google`. Devolve o corpo do GET.

    Lança `GoogleNaoConfigurado`/`GoogleIndisponivel` (503), `CompraInvalida`
    (400), `CompraDeOutraConta` (403), `AssinaturaDeOutraConta` e
    `AssinaturaEmOutraLoja` (409). Nada é gravado antes da resposta do Google;
    o `acknowledge` só sai depois do commit da unidade de trabalho.
    """
    agora = agora or agora_utc()
    try:
        with unidade_de_trabalho(db):
            assinatura, cliente, compra = _registrar_google(
                db, user_id, purchase_token, produto, agora
            )
    except IntegrityError:
        # Outra conta ligou o mesmo token no mesmo instante.
        raise AssinaturaDeOutraConta() from None
    if assinatura.google_purchase_token == purchase_token:
        _confirmar_se_pendente(cliente, compra, assinatura.google_status)
    return estado(db, user_id, agora)


def _registrar_google(
    db: Session, user_id: str, purchase_token: str, produto: str, agora: datetime
):
    from services import google_play_service as gp

    gp.exigir_configuracao()
    if produto not in gp.PRODUTOS:
        raise gp.CompraInvalida("produto")

    assinatura = buscar(db, user_id)
    dono = _por_purchase_token(db, purchase_token)
    if dono is not None and dono.user_id != user_id:
        raise AssinaturaDeOutraConta()
    if dono is None and _ativa_na_loja(assinatura, APPLE, agora):
        raise AssinaturaEmOutraLoja(APPLE)

    cliente = gp.obter_cliente_google()
    compra = cliente.obter(purchase_token)
    if compra is None:
        raise gp.CompraInvalida("o Google não conhece a compra")
    if compra.pacote and compra.pacote != gp.pacote():
        raise gp.CompraInvalida("pacote")
    if compra.produto != produto:
        raise gp.CompraInvalida("produto diferente do pedido")
    if not compra.conta_externa:
        raise CompraDeOutraConta()
    if not _token_da_conta(assinatura, compra.conta_externa):
        # Token de outra conta que existe: 403. Sem nenhuma linha com ele
        # (conta apagada), aceita (§9.3.1): quem apagou a conta restaura numa
        # nova. A compra já é livre ou desta conta (o `dono` de outra conta
        # deu 409 acima), e o reenvio pela conta nova continua passando.
        if _por_token(db, compra.conta_externa) is not None:
            raise CompraDeOutraConta()
        logger.info("Compra do Google com token de conta apagada")
        if assinatura is None:
            assinatura = obter_ou_criar(db, user_id)

    if _pode_trocar_token(assinatura, compra, agora):
        reconciliar_google(db, assinatura, compra, agora)
    else:
        logger.info(
            "Compra %s sem acesso não substitui a compra ativa do Google",
            gp.token_curto(purchase_token),
        )
    # O único de `google_purchase_token` aparece aqui (ou no commit).
    db.flush()
    return assinatura, cliente, compra


def _por_message_id(db: Session, message_id: str):
    return (
        db.query(models.GoogleNotificacao)
        .filter(models.GoogleNotificacao.message_id == message_id)
        .first()
    )


def _dados_da_mensagem(mensagem: dict) -> dict | None:
    import base64
    import binascii
    import json

    try:
        bruto = base64.b64decode(mensagem.get("data") or "", validate=False)
        dados = json.loads(bruto)
    except (binascii.Error, ValueError, TypeError):
        return None
    return dados if isinstance(dados, dict) else None


def processar_notificacao_google(
    db: Session, corpo: dict, agora: datetime | None = None
) -> str:
    """`POST /api/webhooks/google` (Pub/Sub push, token OIDC já conferido).

    O aviso só diz qual compra mudou: o estado vem de nova consulta à
    `subscriptionsv2.get`. Com o Google fora do ar, `GoogleIndisponivel`
    sobe (a rota responde 503 e o Pub/Sub repete) e o `messageId` não fica
    gravado. Mensagem ilegível, de outro pacote ou de teste só é registrada
    (200), senão o Pub/Sub a repetiria até o fim da retenção.
    """
    from services import google_play_service as gp

    agora = agora or agora_utc()
    mensagem = corpo.get("message") if isinstance(corpo, dict) else None
    if not isinstance(mensagem, dict):
        raise gp.CompraInvalida("sem message")
    message_id = str(mensagem.get("messageId") or mensagem.get("message_id") or "")[:100]
    if not message_id:
        raise gp.CompraInvalida("sem messageId")

    tipo = "INVALIDA"
    try:
        with unidade_de_trabalho(db):
            texto, tipo, assinatura, compra, cliente = _aplicar_notificacao_google(
                db, mensagem, message_id, agora
            )
    except IntegrityError:
        if _por_message_id(db, message_id) is not None:
            return "repetida"
        logger.error("Webhook do Google recusado pelo banco (%s)", tipo)
        raise
    # O `acknowledge` só depois do commit: falha nele não desfaz a gravação.
    if assinatura is not None and compra is not None:
        _confirmar_se_pendente(cliente, compra, assinatura.google_status)
    return texto


def _aplicar_notificacao_google(
    db: Session, mensagem: dict, message_id: str, agora: datetime
):
    """Registra o aviso e reconcilia; devolve (texto, tipo, assinatura,
    compra, cliente) para o passo depois do commit."""
    from services import google_play_service as gp

    if _por_message_id(db, message_id) is not None:
        return "repetida", None, None, None, None

    dados = _dados_da_mensagem(mensagem)
    tipo = "INVALIDA"
    resultado = "registrada"
    purchase_token = None
    revogada = False
    if dados is None:
        resultado = "ilegivel"
    elif dados.get("packageName") != gp.pacote():
        tipo = "OUTRO_PACOTE"
        resultado = "outro_pacote"
    elif isinstance(dados.get("subscriptionNotification"), dict):
        aviso = dados["subscriptionNotification"]
        try:
            codigo = int(aviso.get("notificationType"))
        except (TypeError, ValueError):
            codigo = None
        tipo = gp.NOTIFICACOES.get(codigo, f"TIPO_{codigo}")[:50]
        revogada = codigo == gp.NOTIFICACAO_REVOGADA
        purchase_token = aviso.get("purchaseToken")
    elif isinstance(dados.get("voidedPurchaseNotification"), dict):
        tipo = "VOIDED_PURCHASE"
        revogada = True
        purchase_token = dados["voidedPurchaseNotification"].get("purchaseToken")
    elif "testNotification" in dados:
        tipo = "TEST"
    else:
        tipo = "OUTRO"

    registro = models.GoogleNotificacao(message_id=message_id, tipo=tipo, recebida_em=agora)
    compra = cliente = assinatura = None
    if purchase_token:
        cliente = gp.obter_cliente_google()
        compra = cliente.obter(purchase_token)
        if compra is None:
            resultado = "desconhecida_no_google"
        elif compra.produto not in gp.PRODUTOS:
            resultado = "produto_desconhecido"
        else:
            assinatura = _por_purchase_token(db, purchase_token)
            if assinatura is None and compra.token_anterior:
                assinatura = _por_purchase_token(db, compra.token_anterior)
            if assinatura is None and compra.conta_externa:
                assinatura = _por_token(db, compra.conta_externa)
            if assinatura is None:
                resultado = "desconhecida"
            else:
                ocupado = _por_purchase_token(db, purchase_token)
                if ocupado is not None and ocupado.id != assinatura.id:
                    resultado = "token_de_outra_conta"
                    assinatura = None
                elif _pode_trocar_token(assinatura, compra, agora):
                    reconciliar_google(db, assinatura, compra, agora, revogada=revogada)
                    resultado = "reconciliada"
                else:
                    resultado = "compra_antiga_ignorada"
                    assinatura = None

    # O `messageId` entra no mesmo commit do resultado (o da unidade de trabalho).
    db.add(registro)
    return f"{tipo}: {resultado}", tipo, assinatura, compra, cliente
