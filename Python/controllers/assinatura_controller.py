import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from database import get_db
from dependencies import get_current_user_id
from dtos.assinatura import (
    AssinaturaResponse,
    CompraGoogleRequest,
    TransacaoRequest,
)
from limiter import limiter, get_real_ip
from services import apple_service, assinatura_service
from services import google_play_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["assinatura"])

MSG_INVALIDO = "Comprovante da compra inválido."
MSG_OUTRA_CONTA = "Esta assinatura pertence a outra conta do SoftSpend."
MSG_APPLE_FORA = "Tente de novo em instantes."
MSG_NAO_CONFIGURADA = "Assinatura indisponível no momento."
MSG_CONTA_DA_COMPRA = "Esta compra foi feita em outra conta do SoftSpend."
MSG_OUTRA_LOJA = {
    assinatura_service.APPLE: "Sua assinatura é do iPhone: gerencie por lá.",
    assinatura_service.GOOGLE: "Sua assinatura é do Android: gerencie por lá.",
}
MSG_CORPO_GRANDE = "Corpo da notificação muito grande."
TAMANHO_MAXIMO_WEBHOOK = 256 * 1024


def _resposta_corpo_grande() -> JSONResponse:
    return JSONResponse(status_code=413, content={"error": MSG_CORPO_GRANDE})


async def _ler_json_do_webhook(request: Request):
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > TAMANHO_MAXIMO_WEBHOOK:
                return None, _resposta_corpo_grande()
        except ValueError:
            pass

    corpo_bytes = bytearray()
    async for chunk in request.stream():
        corpo_bytes.extend(chunk)
        if len(corpo_bytes) > TAMANHO_MAXIMO_WEBHOOK:
            return None, _resposta_corpo_grande()

    try:
        return json.loads(bytes(corpo_bytes)), None
    except ValueError:
        return None, None


