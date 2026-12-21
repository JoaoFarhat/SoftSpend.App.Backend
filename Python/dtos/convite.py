from datetime import datetime

from pydantic import BaseModel, Field

from dtos.ciclo.participante_response import validador_utc


class ConviteResponse(BaseModel):
    # O código em texto só existe nesta resposta: o banco guarda o HMAC.
    codigo: str
    expira_em: datetime

    _utc = validador_utc("expira_em")


class AceitarConviteRequest(BaseModel):
    # Folga para espaços e hífen digitados ("ABCD-EFGH"); a normalização e o
    # formato ficam em `convite_service`.
    codigo: str = Field(min_length=1, max_length=32)
