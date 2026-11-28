"""监听 G-System 发来的 MIDI 消息，抓出"哪个踏板发什么 CC/PC"。

背景：计划让 Pi 站在 G-System 与 KPA 之间（或旁听）——G-System 的 MIDI OUT
接到 Pi 的 USB-MIDI IN，Pi 把踩踏翻译成网络命令发给 KPA（libkp Navigator +
send_raw），不再让 MIDI 线直连 KPA。

动手写映射前必须先知道 G-System 到底发什么。本脚本只读不写：
    1) 列出所有 MIDI 输入端口，按 device_name_keyword 模糊匹配；
    2) 实时打印每条消息（时间、通道、类型、CC 号、值）；
    3) Ctrl+C 退出时打印汇总表并落盘 probe_midi_in_<时间戳>.log。

用法（先停服务，避免两边抢同一个 USB-MIDI 端口）：
    sudo systemctl stop kpa-sync
    cd /home/admin/kpa_sync
    .venv/bin/python probe_midi_in.py

操作步骤：每一路开关/踏板踩 **4 下**（间隔约 1 秒），动作之间停顿 2 秒。
只踩 1 下看不出模式——Toggle 踏板（踩一下 127、再踩一下 0，一条消息=一次踩踏）
和 press+release 型（127 紧跟 0，一对消息=一次踩踏）在"只收到一条"时长得一样，
4 下才看得出节奏。想更准确可在踩之前喊一句"现在踩 slot 1"，汇总表里就能对上号。
"""
from __future__ import annotations

import os
import sys
import time

try:
    import mido
except Exception as exc:
    raise SystemExit(f"mido 未安装: {exc}")

DEFAULT_KEYWORD = "usb midi"     # 与 config.yaml 的 device_name_keyword 一致
HOLD_S = 0.0                     # 0 = 不做节流，原样打印


def load_keyword() -> str:
    """读 config.yaml 的 midi.device_name_keyword，失败回退内置值。"""
    try:
        import yaml
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")
        with open(path, "r", encoding="utf-8") as f:
            kw = str(yaml.safe_load(f)["midi"].get("device_name_keyword", "") or "")
        return kw.strip().lower() or DEFAULT_KEYWORD
    except Exception as exc:
        print(f"!! 读取 config.yaml 失败: {exc}，使用默认关键字 {DEFAULT_KEYWORD!r}")
        return DEFAULT_KEYWORD


def pick_port(keyword: str):
    try:
        names = mido.get_input_names()
    except Exception as exc:
        # 本机缺 python-rtmidi / ALSA 时的友好提示，别甩一屏 traceback。
        raise SystemExit(
            f"!! 无法枚举 MIDI 输入端口: {type(exc).__name__}: {exc}\n"
            "   Pi 上请确认已安装: .venv/bin/pip install python-rtmidi"
        )
    print("可用 MIDI 输入端口:")
    for i, name in enumerate(names):
        print(f"  [{i}] {name}")
    if not names:
        raise SystemExit(
            "!! 没有任何 MIDI 输入端口。检查：USB-MIDI 线是否插好、"
            "G-System 的 MIDI OUT 是否接到这根线的 IN 头、"
            "以及 mido 后端是否可用（python -c \"import mido; print(mido.get_input_names())\"）。"
        )

    for name in names:
        if keyword in name.lower():
            print(f"\n自动选中: {name}")
            return name

    # 模糊匹配失败时让用户手工选，避免在错误的端口上白等。
    raw = input(f"\n未匹配到关键字 {keyword!r}，请输入端口编号（回车跳过自动搜索）: ").strip()
    if raw.isdigit() and int(raw) < len(names):
        return names[int(raw)]
    raise SystemExit("!! 未选择端口。可用 mido 的输入端口名改 config.yaml 的 device_name_keyword。")


