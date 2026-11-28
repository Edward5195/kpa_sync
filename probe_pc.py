"""探测 G-System 是否响应外部 Program Change 切预设、踏板 LED 是否跟随。

背景：实测 G-System 踏板 LED 不响应外部 CC，但手册明确支持 Program Change In。
本脚本逐个发送 PC program 0~4，请观察 G-System 是否切到对应预设、踏板 LED 是否变化。

用法（先停服务，避免它同时发 CC/PC 干扰观察）：
    sudo systemctl stop kpa-sync
    cd /home/admin/kpa_sync
    .venv/bin/python probe_pc.py

注意：G-System 的 "Program Change Out" 必须设为 Off，否则切预设时它会往外发 PC，
      若接回 KPA 会形成环路。本脚本只从 Pi 单向发 PC 给 G-System。
"""
from __future__ import annotations

import os
import time

try:
    import mido
except Exception as exc:
    raise SystemExit(f"mido 未安装: {exc}")

KEYWORD = "usb midi"   # 与 config.yaml 的 device_name_keyword 一致（小写比较）
PROGRAMS = [0, 1, 2, 3, 4]   # 对应 KPA slot 1~5（program = slot-1）
HOLD_S = 5.0                 # 每个 PC 后停留秒数，足够观察预设切换与 LED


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


def pick_port():
    names = mido.get_output_names()
    print("可用 MIDI 输出端口:")
    for i, n in enumerate(names):
        print(f"  [{i}] {n}")
    if not names:
        print("!! 没有 MIDI 输出端口，检查 USB-MIDI 是否插好")
        return None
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
        return mido.open_output(target)
    except Exception as exc:
        print(f"!! 打开端口失败: {exc}")
        return None


def main():
    port = pick_port()
    if port is None:
        return
    ch = midi_channel()
    print("=" * 60)
    print(f"逐个发送 Program Change（MIDI Channel {ch + 1}），请观察 G-System：")
    print("  1) 是否切到对应预设（屏幕/当前 preset 编号变化）")
    print("  2) 踏板 LED 是否按预设里的效果状态亮/灭")
    print("关键：G-System 的 Program Change Out 必须设为 Off，避免环路。")
    print("=" * 60)
    for program in PROGRAMS:
        print(f"\n--- PC program {program}（对应 slot {program + 1}）---")
        input("按回车发送 ...")
        port.send(mido.Message("program_change", channel=ch, program=program))
        print(f"  已发 PC {program}，等待 {HOLD_S:.0f} 秒 —— 预设切了吗？LED 变了吗？")
        time.sleep(HOLD_S)
    port.close()
    print("\n完成。把每个 program 的观察结果（切没切预设 / LED 跟不跟）告诉我。")


if __name__ == "__main__":
    main()
