"""Código de convite de uma viagem (`docs/viagem-compartilhada.md` §8, regra 5).

O banco guarda só o HMAC do código (`codigo_hmac`, único), nunca o texto.
Uma linha por código gerado. A linha usada fica para o reenvio de quem já
entrou continuar reconhecido; a vencida ou cancelada sem uso é apagada depois
de 30 dias, na próxima geração de código daquela viagem.

- usado: `usado_em` preenchido (`usado_por` vira NULL se a conta for
  apagada, por isso o uso é marcado pela data, não pela conta);
- cancelado: `cancelado_em` preenchido (gerar outro ou `DELETE` do dono);
- vencido: `expires_at` no passado.

`ciclo_id` é `ON DELETE CASCADE` no banco: apagar a viagem leva os convites.
"""

from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint

from database import Base


def _agora_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class CicloConvite(Base):
    __tablename__ = "ciclo_convites"

    id = Column(Integer, primary_key=True)
    ciclo_id = Column(
        Integer,
        ForeignKey("ciclos.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # HMAC-SHA256 em hexadecimal; o código em texto nunca é gravado.
    codigo_hmac = Column(String(64), nullable=False)
    # Datas em UTC sem fuso, como as outras do servidor.
    criado_em = Column(DateTime, nullable=False, default=_agora_utc)
    expires_at = Column(DateTime, nullable=False)
    usado_por = Column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    usado_em = Column(DateTime, nullable=True)
    cancelado_em = Column(DateTime, nullable=True)

    __table_args__ = (
        # Também é o índice da busca pelo código no aceite.
        UniqueConstraint("codigo_hmac", name="uix_ciclo_convite_codigo_hmac"),
    )
