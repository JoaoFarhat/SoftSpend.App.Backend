from fastapi import HTTPException, Response

from repositories.paginacao import CursorInvalido, validar_cursor

HEADER_PROXIMO_ANTES_DE = "X-Proximo-Antes-De"


def validar_antes_de(antes_de: str | None) -> str | None:
    if antes_de is None:
        return None
    try:
        validar_cursor(antes_de)
    except CursorInvalido:
        raise HTTPException(status_code=422, detail="Cursor inválido") from None
    return antes_de


def responder_pagina(response: Response, pagina):
    if pagina.proximo_antes_de is not None:
        response.headers[HEADER_PROXIMO_ANTES_DE] = pagina.proximo_antes_de
    return pagina.itens
