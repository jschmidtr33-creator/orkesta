"""Reactiva a los contactos importados o creados a mano que el filtro previo dejó sin enviar.

Con el verificador conectado, los correos que no se pudieron verificar se cerraban como
«Falló». Para los contactos que trajo la persona eso ya no aplica: se reactivan (solo los que no
recibieron nada y cuyo correo no se comprobó como inexistente) y sus campañas, que habían
quedado «Terminada», vuelven a estar activas. Empresa por empresa (RLS).

Revision ID: 0059
Revises: 0058
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

REACTIVATE = """
    UPDATE orkesta.campaign_recipients r SET status = 'pending', next_send_at = now(), error = NULL
    FROM orkesta.contacts c
    WHERE c.id = r.contact_id AND r.status = 'failed' AND r.sent_count = 0
      AND r.error LIKE 'No se pudo verificar el correo antes de enviar%'
      AND c.source IN ('importacion', 'manual') AND c.email_status <> 'invalido'
"""
REOPEN = """
    UPDATE orkesta.campaigns c SET status = 'active'
    WHERE c.status = 'completed' AND EXISTS (
        SELECT 1 FROM orkesta.campaign_recipients r
        WHERE r.campaign_id = c.id AND r.status IN ('pending', 'active'))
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
        bind.execute(sa.text(REACTIVATE))
        bind.execute(sa.text(REOPEN))
    bind.execute(sa.text("SELECT set_config('app.tenant_id', '', true)"))


def downgrade() -> None:
    pass
