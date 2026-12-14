"""vmagent 抓取任务存在 auth_settings 的 key=vmagent_jobs 这一行（JSON 对象）。

和通用配置一样：写库在一个事务里加 advisory 锁 + SELECT ... FOR UPDATE 读出当前值，change(当前值)
返回新值（None 表示不用写）再写回，页面保存和下发后记录状态不会互相覆盖。
"""

from __future__ import annotations

import json

import db

SETTING_KEY = 'vmagent_jobs'

_SELECT = 'SELECT value, updated_by, updated_at FROM auth_settings WHERE key=$1'
_LOCK = 'SELECT pg_advisory_xact_lock(hashtext($1))'
_UPSERT = (
    'INSERT INTO auth_settings (key, value, updated_by, updated_at) VALUES ($1, $2::jsonb, $3, now()) '
    'ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_by=EXCLUDED.updated_by, '
    'updated_at=EXCLUDED.updated_at RETURNING value, updated_by, updated_at'
)


def _row(record):
    if record is None:
        return None
    value = record['value']
    return {'value': json.loads(value) if isinstance(value, str) else value,
            'updated_by': record['updated_by'], 'updated_at': record['updated_at']}


class Store:
    """auth_settings 里 vmagent_jobs 这一行的读写（测试里整体换成内存版）。"""

    async def read(self):
        return _row(await db.pg_fetchrow(_SELECT, SETTING_KEY))

    async def update(self, change, updated_by):
        """change(当前值 dict) 返回新值（None 表示不用写）；返回 (行, 是否写了)。"""
        async with db.get_pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(_LOCK, f'auth_settings:{SETTING_KEY}')
                row = _row(await conn.fetchrow(_SELECT + ' FOR UPDATE', SETTING_KEY))
                current = dict(row['value']) if row and isinstance(row['value'], dict) else {}
                value = change(current)
                if value is None:
                    return row, False
                saved = await conn.fetchrow(_UPSERT, SETTING_KEY, json.dumps(value, ensure_ascii=False), updated_by)
                return _row(saved), True
