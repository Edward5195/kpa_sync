"""Looper 状态推演：KPA 不提供状态回读，只能由 Pi 自己记账。

依据（2026-12-12 手动照步实测，`probe_looper.py --states`）：

KPA 只推**按钮事件** —— `$7D/88` 给 1 紧跟 0（Rec/Play/Dub 键）、`$7D/89`
给 1 紧跟 0（Stop 键）；五个阶段（清空/空闲/录音/播放/停止）里没有任何参数
给出稳定的状态值，`64~83`、`117~124` 那批 libkp 没命名的参数在手动操作下
一条都没推。`$41` 去请求 88 也永远回 0。所以想点灯，只能自己推。

状态机（按 Kemper 官方语义 + 现场踩踏习惯）：

    空 ──81──> 录音 ──81──> 播放 ──81──> 叠录 ──81──> 播放 ──…
                            │              │
                            └──────82──────┴──> 停止 ──81──> 播放
                                                  │
                            82 三连（窗口内）──> 空

两条实测得出的简化：

1. **不区分按下时长**。官方说"第 2 脚按住 = 设终点并直接进叠录"，但现场
   踩踏是 0.3~1.3s，KPA 依然按"点一下"处理（踩完正常进播放），所以这里
   每按一次就是一步。真要支持长按叠录，得把 press/release 两端时刻都传进来。
2. **三次 Stop 的窗口取 1.0s**。现场抓到的三连间隔是 0.29~0.33s，留足余量；
   KPA 自己的窗口没公开，取 1.0s 是"不会误合并两次独立停止"的最小值。

已知不覆盖的场景：**在 KPA 面板上操作 Looper**。面板按键不经过 Pi，状态机会
停在旧值上，灯也就停旧值。这是推演方案的固有限制，不是 bug。
"""

from __future__ import annotations

import time

#: 状态常量（对外就是这几个字符串，midi_out 按它们决定灯怎么亮）
EMPTY = "empty"          # 空 loop（或刚三击清空）
RECORDING = "recording"  # 正在录第一层
PLAYING = "playing"      # 正在循环播放
DUBBING = "dubbing"      # 正在叠录
STOPPED = "stopped"      # 有 loop，但已停止

#: 需要让 SW13 闪的两个状态（录音与叠录是同一件事的两面）
BLINKING = (RECORDING, DUBBING)


class LooperState:
    """把 CC81 / CC82 的**按下**事件推成 Looper 状态。

    只需要"按下了"，不需要时长、不需要设备回读。纯逻辑、无 IO，方便单测。
    """

    def __init__(self, triple_window_s: float = 1.0) -> None:
        self.state = EMPTY
        self.triple_window_s = max(0.2, float(triple_window_s))
        self._stop_times: list[float] = []

    # ------------------------------------------------------------------
    def on_event(self, action: str, now: float | None = None) -> str:
        """`action` 为 `"start"`（CC81）或 `"stop"`（CC82）。返回新状态。"""
        now = time.monotonic() if now is None else now
        act = str(action or "").lower()
        if act == "start":
            return self.on_start(now)
        if act == "stop":
            return self.on_stop(now)
        return self.state

    def on_start(self, now: float) -> str:
        """CC81 每按一次，状态往前一步。

        任何一次按 Start 都会打断"三连 Stop"的计数（人已经从停止动作里出来了）。
        """
        self._stop_times.clear()
        if self.state == EMPTY:
            self.state = RECORDING
        elif self.state == RECORDING:
            self.state = PLAYING
        elif self.state == PLAYING:
            self.state = DUBBING
        elif self.state == DUBBING:
            self.state = PLAYING
        elif self.state == STOPPED:
            self.state = PLAYING
        return self.state

    def on_stop(self, now: float) -> str:
        """CC82。窗口内连按三次 = Erase（清空），否则就是停止。"""
        self._stop_times = [t for t in self._stop_times
                            if now - t <= self.triple_window_s]
        self._stop_times.append(now)
        if len(self._stop_times) >= 3:
            self._stop_times.clear()
            self.state = EMPTY
            return self.state
        if self.state != EMPTY:
            self.state = STOPPED
        return self.state

    # ------------------------------------------------------------------
    @property
    def blink(self) -> bool:
        return self.state in BLINKING

    def reset(self) -> None:
        self.state = EMPTY
        self._stop_times.clear()
