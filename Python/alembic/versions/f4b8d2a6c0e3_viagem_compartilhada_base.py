"""viagem compartilhada (base): ciclo_participantes e gastos_dia.criado_por

Revision ID: f4b8d2a6c0e3
Revises: f4a6c8e0b2d4
Create Date: 2026-12-21 00:00:00.000000

`docs/viagem-compartilhada.md`, regras 1 e 11. Tabela nova
`ciclo_participantes` (uma linha por viagem e conta convidada, únicas juntas,
FKs com `ON DELETE CASCADE`) e a coluna `gastos_dia.criado_por` (quem lançou;
anulável, FK `ON DELETE SET NULL`: a conta apagada some do gasto e o gasto
fica na viagem). Sem backfill: `criado_por` vazio vale como do dono.

O downgrade apaga a tabela (os convidados perdem o acesso) e a coluna. No
SQLite (testes) a coluna com FK entra e sai por `batch_alter_table`; no MySQL
são `ALTER TABLE` comuns, com a FK derrubada antes do índice que ela usa.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f4b8d2a6c0e3'
down_revision: Union[str, None] = 'f4a6c8e0b2d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_FK = 'fk_gastos_dia_criado_por'
_IX = 'ix_gastos_dia_criado_por'


def _sqlite() -> bool:
    # Pelo contexto, não pelo `get_bind()`: vale também no modo offline
    # (`--sql`), em que não há conexão.
    return op.get_context().dialect.name == "sqlite"


def upgrade() -> None:
    op.create_table(
        'ciclo_participantes',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            'ciclo_id',
            sa.Integer(),
            sa.ForeignKey('ciclos.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column(
            'user_id',
            sa.String(36),
            sa.ForeignKey('users.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('entrou_em', sa.DateTime(), nullable=False),
        sa.UniqueConstraint('ciclo_id', 'user_id', name='uix_ciclo_participante'),
    )
    op.create_index(
        'ix_ciclo_participantes_user_id', 'ciclo_participantes', ['user_id']
    )

    coluna = sa.Column('criado_por', sa.String(36), nullable=True)
    if _sqlite():
        with op.batch_alter_table('gastos_dia') as batch:
            batch.add_column(coluna)
            batch.create_foreign_key(
                _FK, 'users', ['criado_por'], ['id'], ondelete='SET NULL'
            )
        op.create_index(_IX, 'gastos_dia', ['criado_por'])
    else:
        op.add_column('gastos_dia', coluna)
        op.create_index(_IX, 'gastos_dia', ['criado_por'])
        op.create_foreign_key(
            _FK, 'gastos_dia', 'users', ['criado_por'], ['id'], ondelete='SET NULL'
        )


def downgrade() -> None:
    if _sqlite():
        op.drop_index(_IX, table_name='gastos_dia')
        with op.batch_alter_table('gastos_dia') as batch:
            batch.drop_constraint(_FK, type_='foreignkey')
            batch.drop_column('criado_por')
    else:
        op.drop_constraint(_FK, 'gastos_dia', type_='foreignkey')
        op.drop_index(_IX, table_name='gastos_dia')
        op.drop_column('gastos_dia', 'criado_por')

    # Sem `drop_index` antes: no MySQL o índice de `user_id` é o que a FK usa
    # (1553); o `DROP TABLE` leva os índices junto.
    op.drop_table('ciclo_participantes')
