"""add uso_ia (teto diário persistente de leituras por IA)

Revision ID: e6a8c1d4b7f0
Revises: d3f7b1c5e9a2
Create Date: 2026-12-18 00:00:00.000000

Uma linha por (usuário, tipo, dia UTC). A chave primária composta sustenta
a reserva atômica de `services/limite_ia.py`: o upsert incrementa `n` só
enquanto há vaga, então deploy/restart não zera a cota e dois workers não
dobram o teto. Excluir o usuário apaga as contagens (FK com CASCADE).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e6a8c1d4b7f0'
down_revision: Union[str, None] = 'd3f7b1c5e9a2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'uso_ia',
        sa.Column(
            'usuario_id',
            sa.String(36),
            sa.ForeignKey('users.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('tipo', sa.String(20), nullable=False),
        sa.Column('dia', sa.Date(), nullable=False),
        sa.Column('n', sa.Integer(), nullable=False, server_default='0'),
        sa.PrimaryKeyConstraint('usuario_id', 'tipo', 'dia', name='pk_uso_ia'),
    )


def downgrade() -> None:
    op.drop_table('uso_ia')
