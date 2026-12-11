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

        # 多路输出：两块踏板各占一路 USB，同一份灯状态要发给每一路。
        # 端口名 → port；last_value 按路分开记，某一路拔插后只需补发那一路。
        self._ports: dict[str, object] = {}
        self._last: dict[str, dict[int, int]] = {}
        self._last_pc: int | None = None
        self._next_scan = 0.0
        self._reopened = False

        # Looper 灯（SW13 = CC81 / SW14 = CC82）：KPA 不提供状态回读，状态由
        # looper_state.LooperState 推演后送到这里。这两颗灯**不进 _last**，
        # 因为 _resend_all 会在每次踏板报文后重发 _last 里的全部 CC —— 若踏板
        # 万一 thru，重发 81/82 就等于替人踩 Looper。灯用独立通道单独发。
        self.looper_led = bool(self.cfg.get("looper_led", True))
        self.looper_blink_ms = max(80, int(self.cfg.get("looper_blink_ms", 450) or 450))
        # 常亮态的重钉周期。**默认 2s，只当安全网**，不靠它维持亮度：
        # 2026-12-12 曾一路压到 200ms、60ms，理由都是"稳态被看成在闪"，最后发现
        # 真正原因是**踏板配置软件里 SW13 的灯被设成了"闪烁"模式** —— 我们下发
        # 常亮 127，它自己按闪烁显示。灯改回常亮（电平）模式后，重钉就只是兜底：
        # 覆盖 4.22 那条"踏板固件会在按键抬起时清灯"（`_resend_all` 另有强制补钉）。
        # 现场意义：如果哪天某颗灯又开始闪，**先去看踏板软件里那颗灯的 LED 模式**，
        # 不要再加大这里的频率 —— 那样只会让总线变吵，不会让灯变常亮。
        self.looper_reassert_ms = max(200, int(
            self.cfg.get("looper_reassert_ms", 2000) or 2000))
        self._looper_state = ""
        self._looper_phase = -1
        self._looper_ports = 0
        self._looper_next = 0.0

        # 重发确认（三重保险，全部绕过去重缓存）：
        # 现场 2026-12-07：踏板固件在"按键抬起"时会把刚点亮的灯清掉，而 Pi 的 CC 往往
        # 早于抬起到达 -> 灯亮一下又被清掉 -> 表现为"有时亮、有时不亮"。
        #   ① 变化后按 reassert_ms 间隔连发 reassert_times 次（覆盖人手按住的时长）；
        #   ② 收到踏板任何报文（按下/松开）后，延迟 reassert_input_delay_ms 再全量重发
        #      一次 —— 抬起清灯发生在它自己固件里，我们从"收到抬起报文"倒推重钉，
        #      比任何固定延时都准，也不怕按住多久；
        #   ③ 顺带修掉"踩的是当前 slot"这种没有状态变化、因而 ①②都触发不了的情况，
        #      因为踏板照样会发报文，②就会补发。
        self.reassert_ms = max(0, int(self.cfg.get("reassert_ms", 300) or 0))
        self.reassert_times = max(1, int(self.cfg.get("reassert_times", 6) or 1))
        self.reassert_on_input = bool(self.cfg.get("reassert_on_input", True))
        self.reassert_input_delay_ms = max(
            0, int(self.cfg.get("reassert_input_delay_ms", 120) or 0))
        self._reassert: dict[int, int] = {}
        self._reassert_at = 0.0
        self._reassert_left = 0
        self._full_queue: list[float] = []   # 收到踏板报文后的全量重发时刻表
        self._log_led = bool(self.cfg.get("log_led", False))

        if mido is None:
            log.error("mido 未安装，MIDI 输出不可用: %s", _MIDO_IMPORT_ERROR)
        else:
            self._rescan()

    # ------------------------------------------------------------------
    def _matches(self, name: str) -> bool:
        low = name.lower()
        # 自家的监听客户端和 ALSA 的 Midi Through 都不是踏板：关键字留空时
        # 它们会一起命中，往那儿发等于把灯发进虚空（Midi Through 还可能自环）。
        if "midi through" in low or "rtmidi" in low:
            return False
        return (not self.keyword) or (self.keyword.lower() in low)

    def _rescan(self) -> bool:
        """枚举 → 多退少补：新出现的打开、消失的关掉，两路互不影响。"""
        if mido is None:
            return False
        try:
            names = mido.get_output_names()
        except Exception as exc:
            log.error("枚举 MIDI 输出端口失败: %s", exc)
            return bool(self._ports)
        want = [n for n in names if self._matches(n)]
        for name in list(self._ports):
            if name not in want:
                log.warning("MIDI 输出断开：%s（剩 %d 路，每 %.0fs 重扫）",
                            name, len(self._ports) - 1, self.rescan_interval)
                self._close_named(name)
        opened = False
        for name in want:
            if name in self._ports:
                continue
            try:
                port = mido.open_output(name)
            except Exception as exc:
                log.error("打开 MIDI 输出 %s 失败: %s", name, exc)
                continue
            self._ports[name] = port
            self._last[name] = {}
            opened = True
            log.warning("MIDI 输出已连接：%s（共 %d 路）", name, len(self._ports))
        if opened:
            self._last_pc = None            # 新开的一路要补发全量
            self._last_slot_pc = None
            self._reopened = True
        return bool(self._ports)

    def _close_named(self, name: str) -> None:
        port = self._ports.pop(name, None)
        self._last.pop(name, None)
        if port is None:
            return
        try:
            port.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    def tick(self) -> None:
        """主循环调用：定期重枚举，保证插回后无需状态变化也能恢复。

        与 4.18 同一个教训：端口对象在设备消失后不一定抛异常，
        所以不能靠 `closed` 标志判断，必须主动重扫（默认每 5s）。
        另外负责到点的"重发确认"（见 __init__ 里的 reassert_ms）。
        """
        now = time.monotonic()
        dropped = False
        for name in list(self._ports):          # 先摘掉已关闭的，再重扫补位
            try:
                closed = bool(getattr(self._ports[name], "closed", False))
            except Exception:
                closed = True
            if closed:
                log.warning("MIDI 输出端口已关闭：%s", name)
                self._close_named(name)
                dropped = True
        if dropped or now >= self._next_scan:
            self._next_scan = now + max(self.rescan_interval, 0.5)
            self._rescan()
        while self._full_queue and now >= self._full_queue[0]:
            self._full_queue.pop(0)
            self._resend_all()
        if self._reassert and now >= self._reassert_at:
            pending = dict(self._reassert)
            self._reassert_left -= 1
            if self._reassert_left > 0 and self.reassert_ms:
                self._reassert_at = now + self.reassert_ms / 1000.0
            else:
                self._reassert = {}
            for cc, value in pending.items():
                self._send_cc_force(cc, value)
        self._drive_looper()

    def note_pedal_input(self) -> None:
        """主循环调用：收到踏板报文（按下或松开）后安排全量重发。

        踏板固件在"按键抬起"时清灯，它发完报文我们就知道该重钉了。这里不立即发，
        留 `reassert_input_delay_ms` 让它先把自己的灯处理完，避免抢在前面又被清掉；
        再多补一枪（+350ms）兜住固件异步刷灯的少数情况。队列按"新事件覆盖旧队列"
        处理：一次踩踏会先来按下、再来松开，最后那枪正好落在松开之后。
        """
        if not self.reassert_on_input or not self._ports:
            return
        now = time.monotonic()
        delay = self.reassert_input_delay_ms / 1000.0
        self._full_queue = [now + delay, now + delay + 0.35]

    # ------------------------------------------------------------------
    # Looper 灯（SW13 / SW14）
    # ------------------------------------------------------------------
    def set_looper(self, state: str) -> None:
        """更新 Looper 状态（`looper_state.LooperState` 推演的结果）。

        桥接线程会调它，所以只做纯赋值，不在这里发 MIDI —— 真正下发在 `tick()`
        里由主循环完成，避免两个线程同时写同一路端口。
        """
        state = str(state or "").lower()
        if state != self._looper_state:
            self._looper_state = state
            self._looper_phase = -1

    def _send_cc_plain(self, cc: int, value: int) -> None:
        """发一条灯控 CC，**不写 `_last`、不进重发队列**（理由见 __init__）。"""
        for name in list(self._ports):
            port = self._ports.get(name)
            if port is None:
                continue
            try:
                port.send(mido.Message("control_change", channel=self.channel,
                                       control=cc, value=value))
            except Exception as exc:
                log.error("Looper 灯 CC%d 发送失败（%s），关闭该路等待重扫: %s", cc, name, exc)
                self._close_named(name)
                break

    def _drive_looper(self, force: bool = False) -> None:
        """按状态驱动 SW13 / SW14；闪烁只靠相位变化触发，与主循环频率无关。

        灯语义（现场约定 2026-12-12）：

            录音 / 叠录 -> SW13 闪，SW14 灭
            播放       -> SW13 常亮，SW14 灭
            停止       -> SW13 灭，SW14 常亮
            空         -> 两颗全灭

        **常亮由"踏板侧的 LED 模式"决定，Pi 只下发电平**：`127` = 亮、`0` = 灭。
        2026-12-12 那场"第二脚进播放却还在闪"的排查走了一大圈，最后发现是踏板
        配置软件把 SW13 的灯设成了"闪烁"模式 —— Pi 发的确实是常亮，踏板自己把它
        显示成闪。所以这里的重钉（`looper_reassert_ms`，默认 2s）只是安全网，用来
        覆盖"踏板固件在按键抬起时清灯"（4.22）；**灯闪就是灯的模式问题，不是频率不够**。
        `force=True` 用于踏板报文后的全量重钉（`_resend_all` 只覆盖 `_last`，
        81/82 故意不在里面）。
        """
        if not self.looper_led or not self._looper_state or not self._ports:
            return
        now = time.monotonic()
        state = self._looper_state
        if state in ("recording", "dubbing"):
            phase = int(now * 1000.0 / self.looper_blink_ms) & 1
        else:
            phase = 0
        ports_changed = len(self._ports) != self._looper_ports
        changed = force or ports_changed or phase != self._looper_phase
        due = now >= self._looper_next
        if not (changed or due):
            return
        self._looper_phase = phase
        self._looper_ports = len(self._ports)
        self._looper_next = now + self.looper_reassert_ms / 1000.0
        if state in ("recording", "dubbing"):
            on13, on14 = phase == 1, False
        elif state == "playing":
            on13, on14 = True, False
        elif state == "stopped":
            on13, on14 = False, True
        else:                  # empty / 未知状态 -> 全灭：宁可没信息，也不留假信息
            on13, on14 = False, False
        # 只对"该亮"的灯按重钉节奏反复下发；"该灭"的灯只在状态变化时发一次。
        # 灭的灯本来就该灭，固件扫描会自然维持，反复发 0 纯属占用通道。
        if changed or on13:
            self._send_cc_plain(81, 127 if on13 else 0)
        if changed or on14:
            self._send_cc_plain(82, 127 if on14 else 0)
        if self._log_led and changed:
            log.warning("Looper 灯：%s -> SW13=%s SW14=%s（%d 路%s）",
                        state, "亮" if on13 else "灭", "亮" if on14 else "灭",
                        len(self._ports), "，强制" if force else "")

    def _resend_all(self) -> None:
        """把每一路当前认为的灯状态原样再发一遍（绕过去重缓存）。"""
        if not self._ports:
            return
        if self._log_led:
            log.warning("LED 全量重发（%d 路）：%s", len(self._ports),
                        ", ".join(f"CC{cc}={v}" for cc, v in sorted(
                            self._last.get(next(iter(self._ports)), {}).items())))
        for name in list(self._ports):
            port = self._ports.get(name)
            if port is None:
                continue
            for cc, value in list(self._last.get(name, {}).items()):
                try:
                    port.send(mido.Message("control_change", channel=self.channel,
                                           control=cc, value=value))
                except Exception as exc:
                    log.error("重发 CC %d 失败（%s），关闭该路等待重扫: %s", cc, name, exc)
                    self._close_named(name)
                    break
        # 81/82 不在 _last 里（避免重发等于替人踩 Looper），所以必须单独补钉一次：
        # 踏板固件在抬键时清灯，这一发正好落在松开报文之后。
        self._drive_looper(force=True)

    def consume_reopened(self) -> bool:
        """返回并清除“端口刚打开”标志，主循环据此请求全量状态补发。"""
        was = self._reopened
        self._reopened = False
        return was

    @property
    def ready(self) -> bool:
        return bool(self._ports)

    # ------------------------------------------------------------------
    def _broadcast(self, msg) -> None:
        for name in list(self._ports):
            port = self._ports.get(name)
            if port is None:
                continue
            try:
                port.send(msg)
            except Exception as exc:
                log.error("发送 %s 失败（%s），关闭该路等待重扫: %s", msg, name, exc)
                self._close_named(name)

    def _send_cc(self, cc: int, value: int) -> bool:
        """按去重规则发送；返回"是否真的发出去了"。"""
        if not self._ports:
            return False
        value = max(0, min(127, int(value)))
        msg = None
        sent = False
        for name in list(self._ports):
            port = self._ports.get(name)
            if port is None:
                continue
            last = self._last.setdefault(name, {})
            if last.get(cc) == value:
                continue                # 核心去重：防止 libkp 全量推送刷灯
            if msg is None:
                msg = mido.Message("control_change", channel=self.channel,
                                    control=cc, value=value)
            try:
                port.send(msg)
                last[cc] = value
                sent = True
            except Exception as exc:
                log.error("发送 CC %d 失败（%s），关闭该路等待重扫: %s", cc, name, exc)
                self._close_named(name)
        return sent

    def _send_cc_force(self, cc: int, value: int) -> None:
        """绕过去重强发一次（重发确认用）。`_last` 照旧更新，不影响后续去重。"""
        if not self._ports:
            return
        msg = mido.Message("control_change", channel=self.channel,
                           control=cc, value=max(0, min(127, int(value))))
        for name in list(self._ports):
            port = self._ports.get(name)
            if port is None:
                continue
            try:
                port.send(msg)
                self._last.setdefault(name, {})[cc] = max(0, min(127, int(value)))
            except Exception as exc:
                log.error("重发 CC %d 失败（%s），关闭该路等待重扫: %s", cc, name, exc)
                self._close_named(name)

    # ------------------------------------------------------------------
    def send_state_change(self, change: dict) -> None:
        if not self._ports:
            self.tick()
            if not self._ports:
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

        sent: dict[int, int] = {}
        for cc, value in messages:
            if self._send_cc(cc, value):
                sent[cc] = value

        # P1：调音表锁脚钉
        lock_cc = int(self.cfg.get("tuner_lock_cc", 0) or 0)
        if lock_cc and "tuner_active" in change:
            lock_value = int(self.cfg.get("tuner_lock_value", 127))
            if self._send_cc(lock_cc, lock_value if change["tuner_active"] else 0):
                sent[lock_cc] = lock_value if change["tuner_active"] else 0

        if sent and self.reassert_ms:
            # 到点再原样重发：固件在"按键抬起"清灯时靠这一下把灯钉回正确状态。
            # 按住时间不定，所以连发 reassert_times 次（默认 300ms × 6 ≈ 1.8s）。
            self._reassert = sent
            self._reassert_left = self.reassert_times
            self._reassert_at = time.monotonic() + self.reassert_ms / 1000.0
        if sent and self._log_led:
            log.warning("LED 同步：%s（%d 路）",
                        ", ".join(f"CC{cc}={v}" for cc, v in sorted(sent.items())),
                        len(self._ports))

    # ------------------------------------------------------------------
    def send_program_change(self, perf: int) -> None:
        """P1：Performance 变化时发送 PC，program = perf - 1。"""
        if not self.cfg.get("send_program_change") or not self._ports:
            return
        program = max(0, min(127, int(perf) - 1))
        if self._last_pc == program:
            return
        self._broadcast(mido.Message("program_change", channel=self.channel, program=program))
        self._last_pc = program

    # ------------------------------------------------------------------
    def send_slot_pc(self, slot: int) -> None:
        """Slot 变化时发 PC：program = slot - 1 + slot_pc_offset。

        G-System 收到 PC 会切到对应预设，预设内保存的效果状态带动踏板 LED。
        带去重（同一 program 不重发），端口重开时自动补发。
        """
        if not self.slot_pc_mode or not self._ports:
            return
        slot = int(slot or 0)
        if slot <= 0:
            return
        program = max(0, min(127, slot - 1 + self.slot_pc_offset))
        if self._last_slot_pc == program:
            return
        self._broadcast(mido.Message("program_change", channel=self.channel, program=program))
        self._last_slot_pc = program
        log.info("Slot %d -> PC program %d 已发送", slot, program)

    # ------------------------------------------------------------------
    def close(self) -> None:
        for name in list(self._ports):
            self._close_named(name)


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

    def note_pedal_input(self) -> None:
        pass

    def set_looper(self, state: str) -> None:
        pass

    def close(self) -> None:
        pass
