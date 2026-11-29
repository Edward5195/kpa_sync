"""状态模型：KPA 线程写入，主线程读取。所有读写都加锁，并只记录真正变化的字段。"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, fields


_META_FIELDS = {"dirty"}


@dataclass
class AppState:
    # ---- 业务状态 ----
    rig_name: str = "--"
    # Performance（= KPA 的 bank，屏幕上的 003）名称，如 "Guthrie amps"。
    # libkp 0.3.0 未建模，由 kpa_client 用 $47 扩展字符串在 0x4000 读取；
    # 读不到就留空，界面不画这一行（绝不编一个名字出来）。
    perf_name: str = ""
    # True = 这个名字属于上一组，新组还没读到。界面会用暗色显示而不是整行消失：
    # 换组瞬间 KPA 正在加载 rig，请求常常超时，若直接清空就会出现"名字没了"。
    perf_name_stale: bool = False
    amp_name: str = ""                 # Amp 名称，空 = 回退 Performance 名
    cabinet_name: str = ""             # Cabinet 名称，空 = 回退 Performance 名
    knobs: dict = field(default_factory=dict)  # {"gain": 0.62, ...} 0.0~1.0，缺路不画亮灯
    perf: int = 0
    slot: int = 0                      # 1~5，0 = 未知
    tuner_active: bool = False
    tuner_note: str = "--"
    tuner_cents: int = 0
    tuner_cents_valid: bool = False     # False = Head 未给出 deviance，界面应显示 "--"
    tuner_cents_source: str = ""        # event / request / snapshot / mock
    tuner_strobe_phase: int = 0         # 0..16383，仅用于动画
    tuner_strobe_segments: tuple = ()   # 三个段驱动，仅用于动画
    stomps: dict = field(default_factory=dict)   # {"a": True, "b": False, "delay": ...}
    stomp_names: dict = field(default_factory=dict)  # {"a": "Kemper Drive", ...} 抓取的效果类型名，仅供显示
    morph: int = 0                     # 0~127
    morph_on: bool = False             # MorphButton 按下状态（KP Viewer 的 M 方块高亮）
    conn_ok: bool = False
    data_delay: bool = False
    link_down: bool = False            # 网卡载波丢失（拔网线）-> 界面显示"等待网线"
    midi_ok: bool = False
    # TAP 拍灯：True = 设备这一拍正亮着（跟随 BeatPulse 的 on 值）。
    # tap_ts 是最后一次真实脉冲的 monotonic 时刻，渲染器用它判断"设备还在推拍"，
    # 超过约 2.5 拍没脉冲才退回按 BPM 本地补拍（避免灯死掉看不出活着）。
    tap_beat: bool = False
    tap_ts: float = 0.0
    tempo_bpm: int = 0                 # 0 = 设备还没给过 tempo
    reconnect_count: int = 0
    temp_c: float | None = None
    error_code: str = ""

    # ---- 内部字段 ----
    dirty: bool = True
    _last: dict = field(default_factory=dict)
    _changes: list = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    # ------------------------------------------------------------------
    def snapshot(self) -> dict:
        """返回可安全交给渲染器的浅拷贝（dict 单独复制）。"""
        with self._lock:
            out = {}
            for f in fields(self):
                if f.name.startswith("_") or f.name in _META_FIELDS:
                    continue
                value = getattr(self, f.name)
                out[f.name] = dict(value) if isinstance(value, dict) else value
            return out

    # ------------------------------------------------------------------
    def apply(self, new: dict) -> None:
        """libkp 适配层回调入口：只记录真正变化的部分。

        stomps 是嵌套字典，逐个子键比较，避免一个 stomp 变化导致全部 CC 重发。
        """
        if not new:
            return
        changed: dict = {}
        with self._lock:
            for key, value in new.items():
                if not hasattr(self, key) or key.startswith("_") or key in _META_FIELDS:
                    continue
                if key == "stomps":
                    old = dict(getattr(self, key) or {})
                    sub: dict = {}
                    for stomp_name, stomp_value in (value or {}).items():
                        if old.get(stomp_name) != stomp_value:
                            sub[stomp_name] = stomp_value
                            old[stomp_name] = stomp_value
                    if sub:
                        setattr(self, key, old)
                        changed["stomps"] = sub
                    continue
                if getattr(self, key) != value:
                    setattr(self, key, value)
                    changed[key] = value

            if changed:
                self.dirty = True
                self._changes.append(changed)

    # ------------------------------------------------------------------
    def force_full(self) -> None:
        """把当前全部状态重新排入变更队列（MIDI 端口刚打开/重开时补发全量）。"""
        with self._lock:
            full = {}
            for f in fields(self):
                if f.name.startswith("_") or f.name in _META_FIELDS:
                    continue
                value = getattr(self, f.name)
                full[f.name] = dict(value) if isinstance(value, dict) else value
            self._changes.append(full)
            self.dirty = True

    # ------------------------------------------------------------------
    def drain_changes(self) -> list[dict]:
        with self._lock:
            out = self._changes
            self._changes = []
            return out

    # ------------------------------------------------------------------
    def take_dirty(self) -> bool:
        """读取并清除重绘标记。"""
        with self._lock:
            was = self.dirty
            self.dirty = False
            return was

    def mark_dirty(self) -> None:
        with self._lock:
            self.dirty = True

    # ------------------------------------------------------------------
    @staticmethod
    def now() -> float:
        return time.monotonic()
