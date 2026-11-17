"""REQ-481: where a run's evidence lives and who runs it; safe after create_all.

Three nullable columns on runs (the plan, revision 5, section 2 items 4, 6 and 7):
  evidence      the mark written in the insert that creates a run from REQ-481 on ("durable-v1"). A row without it is
                a run from before TestRobin kept reports, which is how "no longer available" (clause 9) is told from
                "could not be saved".
  owner         who runs it: the ECS task's ARN and the process's start id.
  heartbeat_at  when its owner last said it was still running it.
No code gives them a value yet. But they are on the Run model from this change on, so every ordinary read and insert
of a run names them: a database where this migration failed (init_db logs a failed migration and starts anyway,
REQ-450) breaks runs at once, not only later evidence code. After the deploy that
brings it, check that the schema is at 006 and that a run can be started and read, not only /health.
Existing rows keep NULL in all three, which is what "from before" means; nothing is backfilled and no row is rewritten.

Revision ID: 006
Revises: 005
"""
from alembic import op
import sqlalchemy as sa

revision = "006"
down_revision = "005"
branch_labels = None
depends_on = None

COLUMNS = (("evidence", sa.String(32)), ("owner", sa.String(512)), ("heartbeat_at", sa.DateTime()))


def upgrade():
    # A first start creates every table from the models before the migrations run, so the columns may be there.
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("runs")}
    for name, kind in COLUMNS:
        if name not in present:
            op.add_column("runs", sa.Column(name, kind, nullable=True))


def downgrade():
    # An explicit schema downgrade, never a startup operation. It drops the marks, so every run then reads as one
    # from before REQ-481.
    with op.batch_alter_table("runs") as batch:
        for name, _ in COLUMNS:
            batch.drop_column(name)
