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

2026-12-06 v1.7.0（换踏板，20 键自制板分成两块、各一路 USB）：
    1) 端口管理从"单个"改成"按名字集合收敛"：枚举到的匹配端口全部打开，每
       port_check_s 再枚举一次、多退少补。拔掉一路只关那一路，另一路继续收，
       ready = 至少还有一路在。
    2) device_name_keyword 支持多个（逗号分隔或 YAML 列表）；留空 = 接收全部
       输入端口——专用机器上两块板名字不同也不用逐个填。
    3) channel 支持列表 / 逗号串，两块板可以各用一个通道。
    4) FX_SLOTS 搬进 config（midi_in.fx_map），并补上 X / MOD：原来这两个槽没有
       映射，只能靠透传，屏幕也就永远收不到它们的回显。

2026-12-06 晚修正（对照 KEMPER 官方 MIDI Parameter Documentation 第 1 版）：
    效果块 CC 一律改成 **KPA 原生编号**，踏板按这套配，即便 Pi 掉线、踏板直插
    KPA 也照样能用：
        17 A   18 B   19 C   20 D   22 X   24 MOD   27 DLY(带 spillover)   29 REV
    v1.7.0 里 X=21 / MOD=22 是凭印象填的，与官方冲突（21 官方未定义，22 是 X、
    24 是 MOD），已改。26/28 是"无 spillover"版本，不用。
    另新增 CC80 = Looper 宏：Trigger / Undo / Erase 这些只有 NRPN 入口
    （CC99=125, CC98=参数号, CC06=0, CC38=1），单 CC 踏板一键发不出来，
    由 Pi 代发这一组。参数号由 `midi_in.looper_macro_param` 指定：
    **90 = Trigger（默认，2026-12-12 现场所配）**，93 = Undo/Redo，94 = Erase。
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
CC_LOOPER_START = 81        # Looper Start（Rec/Play/Dub），灯在 SW13
CC_LOOPER_STOP = 82         # Looper Stop（连按三次 = Erase），灯在 SW14
PRESS_THRESHOLD = 64        # 踩下=127、松开=0；只在 >=64 时触发，避免一次踩踏切两次

# 效果块 / Delay / Reverb：走 libkp 状态写（set_effect_enabled），按 CC 值下发。
# G-System 这几个踏板是 Toggle 模式（踩一下 127、再踩一下 0），所以值本身就是
# 目标状态，不需要翻转；也不需要看 KPA 当前状态，少一次往返、不怕读到旧值。
# v1.7.0 起这张表可被 config 覆盖（midi_in.fx_map），换踏板只需改配置、不动代码。
# 这里的默认值 = G-System 的编号，仅补上 X / MOD 两项（原来缺，那两个槽只能靠透传，
# 屏幕也就收不到回显）。
FX_SLOTS = {
    17: "A",    # module A
    18: "B",    # module B
    19: "C",    # module C
    20: "D",    # module D
    22: "X",    # module X（官方：22 = X，24 = MOD；21 未定义）
    24: "MOD",  # module MOD
    27: "DLY",  # delay（带 spillover；26 是不带 spillover 的版本，不用）
    29: "REV",  # reverb（带 spillover；28 是不带 spillover 的版本，不用）
}

# Looper 里只有 Start(CC81) / Stop(CC82) 有独立单 CC；Trigger / Undo / Erase /
# Reverse / 半速 全在 NRPN 页 125（CC99=125 选页，CC98=参数号，CC06=0，CC38=值）。
# 单 CC 踏板一键发不出四连发，所以留一个"宏 CC"：踩下 → Pi 代发 NRPN，松开 → CC38=0。
# 80 官方未定义，专用于本宏；脱机（踏板直插 KPA）时这一键无效。
#
# 2026-12-12 现场改配：这个宏从 "Undo/Redo（参数 93）" 改成 "Trigger（参数 90）"，
# 由 `midi_in.looper_macro_param` 指定，改主意只动配置、不动代码。
CC_LOOPER_MACRO = 80        # 宏 CC（踏板侧固定 80）
NRPN_PAGE = 125             # 官方：Looper 相关参数在 page 125 ($7D)
NRPN_LOOPER_TRIGGER = 90    # 90=Trigger（按住播、松开停）；93=Undo/Redo；94=Erase
NRPN_LOOPER_UNDO = 93       # 兼容旧配置/旧测试
CC_LOOPER_UNDO = CC_LOOPER_MACRO

