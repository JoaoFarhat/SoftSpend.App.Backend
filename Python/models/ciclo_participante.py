"""Quem participa de uma viagem sem ser o dono (`docs/viagem-compartilhada.md`).

Uma linha por (viagem, conta). O dono continua em `ciclos.id_usuario` e nunca
entra aqui. Quem decide o acesso é só `services/acesso_ciclo.py`.

As duas FKs são `ON DELETE CASCADE` no banco: apagar a viagem ou a conta do
convidado leva a linha junto, sem relationship no ORM (o ORM não precisa
carregar participantes para apagar nada).
"""

from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint

from database import Base


def _agora_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class CicloParticipante(Base):
    __tablename__ = "ciclo_participantes"

    id = Column(Integer, primary_key=True)
    ciclo_id = Column(
        Integer, ForeignKey("ciclos.id", ondelete="CASCADE"), nullable=False
    )
    user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # UTC sem fuso, como as outras datas do servidor.
    entrou_em = Column(DateTime, nullable=False, default=_agora_utc)

    __table_args__ = (
        # Também é o índice da consulta de acesso (ciclo_id, user_id).
        UniqueConstraint("ciclo_id", "user_id", name="uix_ciclo_participante"),
    )
