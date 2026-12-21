import logging
import os
import re
import time
import uuid

from fastapi import Request, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from slowapi.errors import RateLimitExceeded
from starlette.middleware.base import BaseHTTPMiddleware

from limiter import get_real_ip
from services.assinatura_service import AssinaturaNecessaria, ERRO_SEM_ASSINATURA
from services import export_service
from logging_config import request_id_var

logger = logging.getLogger(__name__)
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

HSTS_MAX_AGE = int(os.getenv("HSTS_MAX_AGE", "31536000"))

USER_AGENT_MAX_LEN = 200


def _user_agent(request: Request) -> str:
    # O header vem do cliente sem limite e entra em toda linha do app.log.
    return request.headers.get("User-Agent", "-")[:USER_AGENT_MAX_LEN]


class PacoteTemporarioMiddleware:
    """Rede de segurança para apagar o ZIP se a resposta nem chegar a começar.

    `_PacoteTemporarioResponse` já apaga o arquivo no `finally` do envio. Esta
    camada cobre a janela em que o pacote foi montado, mas uma dependência ou
    outro middleware falha antes do envio da resposta.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            estado = scope.get("state") or {}
            caminho = estado.get(export_service.CHAVE_PACOTE_TEMPORARIO)
            if caminho:
                export_service.apagar_pacote(caminho)


class RequestIDMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID")
        if not request_id or not REQUEST_ID_PATTERN.fullmatch(request_id):
            request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        token = request_id_var.set(request_id)

        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            request_id_var.reset(token)


class LoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        start = time.perf_counter()

        logger.info(
            "Request started",
            extra={
                "method": request.method,
                "path": request.url.path,
                "ip": self._get_client_ip(request),
                "user_agent": _user_agent(request),
            },
        )

        try:
            response = await call_next(request)
        except Exception:
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.error(
                "Request failed",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": 500,
                    "duration_ms": duration_ms,
                    "ip": self._get_client_ip(request),
                    "user_agent": _user_agent(request),
                },
            )
            raise

        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.info(
            "Request finished",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
                "ip": self._get_client_ip(request),
                "user_agent": _user_agent(request),
            },
        )

        return response

    def _get_client_ip(self, request: Request) -> str:
        return get_real_ip(request)


class EnforceHTTPSMiddleware(BaseHTTPMiddleware):
    """Redireciona HTTP para HTTPS quando o proxy informa X-Forwarded-Proto.

    Em producao o nginx/ALB termina TLS e repassa o protocolo real no header
    X-Forwarded-Proto. Requisicoes diretas (ex: health check local) nao tem esse
    header, entao nao sao redirecionadas — isso permite health checks HTTP
    internos sem quebrar o CI/deploy.
    """

    async def dispatch(self, request: Request, call_next):
        forwarded_proto = request.headers.get("X-Forwarded-Proto")
        is_https = request.url.scheme == "https" or forwarded_proto == "https"

        if not is_https and forwarded_proto == "http":
            https_url = str(request.url.replace(scheme="https"))
            response = RedirectResponse(url=https_url, status_code=308)
            response.headers["Strict-Transport-Security"] = (
                f"max-age={HSTS_MAX_AGE}; includeSubDomains"
            )
            return response

        response = await call_next(request)

        if is_https:
            response.headers["Strict-Transport-Security"] = (
                f"max-age={HSTS_MAX_AGE}; includeSubDomains"
            )

        return response


def get_request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "-")


def build_error_response(request: Request, status_code: int, message: str):
    return JSONResponse(
        status_code=status_code,
        content={
            "error": message,
            "request_id": get_request_id(request),
        },
    )


MENSAGEM_LIMITE_POR_MINUTO = (
    "Muitas tentativas em pouco tempo. Espere um minuto e tente de novo."
)


async def rate_limit_exceeded_handler(
    request: Request, exc: RateLimitExceeded
) -> Response:
    """429 do limite por minuto no formato dos outros erros da API.

    O handler padrão do slowapi respondia "Rate limit exceeded: ..." em
    inglês e sem `request_id`; este sai por `build_error_response` e
    mantém a injeção dos cabeçalhos de limite (`_inject_headers`), como
    o handler padrão fazia.
    """
    response = build_error_response(request, 429, MENSAGEM_LIMITE_POR_MINUTO)
    return request.app.state.limiter._inject_headers(
        response, request.state.view_rate_limit
    )


def setup_exception_handlers(app):
    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        if exc.status_code >= 500:
            logger.error(
                exc.detail,
                extra={
                    "status_code": exc.status_code,
                    "path": request.url.path,
                },
            )
        else:
            logger.warning(
                exc.detail,
                extra={
                    "status_code": exc.status_code,
                    "path": request.url.path,
                },
            )
        return build_error_response(request, exc.status_code, exc.detail)

    @app.exception_handler(AssinaturaNecessaria)
    async def assinatura_necessaria_handler(
        request: Request, exc: AssinaturaNecessaria
    ):
        logger.info(
            ERRO_SEM_ASSINATURA,
            extra={"status_code": 403, "path": request.url.path},
        )
        # `detail` é o contrato com o app; `error` e `request_id` mantêm o
        # formato dos outros erros da API.
        return JSONResponse(
            status_code=403,
            content={
                "detail": ERRO_SEM_ASSINATURA,
                "error": ERRO_SEM_ASSINATURA,
                "request_id": get_request_id(request),
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        logger.warning(
            "Validation error",
            extra={
                "path": request.url.path,
                # `input` (o valor enviado), `msg`, `ctx` e `url` nunca vao
                # para o log: o `input` de um erro no corpo traria ate a
                # senha digitada. So `loc` e `type` identificam o campo.
                "errors": [
                    {"loc": erro.get("loc"), "type": erro.get("type")}
                    for erro in exc.errors()
                ],
            },
        )
        # Nome do campo recusado: ultimo item de texto de cada `loc`
        # (("body", 0, "data") -> "data"), sem repeticao e na ordem dos erros.
        # O valor enviado (`input`) e o `ctx` nunca vao para o corpo.
        campos = []
        for erro in exc.errors():
            for item in reversed(erro.get("loc") or ()):
                if isinstance(item, str):
                    if item not in campos:
                        campos.append(item)
                    break
        return JSONResponse(
            status_code=422,
            content={
                "error": "Dados de entrada invalidos",
                "request_id": get_request_id(request),
                "campos": campos,
            },
        )

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        logger.exception(
            "Unhandled exception",
            extra={
                "path": request.url.path,
            },
        )
        return build_error_response(request, 500, "Erro interno no servidor")
