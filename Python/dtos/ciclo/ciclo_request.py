from datetime import datetime
from decimal import Decimal
from typing import Optional
from pydantic import BaseModel, Field, field_validator

from dtos.tipos import (
    arredondar_monetario,
    validador_hora_tolerante,
    validador_monetario,
    validar_moeda,
)


class CicloRequest(BaseModel):
    client_id: Optional[str] = Field(default=None, max_length=50)
    valor_total: Decimal = Field(..., gt=0, max_digits=10, decimal_places=2)
    periodo: str = Field(..., min_length=1, max_length=100)
    diaria: Decimal = Field(..., gt=0, max_digits=10, decimal_places=2)
    titulo: str = Field(..., min_length=1, max_length=100)
    # Moeda da viagem (só informativa: os valores seguem em reais). Ausente no
    # POST vira "BRL"; ausente no PUT mantém a gravada; `null` no PUT volta a
    # "BRL" (ver `ciclo_repository.update_ciclo`).
    moeda: Optional[str] = None
    # Hora em que o aparelho criou a viagem (`docs/hora-do-gasto.md`). Só o
    # POST lê, com o limite de `services/hora_do_lancamento.py` (nunca 422);
    # o PUT ignora a chave.
    criado_em: Optional[datetime] = None

    _arredondar = validador_monetario("valor_total", "diaria")
    _hora = validador_hora_tolerante("criado_em")

    @field_validator("moeda", mode="before")
    @classmethod
    def _validar_moeda(cls, v):
        return validar_moeda(v)

    @field_validator("periodo", "titulo")
    @classmethod
    def nao_somente_espacos(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Campo não pode conter apenas espaços")
        return v.strip()