@router.get("/api/assinatura", response_model=AssinaturaResponse)
@limiter.limit("60/minute")
def obter_assinatura(
    request: Request,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    """Estado da assinatura e o `app_account_token` para a compra no StoreKit.

    A primeira chamada cria a linha com o token; as seguintes devolvem o mesmo.
    """
    return assinatura_service.estado(db, user_id)


@router.post("/api/assinatura/transacoes", response_model=AssinaturaResponse)
@limiter.limit("20/minute")
def registrar_transacao(
    request: Request,
    corpo: TransacaoRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    """Recebe a `jwsRepresentation` do StoreKit 2 (`docs/assinatura.md` §2.3)."""
    try:
        return assinatura_service.registrar_transacao(db, user_id, corpo.jws)
    except apple_service.AppleNaoConfigurada:
        db.rollback()
        logger.error("POST /api/assinatura/transacoes sem configuração da Apple")
        raise HTTPException(status_code=503, detail=MSG_NAO_CONFIGURADA)
    except apple_service.ComprovanteInvalido as exc:
        db.rollback()
        logger.info("Transação recusada: %s", exc)
        raise HTTPException(status_code=400, detail=MSG_INVALIDO)
    except assinatura_service.AssinaturaDeOutraConta:
        db.rollback()
        logger.info("Transação de outra conta recusada")
        raise HTTPException(status_code=409, detail=MSG_OUTRA_CONTA)
    except assinatura_service.AssinaturaEmOutraLoja as exc:
        db.rollback()
        logger.info("Compra da Apple recusada: assinatura ativa na outra loja")
        raise HTTPException(status_code=409, detail=MSG_OUTRA_LOJA[exc.loja])
    except apple_service.AppleIndisponivel:
        db.rollback()
        logger.warning("Apple indisponível em /transacoes")
        raise HTTPException(status_code=503, detail=MSG_APPLE_FORA)


def _processar(db: Session, signed_payload: str) -> JSONResponse:
    try:
        resultado = assinatura_service.processar_notificacao(db, signed_payload)
    except apple_service.AppleNaoConfigurada:
        db.rollback()
        logger.error("Webhook da Apple sem configuração")
        return JSONResponse(status_code=503, content={"error": MSG_NAO_CONFIGURADA})
    except apple_service.ComprovanteInvalido as exc:
        db.rollback()
        logger.warning("Webhook da Apple com assinatura inválida: %s", exc)
        return JSONResponse(status_code=400, content={"error": MSG_INVALIDO})
    except Exception:
        # A Apple repete; o notificationUUID não ficou gravado.
        db.rollback()
        logger.exception("Webhook da Apple falhou ao reconciliar")
        return JSONResponse(status_code=500, content={"error": "Erro interno."})
    logger.info("Webhook da Apple: %s", resultado)
    return JSONResponse(status_code=200, content={"ok": True})


@router.post("/api/webhooks/apple", include_in_schema=False)
@limiter.limit("300/minute", key_func=get_real_ip)
async def webhook_apple(request: Request, db: Session = Depends(get_db)):
    """App Store Server Notifications V2.

    Sempre registrada, sem login: a única autenticação é a assinatura do
    `signedPayload`, verificada com a cadeia da Apple.
    """
    corpo, erro = await _ler_json_do_webhook(request)
    if erro is not None:
        return erro
    signed_payload = corpo.get("signedPayload") if isinstance(corpo, dict) else None
    if not isinstance(signed_payload, str) or not signed_payload:
        return JSONResponse(status_code=400, content={"error": MSG_INVALIDO})
    return await run_in_threadpool(_processar, db, signed_payload)


# ================================================== Google Play (fase 7)


@router.post("/api/assinatura/google", response_model=AssinaturaResponse)
@limiter.limit("20/minute")
def registrar_compra_google(
    request: Request,
    corpo: CompraGoogleRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    """Recebe o `purchaseToken` da compra no Google Play (`docs/assinatura.md` §9.3)."""
    try:
        return assinatura_service.registrar_google(
            db, user_id, corpo.purchase_token, corpo.produto
        )
    except google_play_service.GoogleNaoConfigurado:
        db.rollback()
        logger.error("POST /api/assinatura/google sem configuração do Google")
        raise HTTPException(status_code=503, detail=MSG_NAO_CONFIGURADA)
    except google_play_service.CompraInvalida as exc:
        db.rollback()
        logger.info("Compra do Google recusada: %s", exc)
        raise HTTPException(status_code=400, detail=MSG_INVALIDO)
    except assinatura_service.CompraDeOutraConta:
        db.rollback()
        logger.info("Compra do Google de outra conta recusada (403)")
        raise HTTPException(status_code=403, detail=MSG_CONTA_DA_COMPRA)
    except assinatura_service.AssinaturaDeOutraConta:
        db.rollback()
        logger.info("Compra do Google já ligada a outra conta (409)")
        raise HTTPException(status_code=409, detail=MSG_OUTRA_CONTA)
    except assinatura_service.AssinaturaEmOutraLoja as exc:
        db.rollback()
        logger.info("Compra do Google recusada: assinatura ativa na outra loja")
        raise HTTPException(status_code=409, detail=MSG_OUTRA_LOJA[exc.loja])
    except google_play_service.GoogleIndisponivel:
        db.rollback()
        logger.warning("Google indisponível em /api/assinatura/google")
        raise HTTPException(status_code=503, detail=MSG_APPLE_FORA)


def _processar_google(db: Session, authorization: str | None, corpo) -> JSONResponse:
    try:
        google_play_service.exigir_configuracao()
        google_play_service.verificar_pubsub(authorization)
    except google_play_service.GoogleNaoConfigurado:
        logger.error("Webhook do Google sem configuração")
        return JSONResponse(status_code=503, content={"error": MSG_NAO_CONFIGURADA})
    except google_play_service.TokenPubSubInvalido as exc:
        logger.warning("Webhook do Google com token inválido: %s", exc)
        return JSONResponse(status_code=401, content={"error": "Não autorizado."})
    except google_play_service.RemetentePubSubErrado:
        logger.warning("Webhook do Google de outro remetente")
        return JSONResponse(status_code=403, content={"error": "Proibido."})
    except google_play_service.GoogleIndisponivel:
        logger.warning("Chaves do Google indisponíveis no webhook")
        return JSONResponse(status_code=503, content={"error": MSG_APPLE_FORA})

    if not isinstance(corpo, dict):
        return JSONResponse(status_code=400, content={"error": MSG_INVALIDO})
    try:
        resultado = assinatura_service.processar_notificacao_google(db, corpo)
    except google_play_service.GoogleNaoConfigurado:
        db.rollback()
        logger.error("Webhook do Google sem configuração")
        return JSONResponse(status_code=503, content={"error": MSG_NAO_CONFIGURADA})
    except google_play_service.CompraInvalida as exc:
        db.rollback()
        logger.warning("Webhook do Google com corpo inválido: %s", exc)
        return JSONResponse(status_code=400, content={"error": MSG_INVALIDO})
    except google_play_service.GoogleIndisponivel:
        # O Pub/Sub repete; o messageId não ficou gravado.
        db.rollback()
        logger.warning("Google indisponível no webhook; o Pub/Sub repete")
        return JSONResponse(status_code=503, content={"error": MSG_APPLE_FORA})
    except Exception:
        db.rollback()
        logger.exception("Webhook do Google falhou ao reconciliar")
        return JSONResponse(status_code=500, content={"error": "Erro interno."})
    logger.info("Webhook do Google: %s", resultado)
    return JSONResponse(status_code=200, content={"ok": True})


@router.post("/api/webhooks/google", include_in_schema=False)
@limiter.limit("300/minute", key_func=get_real_ip)
async def webhook_google(request: Request, db: Session = Depends(get_db)):
    """Notificações em tempo real do Google Play (Pub/Sub por push).

    Sem login: a autenticação é o token OIDC que o Pub/Sub manda no
    `Authorization` (emissor do Google, `aud` e e-mail da conta de serviço).
    """
    corpo, erro = await _ler_json_do_webhook(request)
    if erro is not None:
        return erro
    return await run_in_threadpool(
        _processar_google, db, request.headers.get("authorization"), corpo
    )
