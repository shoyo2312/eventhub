"""payment outcomes for partial and surplus transfers

Revision ID: 44409e41183e
Revises: d8b5f1cbac75
Create Date: 2026-12-10 13:41:01.500029

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '44409e41183e'
down_revision: Union[str, Sequence[str], None] = 'd8b5f1cbac75'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD = ('CONFIRMED', 'LATE_CONFIRMED', 'AMOUNT_MISMATCH', 'NEEDS_REFUND', 'UNMATCHED',
       'DUPLICATE_PAYMENT')
NEW = OLD + ('UNDERPAID', 'OVERPAID')


def _set_outcomes(outcomes: tuple[str, ...], flagged: tuple[str, ...]) -> None:
    # op.f(): the name is final, so the naming convention does not prefix it a second time.
    op.drop_constraint(op.f('ck_payment_events_outcome'), 'payment_events', type_='check')
    op.create_check_constraint(
        op.f('ck_payment_events_outcome'), 'payment_events',
        f"outcome IS NULL OR outcome IN ({', '.join(repr(o) for o in outcomes)})",
    )
    op.drop_index('ix_payment_events_flagged', table_name='payment_events')
    op.create_index(
        'ix_payment_events_flagged', 'payment_events', ['received_at'],
        postgresql_where=sa.text(
            f"outcome IN ({', '.join(repr(o) for o in flagged)}) AND resolved_at IS NULL"
        ),
    )


def upgrade() -> None:
    """Upgrade schema."""
    _set_outcomes(NEW, ('UNMATCHED', 'DUPLICATE_PAYMENT', 'OVERPAID'))


def downgrade() -> None:
    """Downgrade schema. Fails while UNDERPAID or OVERPAID rows exist, rather than lose them."""
    _set_outcomes(OLD, ('UNMATCHED', 'DUPLICATE_PAYMENT'))
