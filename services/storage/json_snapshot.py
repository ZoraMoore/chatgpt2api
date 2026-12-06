"""同步 JSON 快照：只编码发生变化的记录，保持文件格式和原子提交语义。"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from threading import Lock


MAX_CACHE_BYTES = 32 * 1024 * 1024
MAX_CACHE_RECORDS = 8192


def _encode_record(record: dict) -> str:
    # 无缩进的 dumps 使用 C 编码器，避免 dump 的 Python 逐字段写入持有 GIL。
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def _json_equal(left, right) -> bool:
    # 先用原生相等比较快速排除变化；只检查相等值的类型，避免Python逐叶递归。
    # deepcopy保留不可变叶子的对象身份，因此绝大多数旧字段可直接跳过。
    if left is right:
        return True
    if type(left) is not type(right) or left != right:
        return False
    if isinstance(left, dict):
        pairs = ((value, right[key]) for key, value in left.items())
    elif isinstance(left, (list, tuple)):
        pairs = zip(left, right)
    else:
        return True
    for value, other in pairs:
        if value is other:
            continue
        if type(value) is not type(other):
            return False
        if isinstance(value, (dict, list, tuple)) and not _json_equal(value, other):
            return False
    return True


class CachedJSONSnapshot:
    def __init__(self, path: Path, *, wrapper_key: str | None = None):
        self.path = Path(path)
        if wrapper_key is not None and (not isinstance(wrapper_key, str) or len(wrapper_key) > 80):
            raise ValueError("invalid JSON snapshot wrapper")
        self._prefix = "[" if wrapper_key is None else "{" + json.dumps(wrapper_key) + ":["
        self._suffix = "]\n" if wrapper_key is None else "]}\n"
        self._lock = Lock()
        self._cache: dict[str, tuple[dict, str]] = {}
        self._order: tuple[str, ...] | None = None
        self._signature = None

    def _file_signature(self):
        try:
            value = self.path.stat()
            return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        except FileNotFoundError:
            return None

    def save(self, records: dict[str, dict], *, dirty_keys: set[str] | None = None) -> bool:
        if not isinstance(records, dict):
            raise ValueError("invalid JSON snapshot records")
        if dirty_keys is not None and (not isinstance(dirty_keys, (set, frozenset))
                                       or any(not isinstance(key, str) for key in dirty_keys)):
            raise ValueError("invalid JSON snapshot dirty keys")
        with self._lock:
            try:
                order = tuple(records)
                changed = self._order != order or self._signature != self._file_signature()
                next_cache = {}
                encoded_rows = []
                cached_bytes = 0
                for key, record in records.items():
                    if not isinstance(key, str) or not isinstance(record, dict):
                        raise ValueError("invalid JSON snapshot record")
                    previous = self._cache.get(key)
                    if previous is not None and ((dirty_keys is not None and key not in dirty_keys)
                                                 or _json_equal(previous[0], record)):
                        snapshot, encoded = previous
                    else:
                        encoded = _encode_record(record)
                        snapshot = None
                        changed = True
                    encoded_rows.append(encoded)
                    # 缓存是优化而不是权威数据。超出上限仍完整保存，只不保留深副本。
                    # Python Unicode 最坏每字符四字节，按上界限制编码缓存的驻留大小。
                    size = len(encoded) * 4
                    if len(next_cache) < MAX_CACHE_RECORDS and cached_bytes + size <= MAX_CACHE_BYTES:
                        next_cache[key] = (snapshot if snapshot is not None else copy.deepcopy(record), encoded)
                        cached_bytes += size
                if not changed:
                    return False
                payload = self._prefix + ",".join(encoded_rows) + self._suffix
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                                     prefix=f".{self.path.name}.", delete=False) as stream:
                        temporary = Path(stream.name)
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, self.path)
                    directory = os.open(self.path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
                # 必须等文件及目录同步都成功，失败后下一次仍完整重试；不能缓存可变原对象。
                self._cache = next_cache
                self._order = order
                self._signature = self._file_signature()
                return True
            except BaseException:
                # A任务提交失败后，下次可能由B触发保存；失效整个缓存才能带上A未提交变更。
                self._cache.clear()
                self._order = None
                self._signature = None
                raise
