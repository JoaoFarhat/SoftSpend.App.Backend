"""Contagem diária de leituras por IA (`services/limite_ia.py`).

Uma linha por (usuário, tipo, dia UTC). A chave primária composta é o que
permite a reserva atômica por upsert: dois workers ou dois processos não
passam juntos do teto, e reiniciar a API não zera a contagem.
"""

from sqlalchemy import Column, Date, ForeignKey, Integer, PrimaryKeyConstraint, String
from sqlalchemy.orm import relationship

from database import Base


class UsoIA(Base):
    __tablename__ = "uso_ia"

    usuario_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    tipo = Column(String(20), nullable=False)
    dia = Column(Date, nullable=False)
    n = Column(Integer, nullable=False, default=0, server_default="0")

    usuario = relationship("User", back_populates="usos_ia")

    __table_args__ = (
        PrimaryKeyConstraint("usuario_id", "tipo", "dia", name="pk_uso_ia"),
    )
