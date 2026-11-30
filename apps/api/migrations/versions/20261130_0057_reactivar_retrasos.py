"""Reactivar destinatarios marcados como «bloqueados» por un aviso de RETRASO.

Antes del 24/11/2026 un «Delivery Status Notification (Delay)» («No se ha completado la entrega
todavía»: Gmail sigue reintentando) se contaba como bloqueo y detenía la secuencia, aunque el
correo muchas veces sí llegó. Esos destinatarios vuelven a su secuencia: antes de cada envío
ORKESTA revisa de nuevo el hilo, así que si al final hubo un rechazo real se detecta y no se envía.

Revision ID: 0057
Revises: 0056
"""

from __future__ import annotations

from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE orkesta.campaign_recipients SET status = 'active', next_send_at = now(), "
        "error = NULL "
        "WHERE status = 'blocked' AND replied_at IS NULL AND ("
        "lower(coalesce(error, '')) LIKE '%(delay)%' "
        "OR lower(coalesce(error, '')) LIKE '%no se ha completado la entrega%' "
        "OR lower(coalesce(error, '')) LIKE '%delivery incomplete%')"
    )


def downgrade() -> None:
    pass
