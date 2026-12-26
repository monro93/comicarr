#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Store the Suwayomi manga a Comicarr Series is bound to.

Revision ID: 0026_suwayomi_map
Revises: 0025_storyarcs_empty_rows
"""

import sqlalchemy as sa

from alembic import op

revision = "0026_suwayomi_map"
down_revision = "0025_storyarcs_empty_rows"
branch_labels = None
depends_on = None


def upgrade():
    if "suwayomi_map" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "suwayomi_map",
        sa.Column("ComicID", sa.String(length=255), primary_key=True),
        sa.Column("SourceID", sa.String(length=32), nullable=False),
        sa.Column("MangaID", sa.Integer(), nullable=False),
        sa.Column("Title", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.String(length=40), nullable=False),
    )


def downgrade():
    op.drop_table("suwayomi_map")
