from decimal import Decimal
from typing import List

from pydantic import BaseModel, ConfigDict, model_validator
from dtos.dia.dia_response import DiaResponse
from dtos.tipos import Dinheiro, PAGO_POR_PROPRIO


class CicloResponse(BaseModel):
    id: int
    client_id: str | None
    valor_total: Dinheiro
    gasto_total: Dinheiro
    diaria: Dinheiro
    titulo: str
    periodo: str
    moeda: str = "BRL"
    dias: List[DiaResponse]
    a_reembolsar: Dinheiro = Decimal("0.00")

    @model_validator(mode="after")
    def calcular_a_reembolsar(self):
        # Soma dos gastos já validados/carregados na resposta; não toca
        # nos objetos do SQLAlchemy e não pode disparar SELECT novo.
        total = Decimal("0.00")
        for dia in self.dias:
            for gasto in dia.gastos:
                if gasto.pago_por == PAGO_POR_PROPRIO:
                    total += gasto.valor
        self.a_reembolsar = total
        return self

    model_config = ConfigDict(from_attributes=True)
