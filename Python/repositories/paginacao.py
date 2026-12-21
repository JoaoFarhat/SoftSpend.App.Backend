import base64
import binascii
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Generic, TypeVar

from sqlalchemy import and_, or_

T = TypeVar("T")


@dataclass(frozen=True)
class Pagina(Generic[T]):
    itens: list[T]
    proximo_antes_de: str | None


class CursorInvalido(ValueError):
    pass


def _codificar_cursor(valor: datetime | None, item_id: int) -> str:
    conteudo = json.dumps(
        [1, valor.isoformat() if valor is not None else None, item_id],
        separators=(",", ":"),
    ).encode("ascii")
    return base64.urlsafe_b64encode(conteudo).decode("ascii").rstrip("=")


def _decodificar_cursor(cursor: str) -> tuple[datetime | None, int]:
    try:
        if not cursor or len(cursor) > 200:
            raise ValueError("tamanho inválido")
        preenchimento = "=" * (-len(cursor) % 4)
        bruto = base64.b64decode(
            cursor + preenchimento, altchars=b"-_", validate=True
        )
        dados = json.loads(bruto)
        if (
            not isinstance(dados, list)
            or len(dados) != 3
            or type(dados[0]) is not int
            or dados[0] != 1
        ):
            raise ValueError("formato inválido")
        texto, item_id = dados[1], dados[2]
        if texto is not None and not isinstance(texto, str):
            raise ValueError("data inválida")
        if (
            not isinstance(item_id, int)
            or isinstance(item_id, bool)
            or not 0 < item_id <= 2147483647
        ):
            raise ValueError("id inválido")
        valor = datetime.fromisoformat(texto) if texto is not None else None
    except (binascii.Error, TypeError, ValueError) as exc:
        raise CursorInvalido("Cursor inválido") from exc
    return valor, item_id


def validar_cursor(cursor: str) -> None:
    _decodificar_cursor(cursor)


def _depois_do_cursor_desc(campo, modelo, valor, cursor_id):
    if valor is None:
        return and_(campo.is_(None), modelo.id < cursor_id)
    return or_(
        campo < valor,
        and_(campo == valor, modelo.id < cursor_id),
        campo.is_(None),
    )


def paginar_desc(
    query,
    modelo,
    campo,
    antes_de: str | None = None,
    skip: int = 0,
    limit: int = 1000,
):
    if antes_de is not None:
        valor, cursor_id = _decodificar_cursor(antes_de)
        query = query.filter(
            _depois_do_cursor_desc(campo, modelo, valor, cursor_id)
        )
    itens = (
        query.order_by(campo.desc(), modelo.id.desc())
        .offset(skip)
        .limit(limit + 1)
        .all()
    )
    tem_proxima = len(itens) > limit
    itens = itens[:limit]
    proximo = None
    if tem_proxima and itens:
        proximo = _codificar_cursor(getattr(itens[-1], campo.key), itens[-1].id)
    return Pagina(itens=itens, proximo_antes_de=proximo)
