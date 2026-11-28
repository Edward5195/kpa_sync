"""探测 G-System 踏板 LED 是否响应外部 MIDI CC。

用法（先停服务，避免它同时发 CC 干扰观察）：
    sudo systemctl stop kpa-sync
    .venv/bin/python probe_led.py

脚本会枚举真实端口名（模糊匹配），逐个发送测试 CC，
请盯着 G-System 对应踏板 LED，回答每一行提示的问题。
"""
from __future__ import annotations

import os
import time

try:
    import mido
except Exception as exc:
    raise SystemExit(f"mido 未安装: {exc}")


def midi_channel() -> int:
    """读取 config.yaml 的 midi.channel，转成 mido 的 0-based；失败回退 10。"""
    try:
        import yaml
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")
        with open(path, "r", encoding="utf-8") as f:
            ch = int(yaml.safe_load(f)["midi"]["channel"])
        if 1 <= ch <= 16:
            return ch - 1
    except Exception as exc:
        print(f"!! 读取 config.yaml midi.channel 失败: {exc}，回退通道 10")
    return 9

# 要测试的 CC（与 config.yaml 的 cc_mapping 对齐）
TESTS = [
    (27, "DELAY (Switch 9)"),
    (29, "REVERB (Switch 10)"),
    (17, "COMP (Switch 2)"),
]

KEYWORD = "usb midi"   # 与 config.yaml 的 device_name_keyword 一致（小写比较）
HOLD_S = 3.0           # 每个 CC=127 保持的秒数，足够观察 LED


def pick_port():
    names = mido.get_output_names()
    print("可用 MIDI 输出端口:")
    for i, n in enumerate(names):
        print(f"  [{i}] {n}")
    if not names:
        print("!! 没有 MIDI 输出端口，检查 USB-MIDI 线是否插好")
        return None, None
    target = None
    for n in names:
        if not KEYWORD or KEYWORD in n.lower():
            target = n
            break
    if target is None:
        target = names[0]
        print(f"!! 没有匹配 '{KEYWORD}' 的端口，退化使用第一个: {target}")
    print(f"使用端口: {target}\n")
    try:
        return target, mido.open_output(target)
    except Exception as exc:
        print(f"!! 打开端口失败: {exc}")
        return target, None


def main():
    _, port = pick_port()
    if port is None:
        return
    ch = midi_channel()
    print("=" * 60)
    print(f"注意：下面每一行会在 MIDI Channel {ch + 1} 发送 CC=127 保持 %.0f 秒，再发 CC=0。" % HOLD_S)
    print("请盯着对应踏板的 LED：发送 127 时是否亮、发送 0 时是否灭。")
    print("（踩一下踏板能让它本地亮，是正常现象；关键看「脚本发 CC」时它是否跟着变化。）")
    print("=" * 60)
    for cc, label in TESTS:
        print(f"\n--- CC {cc} -> {label} ---")
        input("按回车开始发送 ...")
        port.send(mido.Message("control_change", channel=ch, control=cc, value=127))
        print(f"  已发 CC{cc}=127，等待 {HOLD_S:.0f} 秒 —— LED 亮了吗？")
        time.sleep(HOLD_S)
        port.send(mido.Message("control_change", channel=ch, control=cc, value=0))
        print(f"  已发 CC{cc}=0 —— LED 灭了吗？")
        time.sleep(1.0)
    port.close()
    print("\n完成。把每个 CC 的 LED 表现（跟/不跟）告诉我。")


if __name__ == "__main__":
    main()
