"""add cotacoes_dia

Revision ID: e5b9d3a7c1f4
Revises: d3f7b1c5e9a2
Create Date: 2026-12-18 00:00:00.000000

Fechamento PTAX do Banco Central guardado por dia (`docs/cotacao-do-dia.md`):
uma linha por (data do boletim, moeda) com a taxa de venda; feriado vira uma
linha com `moeda = '---'` e `venda` nula. O downgrade so apaga a tabela (e
um cache: o servidor baixa de novo o que precisar).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e5b9d3a7c1f4'
down_revision: Union[str, None] = 'e5b7c9d1f3a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'cotacoes_dia',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('data', sa.Date(), nullable=False),
        sa.Column('moeda', sa.String(3), nullable=False),
        sa.Column('venda', sa.Numeric(18, 8), nullable=True),
        sa.Column('criado_em', sa.DateTime(), nullable=False),
        sa.UniqueConstraint('data', 'moeda', name='uix_cotacao_dia_data_moeda'),
    )


def downgrade() -> None:
    op.drop_table('cotacoes_dia')