# KPA 参数流接受的 MIDI 通道（1-based）。libkp 的 CC_CHANNEL 是 0，即通道 1；
# 它自己的 CC47/CC50~54 走这条通道切换 slot 有效，证明设备认的是通道 1。
KPA_CHANNEL_DEFAULT = 1


def _channel_set(channel) -> frozenset[int]:
    """把通道配置归一化为 1-based 通道集合；空集合表示"不过滤"。

    踏板可以只有一块、也可以像现在这样两块各占一路 USB、各自设通道，所以这里
    同时接受 `0`（不过滤）、`10`、`"10"`、`"10,11"`、`[10, 11]` 以及 YAML 列表。
    """
    if channel is None or isinstance(channel, bool):
        return frozenset()
    if isinstance(channel, (int, float)):
        value = int(channel)
        return frozenset() if value <= 0 else frozenset({value})
    if isinstance(channel, (list, tuple, set, frozenset)):
        merged: set[int] = set()
        for item in channel:
            merged |= _channel_set(item)
        return frozenset(merged)
    out: set[int] = set()
    for part in str(channel).replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except ValueError:
            continue
        if value > 0:
            out.add(value)
    return frozenset(out)


def _channel_text(channel) -> str:
    """日志里怎么念通道：空集合念"全部"。"""
    chans = _channel_set(channel)
    return "全部" if not chans else "、".join(str(c) for c in sorted(chans))


def _keyword_list(raw) -> list[str]:
    """端口名关键字归一化：支持逗号分隔字符串与 YAML 列表，统一小写。"""
    if isinstance(raw, (list, tuple, set)):
        parts = [str(x) for x in raw]
    else:
        parts = str(raw or "").replace("，", ",").split(",")
    return [p.strip().lower() for p in parts if p and p.strip()]


def _fx_map(raw) -> dict[int, str]:
    """把 config 的 `fx_map` 归一化成 {cc: 槽位名}；为空则用默认表。

    YAML 里写成 `17: A` 就是 int 键；写成字符串 `"17:A,18:B"` 也认。
    """
    if not raw:
        return dict(FX_SLOTS)
    items = []
    if isinstance(raw, dict):
        items = list(raw.items())
    else:
        for pair in str(raw).replace("，", ",").replace(";", ",").split(","):
            if ":" in pair:
                items.append(tuple(pair.split(":", 1)))
    out: dict[int, str] = {}
    for key, value in items:
        try:
            cc = int(key)
        except (TypeError, ValueError):
            continue
        name = str(value).strip()
        if cc >= 0 and name:
            out[cc] = name
    return out or dict(FX_SLOTS)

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


def _cc_bytes(cc: int, value: int, kpa_channel: int = KPA_CHANNEL_DEFAULT) -> bytes:
    """按 KPA 认的通道拼一条 CC（用于软件代发的 NRPN 宏）。"""
    try:
        ch = int(kpa_channel)
    except (TypeError, ValueError):
        ch = KPA_CHANNEL_DEFAULT
    low = (max(1, min(16, ch or KPA_CHANNEL_DEFAULT)) - 1) & 0x0F
    return bytes([0xB0 | low, int(cc) & 0x7F, int(value) & 0x7F])


