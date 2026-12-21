"""Contagem diária de relatórios enviados por e-mail (`services/limite_email.py`).

Uma linha por (escopo, dia UTC). O escopo é o `users.id` da conta (teto por
conta) ou `geral` (teto do servidor inteiro, que protege a cota e a
reputação do SES). A chave primária composta é o que permite a reserva
atômica por upsert, como em `uso_ia`.

Sem chave estrangeira para `users`, porque a linha `geral` não é de ninguém;
excluir a conta apaga as linhas dela em `auth_repository.excluir_usuario_por_id`.
"""

from sqlalchemy import Column, Date, Integer, PrimaryKeyConstraint, String

from database import Base


class UsoEmail(Base):
    __tablename__ = "uso_email"

    escopo = Column(String(36), nullable=False)
    dia = Column(Date, nullable=False)
    n = Column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        PrimaryKeyConstraint("escopo", "dia", name="pk_uso_email"),
    )
