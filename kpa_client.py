"""KPA 协议适配层。

真实模式：在独立线程中运行 libkp 的 asyncio DeviceModel，事件订阅（非轮询），
把 DeviceState 映射为 AppState 需要的字典。任何异常都被吞掉并降级为“未连接”，
绝不让进程崩溃。

Mock 模式：kpa.mock = true 时不需要 KPA 硬件，按节拍生成状态，用于本机验证
渲染 / MIDI / 去重 / 重连逻辑。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

log = logging.getLogger(__name__)

try:
    from libkp import (
        Backoff,
        BeatPulse,
        ConnectOptions,
        Connection,
        ControlPolicy,
        DeviceModel,
        EffectChanged,
        ReconnectPolicy,
        RecyclePolicy,
        SyncStrategy,
        MorphButton,
        ParamChanged,
        TempoBpm,
        TunerDeviance,
        TunerNote,
    )
    try:                       # 0.3.0 有；缺了也不影响主体
        from libkp import SessionRecycled
    except Exception:
        SessionRecycled = None
    try:                       # 槽索引 -> 槽名（A..REV），EffectChanged 只给索引
        from libkp.params import EFFECT_SLOT_NAMES as _EFFECT_SLOT_NAMES
    except Exception:
        _EFFECT_SLOT_NAMES = ()
    try:                       # 槽名 -> 页码（A=50 … REV=61），轮询对账要用
        from libkp.params import EFFECT_SLOTS as _EFFECT_SLOTS
        from libkp.params import EFFECT_PARAM_STATE as _EFFECT_PARAM_STATE
    except Exception:
        _EFFECT_SLOTS = ()
        _EFFECT_PARAM_STATE = 3
    _LIBKP_IMPORT_ERROR = None
except Exception as exc:                       # 未安装 libkp 时仍可启动并给出明确提示
    DeviceModel = None
    ControlPolicy = None
    SyncStrategy = None
    ReconnectPolicy = None
    RecyclePolicy = None
    Backoff = None
    Connection = None
    BeatPulse = ()
    TempoBpm = ()
    EffectChanged = ()
    MorphButton = ()
    ParamChanged = ()
    TunerNote = ()
    TunerDeviance = ()
    SessionRecycled = None
    _EFFECT_SLOT_NAMES = ()
    _EFFECT_SLOTS = ()
    _EFFECT_PARAM_STATE = 3
    _LIBKP_IMPORT_ERROR = exc

# KPA 调音表页面开关的真实状态位（现场实测确认）：
#   libkp 协议 (page=0x7F, number=126) = "Tuner Mode State"
#   实测：未踩 TUNER 键时 value=3；踩下进入调音表页面时 value=1（连发多次）
#   strobe_active 在 Head 固件常年为 True，不能用来判断页面开关。
TUNER_MODE_PAGE = 0x7F
TUNER_MODE_NUMBER = 126
TUNER_MODE_OPEN_VALUE = 1

# 绝对音分偏差（NRPN $7C/$0F，14-bit，8192 = 准）。libkp 官方协议文档明确：
# 只有这个值能表示音分；strobe_phase / strobe_segments 只用于动画，不能当 cents。
# 现场实测 KPA Head 不主动推送该值，因此除了等事件，还主动发 tuner beacon 并轮询读取。
TUNER_DEVIANCE_PAGE = 0x7C
TUNER_DEVIANCE_NUMBER = 0x0F

# Amp/EQ 旋钮参数（libkp NON_EFFECT_PARAMS 中的地址）。
# Gain 与 Rig Volume 在 state 树里有字段；Bass/Middle/Treble/Presence 没有，
# 必须主动 request_param 读初值，之后靠 ParamChanged 事件更新指针。
KNOB_FULL_SCALE = 16383.0
KNOB_PARAMS = {
    "gain": (0x0A, 0x04),
    "bass": (0x0B, 0x04),
    "middle": (0x0B, 0x05),
    "treble": (0x0B, 0x06),
    "presence": (0x0B, 0x07),
    "volume": (0x04, 0x01),      # Rig Volume，不是 Main Volume(0x7F/0)
}
KNOB_REVERSE = {(page, number): name for name, (page, number) in KNOB_PARAMS.items()}

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# Performance 名称（$47 扩展字符串）的地址 = 5×7bit 编码后的平铺值 page*128+number。
# 0x4000 = 报文 "00 00 01 00 00"（Kemper 论坛实测）；0x4001~0x4005 是同组 5 个
# slot 的 rig 名。曾误用 0x10000，现场 RequestTimeoutError（address 65536）无应答。
PERF_NAME_ADDRESS_DEFAULT = 0x4000
PERF_NAME_SLOT_RIG_BASE = 0x4001      # 0x4001..0x4005
BANK_PREVIEW_RIG_BASE = 0x4B00        # libkp PAGE_BANK_PREVIEW(150)*128，备选地址组


def note_name(note: int | None) -> str:
    if note is None:
        return "--"
    try:
        note = int(note)
    except (TypeError, ValueError):
        return "--"
    return f"{NOTE_NAMES[note % 12]}{note // 12 - 1}"


def read_link_carrier(iface: str) -> bool | None:
    """读网卡载波状态：True=有载波（网线插着且对端 up），False=无载波（拔线）。

    返回 None 表示该环境下不可用（未配网卡、Windows 开发机、无此网卡），
    调用方据此退回"事件静默"的应用层兜底，绝不影响原有行为。

    这是演出拔插网线的第一手信号：内核 PHY 层在拔线瞬间即更新，毫秒级，
    且读取 sysfs 不产生任何网络流量——不向 KPA 发请求，因此完全不制造 churn。
    """
    if not iface:
        return None
    try:
        with open(f"/sys/class/net/{iface}/carrier", "r", encoding="ascii") as f:
            return f.read().strip() == "1"
    except (OSError, ValueError):
        pass
    # 部分驱动在网卡未 up 时 carrier 不可读，退回 operstate
    try:
        with open(f"/sys/class/net/{iface}/operstate", "r", encoding="ascii") as f:
            state = f.read().strip().lower()
    except (OSError, ValueError):
        return None
    if state == "up":
        return True
    if state in ("down", "lowerlayerdown", "notpresent", "dormant"):
        return False
    return None


def carrier_link_state(down_for: float, data_delay_after: float,
                       offline_after: float) -> tuple[bool, bool]:
    """载波丢失时长 -> (是否提示 DATA DELAY, 是否仍认为链路在线)。

    演出要求的节奏：0.5s 提示数据延迟、1s 切离线。独立成纯函数，便于精确测试边界。
    """
    down_for = max(0.0, float(down_for))
    return (down_for >= data_delay_after, down_for < offline_after)



def _fx_diag_verdict(prev, want: bool, got) -> str:
    """判定"设备有没有回推效果块状态"。抽成纯函数，便于回归测试。

    关键在于 **prev**（下发前的设备值）：没有它，"下发值 == 后值" 会把
    "设备本来就这值、什么都没发生" 误判成 "已回推"（v1.5.3 首版踩过：
    现场一条 `DLY=False, on=False → 已回推` 差点把排查方向带偏）。
    """
    if got is None:
        return "设备没有该槽的状态字段"
    if prev is not None and bool(prev) == want:
        return "无区分度：下发前已是该值，请反向再踩一次"
    if bool(got) == want:
        return "已回推（从旧值翻到了新值）"
    return "未回推（快照仍是旧值）"


class KpaClient:
    """封装 libkp：连接、订阅、字段映射、断线重连。"""

    def __init__(self, cfg: dict, state, on_state):
        self.cfg = cfg["kpa"] or {}
        self.state = state
        self.on_state = on_state
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._model = None

        self._backoff = max(float(self.cfg.get("reconnect_interval_s", 2.0)), 0.5)
        self._max_backoff = max(float(self.cfg.get("reconnect_max_s", 30.0)), self._backoff)
        self._tuner_ts = 0.0
        self._tuner_mode_open = False   # 由 (page=127, number=126) Tuner Mode State 驱动
        self._tuner_deviance = None     # deviance 值，来源：事件 / 主动请求 / 快照
        self._deviance_source = ""      # "event" / "request" / "snapshot" / ""
        self._tuner_cents_valid = False  # False = Head 没给出 deviance，不该显示假 0 cents
        self._strobe_phase = 0          # 0..16383，仅用于 tuner 动画
        self._strobe_segments = (0, 0, 0)
        self._morph_on = False          # MorphButton 事件
        # 六个 Amp 旋钮的归一化值 0.0~1.0；None = 尚未拿到（UI 不画亮灯，不伪造位置）
        self._knobs: dict[str, float] = {}
        self._knobs_initialized = False
        # Performance 名称（$47 @0x4000 扩展字符串）：libkp 没建模，自己读。
        # 换组后延迟一小会儿再读（KPA 正在加载 rig，此时请求几乎必然 300ms 超时），
        # 失败按 3s/6s/12s… 递增重试，之后转 60s 低频兜底——不彻底放弃，
        # 否则一次超时就要重启服务才能把名字找回来（v1.4.6 的现场问题）。
        self._perf_name = ""
        self._perf_name_stale = False
        self._perf_name_bank: int | None = None
        self._perf_name_attempts = 0
        self._perf_name_next_try = 0.0
        self._perf_name_task = None
        self._reconnects = 0
        # libkp 主动回收会话的次数（SessionRecycled）。与"设备断流"分开计数：
        # 回收是我们自己配置造成的，断流是设备侧行为，修法完全不同。
        self._recycles = 0
        # 外层会话重建次数。libkp 只在"内部自愈"时把状态置 reconnecting，
        # 而我们主动丢弃会话再连的情况它不会计数，界面上就永远显示 RECONN 0
        # ——现场会误以为没重连过（v1.4.8 排查堆断言时踩到）。两者相加才是真数。
        self._session_rebuilds = 0
        self._last_conn = ""
        # 网线插回后进入"零退避快速重连"的截止时刻（monotonic）；0 = 未在快速窗口内。
        self._relink_fast_until = 0.0
        # 本轮快速重连已尝试的次数：无上限时会在 3s 窗口里连开十几次 TCP，
        # 每次握手都会让 KPA 固件分配内存（_sbrk_r 断言的诱因）。
        self._relink_attempts = 0
        # 本次会话结束的原因，只写日志用：出现重建时一眼能看出是谁触发的
        # （事件静默 / libkp 自愈超时 / 网线恢复），不必再靠时间线反推。
        self._exit_reason = "启动"
        # 滚动 1 小时内的会话重建时刻。**只用于日志遥测**，不参与任何限流：
        # 每次重建 = 一次 TCP 握手 + 46 条 burst，KPA Head 的堆只增不减，
        # 所以"近 1 小时第几次"是判断有没有又陷入抖动循环的关键线索。
        # 但绝不拿它去拦住重连（设备重启后屏幕必须立刻恢复，2026-11-29 定）。
        self._rebuild_times: list[float] = []
        # 事件静默时的探活连续失败次数（有载波才探，连续 2 次才判死）。
        self._probe_fails = 0
        # 空闲保活计数（$41 读 + beacon）。设备侧约 600s 收不到客户端任何报文
        # 就掐掉这个会话，整晚无人操作时会变成每 10 分钟一次握手（2026-11-29）。
        self._keepalives = 0
        # TAP 拍灯：设备在 FAST 块里推 BeatPulse（on=True 亮 / False 灭），
        # 直接跟随即可，不必按 BPM 自己算相位——那样一旦 BPM 变更就会错拍。
        self._beat_on = False
        self._beat_ts = 0.0        # 最后一次真实脉冲的 monotonic 时刻
        self._beat_seen = False    # 是否收到过 BeatPulse（用于只打一次诊断日志）
        self._tempo_bpm = 0        # 0 = 未知（设备没给过 tempo）
        # MIDI 桥接：USB-MIDI 读取线程 -> 此处 -> 会话所在事件循环执行。
        # libkp 的对象只能在它自己的 loop 里用，跨线程必须走 call_soon_threadsafe。
        self._loop = None
        self._actions = None
        # 效果块本地回显（v1.5.3）。踩 G-System 踏板后 KPA 音色确实变了，但
        # 设备**不保证**把 set_effect_enabled 的结果回推到状态流，libkp 本地快照
        # 因此停在旧值，屏幕方块不动。我们刚写下去的是确定值（不是翻转），
        # 直接记下来供渲染使用；换 rig / 换组 / 重连时清空，让设备值重新接管。
        self._stomp_local: dict[str, bool] = {}
        # 本地回显的时刻。设备回推（实测 0.5s 内到）后必须立刻交还控制权，
        # 否则面板手动改动会被 local 永久压住 —— 那比"不跟"更糟：屏幕会说谎。
        self._stomp_local_ts: dict[str, float] = {}
        # 设备侧效果块状态的上一次观测值。只用于"设备到底会不会推效果块状态"
        # 这条诊断：值真的翻转时打一行 WARNING，在 KPA 面板上手动开关一次即可验证。
        # 不参与控制逻辑，纯观测。
        self._last_device_stomp: dict[str, bool] = {}
        # 上一次观测到该槽翻转的时刻。只用于对账日志措辞：对账是"先取快照再
        # 发读请求"，设备若正好在中间推来这次变化，会被记成一次漂移，但屏幕
        # 其实一直是对的。有它才能把"擦肩"和"真掉推"分开说。
        self._last_device_stomp_ts: dict[str, float] = {}
        # 槽名 -> 页码。轮询对账要用：$41 读 page/3 就是该槽的开关状态。
        self._stomp_pages: dict[str, int] = {
            str(name).upper(): int(page) for name, page in (_EFFECT_SLOTS or ())
        }
        # 已经就"本地写入迟迟没被设备确认"告警过的槽，避免每 0.5s 刷一行。
        self._stomp_local_warned: set[str] = set()
        # 每个槽最近一次"踩踏指令"的序号。回读确认睡 1.0~1.6s 才落地，而现场
        # 连踩同一槽的间隔只有 0.5s 左右：确认醒来时读到的是**后一条**指令的
        # 结果，却拿去和**前一条**的期望值比，会把正常的连踩报成"写入未生效"。
        # 2026-11-29 22:44 那次日志里所有"踏板指令可能丢了"都是这么来的。
        # 序号不匹配 = 已被新指令接管，本次确认静默作废。
        self._stomp_cmd_tick = 0
        self._stomp_cmd_seq: dict[str, int] = {}
        # 上一轮对账里"漂移发生时该槽本来在用本地回显"的槽集合。只用于措辞：
        # 这种漂移屏幕本来就是对的（回显值=设备值），没有可见故障，
        # 不能一概说成"推送已中断"——那会把正常情况写成事故。
        self._reconcile_local_seen: set[str] = set()
        self._slot_semantics = {
            str(slot): str(sem)
            for sem, slot in (self.cfg.get("stomp_slots") or {}).items()
        }
        self._last_perf_slot: tuple[int, int] = (-1, -1)
        self._diag_tasks: set = set()

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    def _forget_fx(self) -> None:
        """丢掉效果块回显与设备侧观测。

        换 rig / 换组 / 选槽 / 新会话时调用：新音色的块状态完全由设备决定，
        旧回显会画错；旧的"设备侧观测"也会让第一次对比打出一堆假变化。
        """
        self._stomp_local.clear()
        self._stomp_local_ts.clear()
        self._last_device_stomp.clear()
        self._last_device_stomp_ts.clear()
        self._stomp_local_warned.clear()
        # 在途的回读确认一并作废：它们读的是新音色的槽，比旧音色的期望值只会误报。
        self._stomp_cmd_seq.clear()

    def submit(self, kind: str, arg=None) -> bool:
        """线程安全地投递一条 MIDI 动作（供 MidiBridge 调用）。

        返回 False 表示当前没有活的会话（未连接/正在重连），动作被丢弃。
        丢而不错序：宁可这次踩踏没反应，也不要在重连后补执行一条几秒前的
        旧指令，把音色跳回上一首。
        """
        loop = self._loop
        queue = self._actions
        if loop is None or queue is None or self._stop.is_set():
            return False
        try:
            loop.call_soon_threadsafe(queue.put_nowait, (kind, arg, time.monotonic()))
            return True
        except RuntimeError:
            return False

    # ------------------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="kpa-client", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ------------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                asyncio.run(self._session())
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.exception("KPA 客户端异常: %s", exc)
                self.on_state({"conn_ok": False, "error_code": "E_KPA_THREAD"})
            # 会话已结束，loop 随之关闭：此后 submit() 直接返回 False，
            # 避免把指令投进一个已经死掉的 loop。
            self._loop = None
            self._actions = None
            if self._stop.is_set():
                break
            self._session_rebuilds += 1
            self.on_state({"conn_ok": False, "data_delay": False})
            now = time.monotonic()
            reason = self._exit_reason or "未知"
            delay, kind = self._rebuild_decision(now)
            self._rebuild_times.append(now)
            # 只做遥测，不做闸门：一小时内的重建次数写进日志，方便事后判断
            # 是不是又被"静默"骗了。绝不因为它多就拦住重连——设备重启后
            # 屏幕必须立刻能恢复，这是演出底线（v1.4.9 撤掉硬上限的原因）。
            recent = sum(1 for t in self._rebuild_times if t > now - 3600.0)
            if kind == "fast":
                self._relink_attempts += 1
                log.warning("网线已恢复，快速重连：%.2fs 后重试（第 %d/%d 次，窗口剩余 %.1fs）",
                            delay, self._relink_attempts,
                            max(1, int(self.cfg.get("relink_fast_max", 3))),
                            self._relink_fast_until - now)
            else:
                if now < self._relink_fast_until:
                    log.warning("快速重连已试满 %d 次仍未成功，转入常规退避",
                                max(1, int(self.cfg.get("relink_fast_max", 3))))
                    self._relink_fast_until = 0.0
                    self._relink_attempts = 0
                self._backoff = min(delay * 2, self._max_backoff)
                # 进程级兜底：正常情况下 _session() 常驻不返回。
                # 若日志里频繁出现这一行，说明链路在抖动，需现场排查网线/交换机。
                log.warning("KPA 会话结束（原因：%s），%.0fs 后单次重建"
                            "（累计重建 %d 次，近 1 小时第 %d 次）",
                            reason, delay, self._session_rebuilds, recent)
            self._stop.wait(delay)

    def _rebuild_decision(self, now: float) -> tuple[float, str]:
        """决定下一次重建的等待时长与类型：`fast` / `normal`。

        纯查询，不改状态（`_rebuild_times` 由调用方记录），方便单测。

        这里刻意**不设**"每小时最多重建 N 次"的硬上限：冷却期内设备即便
        已经恢复，屏上也只会一直显示 OFFLINE，演出中不可接受。真正要治的是
        "静默被误判成断线"这个起因（见 `_consume` 里的探活），而不是把
        重连能力锁死。
        """
        fast_max = max(1, int(self.cfg.get("relink_fast_max", 3)))
        if now < self._relink_fast_until and self._relink_attempts < fast_max:
            return max(0.05, float(self.cfg.get("relink_retry_s", 0.25))), "fast"
        return self._backoff, "normal"

    # ------------------------------------------------------------------
    async def _await_link_up(self) -> None:
        """网线未插上时先等待，插上后立即返回；载波检测不可用时不阻塞。"""
        iface = str(self.cfg.get("link_iface", "") or "")
        if not iface:
            return
        poll = max(0.02, float(self.cfg.get("link_poll_ms", 100)) / 1000.0)
        warned = False
        while not self._stop.is_set():
            if read_link_carrier(iface) is not False:
                return
            if not warned:
                warned = True
                log.warning("网线载波缺失（%s），等待网线插上后再连接 KPA", iface)
                self.on_state({"conn_ok": False, "data_delay": False, "link_down": True})
            try:
                await asyncio.sleep(poll)
            except asyncio.CancelledError:
                raise

    # ------------------------------------------------------------------
    async def _session(self) -> None:
        # 会话级事件循环与指令队列：MidiBridge 的线程通过 submit() 投递，
        # 这里负责在正确的 loop 里执行 libkp 调用。
        self._loop = asyncio.get_running_loop()
        self._actions = asyncio.Queue()

        if bool(self.cfg.get("mock")):
            await self._mock_loop()
            return

        if DeviceModel is None:
            log.error("libkp 未安装，无法连接 KPA: %s", _LIBKP_IMPORT_ERROR)
            self.on_state({"conn_ok": False, "error_code": "E_NO_LIBKP"})
            while not self._stop.is_set():
                await asyncio.sleep(1.0)
            return

        # 网线没插时先等，别做无意义的连接尝试（避免启动期日志刷屏与无谓握手）。
        await self._await_link_up()
        if self._stop.is_set():
            return

        options = self._build_options()
        host = str(self.cfg.get("host", "192.168.10.10"))
        port = int(self.cfg.get("port", 5727))
        timeout = float(self.cfg.get("timeout_s", 3.0))

        # 单一会话：只 connect 一次，_consume() 常驻消费事件。
        # 链路瞬断由 libkp 内部 ReconnectPolicy.stream 在同一会话内自愈（不重放
        # sync burst、不重置旋钮初值）；只有持续断开超过 disconnect_grace_s 才
        # 返回，交由 _run() 单次兜底重建。
        # 这里不再用内层 while 反复 connect —— 它会与 libkp 内部重连叠加，
        # 制造额外的 TCP 开合（churn），是 KPA Head 固件断言的直接诱因。
        model = None
        try:
            model = await asyncio.wait_for(
                DeviceModel.connect(host, port, options=options),
                timeout=max(timeout, 1.0),
            )
            self._model = model
            self._backoff = max(float(self.cfg.get("reconnect_interval_s", 5.0)), 0.5)
            self._relink_fast_until = 0.0   # 已连上，退出快速重连窗口
            self._relink_attempts = 0
            # 立刻点亮 LINKED：_consume 首次完整映射最多还要等一个轮询周期。
            self.on_state({"error_code": "", "conn_ok": True,
                           "data_delay": False, "link_down": False})
            await self._consume(model)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("KPA 连接异常 %s: %s", type(exc).__name__, exc)
            self.on_state({"conn_ok": False, "error_code": "E_KPA_LINK"})
        finally:
            if model is not None:
                try:
                    await model.close()
                except Exception:
                    pass
            self._model = None
            if not self._stop.is_set():
                self.on_state({"conn_ok": False, "data_delay": False})

    # ------------------------------------------------------------------
    def _build_options(self):
        """构造连接策略：单一长连接，禁止任何周期性会话重建。

        libkp 官方文档明确：设备危害来自 "Connection churn"（反复开合 TCP），
        不是并发也不是请求内容。KPA Head 14.2.2 上每次握手 / 46 条 burst 都会
        让设备侧堆增长且不释放，累积数小时后触发 heap/stack 保护断言停机。
        因此这里：
          - 不传 control_reopen：官方默认关闭，周期性重开 CBOR 链路是最大危害；
          - recycle=None：显式禁用出厂默认的 600s 会话回收；
          - stream Backoff 只用于"真断线"时在同一会话内自愈，不会定时触发。
        """
        policy = str(self.cfg.get("control", "best_effort")).lower()
        control = {
            "best_effort": ControlPolicy.BEST_EFFORT,
            "required": ControlPolicy.REQUIRED,
            "off": ControlPolicy.OFF,
        }.get(policy, ControlPolicy.BEST_EFFORT)
        sync = SyncStrategy.STREAM_BURST if self.cfg.get("sync_burst", True) else SyncStrategy.OFF

        stream_backoff = Backoff(
            initial=max(float(self.cfg.get("reconnect_interval_s", 5.0)), 1.0),
            max=max(float(self.cfg.get("reconnect_max_s", 60.0)), 2.0),
        )
        reconnect = ReconnectPolicy(stream=stream_backoff)
        # control_reopen 默认 0（关闭）。非 0 仅用于受控实验，生产必须保持 0。
        reopen = float(self.cfg.get("control_reopen_s", 0) or 0)
        if reopen > 0:
            reconnect = ReconnectPolicy(stream=stream_backoff, control_reopen=reopen)

        recycle_age = float(self.cfg.get("recycle_session_s", 0) or 0)
        recycle = RecyclePolicy(max_age=recycle_age) if recycle_age > 0 else None
        # 把"到底要不要周期回收"打成一行日志。这一行是本工程最贵的一条经验：
        # 2026-11-29 一整晚每小时 6 次握手，就是被 libkp 的 600s 会话回收偷偷做的；
        # 而当时日志里只留下"KPA 链路 reconnecting"，谁也看不出是谁在掐连接。
        # 现在每次建连都把生效值写出来，`recycle=off` 是正常，其他值都是 bug。
        log.warning("会话回收策略：%s；同步策略：%s",
                    "已禁用（recycle=None，会话一直保持）" if recycle is None
                    else f"每 {recycle_age:.0f}s 主动断链重建（危险，仅限实验）",
                    "STREAM_BURST（建连时一次 46 条）" if sync is SyncStrategy.STREAM_BURST
                    else "OFF（不自动 burst）")
        return ConnectOptions(
            port=int(self.cfg.get("port", 5727)),
            control=control,
            sync=sync,
            reconnect=reconnect,
            recycle=recycle,
        )

    # ------------------------------------------------------------------
    async def _probe_alive(self, model) -> bool:
        """廉价探活：读一次 Rig Volume（$41，page 4 / number 1）。

        只在"有载波但长时间没有事件"时调用，用来区分两件完全不同的事：
          - KPA 空闲，本来就没东西可推（整晚无人操作）→ 会话是好的；
          - KPA 已经不认这个会话（固件卡死、半开连接）→ 才需要重建。

        一次读请求对设备的成本远低于重建会话（握手 + 46 条 sync burst），
        而后者才是固件堆只增不减的来源。探不到也不立刻判死，由调用方
        连续 2 次失败才动手，避免单次超时（正好撞上换组读名字）误杀会话。
        """
        try:
            await asyncio.wait_for(model.request_param(0x04, 0x01), timeout=0.6)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("会话探活失败：%s: %s", type(exc).__name__, exc)
            return False

    # ------------------------------------------------------------------
    async def _send_tuner_beacon(self, model, init: bool) -> None:
        """请求 Head 推送 tuner 参数；首次 init=True，续租只需 init=False。"""
        if not bool(self.cfg.get("tuner_beacon", True)):
            return
        lease = max(5, int(self.cfg.get("tuner_beacon_lease_s", 30)))
        try:
            await model.send_beacon(init=init, tuner=True, lease_secs=lease)
            log.info("已发送 tuner beacon (init=%s, lease=%ds)", init, lease)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("tuner beacon 发送失败: %s: %s", type(exc).__name__, exc)

    # ------------------------------------------------------------------
    async def _send_keepalive(self, model) -> bool:
        """空闲保活：每 `keepalive_idle_s` 给设备发一次廉价报文。

        为什么需要它：2026-11-29 现场日志显示，设备在**客户端 600s 没发过任何
        报文**之后会主动关掉这个会话（间隔精确到 600.0s，23 次全部如此，
        且 `recycle_session=None` 已确认不是 libkp 的 10 分钟回收）。整晚
        无人操作时这就是每 10 分钟一次握手 + 一次 burst，固件堆被慢慢顶穿。

        保活内容刻意选最便宜的两种：
          - `$41` Rig Volume 读一次（走请求通道，带应答，顺带能确认真还活着）；
          - 一条 tuner=False 的 beacon（走 stream 写通道），避免"设备只认
            stream 上的报文"这种可能。
        两者都不改设备状态，也不触发参数树重扫——这是"续命"，不是"重建"。
        """
        self._keepalives += 1
        ok = await self._probe_alive(model)
        if ok and bool(self.cfg.get("keepalive_beacon", True)):
            lease = max(5, int(self.cfg.get("tuner_beacon_lease_s", 30)))
            try:
                await model.send_beacon(init=False, tuner=bool(self._tuner_mode_open),
                                        lease_secs=lease)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("保活 beacon 发送失败: %s: %s", type(exc).__name__, exc)
        return ok

    # ------------------------------------------------------------------
    async def _deviance_poll_loop(self, model) -> None:
        """TUNER 页内主动读取 deviance（$7C/15），Head 不推送时的兜底。

        请求通道同一时刻只允许一个在途请求；读不到时降频，避免长期占用。
        """
        hz = float(self.cfg.get("tuner_deviance_poll_hz", 10) or 0)
        if hz <= 0:
            return
        interval = 1.0 / max(min(hz, 20.0), 0.5)
        max_failures = max(1, int(self.cfg.get("tuner_deviance_poll_max_failures", 20) or 20))
        failures = 0
        while not self._stop.is_set():
            if self._tuner_mode_open:
                try:
                    value = await asyncio.wait_for(
                        model.request_param(TUNER_DEVIANCE_PAGE, TUNER_DEVIANCE_NUMBER),
                        timeout=0.5,
                    )
                    self._tuner_deviance = int(value)
                    self._deviance_source = "request"
                    failures = 0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures += 1
                    if failures == 1:
                        log.warning("Head 未响应 deviance 请求，重试 %d 次后放弃轮询", max_failures)
                    if failures >= max_failures:
                        # Head 固件不支持该地址时，持续请求只会占用唯一的请求通道。
                        log.warning("Head 不响应 $7C/15，停止 deviance 轮询；指针只做动画，不显示音分")
                        return
                    if failures % 5 == 0:
                        log.debug("主动读取 tuner deviance 失败(%d): %s: %s",
                                  failures, type(exc).__name__, exc)
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise

    # ------------------------------------------------------------------
    def _emit_status(self, model) -> None:
        """只推送 strobe 字段的轻量更新，供 tuner 页高频动画使用。

        不调用 _map()：那会重复查 8 个 effect 槽，在 20Hz 下纯属浪费。
        """
        try:
            status = model.status()
            phase = int(getattr(status, "strobe_phase", 0) or 0)
            segments = tuple(getattr(status, "strobe_segments", ()) or ())
            self.on_state({
                "tuner_strobe_phase": phase % 16384,
                "tuner_strobe_segments": tuple(int(v) for v in segments[:3]),
            })
        except Exception as exc:
            log.debug("读取高频 strobe 状态失败: %s: %s", type(exc).__name__, exc)

    # ------------------------------------------------------------------
    async def _read_knobs(self, model) -> None:
        """主动读六个 Amp 旋钮初值。

        Gain / Rig Volume 在 state 树中有字段，另外四个 EQ 参数没有，
        connection 建立后主动 request_param 一次性读取。读不到的保持 None，
        UI 不画亮灯，不伪造位置。实时变化统一靠 ParamChanged 事件。
        """
        if bool(self.cfg.get("knob_poll", True)) is False:
            return
        timeout = max(0.2, min(2.0, float(self.cfg.get("knob_read_timeout_s", 0.6))))
        for name, (page, number) in KNOB_PARAMS.items():
            try:
                raw = await asyncio.wait_for(
                    model.request_param(page, number), timeout=timeout)
                value = int(raw)
                self._knobs[name] = max(0.0, min(1.0, value / KNOB_FULL_SCALE))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("读取旋钮 %s (%02X/%02X) 失败: %s: %s",
                          name, page, number, type(exc).__name__, exc)
        self._knobs_initialized = True
        log.info("Amp 旋钮初值读取完成: %s",
                 ", ".join(f"{k}={v:.2f}" for k, v in self._knobs.items()) or "全部不可用")

    # ------------------------------------------------------------------
    def _perf_name_address(self) -> int:
        """0x4000 = 当前 performance 名称；0 = 关闭（不请求）。

        地址是 5×7bit 扩展编码后的平铺值（= page*128 + number）。0x4000 即论坛
        实测报文里的 ``$47 00 00 01 00 00``；换成 0x10000 设备不会应答
        （现场已验：RequestTimeoutError, address 65536）。
        """
        raw = self.cfg.get("perf_name_address", PERF_NAME_ADDRESS_DEFAULT)
        try:
            addr = int(raw, 0) if isinstance(raw, str) else int(raw)
        except (TypeError, ValueError):
            log.warning("kpa.perf_name_address 非法（%r），改用默认 0x%05X",
                        raw, PERF_NAME_ADDRESS_DEFAULT)
            addr = PERF_NAME_ADDRESS_DEFAULT
        return max(0, addr)

    def _maybe_refresh_perf_name(self, model, perf: int) -> None:
        """换组（或首次连接）后读取 performance 名称。

        为什么值得单独请求：libkp 0.3.0 的 Rig/DeviceState 只有 rig / amp /
        cabinet 名称，没有 performance 名称；而屏幕标题下的 "Guthrie amps"
        正是这个字段。设备支持 $47 扩展字符串 @0x4000，一问一答即可，不改变
        任何设备状态，也不构成连接抖动（churn 指反复开合 TCP）。

        v1.4.7 修正（现场：换组后名字永久消失，只能重启服务找回）：
          1) 换组后延迟 ``perf_name_after_bank_s`` 再发第一个请求——KPA 正在
             加载 rig，参数流刷满链路，此时 300ms 必超时；
          2) 失败不再"3 次后放弃"，改为递增退避（3/6/12/20s）后转低频兜底
             （60s 一次），本组内只要有空档就会读回来，不需要重启；
          3) 换组时不再清空旧名字，只把它标成 stale（界面画暗），读到新名字
             再转亮——名字整行消失比"暗一会儿"更让人以为服务挂了。
        """
        if not bool(self.cfg.get("perf_name_enabled", True)) or perf <= 0:
            return
        if self._perf_name_task is not None and not self._perf_name_task.done():
            return
        if self._perf_name_address() <= 0:
            return

        now = time.monotonic()
        after_bank = max(0.0, float(self.cfg.get("perf_name_after_bank_s", 1.2)))
        if perf != self._perf_name_bank:
            self._perf_name_bank = perf
            self._perf_name_attempts = 0
            # 换组那一刻先把首个请求往后推，等 KPA 把 rig 加载完。
            self._perf_name_next_try = now + after_bank
            if self._perf_name and not self._perf_name_stale:
                # 旧名字已不属于当前组：不清空，改画暗色，读到新名字再转亮。
                self._perf_name_stale = True
                self.on_state({"perf_name_stale": True})

        if self._perf_name and not self._perf_name_stale:
            return                        # 已经是本组的新鲜名字
        if now < self._perf_name_next_try:
            return

        self._perf_name_attempts += 1
        self._perf_name_next_try = now + self._perf_name_backoff(self._perf_name_attempts)
        self._perf_name_task = asyncio.create_task(self._fetch_perf_name(model))

    def _perf_name_backoff(self, attempt: int) -> float:
        """第 n 次失败后的等待秒数：3/6/12/20s，之后每 60s 兜底一次。"""
        base = max(0.5, float(self.cfg.get("perf_name_retry_s", 3.0)))
        cap = max(base, float(self.cfg.get("perf_name_retry_max_s", 20.0)))
        max_attempts = max(1, int(self.cfg.get("perf_name_max_attempts", 5) or 5))
        if attempt <= max_attempts:
            return min(base * (2 ** (attempt - 1)), cap)
        # 快速重试已用完：不放弃，只是把间隔拉长，避免刷日志又不至重启才能恢复。
        return max(cap, float(self.cfg.get("perf_name_idle_retry_s", 60.0)))

    async def _fetch_perf_name(self, model) -> None:
        addr = self._perf_name_address()
        attempt = self._perf_name_attempts
        # libkp 的请求超时固定 300ms，wait_for 只是兜住"连 300ms 都不回"的情形，
        # 配得更大不会等更久（设备不答时 RequestTimeoutError 先抛）。
        timeout = max(0.3, float(self.cfg.get("perf_name_timeout_s", 0.3)))
        try:
            text = await asyncio.wait_for(model.request_ext_string(addr), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            max_attempts = max(1, int(self.cfg.get("perf_name_max_attempts", 5) or 5))
            if attempt == 1:
                log.warning("读取 Performance 名称失败（$47 @0x%05X）：%s: %s；"
                            "换组瞬间 KPA 正在加载 rig，属正常现象，稍后自动重试",
                            addr, type(exc).__name__, exc)
            elif attempt == max_attempts:
                log.warning("Performance 名称连续 %d 次读不到（$47 @0x%05X），"
                            "转为每分钟重试一次（不会放弃，也不需要重启服务）",
                            attempt, addr)
            return
        name = str(text or "").strip()
        if not name:
            # 该组未命名：清掉可能残留的旧名字，并退出快速重试（换组会重置计数）。
            if self._perf_name:
                self._perf_name = ""
                self._perf_name_stale = False
                self.on_state({"perf_name": "", "perf_name_stale": False})
            self._perf_name_attempts = max(
                self._perf_name_attempts,
                int(self.cfg.get("perf_name_max_attempts", 5) or 5))
            return
        if name == self._perf_name and not self._perf_name_stale:
            return
        self._perf_name = name
        self._perf_name_stale = False
        self.on_state({"perf_name": name, "perf_name_stale": False})
        # 本项目"可观测事件"统一走 WARNING（logging.level 默认 WARNING），
        # 否则现场 journalctl 里看不到这行，也就无法确认读到的到底是哪个名字。
        log.warning("Performance 名称：%s（$47 @0x%05X）", name, addr)

    # ------------------------------------------------------------------
    def _apply_knob_event(self, event) -> bool:
        """把 ParamChanged 的 Amp 参数写入旋钮缓存。返回是否命中。"""
        if not isinstance(event, ParamChanged):
            return False
        key = (getattr(event, "page", None), getattr(event, "number", None))
        name = KNOB_REVERSE.get(key)
        if name is None:
            return False
        try:
            raw = int(getattr(event, "value", 0))
        except (TypeError, ValueError):
            return False
        self._knobs[name] = max(0.0, min(1.0, raw / KNOB_FULL_SCALE))
        return True

    # ------------------------------------------------------------------
    async def _apply_actions(self, model) -> None:
        """执行 MidiBridge 投递的指令。每轮主循环调用一次（~100ms 内响应）。

        切音色只能走 Navigator（libkp 硬性拒收 PC 与 CC48~54 的原始字节）；
        效果块 / Delay / Reverb 按 CC 值写状态，Tap / Tuner 走 libkp 原生控制，
        三者都由库自己决定通道，绕开"G-System 发 ch10、设备只认 ch1"的坑。
        未知 CC 用 send_raw 透传（通道已在 midi_in 改写）。
        """
        queue = self._actions
        if queue is None:
            return
        ttl = max(0.2, float(self.cfg.get("midi_action_ttl_s", 1.5)))
        while True:
            try:
                kind, arg, ts = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            age = time.monotonic() - ts
            if age > ttl:
                log.warning("MIDI 指令 %s %s 已过期（%.1fs），丢弃", kind, arg, age)
                continue
            try:
                if kind == "slot":
                    model.select_slot(int(arg))
                    self._forget_fx()      # 新 rig，效果块状态由设备决定
                elif kind == "step":
                    model.step_rig(int(arg))
                    self._forget_fx()
                elif kind == "bank":
                    model.step_bank(int(arg) > 0)
                    self._forget_fx()
                elif kind == "nav":
                    model.navigate_to(int(arg))
                    self._forget_fx()
                elif kind == "fx":
                    # 效果块：arg 是 (槽名, 是否开启)，来自 Toggle 踏板的 CC 值本身
                    # （踩一下 127、再踩一下 0）。按值写，不读当前状态——少一次往返，
                    # 也避免"读到旧状态 → 写反"。重复写同一值是幂等的。
                    slot, on = str(arg[0]), bool(arg[1])
                    # 下发前先记一次设备侧旧值：诊断要靠它区分"设备回推了"和
                    # "本来就是这值、什么也没发生"。只读内存快照，不发报文。
                    prev = None
                    try:
                        eff0 = model.state().effect(slot)
                        prev = None if eff0 is None else getattr(eff0, "on", None)
                    except Exception:
                        prev = None
                    await model.set_effect_enabled(slot, on)
                    # 立刻回显：不依赖设备回推（2026-11-29 现场：音色变了、方块不动）
                    self._stomp_local[slot] = on
                    self._stomp_local_ts[slot] = time.monotonic()
                    self._stomp_cmd_tick += 1
                    seq = self._stomp_cmd_tick
                    self._stomp_cmd_seq[slot] = seq
                    semantic = self._slot_semantics.get(slot)
                    if semantic:
                        self.on_state({"stomps": {semantic: on}})
                    # 逐个踩踏留痕（WARNING 级：现场日志级别是 WARNING）。
                    # 2026-11-29 排练：KPA 收到了、屏幕不动。若踩下后这里没有
                    # 这行，说明命令走的是透传分支（没经过本函数），跟推送无关；
                    # 有这行而屏幕仍不动，才是渲染/推送的事。一次踩踏即可分辨。
                    if bool(self.cfg.get("stomp_trace", True)):
                        log.warning("效果块指令：%s → %s（本地回显 %s=%s，semantic=%s）",
                                    slot, "开" if on else "关", slot, on, semantic or "无映射")
                    # 回读确认：推送断了的时候，这一步是屏幕唯一的校正手段。
                    self._spawn_stomp_confirm(model, slot, on, seq)
                    self._spawn_fx_diag(model, slot, on, prev)
                elif kind == "tap":
                    await model.tap_tempo()
                elif kind == "tuner":
                    await model.tuner_mode(bool(arg))
                elif kind == "raw_seq":
                    # 软件代发的多消息序列（目前是 Looper 宏的 NRPN 四连发：
                    # 宏 CC80 → page 125 的 90 Trigger / 93 Undo / 94 Erase 等）。
                    # 必须按序一次发完：NRPN 靠"先选 page、再选参数、最后给值"生效，
                    # 中间插入别的 CC 会把这组参数选错。
                    seq = [bytes(b) for b in arg]
                    if bool(self.cfg.get("stomp_trace", True)):
                        log.warning("Looper 宏：代发 %d 条 CC（NRPN）%s",
                                    len(seq), " / ".join(b.hex(" ") for b in seq))
                    for b in seq:
                        await model.send_raw(b)
                elif kind == "raw":
                    # 透传意味着"桥接不认识这个 CC"，也就不会有本地回显，
                    # 屏幕只能等设备推送。踩下后出现这行 = 命令有效但屏幕不会跟。
                    if bool(self.cfg.get("stomp_trace", True)):
                        log.warning("透传原始 CC：%s（未经效果块映射，屏幕不会主动回显）",
                                    bytes(arg).hex(" "))
                    await model.send_raw(bytes(arg))
                else:
                    log.debug("未知 MIDI 指令 %s，忽略", kind)
                    continue
                log.info("MIDI 指令已下发：%s %s", kind, arg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 未连接、目标越界、地址被拒等都在这里吞掉：踩踏不该让会话退出。
                log.warning("MIDI 指令 %s %s 失败: %s: %s",
                            kind, arg, type(exc).__name__, exc)

    # ------------------------------------------------------------------
    # 效果块状态轮询对账
    # ------------------------------------------------------------------
    #
    # 2026-11-29 排练现场：换了几个音色之后，A~REV 八个方块不再跟屏幕同步，
    # 而换音色、slot、tuner、tap 全都正常。tuner/tap 正常说明事件流没断，
    # 差别在于那些方块的内容全靠"设备主动推 EffectChanged"，而推可能会停。
    #
    # `_map` 读的是 libkp 的本地快照，不是设备。一旦设备不再推，快照就冻在
    # 最后一次的值上，屏幕随之冻住——而且不会报错，因为"没变化"和"没收到"
    # 在快照里长得一模一样。所以不能只靠推送，必须能主动去问。
    #
    # `$41` 请求 page×128+3 就是这个槽的开关（page: A=50 … REV=61）。
    # 应答本身会把值折进快照（libkp 的 request_param 文档明确写 "The reply
    # also folds into the tree"），所以一次读请求同时完成两件事：
    #   1) 拿到设备真值；2) 修好被冻住的快照。
    # 这也让它能治愈另一种可能：换 rig 后快照里该槽被清成 None/空。
    def _stomp_page(self, slot: str) -> int | None:
        return self._stomp_pages.get(str(slot).upper())

    async def _read_stomp(self, model, slot: str) -> bool | None:
        """主动读一个效果槽的开关状态；失败返回 None（绝不猜）。"""
        page = self._stomp_page(slot)
        if page is None:
            return None
        timeout = max(0.1, float(self.cfg.get("stomp_poll_timeout_s", 0.4)))
        try:
            value = await asyncio.wait_for(
                model.request_param(page, _EFFECT_PARAM_STATE), timeout=timeout
            )
            return int(value) != 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("读取效果块 %s 状态失败: %s: %s", slot, type(exc).__name__, exc)
            return None

    async def _reconcile_stomps_once(self, model) -> tuple[dict, bool]:
        """跑一轮对账，返回 (漂移表, 是否读通)。

        漂移表形如 {"dly": (快照值, 设备值)}；读通 = 本轮至少有一次读请求成功
        （或全部槽都因刚写过而跳过）。调用方用第二个值区分"没有漂移"和
        "压根没读到"——这两件事在返回值上长得一样，但含义完全相反。

        设计要点：
          - **跳过刚写过的槽**（本地回显还在有效期内）。此刻设备可能尚未
            处理完这次写入，抢着问会读到旧值，把屏幕打回原状态——那是自伤。
          - 第一个槽失败就结束本轮：请求通道只有一条，设备不应答时（例如
            正在换 rig）继续问剩下 7 个只是排队等超时，会拖慢事件处理。
          - 应答即权威：读到值就交还本地回显的控制权，屏幕以设备为准。
        """
        slots = self.cfg.get("stomp_slots") or {}
        if not slots or not self._stomp_pages:
            return {}, False
        hold = max(0.5, float(self.cfg.get("stomp_echo_hold_s", 3.0)))
        now = time.monotonic()
        drift: dict = {}
        read_ok = True
        self._reconcile_local_seen = set()
        for semantic, slot_name in slots.items():
            slot = str(slot_name)
            ts = self._stomp_local_ts.get(slot)
            if ts is not None and (now - ts) < hold:
                continue                      # 自己刚写过，别抢
            if ts is not None:
                # 回显已过期：这次读到的才是真值，先交还控制权再问。
                # 记下来供调用方措辞：这种漂移屏幕本来就是对的，没有可见故障。
                self._reconcile_local_seen.add(str(semantic))
                self._stomp_local.pop(slot, None)
                self._stomp_local_ts.pop(slot, None)
                self._stomp_local_warned.discard(slot)
            before = None
            try:
                snap = model.state()
                eff = snap.effect(slot) if hasattr(snap, "effect") else None
                before = None if eff is None else getattr(eff, "on", None)
            except Exception:
                before = None
            got = await self._read_stomp(model, slot)
            if got is None:
                read_ok = False
                break                         # 设备不应答：本轮到此为止
            if before is None:
                continue                      # 快照原本没有这个槽，无从比较
            if bool(before) != bool(got):
                drift[str(semantic)] = (bool(before), bool(got))
        return drift, read_ok

    def _drift_raced_with_push(self, drift: dict, interval: float) -> bool:
        """漂移是否全部属于"设备推送与本轮对账擦肩"。

        对账是先取一次快照（before）再发 `$41`。设备正在推这次变化时，推送
        可能正好落在两者之间：before 还是旧值，读回来已是新值，于是记成一次
        漂移。这种漂移屏幕最多错不到一秒、推送并没有断，不该写成掉推。
        判据：**所有**漂移槽都在近 1.5s（或半个对账周期）内观测到过设备翻转。
        """
        if not drift:
            return False
        window = max(1.5, interval * 0.5)
        now = time.monotonic()
        sem_to_slot = {v: k for k, v in self._slot_semantics.items()}
        for sem in drift:
            slot = sem_to_slot.get(str(sem))
            ts = self._last_device_stomp_ts.get(str(slot)) if slot else None
            if ts is None or (now - ts) > window:
                return False
        return True

    async def _stomp_reconcile_loop(self, model) -> None:
        """定期对账，把"设备不再推、屏幕冻住"这一类问题自愈掉。"""
        interval = float(self.cfg.get("stomp_poll_s", 4.0) or 0)
        if interval <= 0:
            return
        if not self._stomp_pages:
            log.warning("libkp 未导出效果槽页码，效果块轮询对账已关闭")
            return
        log.info("效果块轮询对账已启用：每 %.1fs 主动读一次设备（8 个槽），"
                 "设备停止推送时由它兜底", interval)
        base_interval = interval
        loop_start = time.monotonic()          # 用于区分"首轮校准"与"运行中掉推"
        fails = 0
        while not self._stop.is_set():
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            if self._tuner_mode_open:
                continue                      # 调音页不显示主界面，把请求通道让出去
            try:
                drift, read_ok = await self._reconcile_stomps_once(model)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("效果块对账异常: %s: %s", type(exc).__name__, exc)
                continue
            if drift:
                fails = 0
                interval = base_interval
                age = time.monotonic() - loop_start
                diff = {k: f"{a}→{b}" for k, (a, b) in drift.items()}
                if age < 12:
                    # 刚建连：burst 里的初始值与设备当前状态对不齐，属正常首轮校准。
                    # 2026-11-29 22:52:07 那条 A False→True 就是它，不是推送故障。
                    log.warning("效果块对账：建连 %.0fs 首轮校准，快照与设备不一致 %s —— "
                                "已按设备值对齐（正常，无需处理）", age, diff)
                elif set(drift) & self._reconcile_local_seen:
                    # 漂移的槽本来由本地回显显示，值等于设备值：屏幕本来就对，
                    # 只是 libkp 快照陈旧。不能说成"推送已中断"。
                    log.warning("效果块对账：快照陈旧 %s（该槽此前按本地回显显示，屏幕无变化）"
                                "—— 已按设备值刷新快照", diff)
                elif self._drift_raced_with_push(drift, interval):
                    # 推送在"取快照"与"读回"之间到达：漂移是真的，但推送没断，
                    # 屏幕最多错不到一秒。写成"掉推"会让人白翻一晚上日志。
                    log.warning("效果块对账：%s 与本轮对账擦肩（设备推送恰好在取快照后才到）"
                                "—— 已按设备值对齐，屏幕本来就对（无需处理）", diff)
                else:
                    log.warning("效果块对账：设备值变了但没推给我们 %s —— 已按设备值刷新屏幕"
                                "（屏幕此前停在旧值，最多晚 %.0fs）", diff, interval)
                try:
                    self.on_state(self._map(model.state()))
                except Exception as exc:
                    log.debug("对账后刷新状态失败: %s: %s", type(exc).__name__, exc)
            elif read_ok:
                fails = 0
                interval = base_interval
            else:
                # 读不通多半是暂时的（刚建连的 burst、换 rig 正在加载）。
                # 退避但**永不放弃**：一旦放弃，设备后来又"不说话"，屏幕就又冻住了。
                fails += 1
                if fails in (3, 8):
                    interval = min(base_interval * (4 if fails == 3 else 15), 60.0)
                    log.warning("效果块轮询连续 %d 轮无应答（设备忙或读请求不被支持）："
                                "间隔退到 %.0fs 继续尝试", fails, interval)

    def _spawn_stomp_confirm(self, model, slot: str, want: bool, seq: int = 0) -> None:
        """写入后主动回读一次，确认这次踩踏真的落到设备上了。

        有推送时这一步是冗余的（0.5s 内回推就到）；没有推送时它是唯一
        能在一秒内把屏幕校正过来的手段，也让"踩了但没生效"能留下日志，
        而不是让用户对着不动的方块猜。

        **seq 校验是这个函数的关键。** 它会睡 1.0~1.6s，而现场连踩同一槽
        只要 0.5s：醒来时设备反映的是后一条指令，若拿它比前一条的期望值，
        就会把正常的连踩全部报成"写入未生效"。所以每次踩踏带一个递增序号，
        比对前先确认"这个槽最近一次指令还是我这条"，否则静默作废。
        """
        delay = float(self.cfg.get("stomp_confirm_s", 1.0) or 0)
        if delay <= 0:
            return

        def _superseded() -> bool:
            # 槽丢了序号（换 rig 时清空）也算作废：那条确认读的是新音色的槽，
            # 拿去比旧音色的期望值只会误报。
            return bool(seq) and self._stomp_cmd_seq.get(slot) != seq

        async def _run() -> None:
            try:
                await asyncio.sleep(delay)
                if _superseded():
                    return                    # 期间又踩了同一槽，本条期望已过期
                # 快照已等于期望值：要么设备已经推回来了，要么本来就是这值
                # （写入幂等，结果相同）。两种情况都不必再占用单线程的请求通道。
                got = None
                try:
                    eff = model.state().effect(slot)
                    dev = None if eff is None else getattr(eff, "on", None)
                    if dev is not None and bool(dev) == bool(want):
                        got = want
                except Exception:
                    got = None
                if got is None:
                    got = await self._read_stomp(model, slot)
                    if got is None:
                        return
                    # 读请求本身是一次 await（几十到几百毫秒）。这段时间里用户
                    # 可能已经踩了同一槽的下一脚：`_stomp_local` 已被新指令改写、
                    # 序号也变了。此时拿旧读回值去 pop 回显、去 on_state，就会把
                    # 新一脚刚刚点亮的方块打回旧值 —— 屏幕闪一下，还顺带把
                    # 本地回显抹掉，下一轮对账因此把"推送还在路上"报成掉推。
                    # 2026-11-29 23:43:02 那条 A False→True 就是这么来的。
                    if _superseded():
                        return
                    if got != want:
                        # 再给设备一次机会：换 rig 时写入可能被延后处理。
                        await asyncio.sleep(max(0.0, float(self.cfg.get("stomp_confirm_retry_s", 0.6) or 0)))
                        if _superseded():
                            return            # 复读等待期间又被踩了一次，判据同样作废
                        again = await self._read_stomp(model, slot)
                        if again is None:
                            return
                        if _superseded():
                            return            # 复读回来才发现被接管：旧结论作废
                        if again == want:
                            return
                        log.warning("效果块 %s 写入未生效：想要 %s，设备回读 %s（踏板指令可能丢了）",
                                    slot, want, again)
                        got = again
                # 读到真值就交还控制权，本地回显不再参与显示。
                self._stomp_local.pop(slot, None)
                self._stomp_local_ts.pop(slot, None)
                self._stomp_local_warned.discard(slot)
                semantic = self._slot_semantics.get(slot)
                if semantic:
                    self.on_state({"stomps": {semantic: bool(got)}})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("效果块写入回读失败: %s: %s", type(exc).__name__, exc)

        task = asyncio.create_task(_run())
        self._diag_tasks.add(task)
        task.add_done_callback(self._diag_tasks.discard)

    # ------------------------------------------------------------------
    def _spawn_fx_diag(self, model, slot: str, want: bool, prev=None) -> None:
        """诊断：0.5s 后读一次设备快照，看它到底有没有回推效果块状态。

        判定必须三点对比：**下发前**、下发值、**0.5s 后**。只看"下发值 == 后值"
        是没有区分度的——下发 False 而设备本来就 False，快照仍读 False，
        既不证明回推、也不证明不回推（v1.5.3 首版就踩了这个坑）。

        三种结论：
          「已回推」      → 屏幕不动是别处的问题（映射/渲染），不该用本地回显遮住；
          「未回推」      → 设备确实不说，必须靠本地回显；
          「无区分度」    → 下发前已是该值，本次测试作废，请反向再踩一次。
        只读本地快照，不发报文、不占请求通道，对设备零影响。
        """
        if not bool(self.cfg.get("stomp_echo_diag", False)):
            return

        async def _run() -> None:
            try:
                await asyncio.sleep(0.5)
                snap = model.state()
                eff = snap.effect(slot) if hasattr(snap, "effect") else None
                got = None if eff is None else getattr(eff, "on", None)
                empty = None if eff is None else getattr(eff, "is_empty", None)
                tname = None if eff is None else getattr(eff, "type_name", None)
                verdict = _fx_diag_verdict(prev, want, got)
                log.warning("FX 回显诊断：%s 下发前 on=%s → 下发 %s → 0.5s 后 on=%s"
                            "（is_empty=%s, type=%s）→ %s",
                            slot, prev, want, got, empty, tname, verdict)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("FX 回显诊断失败: %s: %s", type(exc).__name__, exc)

        try:
            task = asyncio.create_task(_run())
        except RuntimeError:
            return
        self._diag_tasks.add(task)
        task.add_done_callback(self._diag_tasks.discard)

    # ------------------------------------------------------------------
    async def _consume(self, model) -> None:
        """事件订阅主循环。FAST + SLOW 事件都从 events() 取，状态树只读快照。"""
        events = model.events()
        last_mapped = self._map(model.state())
        self.on_state(dict(last_mapped))
        last_rx = time.monotonic()
        # 断开宽限：给 libkp 内部 stream 重连自愈的机会，避免瞬断就重建 TCP。
        disconnect_grace = max(0.0, float(self.cfg.get("disconnect_grace_s", 20.0)))
        disconnected_since = None
        # 链路死亡兜底：物理拔网线时 TCP 半开，libkp 收不到 EOF，本地 connection
        # 快照会一直停在 connected，也不发任何链路事件。只有"事件流停了"能发现。
        # 仅当本会话曾收到过事件才生效，避免 KPA 静默时误判并反复重建（churn）。
        link_dead_after = max(1.0, float(self.cfg.get("link_dead_after_s", 10.0)))
        ever_received = False
        self._probe_fails = 0
        self._last_conn = ""
        # 新会话重新给 performance 名称一次机会（上一会话可能因断线没读到）。
        self._perf_name_attempts = 0
        self._perf_name_next_try = 0.0
        # 新会话的设备状态是全新的：效果块回显不能跨会话沿用。
        self._forget_fx()
        self._last_perf_slot = (-1, -1)
        stale_after = float(self.cfg.get("stale_after_s", 3.0))

        # ---- 链路层快速检测（演出拔插网线）----
        # 拔线瞬间内核即知，比"等 KPA 不推数据"快一个数量级，且不发任何请求。
        link_iface = str(self.cfg.get("link_iface", "") or "")
        link_poll = max(0.02, float(self.cfg.get("link_poll_ms", 100)) / 1000.0)
        confirm_samples = max(1, int(self.cfg.get("link_confirm_samples", 2) or 1))
        dd_after = max(0.0, float(self.cfg.get("data_delay_after_s", 0.5)))
        off_after = max(dd_after, float(self.cfg.get("link_offline_after_s", 1.0)))
        relink_window = max(0.0, float(self.cfg.get("relink_fast_window_s", 3.0)))
        carrier_down_since = None     # 确认拔线的时刻；None = 未断开
        carrier_false = 0             # 连续读到无载波的次数（去抖）
        if link_iface:
            log.info("链路层检测已启用：%s（采样 %dms，%.1fs 提示延迟，%.1fs 判定离线）",
                     link_iface, int(link_poll * 1000), dd_after, off_after)

        lease = max(5, int(self.cfg.get("tuner_beacon_lease_s", 30)))
        renew_s = lease * 0.6
        await self._send_tuner_beacon(model, init=True)
        next_beacon = time.monotonic() + renew_s
        # 旋钮初值：后台跑，不阻塞事件订阅；读不到就保持 None（UI 不画假指针）。
        knob_task = None
        if not self._knobs_initialized:
            knob_task = asyncio.create_task(self._read_knobs(model))
        poll_task = None
        if float(self.cfg.get("tuner_deviance_poll_hz", 10) or 0) > 0:
            poll_task = asyncio.create_task(self._deviance_poll_loop(model))
        # 效果块对账：设备可能中途停止推送效果状态（2026-11-29 排练现场），
        # 靠这个循环主动去问，屏幕不会长期冻在旧值上。
        stomp_task = None
        if float(self.cfg.get("stomp_poll_s", 4.0) or 0) > 0:
            stomp_task = asyncio.create_task(self._stomp_reconcile_loop(model))

        status_hz = float(self.cfg.get("status_poll_hz", 20) or 0)
        status_interval = 1.0 / max(min(status_hz, 50.0), 1.0) if status_hz > 0 else 0.5
        wait_timeout = min(0.5, status_interval)
        last_status = 0.0
        last_full_map = 0.0
        # 空闲保活：设备约 600s 收不到客户端报文就掐会话，默认每 240s 续一次命。
        # 0 = 关闭（回到旧行为：整晚无人操作时每 10 分钟一次重连）。
        keepalive_s = max(0.0, float(self.cfg.get("keepalive_idle_s", 240.0) or 0))
        next_keepalive = time.monotonic() + keepalive_s if keepalive_s > 0 else 0.0
        if keepalive_s > 0:
            log.info("空闲保活已启用：每 %.0fs 发一次 $41 读（+beacon），"
                     "避免设备 %ds 掐流", keepalive_s, 600)

        try:
            while not self._stop.is_set():
                # ---- 1) 网卡载波采样：拔线/插回的第一手信号 ----
                now = time.monotonic()
                carrier = read_link_carrier(link_iface) if link_iface else None

                if carrier is False:
                    carrier_false += 1
                    if carrier_false >= confirm_samples and carrier_down_since is None:
                        # 回溯到首次读到无载波的时刻，别让去抖采样吃掉 0.5s/1s 阈值
                        carrier_down_since = now - (carrier_false - 1) * link_poll
                        log.warning("网线载波丢失（%s）：%.1fs 提示延迟，%.1fs 判定离线",
                                    link_iface, dd_after, off_after)
                elif carrier is True:
                    carrier_false = 0
                    if carrier_down_since is not None:
                        down_for = now - carrier_down_since
                        carrier_down_since = None
                        if down_for >= dd_after:
                            # 真实拔插：立即退回外层，进入零退避快速重连（目标 1s 内恢复）
                            log.warning("网线恢复（断开 %.2fs），立即重建会话", down_for)
                            self._relink_fast_until = now + relink_window
                            self._exit_reason = f"网线恢复（断开 {down_for:.1f}s）"
                            self.on_state({"conn_ok": False, "data_delay": True,
                                           "link_down": False})
                            return
                        # 极短闪断（如磕到接头）：TCP 多半已自愈，保持会话不重建。
                        log.info("网线瞬断 %.2fs（未达重建阈值），继续当前会话", down_for)

                if carrier_down_since is not None:
                    # 网线仍拔着：渐进提示，但绝不重建——网线没插回时重建必然失败，
                    # 白白制造 TCP 握手（正是 KPA 固件堆泄漏的诱因）。
                    down_for = now - carrier_down_since
                    data_delay, conn_ok = carrier_link_state(down_for, dd_after, off_after)
                    mapped = dict(last_mapped)
                    mapped.update(conn_ok=conn_ok, data_delay=data_delay,
                                  link_down=True,
                                  reconnect_count=self._reconnects + self._session_rebuilds)
                    self.on_state(mapped)
                    await asyncio.sleep(link_poll)
                    continue

                # ---- 2) 应用层事件 ----
                event = None
                # 载波采样周期同时作为事件轮询上限，保证拔线能在 ~100ms 内被发现。
                poll_timeout = min(wait_timeout, link_poll) if link_iface else wait_timeout
                try:
                    event = await asyncio.wait_for(events.get(), timeout=poll_timeout)
                except asyncio.TimeoutError:
                    pass
                except asyncio.CancelledError:
                    raise

                now = time.monotonic()
                if now >= next_beacon:
                    await self._send_tuner_beacon(model, init=False)
                    next_beacon = now + renew_s

                # MIDI 桥接指令：G-System 的踩踏在这里落到网络上。
                await self._apply_actions(model)

                # ---- 空闲保活：别让设备因为"没人说话"而掐掉会话 ----
                if keepalive_s > 0 and now >= next_keepalive:
                    quiet = now - last_rx
                    ok = await self._send_keepalive(model)
                    next_keepalive = time.monotonic() + keepalive_s
                    if ok:
                        last_rx = now        # 会话活着，顺带把静默计时刷新
                        # 只在首次和第 10/20/30… 次打一行，避免日志被它刷满。
                        if self._keepalives == 1 or self._keepalives % 10 == 0:
                            log.warning("空闲 %.0fs，已发保活第 %d 次（$41+beacon）："
                                        "会话保持，不重建", quiet, self._keepalives)
                    else:
                        # 保活失败不等于要立刻重建：交给 libkp 的 stream 断链判定，
                        # 这里只记录，避免又造出一条"读不到就推倒会话"的路径。
                        log.warning("保活第 %d 次无应答（$41 超时）：等 libkp 判定链路",
                                    self._keepalives)

                if event is not None:
                    last_rx = now
                    ever_received = True
                    # libkp 到点自己把会话换掉：这不是断线，是它在执行 600s 回收。
                    # 独立打一条，免得又被误读成"设备断流"（2026-11-29 的误判）。
                    if SessionRecycled is not None and isinstance(event, SessionRecycled):
                        self._recycles += 1
                        log.warning("libkp 主动回收会话（本会话已存活 %.0fs，累计 %d 次）："
                                    "这是一次完整握手 + 一次 burst，不是设备断流；"
                                    "若频繁出现，检查 recycle_session_s 是否被设成了非 0",
                                    float(getattr(event, "age", 0) or 0), self._recycles)
                    if isinstance(event, (TunerNote, TunerDeviance)):
                        self._tuner_ts = now
                    if isinstance(event, TunerDeviance):
                        self._tuner_deviance = int(getattr(event, "value", 8192))
                        self._deviance_source = "event"
                    if isinstance(event, MorphButton):
                        self._morph_on = bool(getattr(event, "on", False))
                    # 设备主动报某槽 Type/On/Mix 变了（面板操作，或它回推我们的写入）。
                    # 注意：**不能无条件丢掉本地回显**。设备在推送不稳定时可能先重发
                    # 一条旧值，那一下会把刚点亮的方块立刻打回旧状态——现场看着就是
                    # "踩了没反应"。只有快照真的和本地一致时才交还，其余交给回读
                    # （_spawn_stomp_confirm / 轮询对账）去设备上确认真值。
                    if isinstance(event, EffectChanged):
                        idx = int(getattr(event, "slot", -1) or -1)
                        if 0 <= idx < len(_EFFECT_SLOT_NAMES):
                            key = str(_EFFECT_SLOT_NAMES[idx])
                            local_v = self._stomp_local.get(key)
                            if local_v is not None:
                                try:
                                    eff = model.state().effect(key)
                                    dev_v = None if eff is None else getattr(eff, "on", None)
                                except Exception:
                                    dev_v = None
                                if dev_v is not None and bool(dev_v) == bool(local_v):
                                    self._stomp_local.pop(key, None)
                                    self._stomp_local_ts.pop(key, None)
                                    self._stomp_local_warned.discard(key)
                    # TAP 拍灯：设备在 FAST 块里推的拍脉冲。轻量事件，单独推送，
                    # 不陪着跑一次完整 _map（每拍都查 8 个 effect 槽纯属浪费）。
                    if isinstance(event, BeatPulse):
                        self._beat_on = bool(getattr(event, "on", False))
                        self._beat_ts = now
                        if not self._beat_seen:
                            self._beat_seen = True
                            # 只打一次：现场据此判断灯是真跟随设备，还是在本地补拍
                            log.warning("已收到设备拍脉冲（BeatPulse），TAP 灯跟随设备节拍")
                        self.on_state({"tap_beat": self._beat_on, "tap_ts": self._beat_ts})
                    if isinstance(event, TempoBpm):
                        bpm = int(getattr(event, "bpm", 0) or 0)
                        if bpm != self._tempo_bpm:
                            log.warning("设备 tempo：%d BPM（TAP 灯基准）", bpm)
                            self._tempo_bpm = bpm
                            self.on_state({"tempo_bpm": self._tempo_bpm})
                    # 调音表页面开关：真实状态位，只有踩 TUNER 键时才会变化
                    if isinstance(event, ParamChanged):
                        if getattr(event, "page", None) == TUNER_MODE_PAGE and \
                           getattr(event, "number", None) == TUNER_MODE_NUMBER:
                            self._tuner_mode_open = (int(event.value) == TUNER_MODE_OPEN_VALUE)
                        # Amp 六旋钮实时指针（EQ 四路无 state 字段，只能靠事件）
                        self._apply_knob_event(event)

                # TUNER 页：20Hz 只读 strobe 字段，让动画流畅；不跑完整状态映射。
                if status_hz > 0 and self._tuner_mode_open and \
                   (now - last_status) >= status_interval:
                    last_status = now
                    self._emit_status(model)

                # 完整映射只在事件到来或每 0.5s 心跳时跑，避免高频下重复查 8 个 effect 槽。
                # 拍脉冲/变速是纯 UI 事件，已经单独 push 过，不必再触发完整映射：
                # 120 BPM 下每秒 4 个脉冲，每次都查 8 个 effect 槽毫无意义。
                tap_only = isinstance(event, (BeatPulse, TempoBpm))
                if (event is not None and not tap_only) or (now - last_full_map) >= 0.5:
                    last_full_map = now
                    try:
                        snap = model.state()
                        mapped = self._map(snap)

                        conn = getattr(snap, "connection", None)
                        value = getattr(conn, "value", str(conn).lower()) if conn is not None else "disconnected"

                        # 链路刚恢复时重置新鲜度计时，别让恢复瞬间被死链判定打断。
                        # 只认"从断开/重连跃迁回来"，避免会话第一帧（_last_conn=""）
                        # 被误判成恢复而清掉 ever_received。
                        recovered = (value in ("connected", "degraded")
                                     and self._last_conn in ("disconnected", "reconnecting"))
                        if recovered:
                            last_rx = now
                            ever_received = False

                        # 数据新鲜度兜底：真的断线时 libkp 本地快照会一直报 connected，
                        # 只有"事件流停了"能发现。但"事件静默"≠"断线"——整晚没人
                        # 碰设备时 KPA 本来就不推送。v1.4.8 及以前只要静默 30s 就
                        # 重建会话，等于整夜反复握手，KPA 堆被压穿（2026-11-29 实测
                        # 一晚 23 次）。现在分两步：有载波时先发一次廉价读请求探活，
                        # 能应答就只把计时刷新、绝不动会话；连续 2 次探不到才判死。
                        silent_for = now - last_rx
                        link_dead = False
                        probe_note = ""
                        if (not recovered) and ever_received and silent_for >= link_dead_after:
                            if carrier is True and bool(self.cfg.get("link_dead_probe", True)):
                                alive = await self._probe_alive(model)
                                self._probe_fails = 0 if alive else self._probe_fails + 1
                                if alive:
                                    last_rx = now      # 会话活着，只是没人操作
                                    probe_note = "（探活成功）"
                                elif self._probe_fails < 2:
                                    probe_note = "（探活失败 1 次，再试）"
                                else:
                                    link_dead = True
                                    probe_note = f"（探活连续 {self._probe_fails} 次失败）"
                            else:
                                # 没有载波可用（Windows/留空）或显式关闭探活：退回旧行为
                                link_dead = True
                        mapped["conn_ok"] = value in ("connected", "degraded") and not link_dead
                        # 有载波时以链路层为准：有载波就是通的，不再用"事件静默"推断
                        # 延迟，避免演奏间隙 KPA 不推送时底部一直闪 DATA DELAY。
                        mapped["data_delay"] = ((now - last_rx) > stale_after
                                                if carrier is None else False)
                        mapped["link_down"] = False

                        should_rebuild = False
                        if value in ("connected", "degraded"):
                            disconnected_since = None
                        elif value in ("disconnected", "reconnecting"):
                            # reconnecting 也要计时：libkp 内部 Backoff 可能一直重试，
                            # 若不超时就永远不返回，插回网线也不会走到外层重建。
                            if disconnected_since is None:
                                disconnected_since = now
                                log.warning("KPA 链路 %s，等待自愈（%.0fs 宽限）",
                                            value, disconnect_grace)
                            elif (now - disconnected_since) >= disconnect_grace:
                                log.warning("KPA 持续 %s 超过 %.0fs，退回外层单次重连",
                                            value, disconnect_grace)
                                should_rebuild = True
                        if value == "reconnecting" and self._last_conn != "reconnecting":
                            self._reconnects += 1
                            log.warning("KPA 会话重连中（累计 %d 次）", self._reconnects)
                        self._last_conn = value
                        mapped["reconnect_count"] = self._reconnects + self._session_rebuilds
                        last_mapped = mapped
                        self.on_state(mapped)
                        # 换组后 name 会变：只在 perf 变化/首次连接时读一次，失败退让。
                        self._maybe_refresh_perf_name(model, int(mapped.get("perf", 0) or 0))

                        if link_dead:
                            self._exit_reason = f"事件静默 {silent_for:.0f}s 且探活失败"
                            log.warning("连续 %.0fs 未收到 KPA 事件%s，判定链路已断，退回外层重建",
                                        silent_for, probe_note)
                        elif probe_note:
                            log.info("事件静默 %.0fs%s，保持当前会话不重建",
                                     silent_for, probe_note)
                        if should_rebuild:
                            self._exit_reason = f"libkp {value} 超过 {disconnect_grace:.0f}s"
                        if should_rebuild or link_dead:
                            return
                    except Exception as exc:
                        log.error("映射 KPA 状态失败: %s: %s", type(exc).__name__, exc)
                        self.on_state({"conn_ok": False, "error_code": "E_KPA_MAP"})
        finally:
            for task in (poll_task, knob_task, self._perf_name_task, stomp_task):
                if task is None:
                    continue
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

    # ------------------------------------------------------------------
    def _map(self, snap) -> dict:
        """libkp DeviceState -> AppState 增量字典。"""
        out: dict = {}

        rig = getattr(snap, "rig", None)
        name = getattr(rig, "name", None) if rig is not None else None
        out["rig_name"] = name.strip() if isinstance(name, str) and name.strip() else "--"

        # TAP 拍灯：灯态只由 BeatPulse 事件决定，快照里没有这个字段；
        # tempo 则以事件为最新，快照里的 rig.tempo_bpm 只作兜底（首次连上时读到）。
        out["tap_beat"] = self._beat_on
        out["tap_ts"] = self._beat_ts
        snap_tempo = getattr(rig, "tempo_bpm", None) if rig is not None else None
        try:
            out["tempo_bpm"] = int(self._tempo_bpm or snap_tempo or 0)
        except (TypeError, ValueError):
            out["tempo_bpm"] = 0

        # Performance 名称不是 state 树里的字段，由 _fetch_perf_name 单独读取并缓存。
        # stale=True 表示名字取自上一组，界面画暗色，读到新名字后自动转亮。
        out["perf_name"] = self._perf_name
        out["perf_name_stale"] = self._perf_name_stale

        # Amp / Cabinet 名称：抓不到时留空，由渲染器回退显示 Performance 名。
        amp = getattr(snap, "amp", None)
        cab = getattr(snap, "cabinet", None)
        amp_name = getattr(amp, "name", None) if amp is not None else None
        cab_name = getattr(cab, "name", None) if cab is not None else None
        out["amp_name"] = amp_name.strip() if isinstance(amp_name, str) and amp_name.strip() else ""
        out["cabinet_name"] = cab_name.strip() if isinstance(cab_name, str) and cab_name.strip() else ""

        # 六个旋钮：主动读取/事件写入 _knobs；state 字段作兜底（Gain、Rig Volume）。
        knobs = dict(self._knobs)
        amp_gain = getattr(amp, "gain", None) if amp is not None else None
        rig_vol = getattr(rig, "volume", None) if rig is not None else None
        if amp_gain is not None and "gain" not in knobs:
            try:
                knobs["gain"] = max(0.0, min(1.0, int(amp_gain) / KNOB_FULL_SCALE))
            except (TypeError, ValueError):
                pass
        if rig_vol is not None and "volume" not in knobs:
            try:
                knobs["volume"] = max(0.0, min(1.0, int(rig_vol) / KNOB_FULL_SCALE))
            except (TypeError, ValueError):
                pass
        out["knobs"] = knobs

        offset = int(self.cfg.get("performance_offset", 1))
        bank = getattr(snap, "current_bank", None)
        slot0 = getattr(snap, "current_rig_slot", None)   # libkp: 0-based, slot 0 = 1 号槽
        out["perf"] = (int(bank) + offset) if bank is not None else 0
        out["slot"] = (int(slot0) + 1) if slot0 is not None else 0
        # 换 rig 就丢掉效果块回显：新音色的块状态由设备决定，旧回显会画错。
        # 只在**换到另一个确定的 rig** 时清：设备瞬时读不到 bank/slot 时会给出
        # 0（未知），若把这种抖动也当成换 rig，每次抖动都会抹掉刚点亮的方块，
        # 表现就是"踩了踏板屏幕没反应"。
        perf_v = int(out["perf"])
        slot_v = int(out["slot"])
        if perf_v > 0 and slot_v > 0:
            perf_slot = (perf_v, slot_v)
            if perf_slot != self._last_perf_slot:
                if self._last_perf_slot != (-1, -1) and bool(self.cfg.get("stomp_trace", True)):
                    log.warning("换 rig（%s → %s），丢弃效果块本地回显", self._last_perf_slot, perf_slot)
                self._last_perf_slot = perf_slot
                self._forget_fx()

        tuner = getattr(snap, "tuner", None)
        note = getattr(tuner, "note", None) if tuner is not None else None
        deviance = getattr(tuner, "deviance", None) if tuner is not None else None

        # strobe 只用于动画，官方协议明确它不代表音分。
        status = getattr(snap, "status", None)
        phase = getattr(status, "strobe_phase", 0) if status is not None else 0
        segments = getattr(status, "strobe_segments", ()) if status is not None else ()
        try:
            out["tuner_strobe_phase"] = int(phase or 0)
        except (TypeError, ValueError):
            out["tuner_strobe_phase"] = 0
        try:
            out["tuner_strobe_segments"] = tuple(int(v) for v in tuple(segments or ())[:3])
        except (TypeError, ValueError):
            out["tuner_strobe_segments"] = (0, 0, 0)

        # KPA Head 会持续推送 note=0（C-1）的空音高事件；note 0 视为“未检测到音高”。
        # 只有有效音高才算调音表在工作，否则主界面会被音高事件永久占据。
        note_int = None
        if note is not None:
            try:
                ni = int(note)
                if 1 <= ni <= 127:
                    note_int = ni
            except (TypeError, ValueError):
                pass
        out["tuner_note"] = note_name(note_int)
        # 音分优先用实时事件值，其次用主动请求读回的值，最后退回快照 deviance。
        dev = self._tuner_deviance if self._tuner_deviance is not None else deviance
        if dev is None:
            # Head 实测不发 deviance；此时不能显示 0 cents（那是“已调准”的假象）。
            out["tuner_cents"] = 0
            out["tuner_cents_valid"] = False
        else:
            scale = float(self.cfg.get("tuner_cents_full_scale", 50.0))
            cents = int(round((float(dev) - 8192.0) / 8192.0 * scale))
            out["tuner_cents"] = max(-int(scale), min(int(scale), cents))
            out["tuner_cents_valid"] = True
        out["tuner_cents_source"] = self._deviance_source if dev is not None else ""

        # 调音表页面开关只认 Tuner Mode State（page=127, number=126, value=1）。
        # 实测确认：踩 TUNER 键进页面时该位为 1，平时为 3。
        # 不再用 strobe_active（Head 固件常年 True）或音高事件（弹琴也会触发）判断。
        out["tuner_active"] = bool(self._tuner_mode_open)

        stomps: dict = {}
        stomp_names: dict = {}
        now = time.monotonic()
        echo_hold = max(0.5, float(self.cfg.get("stomp_echo_hold_s", 3.0)))
        stomp_slots = self.cfg.get("stomp_slots") or {}
        for semantic, slot_name in stomp_slots.items():
            effect = snap.effect(slot_name) if hasattr(snap, "effect") else None
            if effect is None:
                continue
            # 效果类型名（libkp Effect.type_name，派生自 kind）。仅供 UI 显示，
            # 不参与 MIDI；某些固件/空槽位可能缺失，抓取失败就回退到静态标签。
            try:
                nm = getattr(effect, "type_name", None)
            except Exception:
                nm = None
            if isinstance(nm, str) and nm.strip():
                stomp_names[str(semantic)] = nm.strip()

            on = getattr(effect, "on", None)
            if on is None:
                continue
            empty = bool(getattr(effect, "is_empty", False))
            device_on = bool(on) and not empty
            # 设备侧观测：只报真实翻转，首次观测不报（避免启动刷屏）。
            # 这一行是"设备到底会不会推效果块状态"的直接答案——在 KPA 面板上
            # 手动开关一次方块，若出现这行，说明设备在推，屏幕理应跟着变。
            _key = str(slot_name)
            _prev_dev = self._last_device_stomp.get(_key)
            if _prev_dev is not None and _prev_dev != device_on:
                log.warning("设备侧效果块变化：%s %s→%s（设备推送，非本地回显）",
                            _key, _prev_dev, device_on)
                self._last_device_stomp_ts[_key] = now
            self._last_device_stomp[_key] = device_on
            # 本地回显优先：设备不回推效果块状态时，这是屏幕能跟着踏板变的唯一依据。
            # 只在本次 rig 内有效（换 rig 已在上面清空），不会把旧音色的状态带过来。
            # 本地回显只做"过渡"：踩下瞬间先亮，设备回推一到就交还。
            # 实测 Head 在写入后 0.5s 内必定回推（2026-11-29 17:33 日志，A/DLY/REV
            # 六个槽全部 `已回推`），所以 local 停留时间极短，不会遮住面板操作。
            # 若设备始终不对齐（拒绝写入/固件不推），超过 stomp_echo_hold_s 也交还，
            # 宁可让用户看到设备的真实状态，也不要让屏幕长期显示一个假的亮灯。
            local = self._stomp_local.get(str(slot_name))
            if local is not None:
                if device_on == local:
                    # 设备已对齐：交还控制权（这一步是"面板手动改动也能跟"的关键）
                    self._stomp_local.pop(str(slot_name), None)
                    self._stomp_local_ts.pop(str(slot_name), None)
                    self._stomp_local_warned.discard(str(slot_name))
                    local = None
                else:
                    _ts = self._stomp_local_ts.get(str(slot_name))
                    if _ts is not None and (now - _ts) > echo_hold:
                        # 超时仍不对齐 —— **不要**退回快照里的"设备值"。
                        # 2026-11-29 排练事故：设备停止推送后快照冻在旧值，
                        # 一 revert 就等于把方块弹回旧状态，表现正是"踩了不跟"。
                        # 现在改为继续按本地显示，并由轮询对账去设备上问真值：
                        # 设备若不认这次写入，对账会在几秒内把它纠正回来。
                        key = str(slot_name)
                        if key not in self._stomp_local_warned:
                            self._stomp_local_warned.add(key)
                            log.warning("效果块 %s 写入后 %.1fs 设备快照仍未更新"
                                        "（快照=%s，本地=%s）：先按本地显示，等轮询对账裁决",
                                        slot_name, echo_hold, device_on, local)
            stomps[str(semantic)] = local if local is not None else device_on
        if stomps:
            out["stomps"] = stomps
        if stomp_names:
            out["stomp_names"] = stomp_names

        morph = getattr(snap, "morph", None)      # 0..16383，仅 CBOR 通道提供
        if morph is not None:
            out["morph"] = max(0, min(127, int(morph) >> 7))
        out["morph_on"] = bool(self._morph_on)

        return out

    # ------------------------------------------------------------------
    async def _mock_loop(self) -> None:
        log.warning("KPA Mock 模式已启用：状态由模拟器生成，不连接真实硬件")
        drop_every = float(self.cfg.get("mock_drop_every_s", 0) or 0)
        drop_duration = float(self.cfg.get("mock_drop_duration_s", 3.0) or 3.0)
        started = time.monotonic()
        idx = 0
        while not self._stop.is_set():
            elapsed = time.monotonic() - started
            dropped = drop_every > 0 and (elapsed % drop_every) < drop_duration
            idx += 1
            self.on_state({
                "conn_ok": not dropped,
                "data_delay": False,
                "error_code": "",
                "rig_name": f"MOCK Rig {(idx - 1) // 5 + 1}",
                "perf_name": "Guthrie amps",
                "perf": (idx - 1) // 5 + 1,
                "slot": ((idx - 1) % 5) + 1,
                "amp_name": "MARK V",
                "cabinet_name": "MESA 212",
                "knobs": {
                    "gain": 0.62, "bass": 0.45, "middle": 0.52,
                    "treble": 0.58, "presence": 0.40, "volume": 0.70,
                },
                "stomps": {
                    "delay": idx % 2 == 0,
                    "reverb": idx % 3 != 0,
                    "amp": True,
                    "mod": idx % 4 == 0,
                },
                "stomp_names": {
                    "a": "Kemper Drive", "b": "Boost", "c": "Graphic EQ", "d": "Vintage Chorus",
                    "x": "Wah Wah", "mod": "Mod · Chorus", "delay": "Single Delay", "reverb": "Hall Reverb",
                },
                "morph": (idx * 11) % 128,
                "tuner_active": (idx % 9) == 0,
                "tuner_note": "A4",
                "tuner_cents": ((idx * 7) % 21) - 10,
                "tuner_cents_valid": True,
                "tuner_cents_source": "mock",
                "tuner_strobe_phase": (idx * 500) % 16384,
                "tuner_strobe_segments": (idx % 3, idx % 5, idx % 7),
                # 拍灯：mock 每秒翻转一次，本机就能看清位置与尺寸（真硬件是 FAST 块脉冲）
                "tap_beat": idx % 2 == 0,
                "tap_ts": time.monotonic(),
                "tempo_bpm": 120,
            })
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
