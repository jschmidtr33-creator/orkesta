"""Aplica 0056 y 0057 empresa por empresa.

Las migraciones 0056 (correos por formato → estimados) y 0057 (reactivar retrasos) corrieron sin
contexto de empresa y la seguridad por empresa (RLS) les ocultó todas las filas: no cambiaron
nada. Aquí se repiten fijando ``app.tenant_id`` en cada empresa, como 0054.

Revision ID: 0058
Revises: 0057
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None

FORMAT = """
    UPDATE orkesta.contacts SET email_status = 'estimado',
        status = CASE WHEN status = 'validado' THEN 'nuevo' ELSE status END
    WHERE email_status = 'valido' AND email_check_reason LIKE 'Formato %'
"""
DELAYS = """
    UPDATE orkesta.campaign_recipients SET status = 'active', next_send_at = now(), error = NULL
    WHERE status = 'blocked' AND replied_at IS NULL AND (
        lower(coalesce(error, '')) LIKE '%(delay)%'
        OR lower(coalesce(error, '')) LIKE '%no se ha completado la entrega%'
        OR lower(coalesce(error, '')) LIKE '%delivery incomplete%')
"""


def upgrade() -> None:
    bind = op.get_bind()
    tenants = [r[0] for r in bind.execute(sa.text("SELECT id FROM orkesta.tenants"))]
    for tenant in tenants:
        bind.execute(
            sa.text(
                "SELECT set_config('app.tenant_id', :t, true), set_config('app.scope', '', true), "
                "set_config('app.private', '', true)"
            ),
            {"t": str(tenant)},
        )
        bind.execute(sa.text(FORMAT))
        bind.execute(sa.text(DELAYS))
    bind.execute(sa.text("SELECT set_config('app.tenant_id', '', true)"))


def downgrade() -> None:
    pass
