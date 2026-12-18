import logging

from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session
import filetype
from database import get_db
from dependencies import exigir_assinatura, get_current_user_id
from dtos.gasto import GastoDetalheResponse, GastoResponse, GastoRequest, GastoExtraidoResponse
from services import gasto_service, limite_ia, ocr_service, storage_service
from limiter import limiter

logger = logging.getLogger(__name__)
router = APIRouter()

TAMANHO_MAXIMO_IMAGEM = 5 * 1024 * 1024
# Recibo em PDF (ex: Uber) costuma ser maior que uma foto de cupom.
TAMANHO_MAXIMO_PDF = 10 * 1024 * 1024
# A foto da nota que o app guarda chega a 9 MB (`NotaFiscal.tamanhoMaximo`):
# na rota do comprovante a imagem tem o mesmo teto do PDF.
TAMANHO_MAXIMO_IMAGEM_COMPROVANTE = TAMANHO_MAXIMO_PDF


@router.post("/dias/{dia_id}/gastos", response_model=GastoResponse)
@limiter.limit("300/minute")
def criar_gasto(request: Request, dia_id: int, gasto: GastoRequest, db: Session = Depends(get_db), user_id: str = Depends(get_current_user_id)):
    return gasto_service.criar_gasto(db, dia_id, gasto, user_id)


@router.get("/gastos/{gasto_id}", response_model=GastoDetalheResponse)
@limiter.limit("60/minute")
def buscar_gasto(request: Request, gasto_id: int, db: Session = Depends(get_db), user_id: str = Depends(get_current_user_id)):
    return gasto_service.buscar_gasto(db, gasto_id, user_id)


@router.put("/gastos/{gasto_id}", response_model=GastoResponse)
@limiter.limit("300/minute")
def atualizar_gasto(request: Request, gasto_id: int, gasto: GastoRequest, db: Session = Depends(get_db), user_id: str = Depends(get_current_user_id)):
    return gasto_service.atualizar_gasto(db, gasto_id, gasto, user_id)


@router.delete("/gastos/{gasto_id}", status_code=204)
@limiter.limit("120/minute")
def deletar_gasto(request: Request, gasto_id: int, db: Session = Depends(get_db), user_id: str = Depends(get_current_user_id)):
    return gasto_service.remover_gasto(db, gasto_id, user_id)


MIME_TYPES_PERMITIDOS = {"image/jpeg", "image/jpg", "image/png", "image/webp"}
MIME_TYPE_PDF = "application/pdf"


def _limite_para(content_type: str, tamanho_maximo_imagem: int) -> tuple[int, str]:
    if content_type == MIME_TYPE_PDF:
        return TAMANHO_MAXIMO_PDF, "PDF muito grande (max 10MB)"
    maximo_mb = tamanho_maximo_imagem // (1024 * 1024)
    return tamanho_maximo_imagem, f"Imagem muito grande (max {maximo_mb}MB)"


