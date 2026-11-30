"""Correos deducidos del formato del dominio: estimados, no validados.

Prospección guardaba como «válido» un correo deducido del formato confirmado de su empresa
(«Formato nombre.apellido@empresa.com confirmado por N correo(s)…»), aunque esa dirección nunca
se comprobó. En empresas grandes rebotaban (la persona se fue o usa otra variante) y dañaban la
reputación del dominio de quien enviaba. Pasan a «estimado»: las campañas los envían al final y
con tope diario, y «Solo los de mayor confianza» los excluye.

Revision ID: 0056
Revises: 0055
"""

from __future__ import annotations

from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE orkesta.contacts SET email_status = 'estimado', "
        "status = CASE WHEN status = 'validado' THEN 'nuevo' ELSE status END "
        "WHERE email_status = 'valido' AND email_check_reason LIKE 'Formato %'"
    )


def downgrade() -> None:
    pass
