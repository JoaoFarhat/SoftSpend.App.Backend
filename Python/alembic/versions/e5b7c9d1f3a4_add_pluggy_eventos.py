"""webhook do Pluggy: tabela pluggy_eventos (grava antes de responder)

Revision ID: e5b7c9d1f3a4
Revises: d3f7b1c5e9a2
Create Date: 2026-12-18 00:00:00.000000

O webhook do Pluggy passa a gravar o evento aqui e só responder 200 depois
do commit; um worker no mesmo processo processa os pendentes
(`services/pluggy_eventos_service.py`). `event_id` é único, para o reenvio
do Pluggy não duplicar. O índice `(status, proxima_tentativa)` serve a busca
do worker. Tabela nova, sem backfill; o downgrade só a apaga (eventos ainda
pendentes se perdem, que é o comportamento de antes desta migration).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


# revision identifiers, used by Alembic.
revision: str = 'e5b7c9d1f3a4'
down_revision: Union[str, None] = 'd3f7b1c5e9a2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'pluggy_eventos',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('event_id', sa.String(100), nullable=False),
        sa.Column('tipo', sa.String(60), nullable=False),
        sa.Column('item_id', sa.String(64), nullable=True),
        sa.Column(
            'payload',
            sa.Text().with_variant(mysql.MEDIUMTEXT(), 'mysql'),
            nullable=False,
        ),
        sa.Column(
            'status', sa.String(20), nullable=False, server_default='pendente'
        ),
        sa.Column(
            'tentativas', sa.Integer(), nullable=False, server_default='0'
        ),
        sa.Column('proxima_tentativa', sa.DateTime(), nullable=True),
        sa.Column('travado_ate', sa.DateTime(), nullable=True),
        sa.Column('erro', sa.String(500), nullable=True),
        sa.Column('recebido_em', sa.DateTime(), nullable=False),
        sa.Column('processado_em', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('event_id', name='uix_pluggy_evento_event_id'),
    )
    op.create_index(
        'ix_pluggy_eventos_status_proxima',
        'pluggy_eventos',
        ['status', 'proxima_tentativa'],
    )


def downgrade() -> None:
    op.drop_index('ix_pluggy_eventos_status_proxima', 'pluggy_eventos')
    op.drop_table('pluggy_eventos')
