"""KPA + G-System 状态同步控制器主程序。"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time

import yaml
from logging.handlers import RotatingFileHandler

from kpa_client import KpaClient
from looper_state import LooperState
from midi_in import MidiBridge
from midi_out import MidiSender, NullSender, flatten_cc_mapping
from renderer import ScreenRenderer
from state import AppState

log = logging.getLogger("kpa_sync")


class ConfigError(ValueError):
    """启动时配置校验失败。"""


# ----------------------------------------------------------------------
def load_config(path: str = "config.yaml") -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    if not isinstance(cfg, dict):
        raise ConfigError(f"配置文件不是有效的 YAML 映射: {path}")
    return cfg


# ----------------------------------------------------------------------
def validate_config(cfg: dict) -> None:
    """启动时拒绝非法配置，尤其是 CC 号与 MIDI 通道。"""
    errors: list[str] = []

    def section(name: str) -> dict:
        value = cfg.get(name)
        if not isinstance(value, dict):
            errors.append(f"缺少配置段: {name}")
            return {}
        return value

    kpa = section("kpa")
    midi = section("midi")
    display = section("display")
    cc = section("cc_mapping")
    logging_cfg = section("logging")

    if not str(kpa.get("host", "")).strip():
        errors.append("kpa.host 不能为空")
    try:
        port = int(kpa.get("port", 0))
        if not 1 <= port <= 65535:
            errors.append(f"kpa.port 非法: {port}")
    except (TypeError, ValueError):
        errors.append("kpa.port 必须是整数")

    # Performance 名称地址：允许 0x10000 这种十六进制写法，也允许 0（关闭）
    try:
        raw_addr = kpa.get("perf_name_address", 0x10000)
        addr = int(raw_addr, 0) if isinstance(raw_addr, str) else int(raw_addr)
        if addr < 0 or addr > 0x7FFFFFFF:
            errors.append(f"kpa.perf_name_address 越界: {raw_addr}")
    except (TypeError, ValueError):
        errors.append("kpa.perf_name_address 必须是整数（可写 0x10000）")

    try:
        if float(kpa.get("tuner_in_tune_cents", 5.0)) <= 0:
            errors.append("kpa.tuner_in_tune_cents 必须大于 0")
    except (TypeError, ValueError):
        errors.append("kpa.tuner_in_tune_cents 必须是数字")

    try:
        channel = int(midi.get("channel", 0))
        if not 1 <= channel <= 16:
            errors.append(f"midi.channel 必须在 1~16: {channel}")
    except (TypeError, ValueError):
        errors.append("midi.channel 必须是整数")

    # MIDI 输入桥接为可选段：不写也能启动（方便回退到旧的直连接法）。
    midi_in = cfg.get("midi_in") or {}
    if midi_in:
        try:
            in_channel = int(midi_in.get("channel", 0) or 0)
            if in_channel and not 1 <= in_channel <= 16:
                errors.append(f"midi_in.channel 必须是 0（不过滤）或 1~16: {in_channel}")
        except (TypeError, ValueError):
            errors.append("midi_in.channel 必须是整数")
        mode = str(midi_in.get("updown_mode", "bank")).lower()
        if mode not in ("rig", "bank"):
            errors.append(f"midi_in.updown_mode 只能是 rig / bank: {mode}")
        try:
            kpa_channel = int(midi_in.get("kpa_channel", 1) or 0)
            if kpa_channel and not 1 <= kpa_channel <= 16:
                errors.append(f"midi_in.kpa_channel 必须是 0（不改写）或 1~16: {kpa_channel}")
        except (TypeError, ValueError):
            errors.append("midi_in.kpa_channel 必须是整数")
        # v1.4.2 起效果块按 CC 值下发（G-System 踏板是 Toggle 模式），不再需要翻转开关。
        if "fx_mode" in midi_in:
            print("警告：midi_in.fx_mode 已废弃（v1.4.2 起固定按 CC 值下发），可删除该行",
                  file=sys.stderr)

    try:
        flat = flatten_cc_mapping(cc)
    except (TypeError, ValueError) as exc:
        errors.append(f"cc_mapping 格式错误（应为 {{语义: {{cc: 数字}}}}）: {exc}")
        flat = {}
    if not flat:
        errors.append("cc_mapping 至少要配置 slot / tuner 等映射")
    seen: dict[int, str] = {}
    for name, value in flat.items():
        if not isinstance(value, int) or not 0 <= value <= 127:
            errors.append(f"cc_mapping.{name}.cc 必须在 0~127: {value}")
            continue
        if value in seen:
            errors.append(f"cc_mapping.{name} 与 {seen[value]} 使用了同一个 CC: {value}")
        seen[value] = name
    for required in ("slot", "tuner"):
        if required not in flat:
            errors.append(f"cc_mapping 缺少必需项: {required}")

    stomp_slots = kpa.get("stomp_slots") or {}
    for semantic in stomp_slots:
        if semantic not in flat:
            errors.append(f"kpa.stomp_slots 中的 {semantic} 没有对应的 cc_mapping")

    for key in ("width", "height"):
        try:
            if int(display.get(key, 0)) <= 0:
                errors.append(f"display.{key} 必须为正整数")
        except (TypeError, ValueError):
            errors.append(f"display.{key} 必须是整数")
    try:
        if float(display.get("redraw_hz", 0)) <= 0:
            errors.append("display.redraw_hz 必须大于 0")
    except (TypeError, ValueError):
        errors.append("display.redraw_hz 必须是数字")

    if not logging_cfg.get("file") and not logging_cfg.get("use_memory_only"):
        errors.append("logging.file 不能为空（除非 use_memory_only=true）")

    if errors:
        raise ConfigError("配置校验失败：\n  - " + "\n  - ".join(errors))


# ----------------------------------------------------------------------
# ----------------------------------------------------------------------
class SafeRotatingFileHandler(RotatingFileHandler):
    """轮转失败时退化为原地截断，绝不让每条日志都抛一次 Logging error。

    为什么需要：RotatingFileHandler 的轮转靠 rename，需要**日志目录**的写权限。
    树莓派上 /var/log 归 root 且 0755，服务用户（admin）即使拥有 kpa_sync.log
    也改不了名，于是日志一满 1MB，此后每条 WARNING 都会在 journal 里刷一段
    "--- Logging error --- ... PermissionError: ... kpa_sync.log -> kpa_sync.log.1"。
    根本解法是把日志放到服务用户可写的目录（setup.sh 建 /var/log/kpa_sync/），
    这里是第二道保险：万一目录权限又被改回去，也只丢历史、不丢当前、不刷屏。
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._rollover_warned = False

    def shouldRollover(self, record) -> bool:
        if self.stream is None:
            return False
        return super().shouldRollover(record)

    def emit(self, record) -> None:
        # 文件彻底不可用时（连截断都失败）直接丢弃文件这一路，
        # 仍由 stderr handler 输出到 journal，避免异常刷屏。
        if self.stream is None and self._rollover_warned:
            return
        super().emit(record)

    def doRollover(self) -> None:
        try:
            super().doRollover()
            return
        except OSError as exc:
            if not self._rollover_warned:
                self._rollover_warned = True
                print(f"日志轮转失败（{exc}），改为原地截断继续写；"
                      f"建议确认 logging.file 所在目录对服务用户可写",
                      file=sys.stderr)
        except Exception:       # 极端情况（编码/句柄）也不该把日志系统带崩
            if not self._rollover_warned:
                self._rollover_warned = True
                print("日志轮转异常，改为原地截断继续写", file=sys.stderr)
        try:
            self.stream = open(self.baseFilename, "w", encoding=self.encoding)
        except OSError as exc:
            print(f"日志文件无法重开（{exc}），此后仅输出到 journal", file=sys.stderr)
            self.stream = None


