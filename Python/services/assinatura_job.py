"""Conciliação diária das assinaturas com a Apple e o Google Play
(`docs/assinatura.md` §2.7 e §9.6).

Rede de segurança para aviso perdido (webhook da Apple ou Pub/Sub do
Google). Rodado pelo timer do systemd (`deploy/ec2/softspend-assinaturas.timer`),
sem rota pública:

    cd Python && .venv/bin/python -m services.assinatura_job

1. Apple: cada linha com `original_transaction_id` e status diferente de
   `expired`/`revoked`, ou que expirou nos últimos 7 dias, é consultada em
   `Get All Subscription Statuses` **no ambiente da linha** e passa por
   `reconciliar`.
2. Google: cada linha com `google_purchase_token` e `google_status` diferente
   de `expired`/`revoked`, ou `expired` com `google_expira_em` nos últimos 7
   dias, é consultada na `subscriptionsv2.get` e passa por
   `reconciliar_google`; compra ainda sem `acknowledge` é confirmada (sem ele
   o Google estorna em 3 dias). `revoked` nunca é reconsultado: o estorno não
   aparece na `subscriptionsv2.get`. Compra que o Google não acha conta como
   "sem estado" e não muda a linha.

Só roda a loja configurada. Commit por linha; falha de uma linha não derruba
as outras. O log leva só contagens por loja — nunca token, id ou valor.

Saída: 0 = rodou sem falha, 1 = alguma linha (ou uma loja configurada)
falhou, 2 = nem Apple nem Google configurados.
"""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timedelta

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

import models
from services import apple_service, assinatura_service
from services import google_play_service

logger = logging.getLogger(__name__)

JANELA_EXPIRADAS = timedelta(days=7)
PAUSA_ENTRE_LINHAS = 0.2  # segundos; evita estourar a cota da Apple e do Google


# ================================================================== Apple


def ids_para_conciliar(db: Session, agora: datetime) -> list[int]:
    finais = (assinatura_service.EXPIRED, assinatura_service.REVOKED)
    consulta = (
        db.query(models.Assinatura.id)
        .filter(models.Assinatura.original_transaction_id.isnot(None))
        .filter(
            or_(
                models.Assinatura.status.notin_(finais),
                and_(
                    models.Assinatura.expira_em.isnot(None),
                    models.Assinatura.expira_em >= agora - JANELA_EXPIRADAS,
                ),
            )
        )
        .order_by(models.Assinatura.id)
    )
    return [linha.id for linha in consulta]


def executar_apple(
    db: Session,
    agora: datetime | None = None,
    pausa: float = PAUSA_ENTRE_LINHAS,
    dormir=time.sleep,
) -> dict:
    """Concilia as linhas da Apple e devolve as contagens.

    `AppleNaoConfigurada` sobe (a passada da Apple inteira não tem como rodar).
    """
    agora = agora or assinatura_service.agora_utc()
    ids = ids_para_conciliar(db, agora)
    contagem = {"total": len(ids), "reconciliadas": 0, "sem_estado": 0, "falhas": 0}
    clientes: dict[str, object] = {}

    for indice, assinatura_id in enumerate(ids):
        if indice and pausa:
            dormir(pausa)
        try:
            linha = db.get(models.Assinatura, assinatura_id)
            if linha is None or not linha.original_transaction_id:
                continue
            ambiente = linha.ambiente or apple_service.PRODUCTION
            if ambiente not in clientes:
                clientes[ambiente] = apple_service.obter_cliente_apple(ambiente)
            estado = clientes[ambiente].status(linha.original_transaction_id)
            if estado is None:
                contagem["sem_estado"] += 1
                continue
            assinatura_service.reconciliar(
                db, linha, estado.transacao, estado.renovacao, agora,
                status_apple=estado.status, ambiente=ambiente,
            )
            db.commit()
            contagem["reconciliadas"] += 1
        except apple_service.AppleNaoConfigurada:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            contagem["falhas"] += 1
            # Sem id nem valores: só o tipo do erro.
            logger.warning("Conciliação de uma assinatura falhou: %s", type(exc).__name__)

    logger.info(
        "Conciliação diária: %(total)d linhas, %(reconciliadas)d reconciliadas, "
        "%(sem_estado)d sem estado na Apple, %(falhas)d falhas",
        contagem,
    )
    return contagem


# ================================================================= Google


