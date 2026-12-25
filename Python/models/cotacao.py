"""Fechamento PTAX do Banco Central guardado por dia (`docs/cotacao-do-dia.md`).

Cada arquivo `https://www4.bcb.gov.br/Download/fechamento/AAAAMMDD.csv`
baixado vira uma linha por moeda: `data` é a data do boletim e `venda` a
taxa de venda em reais por 1 unidade, como veio no arquivo (8 casas). Um
dia útil de 3 ou mais dias atrás que não teve boletim (feriado) fica
registrado com uma linha só, `moeda = MARCA_SEM_BOLETIM` e `venda` nula.
Ela só dispensa nova consulta quando foi gravada com o dia tendo 7 dias ou
mais (`criado_em` − `data`); mais nova que isso, o pedido tenta o arquivo
de novo uma vez, apaga a marca se ele vier e renova o `criado_em` se o 404
se repetir. Hoje e os 2 dias antes nunca ganham essa marca: o boletim
ainda pode sair, ou o 404 pode ser passageiro.

O único `(data, moeda)` faz dois pedidos simultâneos gravarem uma linha só
(o segundo esbarra no índice e fica com a do primeiro).
"""

from datetime import datetime, timezone

from sqlalchemy import Column, Date, DateTime, Integer, Numeric, String, UniqueConstraint

from database import Base

# Não é sigla de moeda (só letras), então não colide com uma linha real.
MARCA_SEM_BOLETIM = "---"


def _agora_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class CotacaoDia(Base):
    __tablename__ = "cotacoes_dia"
    __table_args__ = (
        UniqueConstraint("data", "moeda", name="uix_cotacao_dia_data_moeda"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    data = Column(Date, nullable=False)
    moeda = Column(String(3), nullable=False)
    venda = Column(Numeric(18, 8), nullable=True)
    criado_em = Column(DateTime, nullable=False, default=_agora_utc)
