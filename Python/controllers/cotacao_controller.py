from fastapi import APIRouter, Depends, HTTPException, Request

from dependencies import get_current_user_id
from dtos.cotacao import CotacaoResponse
from limiter import limiter
from services import cotacao_service

router = APIRouter(tags=["cotacao"])


@router.get("/cotacao/{moeda}", response_model=CotacaoResponse)
@limiter.limit("30/minute")
def obter_cotacao(
    request: Request,
    moeda: str,
    user_id: str = Depends(get_current_user_id),
):
    """PTAX de venda sugerida ao gasto em moeda estrangeira.

    Login e 30/minuto, mas sem bloqueio de assinatura: mesmo quem ainda não
    assinou pode receber a cotação ao experimentar o lançamento.
    """
    try:
        return cotacao_service.buscar_cotacao(moeda)
    except cotacao_service.CotacaoInvalida:
        raise HTTPException(
            status_code=422, detail=cotacao_service.ERRO_MOEDA_INVALIDA
        )
    except cotacao_service.CotacaoIndisponivel:
        raise HTTPException(
            status_code=404, detail=cotacao_service.ERRO_COTACAO_INDISPONIVEL
        )
    except cotacao_service.BancoCentralIndisponivel:
        raise HTTPException(
            status_code=503,
            detail=cotacao_service.ERRO_BANCO_CENTRAL_INDISPONIVEL,
        )
