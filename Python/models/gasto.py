from sqlalchemy import (
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from enums.categoria_enum import Categoria
from database import Base
from sqlalchemy.orm import relationship

class Gasto(Base):
    __tablename__ = "gastos_dia"

    id = Column(Integer, primary_key=True)
    client_id = Column(String(50), index=True, nullable=True)
    dia_id = Column(Integer, ForeignKey("dias.id"))
    titulo = Column(String(100))
    valor = Column(Numeric(10, 2))
    categoria = Column(Enum(Categoria, values_callable=lambda obj: [e.name for e in obj]))
    comprovante_key = Column(String(255), nullable=True)
    # Gasto em moeda estrangeira: moeda, valor nela e cotação (reais por 1
    # unidade). Os três juntos ou nenhum; `valor` segue em reais e é o único
    # que soma em saldo e gasto_total. Migration c1e5a7b3d9f2.
    moeda_original = Column(String(3), nullable=True)
    valor_original = Column(Numeric(12, 2), nullable=True)
    cotacao = Column(Numeric(14, 6), nullable=True)
    # Quem lançou (viagem compartilhada). Vazio = gasto de antes da coluna,
    # vale como do dono da viagem. A conta apagada vira NULL (`SET NULL` no
    # banco) e o gasto fica na viagem. Migration f4b8d2a6c0e3.
    criado_por = Column(
        String(36),
        ForeignKey(
            "users.id", ondelete="SET NULL", name="fk_gastos_dia_criado_por"
        ),
        nullable=True,
        index=True,
    )
    # Quem pagou: PROPRIO (entra no "a reembolsar"), EMPRESA ou
    # ADIANTAMENTO; vazio é "não informado". Migration f7a9c3e1b5d4.
    pago_por = Column(String(12), nullable=True)
    # Hora do lançamento, UTC sem fuso (`docs/hora-do-gasto.md`). Vem do POST
    # pelo `hora_do_lancamento.resolver_criado_em`; vazio = gasto de antes da
    # coluna (sem backfill). Sem default: só o `criar_gasto` grava.
    # Migration a8d2f4c6e0b3.
    criado_em = Column(DateTime, nullable=True)

    dia = relationship("Dia", back_populates="gastos")
    open_finance_match = relationship(
        "ExpenseTransactionMatch",
        back_populates="gasto",
        uselist=False,
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint("client_id", "dia_id", name="uix_gasto_client_id_dia"),
    )

    @property
    def open_finance_status(self) -> str:
        return self.open_finance_match.status if self.open_finance_match else "PENDENTE"

    @property
    def lancado_por(self) -> str | None:
        # Nome público de `criado_por` no `GastoResponse` (regra 8). Vazio =
        # gasto antigo ou de conta apagada.
        return self.criado_por

    @property
    def tem_comprovante(self) -> bool:
        return self.comprovante_key is not None

    @property
    def comprovante_url(self) -> str | None:
        from services import storage_service

        return storage_service.url_do_comprovante(self.comprovante_key)
