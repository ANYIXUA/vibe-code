"""${message}

修订 ID： ${up_revision}
上一版本： ${down_revision | comma,n}
创建日期： ${create_date}
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
${imports if imports else ""}


revision: str = ${repr(up_revision)}
down_revision: Union[str, None] = ${repr(down_revision)}
branch_labels: Union[str, Sequence[str], None] = ${repr(branch_labels)}
depends_on: Union[str, Sequence[str], None] = ${repr(depends_on)}


# 执行本修订的数据库升级操作。
def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


# 撤销本修订引入的数据库结构变更。
def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