def setup_logging(cfg: dict) -> None:
    log_cfg = cfg["logging"]
    handlers: list[logging.Handler] = []

    if not log_cfg.get("use_memory_only", False):
        path = str(log_cfg.get("file", "/var/log/kpa_sync/kpa-sync.log"))
        folder = os.path.dirname(path) or "."
        try:
            os.makedirs(folder, exist_ok=True)
            # 提前判目录可写：open 追加只需要文件权限，轮转却需要目录权限，
            # 只测 open 会漏掉"能写不能转"这种最常见的现场情况。
            if not os.access(folder, os.W_OK):
                raise PermissionError(f"{folder} 对当前用户不可写（轮转需要在目录内改名）")
            handlers.append(SafeRotatingFileHandler(
                path,
                maxBytes=int(log_cfg.get("max_bytes", 1048576)),
                backupCount=int(log_cfg.get("backup_count", 3)),
                encoding="utf-8",
            ))
        except Exception as exc:
            print(f"日志文件不可用（{path}），仅输出到 journal/stderr: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)

    handlers.append(logging.StreamHandler(sys.stderr))
    level = getattr(logging, str(log_cfg.get("level", "WARNING")).upper(), logging.WARNING)
    logging.basicConfig(
        level=level,
        handlers=handlers,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


# ----------------------------------------------------------------------
def read_temp_c() -> float | None:
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r", encoding="ascii") as f:
            return int(f.read().strip()) / 1000.0
    except Exception:
        return None


# ----------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    config_path = args[0] if args else os.environ.get("KPA_SYNC_CONFIG", "config.yaml")

    try:
        cfg = load_config(config_path)
        validate_config(cfg)
    except (OSError, yaml.YAMLError, ConfigError) as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2

    setup_logging(cfg)
    try:
        import libkp
        libkp_version = getattr(libkp, "__version__", "unknown")
    except Exception:
        libkp_version = "未安装"
    # 启动横幅里带上 performance 名称的读取地址：现场一眼能看出这版是否开着该功能。
    raw_addr = cfg["kpa"].get("perf_name_address", 0x10000)
    try:
        perf_addr = int(raw_addr, 0) if isinstance(raw_addr, str) else int(raw_addr)
    except (TypeError, ValueError):
        perf_addr = 0x10000
    perf_flag = (f"0x{perf_addr:05X}" if cfg["kpa"].get("perf_name_enabled", True) else "off")
    log.warning("kpa-sync 启动：config=%s libkp=%s mock=%s perf_name=%s",
                config_path, libkp_version, bool(cfg["kpa"].get("mock")), perf_flag)

    state = AppState()
    # midi.enabled=false 时用空实现：桥接模式下 Pi 的 MIDI OUT 与 G-System 的
    # OUT 在同一根线上，继续回发 CC50~54 有形成环路的真实风险，而 LED 同步
    # 早已实测无效，这条输出没有收益。
    if bool(cfg["midi"].get("enabled", True)):
        midi = MidiSender(cfg)
    else:
        midi = NullSender()
        log.warning("MIDI 输出已关闭（midi.enabled=false），不再向 G-System 回发 CC")
    screen = ScreenRenderer(cfg)
    kpa = KpaClient(cfg, state, state.apply)
    # Looper 没有状态回读（见 looper_state 模块头），灯只能靠 Pi 自己推演。
    looper = LooperState(triple_window_s=float(
        (cfg.get("midi_in") or {}).get("looper_triple_window_s", 1.0) or 1.0))

    def _route(kind: str, arg=None) -> bool:
        """桥接线程的动作入口：looper 事件在本地消化，其余照旧交给 KPA。"""
        if kind == "looper":
            new_state = looper.on_event(str(arg))
            midi.set_looper(new_state)     # 只赋值，真正发灯在主循环 tick 里
            log.info("Looper 状态：%s（%s）", new_state, arg)
            return True
        return kpa.submit(kind, arg)

    bridge = MidiBridge(cfg, _route)

    running = {"v": True}

    def _stop(signum, frame):
        log.warning("收到信号 %s，准备退出", signum)
        running["v"] = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    kpa.start()
    bridge.start()
    last_draw = 0.0
    redraw_interval = 1.0 / max(float(cfg["display"].get("redraw_hz", 2)), 1.0)
    last_temp = 0.0
    midi_cfg = cfg["midi"]
    log_fps = bool(cfg["display"].get("log_fps", False))
    fps_count = 0
    fps_start = time.monotonic()

    try:
        while running["v"]:
            # 1) MIDI 端口状态：插回后自动重开，并要求全量补发
            midi.tick()
            if midi.consume_reopened():
                state.force_full()
            # 桥接模式下屏幕上"MIDI 就绪"指的是输入（脚踩能否控制 KPA），
            # 而不是早已关闭的输出。
            midi_ok = bridge.ready if bridge.enabled else midi.ready
            state.apply({"midi_ok": midi_ok})

            # 2) 消费状态变更 -> 发 MIDI（内部按 CC 去重）
            for change in state.drain_changes():
                midi.send_state_change(change)
                if "perf" in change and midi_cfg.get("send_program_change"):
                    midi.send_program_change(int(change["perf"] or 0))

            # 2b) 踏板动过（按下/松开）-> 让 LED 端稍后全量重钉一次。
            #     踏板固件在"抬起"时清灯，靠这条把灯补回来；也覆盖"踩的是当前 slot、
            #     状态根本没变化"的情况（那种情况 2) 不会发任何 CC）。
            if bridge.enabled and bridge.consume_input_seq():
                midi.note_pedal_input()

            # 3) 状态变化或心跳触发重绘
            now = time.monotonic()
            if state.take_dirty() or (now - last_draw) >= redraw_interval:
                screen.draw(state.snapshot())
                last_draw = now
                if log_fps:
                    fps_count += 1

            # 4) 温度采样（低频，不给 SD 卡和 CPU 添负担）
            if now - last_temp >= 5.0:
                temp = read_temp_c()
                if temp is not None:
                    state.apply({"temp_c": temp})
                last_temp = now

            if log_fps and (now - fps_start) >= 5.0:
                log.warning("实际重绘 %.1f fps", fps_count / (now - fps_start))
                fps_count = 0
                fps_start = now

            screen.pump()
            time.sleep(0.02)
    finally:
        kpa.stop()
        bridge.stop()
        midi.close()
        screen.close()
        log.warning("kpa-sync 已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
