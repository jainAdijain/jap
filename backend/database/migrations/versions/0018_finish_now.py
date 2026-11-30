"""Finish now and the puzzle alert (PRD 1.42, A6 to A8, v0.37.0).

A job that stops at Finish yourself: puzzle used to wait for `make finish` typed in Terminal.
Finish now in the job panel asks the JAP helper on the Mac to open the filled form instead:
finish_requested_at is the press, and finish_opened_at is when the helper took it and opened
the window. puzzle_alert_sent_at and puzzle_reminder_sent_at keep the alert email (and its
one reminder a day later) to once each, as alert_sent_at does for a failure.

Revision ID: 0018_finish_now
Revises: 0017_company_hold
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018_finish_now"
down_revision: str | None = "0017_company_hold"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE application
          ADD COLUMN finish_requested_at timestamptz,
          ADD COLUMN finish_opened_at timestamptz,
          ADD COLUMN puzzle_alert_sent_at timestamptz,
          ADD COLUMN puzzle_reminder_sent_at timestamptz;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE application
          DROP COLUMN finish_requested_at,
          DROP COLUMN finish_opened_at,
          DROP COLUMN puzzle_alert_sent_at,
          DROP COLUMN puzzle_reminder_sent_at;
        """
    )