async def _ler_arquivo(
    arquivo: UploadFile,
    permitir_pdf: bool = False,
    tamanho_maximo_imagem: int = TAMANHO_MAXIMO_IMAGEM,
) -> tuple[bytes, str]:
    """Le e valida o upload, devolvendo o conteudo e o MIME real (magic bytes).

    O MIME declarado pelo client serve so para a rejeicao antecipada; o tipo
    que vale e o detectado pelos magic bytes.
    """
    tipos_aceitos = set(MIME_TYPES_PERMITIDOS)
    if permitir_pdf:
        tipos_aceitos.add(MIME_TYPE_PDF)

    if permitir_pdf:
        erro_tipo = "Arquivo deve ser uma imagem (JPEG, PNG ou WEBP) ou um PDF"
    else:
        erro_tipo = "Arquivo deve ser uma imagem (JPEG, PNG ou WEBP)"

    if not arquivo.content_type or arquivo.content_type not in tipos_aceitos:
        raise HTTPException(status_code=400, detail=erro_tipo)

    tamanho_maximo, erro_tamanho = _limite_para(
        arquivo.content_type, tamanho_maximo_imagem
    )

    # Aborta o mais cedo possível se o client declarar Content-Length
    if arquivo.size is not None and arquivo.size > tamanho_maximo:
        raise HTTPException(status_code=413, detail=erro_tamanho)

    # Lê em chunks para não carregar arquivos gigantes inteiros em memória/disco
    # caso o Content-Length esteja ausente ou seja mentiroso. O bytearray
    # evita a cópia quadrática de `bytes += chunk` em arquivos de ~10 MB.
    conteudo = bytearray()
    chunk_size = 64 * 1024
    while True:
        chunk = await arquivo.read(chunk_size)
        if not chunk:
            break
        conteudo += chunk
        if len(conteudo) > tamanho_maximo:
            raise HTTPException(status_code=413, detail=erro_tamanho)

    kind = filetype.guess(conteudo)
    if kind is None or kind.mime not in tipos_aceitos:
        raise HTTPException(status_code=400, detail="Conteúdo do arquivo não corresponde ao tipo declarado")

    # O limite depende do tipo real, nao do declarado, senao um PDF renomeado
    # como imagem escaparia do limite menor.
    tamanho_maximo_real, erro_tamanho_real = _limite_para(
        kind.mime, tamanho_maximo_imagem
    )
    if len(conteudo) > tamanho_maximo_real:
        raise HTTPException(status_code=413, detail=erro_tamanho_real)

    return bytes(conteudo), kind.mime


@router.post(
    "/gastos/extrair",
    response_model=GastoExtraidoResponse,
    dependencies=[Depends(exigir_assinatura)],
)
@limiter.limit("20/minute")
async def extrair_gasto_de_imagem(
    request: Request,
    imagem: UploadFile = File(...),
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    conteudo, mime = await _ler_arquivo(imagem, permitir_pdf=True)

    dia_contado = None
    try:
        # O OCR so aceita imagem, entao um recibo em PDF entra pela primeira
        # pagina rasterizada.
        if mime == MIME_TYPE_PDF:
            conteudo = await run_in_threadpool(
                storage_service.pdf_primeira_pagina_para_jpeg, conteudo
            )

        # Teto diário por usuário: depois da validação e da rasterização
        # (arquivo recusado não gasta cota), antes da chamada ao Claude.
        dia_contado = await run_in_threadpool(
            limite_ia.contar, db, user_id, limite_ia.COMPROVANTE
        )
        dados = await run_in_threadpool(ocr_service.extrair_gasto_da_imagem, conteudo)
        return dados
    except HTTPException:
        raise
    except ocr_service.SemRespostaClaude as e:
        # A leitura não aconteceu (sem chave, sem crédito, chave inválida,
        # 429, Claude fora do ar, rede ou imagem que não abriu): 422 e a vaga
        # volta no mesmo dia
        # do `contar` (a virada UTC pode ter passado durante a chamada).
        await run_in_threadpool(
            limite_ia.devolver,
            db,
            user_id,
            limite_ia.COMPROVANTE,
            hoje=dia_contado,
        )
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception:
        logger.exception("Falha ao ler comprovante")
        raise HTTPException(status_code=500, detail="Erro ao processar imagem")


@router.post("/gastos/{gasto_id}/comprovante", response_model=GastoResponse)
@limiter.limit("120/minute")
async def anexar_comprovante(
    request: Request,
    gasto_id: int,
    imagem: UploadFile = File(...),
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    conteudo, mime = await _ler_arquivo(
        imagem,
        permitir_pdf=True,
        tamanho_maximo_imagem=TAMANHO_MAXIMO_IMAGEM_COMPROVANTE,
    )

    return await run_in_threadpool(
        gasto_service.anexar_comprovante, db, gasto_id, conteudo, mime, user_id
    )


@router.delete("/gastos/{gasto_id}/comprovante", response_model=GastoResponse)
@limiter.limit("120/minute")
def remover_comprovante(request: Request, gasto_id: int, db: Session = Depends(get_db), user_id: str = Depends(get_current_user_id)):
    return gasto_service.remover_comprovante(db, gasto_id, user_id)
