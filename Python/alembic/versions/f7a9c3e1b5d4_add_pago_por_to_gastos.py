"""marca de quem pagou o gasto (pago_por)

Revision ID: f7a9c3e1b5d4
Revises: f4a6c8e0b2d4
Create Date: 2026-12-21 00:00:00.000000

`gastos_dia.pago_por` guarda quem pagou (`PROPRIO`, `EMPRESA` ou
`ADIANTAMENTO`; a validação fica na API). Coluna anulável e sem backfill:
gastos que já existiam ficam como "não informado". O downgrade só derruba
a coluna.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f7a9c3e1b5d4'
down_revision: Union[str, None] = 'f4a6c8e0b2d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gastos_dia', sa.Column('pago_por', sa.String(12), nullable=True)
    )


def downgrade() -> None:
    op.drop_column('gastos_dia', 'pago_por')
