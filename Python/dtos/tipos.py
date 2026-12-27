from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Annotated

from pydantic import PlainSerializer, field_validator


def arredondar_monetario(v) -> Decimal:
    """Converte um valor para Decimal monetário (2 casas decimais).

    Levanta ValueError para entradas inválidas, permitindo que o Pydantic
    vire um erro de validação HTTP 422 em vez de um 500.
    """
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
        if not d.is_finite():
            raise ValueError("Valor monetário inválido")
        return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except Exception as exc:
        raise ValueError("Valor monetário inválido") from exc


# Decimal que serializa como número JSON (float) para compatibilidade com o
# app iOS, que decodifica os campos monetários como Decimal a partir de números.
Dinheiro = Annotated[
    Decimal,
    PlainSerializer(lambda v: float(v), return_type=float, when_used="json"),
]


def validador_monetario(*campos: str):
    """Cria um field_validator 'before' para campos monetários."""

    @field_validator(*campos, mode="before")
    @classmethod
    def _validar(cls, v):
        return arredondar_monetario(v)

    return _validar


# Moedas que o app sabe lançar: a lista do `temMoedaEstrangeira` do app, mais o
# Real. Viagem sem moeda é "BRL"; gasto em moeda estrangeira guarda a moeda, o
# valor nela e a cotação usada (reais por 1 unidade), mas `valor` segue em
# reais e é o único que soma nos totais.
MOEDA_PADRAO = "BRL"
MOEDAS_ACEITAS = frozenset(
    {
        "BRL", "USD", "EUR", "GBP", "JPY", "ARS", "UYU", "PYG",
        "CLP", "COP", "MXN", "CAD", "AUD", "CHF", "CNY",
    }
)

# Marca de quem pagou o gasto. Vazio (NULL/ausência) significa "não
# informado"; só PROPRIO entra no total "a reembolsar".
PAGO_POR_PROPRIO = "PROPRIO"
PAGO_POR_EMPRESA = "EMPRESA"
PAGO_POR_ADIANTAMENTO = "ADIANTAMENTO"
PAGO_POR_ACEITOS = frozenset(
    {PAGO_POR_PROPRIO, PAGO_POR_EMPRESA, PAGO_POR_ADIANTAMENTO}
)

CASAS_COTACAO = Decimal("0.000001")


def validar_moeda(v):
    """Código de moeda em maiúsculas e dentro de `MOEDAS_ACEITAS` (ou None)."""
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("Moeda inválida")
    codigo = v.strip().upper()
    if codigo not in MOEDAS_ACEITAS:
        raise ValueError("Moeda não aceita")
    return codigo


def arredondar_cotacao(v) -> Decimal:
    """Cotação com 6 casas (ROUND_HALF_UP); ValueError vira 422."""
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
        if not d.is_finite():
            raise ValueError("Cotação inválida")
        return d.quantize(CASAS_COTACAO, rounding=ROUND_HALF_UP)
    except Exception as exc:
        raise ValueError("Cotação inválida") from exc


# Cotação sai como texto com 6 casas ("5.432100"): float perderia casas.
Cotacao = Annotated[
    Decimal,
    PlainSerializer(
        lambda v: str(v.quantize(CASAS_COTACAO, rounding=ROUND_HALF_UP)),
        return_type=str,
        when_used="json",
    ),
]


def validador_utc(*campos: str):
    """`field_validator` 'before': datas do banco (UTC sem fuso) saem com fuso."""

    @field_validator(*campos, mode="before")
    @classmethod
    def _validar(cls, v):
        if isinstance(v, datetime) and v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v

    return _validar


def validador_hora_tolerante(*campos: str):
    """`field_validator` 'wrap': hora ilegível vira `None`, nunca 422.

    Usado no `criado_em` do gasto e da viagem (`docs/hora-do-gasto.md`): a
    hora do lançamento corrige e nunca recusa, porque um 422 deixaria o
    gasto parado na fila do app. `None` faz o servidor usar a própria hora
    (`services/hora_do_lancamento.py`).
    """

    @field_validator(*campos, mode="wrap")
    @classmethod
    def _validar(cls, v, handler):
        try:
            return handler(v)
        except ValueError:
            # `ValidationError` do pydantic é subclasse de ValueError.
            return None

    return _validar
