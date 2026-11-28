"""USB-MIDI 输出：端口查找、自动重扫、CC 去重发送。"""
from __future__ import annotations

import logging
import time

log = logging.getLogger(__name__)

try:
    import mido
except Exception as exc:                       # 允许在无 mido 的机器上跑逻辑自测
    mido = None
    _MIDO_IMPORT_ERROR = exc
else:
    _MIDO_IMPORT_ERROR = None


def flatten_cc_mapping(cc_mapping: dict) -> dict[str, int]:
    """把 YAML 中的 {语义: {cc: N}} 展平成 {语义: N}，兼容直接的整数写法。"""
    out: dict[str, int] = {}
    for name, item in (cc_mapping or {}).items():
        if isinstance(item, dict):
            value = item.get("cc")
        else:
            value = item
        out[str(name)] = int(value)
    return out


class MidiSender:
    """只发 CC（可选 PC），发送前按 CC 号做 last_value 去重。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg["midi"] or {}
        self.mapping = flatten_cc_mapping(cfg.get("cc_mapping"))
        self.channel = int(self.cfg.get("channel", 1)) - 1
        self.rescan_interval = float(self.cfg.get("rescan_interval_s", 5.0))
        self.keyword = str(self.cfg.get("device_name_keyword", "") or "").strip()
        # Slot 同步：independent = 每个 slot 用独立 CC（匹配 G-System Preset Hold）；
        # 其余情况退回 value 模式（单 CC 带值 1~5）。
        self.slot_mode = str(self.cfg.get("slot_mode", "value")).lower()
        self.slot_ccs: list[int] = []
        for value in (self.cfg.get("slot_ccs") or []):
            try:
                self.slot_ccs.append(int(value))
            except (TypeError, ValueError):
                pass
        self._last_slot = 0

        # Slot 同步走 Program Change（G-System 收到 PC 切预设，间接驱动踏板 LED）。
        # 实测 G-System 踏板 LED 不响应外部 CC，但明确支持 Program Change In。
        # slot_pc_mode=true 时：slot 变化发 PC（program=slot-1+offset），不再发 slot CC。
        self.slot_pc_mode = bool(self.cfg.get("slot_pc_mode", False))
        self.slot_pc_offset = int(self.cfg.get("slot_pc_offset", 0) or 0)
        self._last_slot_pc: int | None = None

        self._port = None
        self._last: dict[int, int] = {}
        self._last_pc: int | None = None
        self._next_scan = 0.0
        self._reopened = False

        if mido is None:
            log.error("mido 未安装，MIDI 输出不可用: %s", _MIDO_IMPORT_ERROR)
        else:
            self._open_port()

    # ------------------------------------------------------------------
    def _matches(self, name: str) -> bool:
        return (not self.keyword) or (self.keyword.lower() in name.lower())

    def _open_port(self) -> bool:
        if mido is None:
            return False
        try:
            names = mido.get_output_names()
        except Exception as exc:
            log.error("枚举 MIDI 输出端口失败: %s", exc)
            names = []
        for name in names:
            if not self._matches(name):
                continue
            try:
                port = mido.open_output(name)
            except Exception as exc:
                log.error("打开 MIDI 端口 %s 失败: %s", name, exc)
                continue
            self._port = port
            self._last.clear()          # 强制补发全量
            self._last_pc = None
            self._last_slot_pc = None
            self._reopened = True
            log.warning("MIDI 端口已打开: %s", name)
            return True
        self._port = None
        return False

    # ------------------------------------------------------------------
    def tick(self) -> None:
        """主循环调用：检查端口存活性与重扫，保证插回后无需状态变化也能恢复。"""
        if self._port is not None:
            try:
                if bool(getattr(self._port, "closed", False)):
                    log.warning("MIDI 端口已关闭，准备重扫")
                    self._port = None
                    self._last.clear()
            except Exception:
                self._port = None
                self._last.clear()

        if self._port is None:
            now = time.monotonic()
            if now >= self._next_scan:
                self._next_scan = now + max(self.rescan_interval, 0.5)
                self._open_port()

    def consume_reopened(self) -> bool:
        """返回并清除“端口刚打开”标志，主循环据此请求全量状态补发。"""
        was = self._reopened
        self._reopened = False
        return was

    @property
    def ready(self) -> bool:
        return self._port is not None

    # ------------------------------------------------------------------
    def _send_cc(self, cc: int, value: int) -> None:
        if self._port is None:
            return
        value = max(0, min(127, int(value)))
        if self._last.get(cc) == value:
            return                      # 核心去重：防止 libkp 全量推送刷灯
        msg = mido.Message(
            "control_change",
            channel=self.channel,
            control=cc,
            value=value,
        )
        self._port.send(msg)
        self._last[cc] = value

    # ------------------------------------------------------------------
    def send_state_change(self, change: dict) -> None:
        if self._port is None:
            self.tick()
            if self._port is None:
                return

        messages: list[tuple[int, int]] = []

        if "slot" in change:
            slot = int(change["slot"] or 0)
            if slot > 0:
                if self.slot_pc_mode:
                    # PC 模式：slot 变化走 Program Change，不再发 slot CC。
                    # 必须在 CC 循环之前单独发送（PC 与 CC 是不同消息类型）。
                    self.send_slot_pc(slot)
                elif self.slot_mode == "independent" and len(self.slot_ccs) >= slot:
                    # 新 slot 发 127，其余发 0（配合 _send_cc 去重，只真正变化的两路）
                    for i, cc in enumerate(self.slot_ccs, start=1):
                        messages.append((cc, 127 if i == slot else 0))
                    self._last_slot = slot
                else:
                    messages.append((self.mapping["slot"], slot))
        if "tuner_active" in change:
            messages.append((self.mapping["tuner"], 127 if change["tuner_active"] else 0))
        if "morph" in change:
            messages.append((self.mapping["morph"], int(change["morph"])))

        for name, on in (change.get("stomps") or {}).items():
            key = str(name).lower()
            if key in self.mapping:
                messages.append((self.mapping[key], 127 if on else 0))

        for cc, value in messages:
            try:
                self._send_cc(cc, value)
            except Exception as exc:
                log.error("发送 CC %d 失败，关闭端口等待重扫: %s", cc, exc)
                self._drop_port()
                return

        # P1：调音表锁脚钉
        lock_cc = int(self.cfg.get("tuner_lock_cc", 0) or 0)
        if lock_cc and "tuner_active" in change:
            lock_value = int(self.cfg.get("tuner_lock_value", 127))
            try:
                self._send_cc(lock_cc, lock_value if change["tuner_active"] else 0)
            except Exception as exc:
                log.error("发送调音锁 CC 失败: %s", exc)
                self._drop_port()

    # ------------------------------------------------------------------
    def send_program_change(self, perf: int) -> None:
        """P1：Performance 变化时发送 PC，program = perf - 1。"""
        if not self.cfg.get("send_program_change") or self._port is None:
            return
        try:
            program = max(0, min(127, int(perf) - 1))
            if self._last_pc == program:
                return
            self._port.send(mido.Message("program_change", channel=self.channel, program=program))
            self._last_pc = program
        except Exception as exc:
            log.error("发送 Program Change 失败: %s", exc)
            self._drop_port()

    # ------------------------------------------------------------------
    def send_slot_pc(self, slot: int) -> None:
        """Slot 变化时发 PC：program = slot - 1 + slot_pc_offset。

        G-System 收到 PC 会切到对应预设，预设内保存的效果状态带动踏板 LED。
        带去重（同一 program 不重发），端口重开时自动补发。
        """
        if not self.slot_pc_mode or self._port is None:
            return
        slot = int(slot or 0)
        if slot <= 0:
            return
        program = max(0, min(127, slot - 1 + self.slot_pc_offset))
        if self._last_slot_pc == program:
            return
        try:
            self._port.send(mido.Message("program_change", channel=self.channel, program=program))
            self._last_slot_pc = program
            log.info("Slot %d -> PC program %d 已发送", slot, program)
        except Exception as exc:
            log.error("发送 Slot PC 失败: %s", exc)
            self._drop_port()

    # ------------------------------------------------------------------
    def _drop_port(self) -> None:
        self._port = None
        self._last.clear()
        self._next_scan = time.monotonic() + max(self.rescan_interval, 0.5)

    def close(self) -> None:
        if self._port is not None:
            try:
                self._port.close()
            except Exception:
                pass
            self._port = None


class NullSender:
    """midi.enabled=false 时的空实现，接口与 MidiSender 一致。

    桥接模式下 Pi 的 MIDI OUT 与 G-System 的 OUT 接在同一根线上，继续回发
    CC50~54 有形成 MIDI 环路的真实风险（G-System 把收到的 CC 转出 -> Pi 再
    转发给 KPA -> 又发一次）。而 LED 同步早已实测无效，这条输出没有收益，
    因此默认关闭。
    """

    def __init__(self, *args, **kwargs):
        self.ready = False

    def tick(self) -> None:
        pass

    def consume_reopened(self) -> bool:
        return False

    def send_state_change(self, change: dict) -> None:
        pass

    def send_program_change(self, perf: int) -> None:
        pass

    def send_slot_pc(self, slot: int) -> None:
        pass

    def close(self) -> None:
        pass
