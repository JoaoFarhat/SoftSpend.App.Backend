from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from enums.categoria_enum import Categoria
from dtos.tipos import (
    MOEDA_PADRAO,
    PAGO_POR_ACEITOS,
    arredondar_cotacao,
    arredondar_monetario,
    validador_hora_tolerante,
    validador_monetario,
    validar_moeda,
)

# Diferença máxima aceita entre `valor` e `valor_original × cotacao`
# arredondado: o app pode arredondar a conta de um jeito um pouco diferente.
TOLERANCIA_CONVERSAO = Decimal("0.01")

CAMPOS_MOEDA = ("moeda_original", "valor_original", "cotacao")


def valor_bate_conversao(
    valor: Decimal,
    valor_original: Decimal | None,
    cotacao: Decimal | None,
) -> bool:
    """Se `valor` em reais bate com `valor_original × cotacao`.

    Mesma conta exigida do corpo do gasto: conversão com 2 casas,
    `ROUND_HALF_UP` e tolerância de um centavo. Sem os dois fatores não há
    como conferir, então não bate.
    """
    if valor_original is None or cotacao is None:
        return False
    convertido = (valor_original * cotacao).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return abs(valor - convertido) <= TOLERANCIA_CONVERSAO


class GastoRequest(BaseModel):
    client_id: Optional[str] = Field(default=None, max_length=50)
    titulo: str = Field(..., min_length=1, max_length=100)
    valor: Decimal = Field(..., gt=0, max_digits=10, decimal_places=2)
    categoria: Categoria
    dia_id: Optional[int] = Field(default=None, gt=0)
    # Gasto lançado em moeda estrangeira: a moeda, o valor nela e a cotação
    # usada (reais por 1 unidade). Os três juntos ou nenhum. `valor` continua
    # em reais e é o que soma nos totais. No PUT, chave presente regrava e
    # `null` limpa; sem nenhuma, o gravado só fica se ainda bater com o valor
    # (ver `gasto_service.atualizar_gasto`).
    moeda_original: Optional[str] = None
    valor_original: Optional[Decimal] = Field(
        default=None, gt=0, max_digits=12, decimal_places=2
    )
    cotacao: Optional[Decimal] = Field(
        default=None, gt=0, max_digits=14, decimal_places=6
    )
    # Quem pagou: PROPRIO, EMPRESA ou ADIANTAMENTO. Ausente/`null` é
    # "não informado"; no PUT, sem a chave mantém e `null` limpa.
    pago_por: Optional[str] = Field(default=None, max_length=12)
    # Hora em que o aparelho lançou (`docs/hora-do-gasto.md`). Só o POST lê:
    # o servidor confere o limite (`services/hora_do_lancamento.py`) e nunca
    # recusa; o PUT ignora a chave.
    criado_em: Optional[datetime] = None

    _arredondar = validador_monetario("valor")
    _hora = validador_hora_tolerante("criado_em")

    @field_validator("moeda_original", mode="before")
    @classmethod
    def _validar_moeda_original(cls, v):
        return validar_moeda(v)

    @field_validator("valor_original", mode="before")
    @classmethod
    def _arredondar_valor_original(cls, v):
        return None if v is None else arredondar_monetario(v)

    @field_validator("cotacao", mode="before")
    @classmethod
    def _arredondar_cotacao(cls, v):
        return None if v is None else arredondar_cotacao(v)

    @field_validator("pago_por")
    @classmethod
    def _validar_pago_por(cls, v):
        if v is None:
            return None
        if v not in PAGO_POR_ACEITOS:
            raise ValueError("pago_por inválido")
        return v

    @field_validator("titulo")
    @classmethod
    def nao_somente_espacos(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Campo não pode conter apenas espaços")
        return v.strip()

    @model_validator(mode="after")
    def _conferir_conversao(self):
        preenchidos = [getattr(self, c) is not None for c in CAMPOS_MOEDA]
        if not any(preenchidos):
            return self
        if not all(preenchidos):
            raise ValueError(
                "moeda_original, valor_original e cotacao vão juntos"
            )
        if self.moeda_original == MOEDA_PADRAO:
            raise ValueError("moeda_original não pode ser BRL")
        if not valor_bate_conversao(self.valor, self.valor_original, self.cotacao):
            raise ValueError(
                "valor não bate com valor_original × cotacao"
            )
        return self

    def mexe_na_moeda(self) -> bool:
        """Se o corpo trouxe alguma das chaves de moeda (mesmo `null`)."""
        return any(c in self.model_fields_set for c in CAMPOS_MOEDA)
