from typing import List
from pydantic import BaseModel, ConfigDict
from dtos.dia.dia_response import DiaResponse
from dtos.tipos import Dinheiro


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

    model_config = ConfigDict(from_attributes=True)
