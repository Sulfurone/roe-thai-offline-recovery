"""Restore the original Thai table archive after the retired SCAR-H patch."""

import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


TABLE_SHA256 = 'f89ded08be1d7d69aa95291c9f6633ccdeca35b8a77748923873ab03964c5404'
PATCHED_SHA256 = '57ef63eb1413003654a0fc2d7423209f718dd12b98ef60a252ee9a9dafb4e216'


def restore_scarh_table(client):
    target = client / 'SFC' / 'TableBin.sfc'
    backup = target.with_suffix('.sfc.roe-scarh-original')
    if hashlib.sha256(target.read_bytes()).hexdigest() != PATCHED_SHA256:
        return False

    try:
        original = backup.read_bytes()
    except FileNotFoundError:
        original = b''
    if hashlib.sha256(original).hexdigest() != TABLE_SHA256:
        raise ValueError(
            '旧枪声补丁的原版备份缺失或校验失败，请从 roe_tai.zip 恢复以下文件。\n'
            'Restore the original Thai archive from roe_tai.zip.\n'
            f'{target}')

    with NamedTemporaryFile(dir=target.parent, prefix='.roe-scarh-', delete=False) as staged:
        pending = Path(staged.name)
        try:
            staged.write(original)
            staged.flush()
            os.fsync(staged.fileno())
            staged.close()
            pending.replace(target)
        finally:
            staged.close()
            pending.unlink(missing_ok=True)
    return True
