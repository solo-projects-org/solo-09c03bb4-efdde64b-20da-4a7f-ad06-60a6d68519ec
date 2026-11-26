"""持久化：分站清单与省站总清单（原子写入 + 进程内/跨进程锁）。

设计要点
--------
- 一个 JSON 文件同时保存各分站清单与由它们合并出的总清单，写入走
  「临时文件 + fsync + os.replace」：进程崩溃或重启时，读到的要么是旧版
  全部内容，要么是新版全部内容，不会出现半份总清单。
- 换报事务在锁内完成「读当前 → 替换本批分站 → 合并 → 整体校验 → 写入」，
  本批未报的分站取的是锁内刚读到的最新状态，因此并发换报不会互相覆盖。
  校验失败直接抛 ``BatchError``，文件保持原样——含失效引用的总清单不会生效。
- 锁分两层：``threading.RLock`` 管同进程（gunicorn 线程），``fcntl.flock``
  管跨进程（多 worker / 多容器共享卷）。两层都不替代原子写入，只防丢更新。
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from dataclasses import dataclass, field

from .aggregation import BatchError, build_master

try:  # pragma: no cover - Linux 上始终可用，保留可移植性
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


class StoreError(RuntimeError):
    """持久化层不可用（文件损坏、权限不足等）。"""


@dataclass
class Snapshot:
    version: int
    stations: dict[str, dict] = field(default_factory=dict)
    master: dict | None = None
    meta: dict = field(default_factory=dict)

    def to_public(self) -> dict:
        """给网页的只读视图（不含内部的分站原始清单）。"""
        return {
            "version": self.version,
            "has_master": self.master is not None,
            "master": copy.deepcopy(self.master),
            "meta": copy.deepcopy(self.meta),
        }


EMPTY_META = {
    "station_count": 0,
    "stations": [],
    "material_count": 0,
    "archive_count": 0,
    "table_count": 0,
    "merged_archives": [],
}


class MasterStore:
    def __init__(self, path: str):
        self.path = path
        self.lock_path = path + ".lock"
        self._lock = threading.RLock()

    # ------------------------------------------------------------- 读
    def _read_locked(self) -> Snapshot:
        try:
            with open(self.path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except FileNotFoundError:
            return Snapshot(version=0, meta=copy.deepcopy(EMPTY_META))
        except (OSError, ValueError) as exc:
            # 文件存在但读不出来：宁可报错，也不把坏文件当成空清单。
            raise StoreError(f"总清单文件不可读：{exc}") from exc

        if not isinstance(payload, dict):
            raise StoreError("总清单文件格式不正确（应为 JSON 对象）")
        version = payload.get("version")
        master = payload.get("master")
        stations = payload.get("stations") or {}
        meta = payload.get("meta") or {}
        if (
            not isinstance(version, int)
            or not isinstance(stations, dict)
            or not isinstance(master, dict)
            or not isinstance(meta, dict)
        ):
            raise StoreError("总清单文件格式不正确（version/stations/master/meta 字段缺失）")
        return Snapshot(
            version=version,
            stations=copy.deepcopy(stations),
            master=copy.deepcopy(master),
            meta=copy.deepcopy(meta),
        )

    def get(self) -> Snapshot:
        with self._lock:
            with self._flock():
                return self._read_locked()

    # ------------------------------------------------------------- 写
    def apply_batch(self, submissions: list[tuple[str, dict]]) -> Snapshot:
        """在一个事务内整份替换本批分站并提交新总清单。

        成功：版本 +1，返回新快照。
        失败：抛 :class:`BatchError`（含全部原因与当前版本），文件不变。
        """
        with self._lock:
            with self._flock():
                current = self._read_locked()
                stations = copy.deepcopy(current.stations)
                for code, state in submissions:
                    stations[code] = state
                try:
                    master, meta = build_master(stations)
                except BatchError as exc:
                    raise BatchError(exc.errors, version=current.version) from None
                snapshot = Snapshot(
                    version=current.version + 1,
                    stations=stations,
                    master=master,
                    meta=meta,
                )
                self._write_atomic(snapshot)
                return copy.deepcopy(snapshot)

    def _flock(self):
        return _FileLock(self.lock_path)

    def _write_atomic(self, snapshot: Snapshot) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".master-", suffix=".json.tmp", dir=directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "version": snapshot.version,
                        "stations": snapshot.stations,
                        "master": snapshot.master,
                        "meta": snapshot.meta,
                    },
                    fh,
                    ensure_ascii=False,
                    indent=2,
                )
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        # 目录项也落盘，避免重启后丢失 rename。
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


class _FileLock:
    """跨进程互斥锁；锁文件独立于总清单，进程崩溃由内核自动释放。"""

    def __init__(self, lock_path: str):
        self.lock_path = lock_path
        self._fh = None

    def __enter__(self):
        directory = os.path.dirname(os.path.abspath(self.lock_path))
        os.makedirs(directory, exist_ok=True)
        self._fh = open(self.lock_path, "a+", encoding="utf-8")
        if fcntl is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fh is None:
            return False
        try:
            if fcntl is not None:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None
        return False
