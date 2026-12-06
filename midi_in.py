"""USB-MIDI 输入：把 G-System 的踩踏翻译成"网络指令"，喂给 KpaClient。

背景与边界（2026-11-28 实测定案）：
    接线改为 G-System 的 MIDI OUT -> Pi 的 USB-MIDI IN，KPA 不再直接收 MIDI。
    Pi 拿到踩踏后分三路处理：
      1) 切音色类（PC 与 CC48~54）：libkp 硬性拒收，必须走 Navigator
         （select_slot / step_rig / step_bank / navigate_to），否则抛
         RigLoadRequiresNavigatorError；两条切音色指令同时在途会让机器错乱。
      2) 效果块/Delay/Reverb/Tap/Tuner：走 libkp 原生接口（set_effect_enabled /
         tap_tempo / tuner_mode）。最初的"原样字节透传"在 Head 上无效，见文末
         v1.4.1 修正。
      3) 其余 CC（音量、表情踏板等）：send_raw 透传，仅把通道位改写为 KPA 认的通道。

G-System 实测输出（ch10，现场抓包）：
    CC17/18/19/20 效果块 A~D   CC27 Delay   CC29 Reverb
    CC30 Tap   CC31 Tuner   CC48 Up   CC49 Down   CC50~54 slot 1~5
    每条消息前还夹一个 0xFF（System Reset），本模块默认丢弃。

2026-11-28 现场反馈修正（v1.4.1）：
    1) CC48/49 改为"上一组/下一组"——libkp 的 step_bank() 就是整组跳
       （内部等价于 step_rig(±BANK_SLOTS)），所以默认 updown_mode = "bank"。
    2) 透传的 CC（17~20 / 27 / 29 / 30 / 31）到了 KPA 没反应：G-System 发的是
       ch10（状态字节 0xB9），而 libkp 自己的控制消息一律用 CC_CHANNEL=0
       （即 MIDI 通道 1）发送，且走同一条 stream 通道时切换 slot 是有效的。
       说明 KPA 的参数流按通道 1 认消息，ch10 的原始字节被丢弃。
       因此这三类改走 libkp 原生接口（通道由库决定）；仍未识别的 CC 才透传，
       并把握手状态字节的通道位改写为 kpa_channel（默认 1）。
    3) 现场抓包 CC17~20 / 27 / 29 只发 value=0，透传只会关不会开，
       故按"翻转"语义处理，并用 fx_debounce_ms 去抖。

2026-11-28 二次抓包修正（v1.4.2）：
    CC17~20 / 27 / 29 在 G-System 上是标准的 **Toggle 模式**：踩一下发 127，
    再踩一下发 0，一次踩踏只发一条消息（每个 CC 4 次踩踏 = 4 条消息，
    时间线上值严格交替，不像 CC48~54 那样 127/0 成对出现）。
    因此不需要"翻转"语义——翻转必须先读 KPA 当前状态再取反，多一次往返，
    且读到旧状态就会把块按反。改为**按值下发**：value >= 64 即开，否则关。
    好处是幂等：连着两条 127 仍然只是"开"，不会因为重复消息反向。
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)

try:
    import mido
except Exception as exc:                       # 允许无 mido 的机器导入本模块做单测
    mido = None
    _MIDO_IMPORT_ERROR = exc
else:
    _MIDO_IMPORT_ERROR = None

# KPA 切音色控制：libkp 只允许走 Navigator，见 model.RIG_LOAD_CONTROLLERS。
CC_UP = 48
CC_DOWN = 49
CC_SLOT_FIRST = 50          # 50~54 -> slot 1~5
CC_SLOT_LAST = 54
CC_TAP = 30
CC_TUNER = 31
PRESS_THRESHOLD = 64        # 踩下=127、松开=0；只在 >=64 时触发，避免一次踩踏切两次

# 效果块 / Delay / Reverb：走 libkp 状态写（set_effect_enabled），按 CC 值下发。
# G-System 这几个踏板是 Toggle 模式（踩一下 127、再踩一下 0），所以值本身就是
# 目标状态，不需要翻转；也不需要看 KPA 当前状态，少一次往返、不怕读到旧值。
FX_SLOTS = {
    17: "A",    # module A
    18: "B",    # module B
    19: "C",    # module C
    20: "D",    # module D
    27: "DLY",  # delay
    29: "REV",  # reverb
}

# KPA 参数流接受的 MIDI 通道（1-based）。libkp 的 CC_CHANNEL 是 0，即通道 1；
# 它自己的 CC47/CC50~54 走这条通道切换 slot 有效，证明设备认的是通道 1。
KPA_CHANNEL_DEFAULT = 1

# 这些消息类型与音乐无关（时钟、系统复位等），一律不转发。
_SKIP_TYPES = frozenset({
    "clock", "start", "continue", "stop", "active_sensing", "reset",
    "quarter_frame", "songpos", "song_select", "tune_request", "sysex",
})


def is_realtime(msg) -> bool:
    """是否属于应丢弃的系统实时/系统公共消息。"""
    return str(getattr(msg, "type", "")) in _SKIP_TYPES


def retarget_channel(raw: bytes, kpa_channel: int = KPA_CHANNEL_DEFAULT) -> bytes:
    """把通道语音消息（0x80~0xEF 状态字节）的通道位改写为 KPA 认的通道。

    kpa_channel <= 0 表示不改写，原样透传（兜底开关）。
    SysEx / 系统消息（0xF0 起）不动通道位。
    """
    try:
        ch = int(kpa_channel)
    except (TypeError, ValueError):
        ch = KPA_CHANNEL_DEFAULT
    if ch <= 0 or not raw:
        return raw
    status = raw[0]
    if not (0x80 <= status <= 0xEF):
        return raw
    low = (max(1, min(16, ch)) - 1) & 0x0F
    new_status = (status & 0xF0) | low
    if new_status == status:
        return raw
    return bytes([new_status]) + bytes(raw[1:])


def decode(msg, channel: int | None = None, updown_mode: str = "bank",
           passthrough_others: bool = True,
           kpa_channel: int = KPA_CHANNEL_DEFAULT) -> list[tuple[str, object]]:
    """把一条 mido 消息解码成 KpaClient 可执行的动作列表。

    返回 [("slot", 1..5) | ("step", ±1) | ("bank", ±1) | ("nav", index)
          | ("fx", (槽名, 是否开启)) | ("tap", None) | ("tuner", bool) | ("raw", bytes)]。
    纯函数，不碰 IO，便于单测覆盖时序与边界。
    """
    if is_realtime(msg):
        return []

    msg_channel = getattr(msg, "channel", None)
    if channel and isinstance(msg_channel, int) and (msg_channel + 1) != channel:
        return []

    kind = getattr(msg, "type", "")
    if kind == "program_change":
        # KPA 的 program 号即扁平 0-based 音色索引，交给 Navigator 解析 bank/slot。
        return [("nav", int(getattr(msg, "program", 0)))]

    if kind != "control_change":
        return []

    cc = int(getattr(msg, "control", -1))
    value = int(getattr(msg, "value", 0))

    if cc in (CC_UP, CC_DOWN):
        if value < PRESS_THRESHOLD:
            return []           # 松开消息，忽略
        forward = cc == CC_UP
        if str(updown_mode).lower() == "rig":
            return [("step", 1 if forward else -1)]
        return [("bank", 1 if forward else -1)]

    if CC_SLOT_FIRST <= cc <= CC_SLOT_LAST:
        if value < PRESS_THRESHOLD:
            return []
        return [("slot", cc - CC_SLOT_FIRST + 1)]

    if cc in FX_SLOTS:
        # Toggle 踏板：127 = 开、0 = 关，按值下发即可（幂等，重复消息不会反向）。
        return [("fx", (FX_SLOTS[cc], value >= PRESS_THRESHOLD))]
    if cc == CC_TAP:
        return [("tap", None)] if value >= PRESS_THRESHOLD else []
    if cc == CC_TUNER:
        return [("tuner", value >= PRESS_THRESHOLD)]

    if 21 <= cc <= 29 and value >= PRESS_THRESHOLD:
        # X / MOD 没有映射（FX_SLOTS 只覆盖 A~D / DLY / REV），会走下面的原样透传：
        # KPA 可能照样切换效果，但桥接不知道是哪个槽，也就无法回显到屏幕。
        # KPA 的效果块 CC 都落在 21~29 这段，踩下时打一行，现场一次即可定位真实编号。
        log.warning("未映射的效果块候选：CC%d = %d（通道 %s）→ 原样透传；"
                    "若这是 X 或 MOD，请把 %d 补进 FX_SLOTS", cc, value, msg_channel, cc)

    if passthrough_others:
        try:
            return [("raw", retarget_channel(bytes(msg.bin()), kpa_channel))]
        except Exception:       # 极少数消息不能序列化时跳过，不让桥接线程崩
            return []
    return []


class MidiBridge:
    """后台线程读 MIDI 输入，解码后调用 on_action(kind, arg) 交给 KpaClient。"""

    def __init__(self, cfg: dict, on_action):
        conf = (cfg or {}).get("midi_in") or {}
        self.enabled = bool(conf.get("enabled", False))
        self.keyword = str(conf.get("device_name_keyword", "") or "").strip().lower()
        self.channel = int(conf.get("channel", 0) or 0)
        self.updown_mode = str(conf.get("updown_mode", "bank") or "bank").lower()
        self.kpa_channel = int(conf.get("kpa_channel", KPA_CHANNEL_DEFAULT) or 0)
        # 效果块去抖：Toggle 踏板一次踩踏只发一条消息，正常踩踏间隔 ≥0.5s，
        # 这个窗口只用来吞掉偶发的重复报文（USB 重传 / 端口重开时的回放），
        # 窗口取 300ms 不会误伤真人连续快踩。
        self.fx_debounce = max(0.0, float(conf.get("fx_debounce_ms", 300)) / 1000.0)
        self.passthrough = bool(conf.get("passthrough_others", True))
        self.rescan_interval = max(1.0, float(conf.get("rescan_interval_s", 5.0)))
        # USB 热插拔检测周期：端口对象不会因为设备消失而报错（实测 2026-12-06），
        # 只能主动重枚举输入端口才能发现"拔了又插回来"。
        self.port_check_interval = max(0.5, float(conf.get("port_check_s", 2.0)))
        self.on_action = on_action

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._port = None
        self._port_name = ""
        self._last_check = 0.0
        self.ready = False
        self._last_error = ""
        self._unknown_channel_logged = False
        # 效果块去抖：同一槽位 fx_debounce 内的重复报文只下发一次。
        self._fx_last: dict[str, float] = {}

    # ------------------------------------------------------------------
    def start(self) -> None:
        if not self.enabled:
            log.warning("MIDI 输入桥接未启用（midi_in.enabled=false），踩 G-System 不会控制 KPA")
            return
        if mido is None:
            log.error("MIDI 输入不可用，mido 未安装: %s", _MIDO_IMPORT_ERROR)
            return
        self._thread = threading.Thread(target=self._run, name="midi-in", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
        self._close_port()

    # ------------------------------------------------------------------
    def _open(self) -> bool:
        try:
            names = mido.get_input_names()
        except Exception as exc:
            self._note_error(f"无法枚举 MIDI 输入端口: {type(exc).__name__}: {exc}")
            return False
        if not names:
            self._note_error("没有 MIDI 输入端口（检查 USB-MIDI 线与 G-System OUT 接线）")
            return False

        target = next((n for n in names if self.keyword and self.keyword in n.lower()), None)
        if target is None:
            # 关键字没配上时，宁可不用也不乱选：选错端口等于脚上没反应却查不出原因。
            self._note_error(f"没有端口匹配关键字 {self.keyword!r}，现有: {names}")
            return False
        try:
            self._port = mido.open_input(target)
            self._port_name = target
            self._last_check = time.monotonic()
            self.ready = True
            self._last_error = ""
            log.warning("MIDI 输入已连接：%s（接收通道 %s，Up/Down=%s，透传改写为 KPA 通道 %s）",
                        target, self.channel or "全部", self.updown_mode,
                        self.kpa_channel if self.kpa_channel > 0 else "不改写")
            return True
        except Exception as exc:
            self._note_error(f"打开 MIDI 输入失败 {target}: {type(exc).__name__}: {exc}")
            return False

    def _close_port(self) -> None:
        self.ready = False
        self._port_name = ""
        if self._port is None:
            return
        try:
            self._port.close()
        except Exception:
            pass
        self._port = None

    def _note_error(self, text: str) -> None:
        """同样的错误只报一次，避免 USB 线没插时日志被刷满。"""
        if text != self._last_error:
            self._last_error = text
            log.warning("MIDI 输入：%s", text)

    # ------------------------------------------------------------------
    def _hotplug_check(self) -> bool:
        """USB 热插拔检测：端口对象不会因设备消失而报错，只能主动重枚举。

        实测（2026-12-06 现场）：拔掉 G-System 的 USB-MIDI 再插回，`iter_pending()`
        既不抛异常也不再返回消息，进程会一直抱着一根死端口，必须重启服务才恢复。
        这里每 `port_check_s` 秒（默认 2s）重枚举一次输入端口：

          - 没有任何名字匹配关键字 → 判定已拔出，关端口、回到重扫；
          - 名字变了（ALSA 客户端号会变，如 `… MIDI 1 28:0` → `… MIDI 1 32:0`）
            → 判定重新枚举过，关掉重开。

        返回 True 表示可以继续读，False 表示端口已关、本轮应重新建连。
        """
        if self._port is None:
            return True
        now = time.monotonic()
        if (now - self._last_check) < self.port_check_interval:
            return True
        self._last_check = now
        try:
            names = mido.get_input_names()
        except Exception:
            # 枚举本身出错（后端异常）不能当作拔线，否则会无谓地抖动端口
            return True
        if not self.keyword:
            return True                 # 没配关键字无法按名字判定，退回异常路径
        target = next((n for n in names if self.keyword in n.lower()), None)
        if target is None:
            log.warning("MIDI 输入中断：设备已拔出（无端口匹配关键字 %r），"
                        "每 %.0fs 重扫，插回即恢复", self.keyword, self.rescan_interval)
            self._close_port()
            return False
        if self._port_name and target != self._port_name:
            log.warning("MIDI 输入端口重新枚举（%s → %s），关闭后重开",
                        self._port_name, target)
            self._close_port()
            return False
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._port is None and not self._open():
                self._stop.wait(self.rescan_interval)
                continue
            if not self._hotplug_check():
                continue            # 端口刚被关掉，下一轮 _open 会重新枚举
            try:
                for msg in self._port.iter_pending():
                    self._dispatch(msg)
            except Exception as exc:
                log.warning("MIDI 输入中断，%s 后重开: %s: %s",
                            self.rescan_interval, type(exc).__name__, exc)
                self._close_port()
                self._stop.wait(self.rescan_interval)
                continue
            self._stop.wait(0.005)      # 5ms 轮询：踩踏到下发 <10ms，远低于人手感知

    def _dispatch(self, msg) -> None:
        if self.channel and not self._unknown_channel_logged:
            ch = getattr(msg, "channel", None)
            if isinstance(ch, int) and not is_realtime(msg) and (ch + 1) != self.channel:
                self._unknown_channel_logged = True
                log.warning("收到非配置通道的 MIDI（ch%d，配置 ch%d），已忽略；"
                            "若全部忽略请改 midi_in.channel", ch + 1, self.channel)

        actions = decode(msg, channel=self.channel, updown_mode=self.updown_mode,
                         passthrough_others=self.passthrough, kpa_channel=self.kpa_channel)
        for kind, arg in actions:
            if kind == "fx":
                # 去抖按槽位计（不是按值）：万一踏板把 127/0 成对发，只认第一条。
                key = str(arg[0])
                now = time.monotonic()
                last = self._fx_last.get(key, 0.0)
                if self.fx_debounce and (now - last) < self.fx_debounce:
                    continue
                self._fx_last[key] = now
            try:
                self.on_action(kind, arg)
            except Exception as exc:
                log.warning("MIDI 动作投递失败 %s %s: %s: %s",
                            kind, arg, type(exc).__name__, exc)
