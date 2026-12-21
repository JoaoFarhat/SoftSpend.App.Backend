from typing import List
from pydantic import BaseModel, ConfigDict
from dtos.ciclo.participante_response import ParticipanteResponse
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
    # Viagem compartilhada (regra 8). Campos novos, que o app antigo ignora.
    # `papel`: "dono" ou "convidado", de quem pediu.
    papel: str = "dono"
    # Dono primeiro, depois os convidados por ordem de entrada. `null` onde o
    # servidor não os carrega: o resumo sem `compartilhadas=true`, que segue
    # exatamente como antes (`docs/viagem-compartilhada.md` §8.5). `null` =
    # "não carregado", nunca "sem participantes" (sem convidados: só o dono).
    participantes: List[ParticipanteResponse] | None = None

    model_config = ConfigDict(from_attributes=True)
