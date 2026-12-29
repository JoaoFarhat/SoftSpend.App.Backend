import logging
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Query
from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session
from database import get_db
from dependencies import exigir_assinatura, get_current_user_id
from dtos.ciclo import CicloResponse, CicloRequest, RelatorioEmailRequest
from repositories import auth_repository
from services import ciclo_service, email_service, export_service, limite_email
from limiter import limiter
from controllers.paginacao import HEADER_PROXIMO_ANTES_DE

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/ciclos", response_model=CicloResponse)
@limiter.limit("20/minute")
def criar_ciclo(request: Request, ciclo: CicloRequest, db: Session = Depends(get_db, scope="function"), user_id: str = Depends(get_current_user_id)):
    # A assinatura é conferida dentro do service, só depois da busca por
    # `client_id`: o reenvio de um ciclo que já existe nunca é bloqueado
    # (`docs/assinatura.md` §3.3).
    return ciclo_service.criar_ciclo(db, ciclo, user_id)


@router.get("/usuario/ciclos/resumo", response_model=list[CicloResponse])
@limiter.limit("60/minute")
def get_ciclos_resumo(
    request: Request,
    response: Response,
    antes_de: int | None = Query(None, gt=0),
    skip: int = Query(0, ge=0),
    limit: int = Query(1000, ge=1, le=1000),
    # Viagem compartilhada (regra 7): sem ele, só as próprias, como sempre —
    # o app publicado trata tudo o que vem aqui como dele. Só o app novo manda.
    compartilhadas: bool = Query(False),
    db: Session = Depends(get_db, scope="function"),
    user_id: str = Depends(get_current_user_id),
):
    pagina = ciclo_service.get_ciclos_resumo(
        db, user_id, antes_de=antes_de, skip=skip, limit=limit, compartilhadas=compartilhadas
    )
    if pagina.proximo_antes_de is not None:
        response.headers[HEADER_PROXIMO_ANTES_DE] = str(pagina.proximo_antes_de)
    return pagina.ciclos


@router.get("/ciclos/{ciclo_id}", response_model=CicloResponse)
@limiter.limit("60/minute")
def get_ciclo(request: Request, ciclo_id: int, db: Session = Depends(get_db, scope="function"), user_id: str = Depends(get_current_user_id)):
    return ciclo_service.ler_ciclo(db, ciclo_id, user_id)


ERRO_PACOTE_GRANDE = "pacote_grande_demais"
ERRO_TENTE_DE_NOVO = "tente_de_novo"


