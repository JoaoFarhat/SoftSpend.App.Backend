"""assinatura do Google Play: loja, campos google_* e google_notificacoes

Revision ID: d3f7b1c5e9a2
Revises: c1e5a7b3d9f2
Create Date: 2026-12-12 00:00:00.000000

App Android, fase 7 (`docs/assinatura.md` §9). A assinatura é da conta e
vale nas duas lojas: a mesma linha de `assinaturas` ganha `loja` ("apple" ou
"google"; as linhas que já existem ficam "apple") e os campos da Play Store
(`google_purchase_token` único, `google_order_id`, `google_produto`,
`google_status`, `google_expira_em`, `google_renovacao_automatica`,
`google_atualizado_em`). `google_notificacoes` guarda o `messageId` dos
avisos do Pub/Sub já processados, no molde de `apple_notificacoes`.

O único do token é um índice único (não constraint) para o `add`/`drop`
funcionar igual no MySQL e no SQLite dos testes, sem recriar a tabela. O
downgrade apaga os dados do Google (as colunas somem); os da Apple ficam.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd3f7b1c5e9a2'
down_revision: Union[str, None] = 'c1e5a7b3d9f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'assinaturas',
        sa.Column('loja', sa.String(10), nullable=False, server_default='apple'),
    )
    op.add_column(
        'assinaturas',
        sa.Column('google_purchase_token', sa.String(512), nullable=True),
    )
    op.add_column(
        'assinaturas', sa.Column('google_order_id', sa.String(100), nullable=True)
    )
    op.add_column(
        'assinaturas', sa.Column('google_produto', sa.String(100), nullable=True)
    )
    op.add_column(
        'assinaturas',
        sa.Column(
            'google_status', sa.String(20), nullable=False, server_default='none'
        ),
    )
    op.add_column(
        'assinaturas', sa.Column('google_expira_em', sa.DateTime(), nullable=True)
    )
    op.add_column(
        'assinaturas',
        sa.Column('google_renovacao_automatica', sa.Boolean(), nullable=True),
    )
    op.add_column(
        'assinaturas',
        sa.Column('google_atualizado_em', sa.DateTime(), nullable=True),
    )
    op.create_index(
        'uix_assinatura_google_purchase_token',
        'assinaturas',
        ['google_purchase_token'],
        unique=True,
    )
    op.create_table(
        'google_notificacoes',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('message_id', sa.String(100), nullable=False),
        sa.Column('tipo', sa.String(50), nullable=False),
        sa.Column('recebida_em', sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            'message_id', name='uix_google_notificacao_message_id'
        ),
    )


def downgrade() -> None:
    op.drop_table('google_notificacoes')
    op.drop_index('uix_assinatura_google_purchase_token', 'assinaturas')
    # `batch_alter_table`: no MySQL vira os mesmos `ALTER TABLE ... DROP
    # COLUMN`; no SQLite dos testes recria a tabela (padrão da b8e4d2f6a1c3).
    with op.batch_alter_table('assinaturas') as batch:
        batch.drop_column('google_atualizado_em')
        batch.drop_column('google_renovacao_automatica')
        batch.drop_column('google_expira_em')
        batch.drop_column('google_status')
        batch.drop_column('google_produto')
        batch.drop_column('google_order_id')
        batch.drop_column('google_purchase_token')
        batch.drop_column('loja')
