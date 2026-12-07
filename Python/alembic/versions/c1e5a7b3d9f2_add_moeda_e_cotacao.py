"""add moeda da viagem e cotacao do gasto

Revision ID: c1e5a7b3d9f2
Revises: b9d4f1a3c6e8
Create Date: 2026-12-06 00:00:00.000000

`ciclos.moeda` (codigo de 3 letras, NOT NULL, default 'BRL': as viagens que
ja existem ficam em reais) e, em `gastos_dia`, `moeda_original`,
`valor_original` e `cotacao` (reais por 1 unidade), todas anulaveis. O
`valor` do gasto continua em reais e e o unico que soma nos totais.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c1e5a7b3d9f2'
down_revision: Union[str, None] = 'b9d4f1a3c6e8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'ciclos',
        sa.Column('moeda', sa.String(3), nullable=False, server_default='BRL'),
    )
    op.add_column(
        'gastos_dia', sa.Column('moeda_original', sa.String(3), nullable=True)
    )
    op.add_column(
        'gastos_dia',
        sa.Column('valor_original', sa.Numeric(12, 2), nullable=True),
    )
    op.add_column(
        'gastos_dia', sa.Column('cotacao', sa.Numeric(14, 6), nullable=True)
    )


def downgrade() -> None:
    op.drop_column('gastos_dia', 'cotacao')
    op.drop_column('gastos_dia', 'valor_original')
    op.drop_column('gastos_dia', 'moeda_original')
    op.drop_column('ciclos', 'moeda')
