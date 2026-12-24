import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import iter_route_contexts
from sqlalchemy.orm import Session
from sqlalchemy import text
from database import get_db
from controllers.ciclo_controller import (
    HEADER_PROXIMO_ANTES_DE,
    router as ciclo_router,
)
from controllers.dia_controller import router as dia_router
from controllers.gasto_controller import router as gasto_router
from controllers.auth_controller import router as auth_router
from controllers.open_finance_controller import router as open_finance_router
from controllers.fatura_controller import router as fatura_router
from controllers.assinatura_controller import router as assinatura_router
from controllers.cotacao_controller import router as cotacao_router
from controllers.convite_controller import router as convite_router
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from limiter import limiter, get_real_ip
from logging_config import setup_logging
from middlewares import (
    RequestIDMiddleware,
    LoggingMiddleware,
    EnforceHTTPSMiddleware,
    PacoteTemporarioMiddleware,
    rate_limit_exceeded_handler,
    setup_exception_handlers,
)
from services import (
    comprovante_cleanup,
    email_service,
    export_service,
    pluggy_eventos_service,
)

setup_logging()
logger = logging.getLogger(__name__)


DOCS_ENABLED = os.getenv("DOCS_ENABLED", "false").lower() == "true"
OPEN_FINANCE_ENABLED = (
    os.getenv("OPEN_FINANCE_ENABLED", "false").lower() == "true"
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Pacote ZIP que sobrou de uma queda no meio do envio (docs/pacote-zip.md,
    # regra 8). Falha aqui nao pode impedir a API de subir.
    try:
        export_service.limpar_temporarios()
    except Exception as erro:
        logger.warning("Falha ao limpar pacotes temporarios: %s", type(erro).__name__)
    # Worker dos eventos do webhook do Pluggy (`pluggy_eventos_service`): ao
    # subir já processa o que ficou pendente do processo anterior.
    tarefa = None
    if OPEN_FINANCE_ENABLED:
        tarefa = pluggy_eventos_service.iniciar_worker()
    try:
        yield
    finally:
        if tarefa is not None:
            await pluggy_eventos_service.parar_worker(tarefa)


class FastAPIRotasAchatadas(FastAPI):
    @property
    def routes(self):
        return [contexto.route for contexto in iter_route_contexts(self.router.routes)]


app = FastAPIRotasAchatadas(
    lifespan=lifespan,
    strict_content_type=False,
    docs_url="/docs" if DOCS_ENABLED else None,
    redoc_url="/redoc" if DOCS_ENABLED else None,
    openapi_url="/openapi.json" if DOCS_ENABLED else None,
)

ALLOWED_ORIGINS_STR = os.getenv("ALLOWED_ORIGINS", "https://softspend.com.br")
ALLOWED_ORIGINS = [o.strip() for o in ALLOWED_ORIGINS_STR.split(",") if o.strip()]

app.add_middleware(LoggingMiddleware)
app.add_middleware(EnforceHTTPSMiddleware)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(SlowAPIMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[HEADER_PROXIMO_ANTES_DE],
)
# Último registrado é o primeiro por onde a requisição passa: a limpeza fica
# por fora de todos os middlewares e roda mesmo quando um deles falha.
app.add_middleware(PacoteTemporarioMiddleware)

app.include_router(ciclo_router)
app.include_router(dia_router)
app.include_router(gasto_router)
app.include_router(auth_router)
# A leitura de fatura não depende do Open Finance: fica sempre registrada.
app.include_router(fatura_router)
app.include_router(assinatura_router)
app.include_router(cotacao_router)
app.include_router(convite_router)
if OPEN_FINANCE_ENABLED:
    app.include_router(open_finance_router)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
setup_exception_handlers(app)


@app.get("/api/features")
def features():
    return {
        "open_finance": OPEN_FINANCE_ENABLED,
        # Lida a cada pedido: ligar/desligar o envio não exige reinício
        # (docs/relatorio-por-email.md). Só `true` com `EMAIL_REMETENTE`.
        "email_relatorio": email_service.relatorio_habilitado(),
    }


def _healthcheck_local(request: Request) -> bool:
    # O health check do deploy vai direto ao uvicorn (127.0.0.1:8000); levar
    # 429 ali quebraria o retry do deploy.yml.
    return get_real_ip(request) in ("127.0.0.1", "::1")


@app.get("/health", include_in_schema=False)
@limiter.limit("30/minute", key_func=get_real_ip, exempt_when=_healthcheck_local)
def health_check(request: Request, db: Session = Depends(get_db, scope="function")):
    try:
        db.execute(text("SELECT 1"))
        return JSONResponse(content={"status": "ok"})
    except Exception as exc:
        logger.error("Health check falhou: %s", exc)
        raise HTTPException(status_code=503, detail="Database unavailable")
