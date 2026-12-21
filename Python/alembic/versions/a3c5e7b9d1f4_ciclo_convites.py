"""viagem compartilhada (convite): ciclo_convites

Revision ID: a3c5e7b9d1f4
Revises: f4b8d2a6c0e3
Create Date: 2026-12-21 06:00:00.000000

`docs/viagem-compartilhada.md` §8, regra 5. Tabela nova `ciclo_convites`:
uma linha por código gerado, só com o HMAC do código (`codigo_hmac`, único),
`expires_at`, quem usou (`usado_por`, FK `ON DELETE SET NULL`) e quando
(`usado_em`), e `cancelado_em`. `ciclo_id` com `ON DELETE CASCADE`: apagar a
viagem leva os convites.

Tabela nova, sem `ALTER` em tabela existente: o mesmo caminho no SQLite e no
MySQL. O downgrade apaga a tabela (códigos abertos deixam de valer; quem já
entrou continua em `ciclo_participantes`).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a3c5e7b9d1f4'
down_revision: Union[str, None] = 'f4b8d2a6c0e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'ciclo_convites',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            'ciclo_id',
            sa.Integer(),
            sa.ForeignKey('ciclos.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('codigo_hmac', sa.String(64), nullable=False),
        sa.Column('criado_em', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column(
            'usado_por',
            sa.String(36),
            sa.ForeignKey('users.id', ondelete='SET NULL'),
            nullable=True,
        ),
        sa.Column('usado_em', sa.DateTime(), nullable=True),
        sa.Column('cancelado_em', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('codigo_hmac', name='uix_ciclo_convite_codigo_hmac'),
    )
    op.create_index('ix_ciclo_convites_ciclo_id', 'ciclo_convites', ['ciclo_id'])
    op.create_index('ix_ciclo_convites_usado_por', 'ciclo_convites', ['usado_por'])


def downgrade() -> None:
    # Sem `drop_index` antes: no MySQL os índices são os que as FKs usam
    # (1553); o `DROP TABLE` leva os índices junto.
    op.drop_table('ciclo_convites')