def looper_macro_actions(param: int = NRPN_LOOPER_TRIGGER,
                         kpa_channel: int = KPA_CHANNEL_DEFAULT,
                         press: bool = True) -> list[tuple[str, list[bytes]]]:
    """Looper 宏的 NRPN 四连发（官方 page 125，参数号由 config 指定）。

    四连发必须在按下时一次性发完（顺序不能换：先选 page，再选参数，再给值）；
    松开只发 CC38=0，让 KPA 把它当作"按钮抬起"，与 Remote 上的行为一致。

    `param` = 90 Trigger（默认）/ 93 Undo-Redo / 94 Erase / 91 Reverse / 92 Half Speed。
    """
    try:
        number = int(param) & 0x7F
    except (TypeError, ValueError):
        number = NRPN_LOOPER_TRIGGER
    if not press:
        return [("raw_seq", [_cc_bytes(38, 0, kpa_channel)])]
    return [("raw_seq", [
        _cc_bytes(99, NRPN_PAGE, kpa_channel),
        _cc_bytes(98, number, kpa_channel),
        _cc_bytes(6, 0, kpa_channel),
        _cc_bytes(38, 1, kpa_channel),
    ])]


def looper_undo_actions(kpa_channel: int = KPA_CHANNEL_DEFAULT,
                        press: bool = True) -> list[tuple[str, list[bytes]]]:
    """旧名，等价于 `looper_macro_actions(NRPN_LOOPER_UNDO, ...)`。"""
    return looper_macro_actions(NRPN_LOOPER_UNDO, kpa_channel, press)


