from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from database import get_db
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
    data: Optional[date] = Query(default=None),
    db: Session = Depends(get_db, scope="function"),
    user_id: str = Depends(get_current_user_id),
):
    """Venda do fechamento PTAX sugerida ao gasto (`docs/cotacao-do-dia.md`).

    Login e 30/minuto, mas sem bloqueio de assinatura: mesmo quem ainda não
    assinou pode receber a cotação ao experimentar o lançamento.
    """
    try:
        return cotacao_service.buscar_cotacao(db, moeda, data)
    except cotacao_service.CotacaoInvalida as exc:
        raise HTTPException(status_code=422, detail=exc.codigo)
    except cotacao_service.CotacaoIndisponivel:
        raise HTTPException(
            status_code=404, detail=cotacao_service.ERRO_COTACAO_INDISPONIVEL
        )
    except cotacao_service.BancoCentralIndisponivel:
        raise HTTPException(
            status_code=503,
            detail=cotacao_service.ERRO_BANCO_CENTRAL_INDISPONIVEL,
        )
