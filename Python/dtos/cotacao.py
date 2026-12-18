from datetime import date

from pydantic import BaseModel

from dtos.tipos import Cotacao


class CotacaoResponse(BaseModel):
    moeda: str
    # Texto com 6 casas, como a cotação gravada no gasto.
    cotacao: Cotacao
    data: date
    fonte: str = "PTAX"
