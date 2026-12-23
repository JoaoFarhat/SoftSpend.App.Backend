"""Convite e participantes da viagem (`docs/viagem-compartilhada.md` §8)."""

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from database import get_db
from dependencies import exigir_assinatura, get_current_user_id
from dtos.ciclo import CicloResponse, ParticipanteResponse
from dtos.convite import AceitarConviteRequest, ConviteResponse
from limiter import limiter
from services import convite_service

router = APIRouter()


@router.post("/ciclos/{ciclo_id}/convites", response_model=ConviteResponse, status_code=201)
@limiter.limit("10/minute")
def gerar_convite(
    request: Request,
    ciclo_id: int,
    db: Session = Depends(get_db, scope="function"),
    user_id: str = Depends(get_current_user_id),
):
    # Só o dono, com assinatura (conferida no service, depois do papel).
    codigo, expira_em = convite_service.gerar(db, ciclo_id, user_id)
    return ConviteResponse(codigo=codigo, expira_em=expira_em)


@router.delete("/ciclos/{ciclo_id}/convites", status_code=204)
@limiter.limit("20/minute")
def cancelar_convites(
    request: Request,
    ciclo_id: int,
    db: Session = Depends(get_db, scope="function"),
    user_id: str = Depends(get_current_user_id),
):
    convite_service.cancelar(db, ciclo_id, user_id)
    return Response(status_code=204)


@router.post(
    "/convites/aceitar",
    response_model=CicloResponse,
    dependencies=[Depends(exigir_assinatura)],
)
# Regra 5: 5 tentativas por minuto contra quem tenta adivinhar o código.
@limiter.limit("5/minute")
def aceitar_convite(
    request: Request,
    corpo: AceitarConviteRequest,
    db: Session = Depends(get_db, scope="function"),
    user_id: str = Depends(get_current_user_id),
):
    return convite_service.aceitar(db, corpo.codigo, user_id)


@router.get("/ciclos/{ciclo_id}/participantes", response_model=list[ParticipanteResponse])
@limiter.limit("60/minute")
def listar_participantes(
    request: Request,
    ciclo_id: int,
    db: Session = Depends(get_db, scope="function"),
    user_id: str = Depends(get_current_user_id),
):
    return convite_service.listar(db, ciclo_id, user_id)


@router.delete("/ciclos/{ciclo_id}/participantes/{participante_id}", status_code=204)
@limiter.limit("20/minute")
def remover_participante(
    request: Request,
    ciclo_id: int,
    participante_id: str,
    db: Session = Depends(get_db, scope="function"),
    user_id: str = Depends(get_current_user_id),
):
    convite_service.remover(db, ciclo_id, participante_id, user_id)
    return Response(status_code=204)