def ids_google_para_conciliar(db: Session, agora: datetime) -> list[int]:
    """Linhas do Google a consultar.

    Fora `expired`/`revoked`, ou `expired` há até 7 dias. `revoked` nunca volta: o estorno não aparece na
    `subscriptionsv2.get`, e reconsultar poderia devolver o acesso.
    """
    A = models.Assinatura
    finais = (assinatura_service.EXPIRED, assinatura_service.REVOKED)
    consulta = (
        db.query(A.id)
        .filter(A.google_purchase_token.isnot(None))
        .filter(
            or_(
                A.google_status.notin_(finais),
                and_(
                    A.google_status == assinatura_service.EXPIRED,
                    A.google_expira_em.isnot(None),
                    A.google_expira_em >= agora - JANELA_EXPIRADAS,
                ),
            )
        )
        .order_by(A.id)
    )
    return [linha.id for linha in consulta]


def executar_google(
    db: Session,
    agora: datetime | None = None,
    pausa: float = PAUSA_ENTRE_LINHAS,
    dormir=time.sleep,
) -> dict:
    """Concilia as linhas do Google e devolve as contagens.

    `GoogleNaoConfigurado` sobe (a passada do Google inteira não tem como
    rodar). `confirmacoes_falhas` conta `acknowledge` que não saiu: a linha
    foi gravada, mas o job sai com 1 para o alerta avisar.
    """
    agora = agora or assinatura_service.agora_utc()
    ids = ids_google_para_conciliar(db, agora)
    contagem = {
        "total": len(ids), "reconciliadas": 0, "sem_estado": 0, "falhas": 0,
        "confirmadas": 0, "confirmacoes_falhas": 0,
    }
    cliente = None

    for indice, assinatura_id in enumerate(ids):
        if indice and pausa:
            dormir(pausa)
        try:
            linha = db.get(models.Assinatura, assinatura_id)
            if (
                linha is None
                or not linha.google_purchase_token
                or linha.google_status == assinatura_service.REVOKED
            ):
                continue
            if cliente is None:
                cliente = google_play_service.obter_cliente_google()
            compra = cliente.obter(linha.google_purchase_token)
            if compra is None:
                contagem["sem_estado"] += 1
                continue
            assinatura_service.reconciliar_google(db, linha, compra, agora)
            db.commit()
            contagem["reconciliadas"] += 1

            # Depois do commit: falha no `acknowledge` não desfaz a gravação.
            status = linha.google_status
            pendente = (
                compra.confirmacao_pendente
                and status in assinatura_service.ESTADOS_COM_ACESSO
            )
            assinatura_service._confirmar_se_pendente(
                cliente, compra, status, com_token=False
            )
            if pendente:
                if compra.confirmacao_pendente:
                    contagem["confirmacoes_falhas"] += 1
                else:
                    contagem["confirmadas"] += 1
        except google_play_service.GoogleNaoConfigurado:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            contagem["falhas"] += 1
            # Sem token, id nem valores: só o tipo do erro.
            logger.warning(
                "Conciliação de uma assinatura do Google falhou: %s", type(exc).__name__
            )

    logger.info(
        "Conciliação diária (Google): %(total)d linhas, %(reconciliadas)d reconciliadas, "
        "%(sem_estado)d sem estado no Google, %(falhas)d falhas, "
        "%(confirmadas)d confirmadas, %(confirmacoes_falhas)d confirmações falharam",
        contagem,
    )
    return contagem


# =================================================================== main


def main() -> int:
    from database import SessionLocal
    from logging_config import setup_logging

    setup_logging()
    apple_ligada = apple_service.configurada()
    google_ligado = google_play_service.configurado()
    if not apple_ligada and not google_ligado:
        logger.error(
            "Conciliação diária: nem Apple (APPLE_* ou certificados) nem Google "
            "(GOOGLE_PLAY_CREDENCIAIS) configurados"
        )
        return 2
    if not apple_ligada:
        logger.info("Conciliação diária: Apple não configurada; só o Google")
    if not google_ligado:
        logger.info("Conciliação diária: Google não configurado; só a Apple")

    rodou = False
    falhou = False
    db = SessionLocal()
    try:
        if apple_ligada:
            try:
                contagem = executar_apple(db)
            except apple_service.AppleNaoConfigurada:
                logger.error("Conciliação diária: Apple não configurada")
                falhou = True
            else:
                rodou = True
                falhou = falhou or bool(contagem["falhas"])
        if google_ligado:
            try:
                contagem = executar_google(db)
            except google_play_service.GoogleNaoConfigurado:
                logger.error("Conciliação diária: Google não configurado")
                falhou = True
            else:
                rodou = True
                falhou = falhou or bool(
                    contagem["falhas"] or contagem["confirmacoes_falhas"]
                )
    finally:
        db.close()
    if not rodou:
        return 2
    return 1 if falhou else 0


if __name__ == "__main__":
    sys.exit(main())
