# -*- coding: utf-8 -*-
"""手动模式的落盘存储（known-issues #4）。

`/offair` 的手动休眠锁、`/onair` 与 `/lurk` 的手动唤醒，原先只存在内存
`_manual_mode` 里，插件 `sync.py --reload` 或进程重启就全丢 —— 每次部署都会
把正在休眠的群悄悄放出来（2026-11-28 实测踩过）。

这里只存「手动」这一层，不存时间窗休眠：没手动过的群重启后仍跟时间窗走，
手动过的群重启后仍按手动走——这正是 `should_sleep()` 的优先级语义。

文件形如 plugin_data/astrbot_plugin_chatterbox/manual_mode.json：

    {"version": 1, "saved_at": 1796…, "groups": {"100000001": {"mode": "sleep", "at": …}}}

写盘失败、文件损坏都只告警不抛：宁可退回「跟时间窗」，也不要因为一个状态
文件让整个插件起不来。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable

from .presence import MANUAL_AWAKE, MANUAL_SLEEP

MODES = (MANUAL_SLEEP, MANUAL_AWAKE)


class ManualModes(dict):
    """{群号: "sleep"|"awake"}，每次变化立即落盘，重启时自动恢复。"""

    def __init__(
        self,
        path: str | Path,
        log=None,
        clock: Callable[[], float] = time.time,
    ):
        super().__init__()
        self._path = Path(path)
        self._log = log
        self._clock = clock
        self._at: dict[str, float] = {}
        self._load()

    # ── 读 ──

    def _load(self) -> None:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return  # 第一次运行，正常
        except OSError as exc:  # noqa: BLE001
            self._warn(f"手动模式文件读取失败：{exc!r}")
            return
        try:
            raw = json.loads(text)
        except ValueError as exc:  # noqa: BLE001
            self._warn(f"手动模式文件不是合法 JSON，按空表启动：{exc!r}")
            return
        groups = raw.get("groups") if isinstance(raw, dict) else None
        if not isinstance(groups, dict):
            self._warn("手动模式文件缺少 groups 字典，按空表启动")
            return
        for gid, item in groups.items():
            gid = str(gid or "").strip()
            if isinstance(item, dict):
                mode = str(item.get("mode") or "").strip()
                at = item.get("at")
            else:  # 手写或旧格式：直接写字符串
                mode = str(item or "").strip()
                at = None
            if not gid or mode not in MODES:
                self._warn(f"忽略手动模式脏数据：{gid!r}={mode!r}")
                continue
            dict.__setitem__(self, gid, mode)  # 绕开 __setitem__，避免加载时又写盘
            try:
                self._at[gid] = float(at) if at else 0.0
            except (TypeError, ValueError):
                self._at[gid] = 0.0
        if self:
            self._info(f"手动模式已恢复 {len(self)} 个群：{self._summary()}")

    # ── 写 ──

    def __setitem__(self, gid: str, mode: str) -> None:
        gid = str(gid or "").strip()
        mode = str(mode or "").strip()
        if not gid or mode not in MODES:
            self._warn(f"拒绝写入非法手动模式：{gid!r}={mode!r}")
            return
        if dict.get(self, gid) == mode:
            return  # 状态没变就不写盘：/onair 连点两次不会反复刷文件
        dict.__setitem__(self, gid, mode)
        self._at[gid] = self._clock()
        self.save()
        self._info(f"手动模式已保存 群={gid} 模式={mode}")

    def clear(self) -> dict[str, str]:
        """清空全部手动设定并落盘，返回被清掉的 {群号: 模式}（方便调用方打日志）。"""
        dropped = dict(self)
        if not dropped:
            return dropped
        dict.clear(self)
        self._at.clear()
        self.save()
        self._info(f"手动模式已清空 {len(dropped)} 个群：{self._summary_of(dropped)}")
        return dropped

    def save(self) -> None:
        """整表原子写：先写 .tmp 再 replace，避免半个文件把下次启动读崩。"""
        payload = {
            "version": 1,
            "saved_at": round(self._clock(), 3),
            "groups": {
                gid: {"mode": mode, "at": round(self._at.get(gid, 0.0), 3)}
                for gid, mode in self.items()
            },
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            tmp.replace(self._path)
        except OSError as exc:  # noqa: BLE001
            self._warn(f"手动模式写盘失败：{exc!r}")

    # ── 杂项 ──

    def _summary(self) -> str:
        return self._summary_of(self)

    def _summary_of(self, table: dict[str, str]) -> str:
        return "，".join(f"{gid}={mode}" for gid, mode in sorted(table.items()))

    def _info(self, text: str) -> None:
        if self._log is not None:
            self._log.info(f"[话匣子] {text}"[:300])

    def _warn(self, text: str) -> None:
        if self._log is not None:
            self._log.warning(f"[话匣子] {text}"[:300])
