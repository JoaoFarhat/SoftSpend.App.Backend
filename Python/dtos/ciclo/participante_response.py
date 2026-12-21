from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, field_validator


def validador_utc(*campos: str):
    """`field_validator` 'before': datas do banco (UTC sem fuso) saem com fuso."""

    @field_validator(*campos, mode="before")
    @classmethod
    def _validar(cls, v):
        if isinstance(v, datetime) and v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v

    return _validar


class ParticipanteResponse(BaseModel):
    """Quem está na viagem (regra 8): id e nome de usuário, nunca e-mail."""

    id: str
    username: str
    papel: str  # "dono" ou "convidado"
    # Quando entrou; `null` para o dono.
    entrou_em: datetime | None = None

    _utc = validador_utc("entrou_em")

    model_config = ConfigDict(from_attributes=True)
