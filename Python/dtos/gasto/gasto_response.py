from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict

from enums.categoria_enum import Categoria
from dtos.open_finance import ExpenseTransactionMatchResponse
from dtos.tipos import Cotacao, Dinheiro, validador_utc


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
    # Id da conta que lançou (viagem compartilhada, regra 8); `null` em gasto
    # anterior à coluna ou de conta apagada, que vale como do dono.
    lancado_por: Optional[str] = None
    pago_por: Optional[str] = None
    # Hora do lançamento em UTC, com `Z` (`docs/hora-do-gasto.md`); `null` em
    # gasto de antes da coluna.
    criado_em: Optional[datetime] = None

    _utc = validador_utc("criado_em")

    model_config = ConfigDict(from_attributes=True)


class GastoDetalheResponse(GastoResponse):
    comprovante_url: Optional[str] = None
