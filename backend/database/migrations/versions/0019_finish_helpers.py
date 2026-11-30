"""Finish now on any computer (PRD 1.43, A7, v0.38.0).

1.42 ran the JAP helper on the Mac only, reaching live over ssh. Now each computer that
finishes puzzle jobs (macOS, Windows or Linux) is added in Settings and gets its own key:
finish_helper keeps its name and the key's SHA-256 (never the key), and when it last asked
for work. application.finish_helper_id is the computer a Finish now press is meant for, and
after the press is taken, the computer that opened the form; only that key may fetch it.
It has no foreign key: an Applied row is frozen (0001), so removing a computer clears it
only on rows still waiting (pipeline/apply/helpers.py), and an old id on an Applied row
matches no computer.

Revision ID: 0019_finish_helpers
Revises: 0018_finish_now
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0019_finish_helpers"
down_revision: str | None = "0018_finish_now"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE finish_helper (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          name text NOT NULL,
          token_hash text NOT NULL UNIQUE,
          platform text,
          last_seen_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now()
        );
        ALTER TABLE application
          ADD COLUMN finish_helper_id uuid;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE application DROP COLUMN finish_helper_id;
        DROP TABLE finish_helper;
        """
    )
