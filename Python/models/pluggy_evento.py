"""Eventos do webhook do Pluggy guardados antes da resposta 200.

O webhook só grava a linha (o `event_id` é único: reenvio do Pluggy não
duplica) e responde depois do commit; o worker de
`services/pluggy_eventos_service.py` processa os pendentes. Assim um
reinício do processo ou uma falha do banco no meio do processamento não
perde o evento: ele continua aqui até virar `feito` ou estourar as tentativas.

Estados (`status`):

- `pendente`: gravado, ainda não processado;
- `processando`: um worker pegou; `travado_ate` diz até quando a vez é dele
  (se o processo morrer, depois disso outro worker pega de novo);
- `feito`: processado com sucesso;
- `falhou`: a última tentativa deu erro. Com `proxima_tentativa` preenchida
  ainda vai ser tentado de novo; com `proxima_tentativa` nula desistiu (teto
  de tentativas ou erro que não melhora com nova tentativa).

Datas em UTC sem fuso (mesmo padrão de `refresh_tokens` e `assinaturas`).
"""

from sqlalchemy import Column, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects import mysql

from database import Base

# TEXT do MySQL para em 64 KB; um `transactions/deleted` com muitos ids pode
# passar disso.
PAYLOAD_TIPO = Text().with_variant(mysql.MEDIUMTEXT(), "mysql")


class PluggyEvento(Base):
    __tablename__ = "pluggy_eventos"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_id = Column(String(100), nullable=False)
    tipo = Column(String(60), nullable=False)
    item_id = Column(String(64), nullable=True)
    # Corpo cru que o Pluggy mandou (JSON em texto).
    payload = Column(PAYLOAD_TIPO, nullable=False)
    status = Column(String(20), nullable=False, default="pendente", server_default="pendente")
    tentativas = Column(Integer, nullable=False, default=0, server_default="0")
    proxima_tentativa = Column(DateTime, nullable=True)
    travado_ate = Column(DateTime, nullable=True)
    erro = Column(String(500), nullable=True)
    recebido_em = Column(DateTime, nullable=False)
    processado_em = Column(DateTime, nullable=True)

    # Mesmos nomes da migration e5b7c9d1f3a4.
    __table_args__ = (
        UniqueConstraint("event_id", name="uix_pluggy_evento_event_id"),
        Index("ix_pluggy_eventos_status_proxima", "status", "proxima_tentativa"),
    )
