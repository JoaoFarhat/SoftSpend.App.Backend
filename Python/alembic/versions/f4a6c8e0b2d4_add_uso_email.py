"""add uso_email (teto diário de relatórios enviados por e-mail)

Revision ID: f4a6c8e0b2d4
Revises: e5b7c9d1f3a4
Create Date: 2026-12-21 00:00:00.000000

Contador do envio do relatório por e-mail (`services/limite_email.py`,
`docs/relatorio-por-email.md`): uma linha por (escopo, dia UTC), em que o
escopo é o id da conta ou `geral`. Sem chave estrangeira (a linha `geral`
não é de ninguém); excluir a conta apaga as linhas dela pelo código. Tabela
nova, sem backfill; o downgrade só a apaga.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f4a6c8e0b2d4'
down_revision: Union[str, None] = 'e5b7c9d1f3a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'uso_email',
        sa.Column('escopo', sa.String(length=36), nullable=False),
        sa.Column('dia', sa.Date(), nullable=False),
        sa.Column('n', sa.Integer(), server_default='0', nullable=False),
        sa.PrimaryKeyConstraint('escopo', 'dia', name='pk_uso_email'),
    )


def downgrade() -> None:
    op.drop_table('uso_email')