def decode(msg, channel=None, updown_mode: str = "bank",
           passthrough_others: bool = True,
           kpa_channel: int = KPA_CHANNEL_DEFAULT,
           fx_slots: dict[int, str] | None = None,
           looper_param: int = NRPN_LOOPER_TRIGGER) -> list[tuple[str, object]]:
    """把一条 mido 消息解码成 KpaClient 可执行的动作列表。

    `channel` 可以是单个通道号、逗号分隔字符串或列表（两块踏板各用一路 USB、
    各自通道时会用到），空值表示不过滤。
    `fx_slots` 覆盖默认的 CC→槽位表（来自 `midi_in.fx_map`）。

    返回 [("slot", 1..5) | ("step", ±1) | ("bank", ±1) | ("nav", index)
          | ("fx", (槽名, 是否开启)) | ("tap", None) | ("tuner", bool) | ("raw", bytes)]。
    纯函数，不碰 IO，便于单测覆盖时序与边界。
    """
    if is_realtime(msg):
        return []

    channels = _channel_set(channel)
    msg_channel = getattr(msg, "channel", None)
    if channels and isinstance(msg_channel, int) and (msg_channel + 1) not in channels:
        return []

    fx_map = FX_SLOTS if fx_slots is None else fx_slots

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

    if cc in fx_map:
        # Toggle 踏板：127 = 开、0 = 关，按值下发即可（幂等，重复消息不会反向）。
        return [("fx", (fx_map[cc], value >= PRESS_THRESHOLD))]
    if cc == CC_TAP:
        return [("tap", None)] if value >= PRESS_THRESHOLD else []
    if cc == CC_TUNER:
        return [("tuner", value >= PRESS_THRESHOLD)]
    if cc == CC_LOOPER_MACRO:
        # 宏：踩下发 NRPN 四连发，松开只发 CC38=0（KPA 按"按钮抬起"处理）。
        return looper_macro_actions(looper_param, kpa_channel,
                                    press=value >= PRESS_THRESHOLD)

    if cc in (CC_LOOPER_START, CC_LOOPER_STOP):
        # 81/82 既要**原样透传**（KPA 靠它动作），又要**通知状态机**（灯靠它推）。
        # 两个动作一起返回：先 raw 让设备动作，再 looper 事件让主循环算状态。
        # 透传关掉时（passthrough_others=false）仍然上报事件，方便只做灯的场合。
        out: list[tuple[str, object]] = []
        if passthrough_others:
            try:
                out.append(("raw", retarget_channel(bytes(msg.bin()), kpa_channel)))
            except Exception:
                pass
        if value >= PRESS_THRESHOLD:
            out.append(("looper", "start" if cc == CC_LOOPER_START else "stop"))
        return out
    if 21 <= cc <= 29 and value >= PRESS_THRESHOLD:
        # KPA 的效果块 CC 都落在 21~29 这段（22=X / 24=MOD 已进表）。踩下时打一行，
        # 现场一次即可定位踏板实际发的编号，不必改代码再试。
        log.warning("未映射的效果块候选：CC%d = %d（通道 %s）→ 原样透传；"
                    "若这是某个效果块，请把 %d 补进 midi_in.fx_map", cc, value, msg_channel, cc)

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
        # 关键字可给多个（逗号分隔或列表）：现场是两块踏板各占一路 USB，
        # 名字未必相同。留空 = 打开全部输入端口，专用机器上"插上就认"最省事。
        self.keywords = _keyword_list(conf.get("device_name_keyword", ""))
        raw_channel = conf.get("channel", 0)
        self.channels = _channel_set(raw_channel)
        self.channel_label = _channel_text(raw_channel)
        self.updown_mode = str(conf.get("updown_mode", "bank") or "bank").lower()
        self.kpa_channel = int(conf.get("kpa_channel", KPA_CHANNEL_DEFAULT) or 0)
        # 宏 CC80 代发的 NRPN 参数号：90=Trigger（默认）/ 93=Undo-Redo / 94=Erase。
        # 2026-12-12 现场把这一键从 Undo 改成 Trigger，改主意只动配置。
        self.looper_param = int(conf.get("looper_macro_param", NRPN_LOOPER_TRIGGER) or 0)
        # 效果块 CC → 槽位：可被 config 覆盖，换踏板只改配置、不动代码。
        self.fx_map = _fx_map(conf.get("fx_map"))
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
        # 多路端口：端口名 → 已打开的 port。两块踏板各一路 USB 时字典里会有两项；
        # 拔掉一路只关那一路，另一路继续收，不用整块重来。
        self._ports: dict[str, object] = {}
        self._last_check = 0.0
        self.ready = False
        self._last_error = ""
        self._unknown_channel_logged = False
        # 效果块去抖：同一槽位 fx_debounce 内的重复报文只下发一次。
        self._fx_last: dict[str, float] = {}
        # 收到的踏板报文计数（按下+松开都算）：主循环据此让 LED 端全量重钉一次。
        # 松开事件在 decode() 里是被丢弃的（对 KPA 无意义），但"踏板刚清过灯"这件事
        # 恰恰要靠它才知道，所以计数放在 decode 之前、通道过滤之后。
        self._input_seq = 0

    # ------------------------------------------------------------------
    def start(self) -> None:
        if not self.enabled:
            log.warning("MIDI 输入桥接未启用（midi_in.enabled=false），踩踏板不会控制 KPA")
            return
        if mido is None:
            log.error("MIDI 输入不可用，mido 未安装: %s", _MIDO_IMPORT_ERROR)
            return
        log.warning("MIDI 输入桥接启动：关键字 %s，接收通道 %s，Up/Down=%s，透传改写为 KPA 通道 %s",
                    "、".join(self.keywords) if self.keywords else "（未配置，接收全部输入端口）",
                    self.channel_label, self.updown_mode,
                    self.kpa_channel if self.kpa_channel > 0 else "不改写")
        self._thread = threading.Thread(target=self._run, name="midi-in", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
        self._close_all()

    # ------------------------------------------------------------------
    def _matching(self, names) -> list[str]:
        """按关键字筛出该收的端口；没配关键字就认为"这台机器上的输入口都是踏板"。"""
        if not self.keywords:
            return list(names)
        return [n for n in names if any(k in str(n).lower() for k in self.keywords)]

    def _open_named(self, name: str) -> bool:
        try:
            port = mido.open_input(name)
        except Exception as exc:
            self._note_error(f"打开 MIDI 输入失败 {name}: {type(exc).__name__}: {exc}")
            return False
        self._ports[name] = port
        self._last_check = time.monotonic()
        self._last_error = ""
        self._unknown_channel_logged = False
        self.ready = True
        log.warning("MIDI 输入已连接：%s（共 %d 路，接收通道 %s）",
                    name, len(self._ports), self.channel_label)
        return True

    def _open_all(self) -> bool:
        try:
            names = mido.get_input_names()
        except Exception as exc:
            self._note_error(f"无法枚举 MIDI 输入端口: {type(exc).__name__}: {exc}")
            return False
        if not names:
            self._note_error("没有 MIDI 输入端口（检查 USB 线与踏板接线）")
            return False
        targets = self._matching(names)
        if not targets:
            # 关键字没配上时宁可不用也不乱选：选错端口等于脚上没反应却查不出原因。
            self._note_error(f"没有端口匹配关键字 {self.keywords!r}，现有: {names}")
            return False
        for name in targets:
            if name not in self._ports:
                self._open_named(name)
        return bool(self._ports)

    def _close_named(self, name: str) -> None:
        port = self._ports.pop(name, None)
        self.ready = bool(self._ports)
        if port is None:
            return
        try:
            port.close()
        except Exception:
            pass

    def _close_all(self) -> None:
        for name in list(self._ports):
            self._close_named(name)
        self.ready = False

    def _note_error(self, text: str) -> None:
        """同样的错误只报一次，避免 USB 线没插时日志被刷满。"""
        if text != self._last_error:
            self._last_error = text
            log.warning("MIDI 输入：%s", text)

    # ------------------------------------------------------------------
    def _hotplug_check(self) -> None:
        """USB 热插拔：端口对象不会因设备消失而报错，只能主动重枚举。

        实测（2026-12-06 现场）：拔掉 USB-MIDI 再插回，`iter_pending()` 既不抛异常
        也不再返回消息，进程会一直抱着一根死端口，必须重启服务才恢复。这里每
        `port_check_s` 秒（默认 2s）重枚举一次，用"应开的名字集合"减"已开的名字集合"：
        多的关掉、少的补开。现场是两块踏板各占一路 USB，所以只影响被动的那一路，
        另一路照常收报文。
        """
        now = time.monotonic()
        if (now - self._last_check) < self.port_check_interval:
            return
        self._last_check = now
        try:
            names = mido.get_input_names()
        except Exception:
            # 枚举本身出错（后端异常）不能当作拔线，否则会无谓地抖动端口
            return
        want = set(self._matching(names))
        have = set(self._ports)
        for name in sorted(have - want):
            log.warning("MIDI 输入断开：%s（剩 %d 路，每 %.0fs 重扫，插回即恢复）",
                        name, len(have) - 1, self.rescan_interval)
            self._close_named(name)
        for name in sorted(want - have):
            self._open_named(name)

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._ports and not self._open_all():
                self._stop.wait(self.rescan_interval)
                continue
            self._hotplug_check()
            for name in list(self._ports):
                port = self._ports.get(name)
                if port is None:
                    continue
                try:
                    for msg in port.iter_pending():
                        self._dispatch(msg)
                except Exception as exc:
                    log.warning("MIDI 输入端口失效（%s），关闭后重扫: %s: %s",
                                name, type(exc).__name__, exc)
                    self._close_named(name)
            self._stop.wait(0.005)      # 5ms 轮询：踩踏到下发 <10ms，远低于人手感知

    # ------------------------------------------------------------------
    def consume_input_seq(self) -> int:
        """返回并清零"收到过几批踏板报文"，主循环据此重钉 LED 状态。"""
        seq = self._input_seq
        self._input_seq = 0
        return seq

    def _dispatch(self, msg) -> None:
        ch = getattr(msg, "channel", None)
        if (self.channels and isinstance(ch, int) and not is_realtime(msg)
                and (ch + 1) not in self.channels):
            if not self._unknown_channel_logged:
                self._unknown_channel_logged = True
                log.warning("收到非配置通道的 MIDI（ch%d，配置 %s），已忽略；"
                            "若全部忽略请改 midi_in.channel", ch + 1, self.channel_label)
            return

        # 记一次"踏板刚动过"（按下/松开都算），供 LED 端做全量重钉。
        if getattr(msg, "type", "") in ("control_change", "program_change"):
            self._input_seq += 1

        actions = decode(msg, channel=self.channels, updown_mode=self.updown_mode,
                         passthrough_others=self.passthrough, kpa_channel=self.kpa_channel,
                         fx_slots=self.fx_map, looper_param=self.looper_param)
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