def describe(msg) -> tuple[str, str]:
    """返回 (短标签, 归类键)。归类键用于汇总表去重。"""
    if msg.type == "control_change":
        return f"CC  ch{msg.channel + 1:<2} cc={msg.control:<3} value={msg.value:<3}", \
               f"CC{msg.control}"
    if msg.type == "program_change":
        return f"PC  ch{msg.channel + 1:<2} program={msg.program}", "PC"
    # 弯音、时钟、aftertouch 等一律原样打印，汇总时按类型合并。
    return f"{msg.type.upper():<4} {msg}", msg.type


def main() -> int:
    keyword = load_keyword()
    port_name = pick_port(keyword)
    log_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        f"probe_midi_in_{time.strftime('%Y-%m-%d_%H%M%S')}.log",
    )
    print(f"\n开始监听（Ctrl+C 结束）。日志将写入 {os.path.basename(log_path)}\n")

    # 统计：归类键 -> {通道集合, 值集合, 次数}
    stats: dict[str, dict] = {}
    started = time.time()
    lines: list[str] = []

    try:
        with mido.open_input(port_name) as port, open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"# probe_midi_in  {port_name}  {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            while True:
                for msg in port.iter_pending():
                    now = time.time() - started
                    text, key = describe(msg)
                    ch = getattr(msg, "channel", -1)
                    value = getattr(msg, "value", getattr(msg, "program", None))
                    line = f"{now:8.3f}s  {text}"
                    print(line)
                    lines.append(line)
                    fh.write(line + "\n")
                    fh.flush()

                    entry = stats.setdefault(
                        key, {"ch": set(), "values": set(), "count": 0, "seq": []})
                    entry["ch"].add(ch + 1 if isinstance(ch, int) and ch >= 0 else 0)
                    if value is not None:
                        entry["values"].add(int(value))
                        entry["seq"].append(int(value))
                        entry["seq"] = entry["seq"][-8:]      # 只留最近 8 条，够看模式
                    entry["count"] += 1
                time.sleep(0.01)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"\n!! 读取失败: {type(exc).__name__}: {exc}")
        return 1

    print_summary(stats, log_path)
    return 0


def print_summary(stats: dict, log_path: str) -> None:
    print("\n" + "=" * 62)
    print("SUMMARY（把这张表发回来，我据此生成映射配置）")
    print("=" * 62)
    if not stats:
        print("  没有收到任何消息。检查 MIDI 线方向：G-System 的 OUT -> USB-MIDI 线的 IN 头。")
        return
    print(f"  {'归类':<8}{'通道':<10}{'次数':<8}{'值序列(最近8条)':<24}取值集合")
    for key in sorted(stats, key=lambda k: (k.startswith("PC"), k)):
        entry = stats[key]
        ch_text = ",".join(str(c) for c in sorted(entry["ch"])) or "-"
        vals = sorted(entry["values"])
        val_text = _compact(vals)
        seq_text = ",".join(str(v) for v in entry.get("seq", [])) or "-"
        print(f"  {key:<8}{ch_text:<10}{entry['count']:<8}{seq_text:<24}{val_text}")
    print(f"\n  逐条时间线见: {os.path.basename(log_path)}")
    print("  判读「值序列」：\n"
          "    * 每个 CC 4 条 = 0,127,0,127 且相邻间隔 >0.5s  -> Toggle 踏板，一条消息就是一次踩踏，\n"
          "      值即目标状态（127 开 / 0 关），按值下发即可，不要翻转；\n"
          "    * 127 紧跟 0（间隔 <0.3s）成对出现            -> press+release 型，只认 127 那条；\n"
          "    * CC48~54 与 Program Change 是 libkp 强制走 Navigator 的切音色控制，必须翻译成\n"
          "      step_bank / select_slot / navigate_to，不能原样透传（会抛 RigLoadRequiresNavigatorError）。")


def _compact(values: list[int]) -> str:
    """把取值集合压成 '0,127' 或 '0~127'，避免一行刷几十个数字。"""
    if not values:
        return "-"
    if len(values) <= 8:
        return ",".join(str(v) for v in values)
    return f"{values[0]}~{values[-1]}（共 {len(values)} 个）"


if __name__ == "__main__":
    sys.exit(main())
