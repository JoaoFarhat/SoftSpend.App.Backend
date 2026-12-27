"""add criado_em em gastos_dia e ciclos

Revision ID: a8d2f4c6e0b3
Revises: e5b9d3a7c1f4
Create Date: 2026-12-27 00:00:00.000000

Hora em que o gasto e a viagem foram lançados (`docs/hora-do-gasto.md`):
`DateTime` anulável, UTC sem fuso. Sem backfill — gasto e viagem antigos
ficam `NULL` ("hora desconhecida") — e sem `CURRENT_TIMESTAMP` do MySQL: a
hora vem do `POST` (`services/hora_do_lancamento.py`). O downgrade só
derruba as duas colunas.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a8d2f4c6e0b3'
down_revision: Union[str, None] = 'e5b9d3a7c1f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('gastos_dia', sa.Column('criado_em', sa.DateTime(), nullable=True))
    op.add_column('ciclos', sa.Column('criado_em', sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column('ciclos', 'criado_em')
    op.drop_column('gastos_dia', 'criado_em')
