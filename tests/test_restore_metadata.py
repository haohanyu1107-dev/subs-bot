"""Recycle-bin metadata, ownership, ordering and concurrent restore regressions."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('BOT_TOKEN', 'TEST:NO-SEND')
from db import Store

async def main():
    with tempfile.TemporaryDirectory(prefix='restore-regression-') as tmp:
        s = Store(str(Path(tmp) / 'test.db'))
        collect = await s.add_sub(123, 'collection', 'collect://single')
        other = await s.add_sub(123, 'other', 'https://example.invalid/sub')
        fields = dict(name_locked=1, hints_json=json.dumps({'notice': 'keep'}),
                      manual_total=100.5, manual_used=20.25, manual_expire=1900000000)
        await s.update_sub(123, collect['id'], **fields)
        await s.delete_sub(123, collect['id'])
        deleted = (await s.list_deleted(123))[0]
        assert all(deleted[k] == v for k, v in fields.items())
        assert await s.restore_deleted(999, deleted['id']) is None
        outcomes = await asyncio.gather(s.restore_deleted(123, deleted['id']),
                                        s.restore_deleted(123, deleted['id']))
        restored = [x for x in outcomes if x is not None]
        assert len(restored) == 1
        got = restored[0]
        assert got['url'] == 'collect://single', 'return restored row, not last sorted subscription'
        assert got['id'] != other['id']
        assert got['token'] == collect['token']
        assert all(got[k] == v for k, v in fields.items())
        assert await s.restore_deleted(123, deleted['id']) is None
        assert len(await s.list_subs(123)) == 2
        assert not await s.list_deleted(123)
        print('restore metadata: 10 assertions passed')

if __name__ == '__main__':
    asyncio.run(main())
