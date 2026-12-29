from datetime import datetime
from decimal import Decimal
from typing import List

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema
from dtos.ciclo.participante_response import ParticipanteResponse
from dtos.dia.dia_response import DiaResponse
from dtos.tipos import Dinheiro, PAGO_POR_PROPRIO, validador_utc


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
    # `membros` (não `participantes`, nome que o iOS já usa para o grupo local
    # do "Dividir com amigos"): dono primeiro, depois os convidados por ordem
    # de entrada. `null` onde o servidor não os carrega: o resumo sem
    # `compartilhadas=true`, que segue exatamente como antes
    # (`docs/viagem-compartilhada.md` §8.5). `null` = "não carregado", nunca
    # "sem participantes" (sem convidados: só o dono).
    membros: List[ParticipanteResponse] | None = None
    a_reembolsar: Dinheiro = Decimal("0.00")
    # Anotações do `ciclo_service.anotar` para calcular o reembolso da conta
    # que pediu. `exclude=True` tira do JSON e `SkipJsonSchema` do OpenAPI.
    quem_pediu: SkipJsonSchema[str | None] = Field(default=None, exclude=True)
    dono: SkipJsonSchema[str | None] = Field(default=None, exclude=True)
    # Hora em que a viagem foi criada, em UTC com `Z`
    # (`docs/hora-do-gasto.md`); `null` em viagem de antes da coluna.
    criado_em: datetime | None = None

    _utc = validador_utc("criado_em")

    @model_validator(mode="after")
    def calcular_a_reembolsar(self):
        # Soma dos gastos já validados/carregados na resposta; não toca
        # nos objetos do SQLAlchemy e não pode disparar SELECT novo. Sem
        # `quem_pediu` (montagem fora das rotas), vale a conta do dono.
        dono = self.dono
        quem_pediu = self.quem_pediu or dono
        total = Decimal("0.00")
        for dia in self.dias:
            for gasto in dia.gastos:
                if (
                    gasto.pago_por == PAGO_POR_PROPRIO
                    and (gasto.lancado_por or dono) == quem_pediu
                ):
                    total += gasto.valor
        self.a_reembolsar = total
        return self

    model_config = ConfigDict(from_attributes=True)
