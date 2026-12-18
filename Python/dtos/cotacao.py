from datetime import date

from pydantic import BaseModel

from dtos.tipos import Cotacao


class CotacaoResponse(BaseModel):
    """Cotação de venda sugerida ao gasto (`docs/cotacao-do-dia.md`)."""

    moeda: str
    # Texto com 6 casas, como a cotação gravada no gasto.
    cotacao: Cotacao
    # Data do boletim usado (o último dia útil com fechamento até a pedida).
    data_cotacao: date
    # Data pedida em `?data=`, ou hoje em Brasília quando não veio.
    data_pedida: date
    # Mesma data de `data_cotacao`: o nome que a rota usava antes.
    data: date
    fonte: str = "PTAX"
