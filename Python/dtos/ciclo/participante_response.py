from datetime import datetime

from pydantic import BaseModel, ConfigDict

# Mora em `dtos.tipos` (o `GastoResponse` também usa e importar daqui faria
# ciclo de import); fica reexportado para quem já importava deste módulo.
from dtos.tipos import validador_utc  # noqa: F401


class ParticipanteResponse(BaseModel):
    """Quem está na viagem (regra 8): id e nome de usuário, nunca e-mail."""

    id: str
    username: str
    papel: str  # "dono" ou "convidado"
    # Quando entrou; `null` para o dono.
    entrou_em: datetime | None = None

    _utc = validador_utc("entrou_em")

    model_config = ConfigDict(from_attributes=True)