class _PacoteTemporarioResponse(FileResponse):
    """Envia o ZIP do disco e apaga o arquivo no fim, mesmo se o envio cair.

    O `background` do `FileResponse` nao roda quando o cliente desconecta no
    meio (o `send` levanta antes); o `finally` roda sempre.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raw_headers[:] = [
            (nome, valor) for nome, valor in self.raw_headers if nome.lower() != b"accept-ranges"
        ]

    async def __call__(self, scope, receive, send):
        escopo = dict(scope)
        escopo["headers"] = [
            (nome, valor)
            for nome, valor in scope.get("headers", [])
            if nome.lower() not in (b"range", b"if-range")
        ]
        try:
            await super().__call__(escopo, receive, send)
        finally:
            export_service.apagar_pacote(self.path)


def _so_pacote_zip_conta(request: Request) -> bool:
    # O limite de 5 por hora e so do ZIP; PDF e CSV ficam isentos.
    return request.query_params.get("formato") != "zip"


def _disposicao(nome: str) -> str:
    return f"attachment; filename*=UTF-8''{quote(nome)}"


def _responder_pacote(ciclo, request: Request, user_id: str) -> FileResponse:
    try:
        caminho = export_service.gerar_zip(ciclo, quem_pediu=user_id)
    except export_service.ArmazenamentoIndisponivel:
        raise HTTPException(status_code=503, detail="Armazenamento de comprovantes indisponível")
    except export_service.PacoteGrandeDemais:
        raise HTTPException(status_code=413, detail=ERRO_PACOTE_GRANDE)
    except export_service.PacoteOcupado:
        raise HTTPException(status_code=503, detail=ERRO_TENTE_DE_NOVO)

    # Se algo falhar depois da montagem e antes do envio, o middleware externo
    # apaga este caminho; num envio normal, o `finally` da resposta apaga antes.
    setattr(request.state, export_service.CHAVE_PACOTE_TEMPORARIO, caminho)
    try:
        return _PacoteTemporarioResponse(
            caminho,
            media_type="application/zip",
            headers={
                "Content-Disposition": _disposicao(export_service.nome_arquivo(ciclo, "zip")),
                # O nginx repassa o arquivo sem guardar uma copia no disco dele.
                "X-Accel-Buffering": "no",
            },
        )
    except BaseException:
        export_service.apagar_pacote(caminho)
        raise


@router.get("/ciclos/{ciclo_id}/export", dependencies=[Depends(exigir_assinatura)])
# Gerar PDF com comprovantes envolve varios downloads do bucket; limite mais
# apertado que as leituras normais.
@limiter.limit("10/minute")
# Pacote ZIP: limite proprio por usuario (docs/pacote-zip.md, regra 6).
@limiter.limit("5/hour", exempt_when=_so_pacote_zip_conta)
def exportar_ciclo(
    request: Request,
    ciclo_id: int,
    formato: str = Query("pdf", pattern="^(pdf|csv|zip)$"),
    comprovantes: str = Query("imagem", pattern="^(imagem|link|nenhum)$"),
    db: Session = Depends(get_db, scope="function"),
    user_id: str = Depends(get_current_user_id),
):
    """Relatorio dos gastos do ciclo.

    Handler sincrono de proposito: boto3, Pillow e ReportLab sao bloqueantes,
    entao o FastAPI executa isso no threadpool. Como `async def`, uma exportacao
    longa travaria o event loop e, com ele, a API inteira.

    `formato=zip` devolve o pacote com PDF, CSV e as notas originais
    (`docs/pacote-zip.md`); `comprovantes` nao vale para ele.
    """
    ciclo = ciclo_service.get_user_ciclo_by_id(db, ciclo_id, user_id)
    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")

    if formato == "zip":
        return _responder_pacote(ciclo, request, user_id)

    if formato == "csv":
        conteudo = export_service.gerar_csv(ciclo, quem_pediu=user_id)
        media_type = "text/csv; charset=utf-8"
    else:
        conteudo = export_service.gerar_pdf(
            ciclo, comprovantes=comprovantes, quem_pediu=user_id
        )
        media_type = "application/pdf"

    nome = export_service.nome_arquivo(ciclo, formato)

    return Response(
        content=conteudo,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(nome)}",
            "Content-Length": str(len(conteudo)),
        },
    )


ERRO_EMAIL_INDISPONIVEL = "email_unavailable"
ERRO_EMAIL_FALHOU = "email_send_failed"
ERRO_ANEXO_GRANDE = "anexo_grande_demais"


@router.post(
    "/ciclos/{ciclo_id}/export/email",
    status_code=204,
    dependencies=[Depends(exigir_assinatura)],
)
@limiter.limit("5/minute")
def enviar_relatorio_por_email(
    request: Request,
    ciclo_id: int,
    corpo: RelatorioEmailRequest,
    db: Session = Depends(get_db, scope="function"),
    user_id: str = Depends(get_current_user_id),
):
    """Envia o relatorio do ciclo (PDF sem links ou CSV) para um e-mail.

    `docs/relatorio-por-email.md`. Sincrono pelo mesmo motivo do export
    (ReportLab, boto3). O destinatario nunca vai para o log.
    """
    if not email_service.relatorio_habilitado():
        raise HTTPException(status_code=503, detail=ERRO_EMAIL_INDISPONIVEL)

    ciclo = ciclo_service.get_user_ciclo_by_id(db, ciclo_id, user_id)
    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")
    usuario = auth_repository.buscar_por_id(db, user_id)
    if not usuario:
        raise HTTPException(status_code=404, detail="Usuario nao encontrado")

    limite_email.conferir_vaga(db, user_id)

    if corpo.formato == "csv":
        anexo = export_service.gerar_csv(ciclo, quem_pediu=user_id)
        tipo = "text/csv"
    else:
        anexo = export_service.gerar_pdf(ciclo, links=False, quem_pediu=user_id)
        tipo = "application/pdf"
    if len(anexo) > email_service.RELATORIO_MAX_BYTES:
        raise HTTPException(status_code=413, detail=ERRO_ANEXO_GRANDE)

    # Tudo o que o e-mail precisa sai do ORM antes do commit da cota, que
    # expira os objetos carregados.
    dados = {
        "para": str(corpo.email),
        "responder_para": usuario.email,
        "nome": usuario.nome,
        "titulo": ciclo.titulo,
        "periodo": ciclo.periodo,
        "anexo": anexo,
        "nome_anexo": export_service.nome_arquivo(ciclo, corpo.formato),
        "tipo_anexo": tipo,
    }
    ciclo_id_log = ciclo.id

    dia = limite_email.contar(db, user_id)
    inicio = time.monotonic()
    try:
        email_service.enviar_relatorio(**dados)
    except email_service.FalhaEnvioEmail:
        limite_email.devolver(db, user_id, dia)
        raise HTTPException(status_code=503, detail=ERRO_EMAIL_FALHOU)

    logger.info(
        "Relatorio enviado por e-mail: ciclo %s, %s, %d bytes, %.1f s",
        ciclo_id_log,
        corpo.formato,
        len(anexo),
        time.monotonic() - inicio,
    )
    return Response(status_code=204)


@router.delete("/ciclos/{ciclo_id}", status_code=204)
@limiter.limit("20/minute")
def delete_ciclo(request: Request, ciclo_id: int, db: Session = Depends(get_db, scope="function"), user_id: str = Depends(get_current_user_id)):
    ciclo_service.delete_ciclo(db, ciclo_id, user_id)
    return None
    

@router.put("/ciclos/{ciclo_id}", response_model=CicloResponse)
@limiter.limit("20/minute")
def update_ciclo(request: Request, ciclo_id: int, ciclo_request: CicloRequest, db: Session = Depends(get_db, scope="function"), user_id: str = Depends(get_current_user_id)):
    return ciclo_service.update_ciclo(db, ciclo_id, user_id, ciclo_request)
