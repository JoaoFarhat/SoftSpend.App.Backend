from typing import Optional

from pydantic import BaseModel, ConfigDict

from enums.categoria_enum import Categoria
from dtos.open_finance import ExpenseTransactionMatchResponse
from dtos.tipos import Cotacao, Dinheiro


class GastoResponse(BaseModel):
    id: int
    client_id: Optional[str] = None
    titulo: str
    valor: Dinheiro
    categoria: Categoria
    tem_comprovante: bool = False
    open_finance_status: str = "PENDENTE"
    open_finance_match: Optional[ExpenseTransactionMatchResponse] = None
    moeda_original: Optional[str] = None
    valor_original: Optional[Dinheiro] = None
    cotacao: Optional[Cotacao] = None
    pago_por: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class GastoDetalheResponse(GastoResponse):
    comprovante_url: Optional[str] = None
