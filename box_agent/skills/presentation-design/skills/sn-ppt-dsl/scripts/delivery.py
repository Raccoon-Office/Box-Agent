"""Keep published PowerPoint files addressable across later edits."""

from contextlib import suppress
import hashlib
import os
from pathlib import Path
import re
import tempfile


def _directory(parent, name):
    directory = parent / name
    if directory.is_symlink():
        raise ValueError(f"交付目录指向其他位置：{directory}")
    directory.mkdir(exist_ok=True)
    return directory


def _digest(stream, output=None):
    value = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        value.update(chunk)
        if output is not None:
            output.write(chunk)
    return value.hexdigest()


def keep_reviewed(source, expected):
    """Publish only complete bytes with the fingerprint of the reviewed artifact."""
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("缺少当前审阅成品的 SHA-256")
    source = Path(source)
    editions = _directory(source.parent, "deliveries")
    edition = _directory(editions, expected)
    target = edition / source.name
    if target.is_symlink():
        raise ValueError(f"交付文件指向其他位置：{target}")
    if target.exists():
        with target.open("rb") as saved:
            if _digest(saved) != expected:
                raise ValueError(f"已保存的交付文件与原版本不符：{target}")
        return target
    with tempfile.NamedTemporaryFile(dir=edition, prefix=".saving-", delete=False) as staged:
        temporary = Path(staged.name)
        try:
            with source.open("rb") as current:
                if _digest(current, staged) != expected:
                    raise ValueError("保存期间工作稿已变化，请沿用与本次看图对应的成品")
            staged.flush()
            os.fsync(staged.fileno())
            staged.close()
            # Concurrent writers of this destination have verified identical bytes.
            os.replace(temporary, target)
        finally:
            staged.close()
            if temporary.exists():
                with suppress(OSError):
                    temporary.unlink()
    return target
