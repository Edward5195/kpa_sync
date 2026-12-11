"""探测踏板 LED 能否被外部 CC 驱动（做 Looper 灯之前先跑这个）。

用法（**先停服务**，否则 kpa-sync 自己也在发灯，观察会混）：
    sudo systemctl stop kpa-sync
    .venv/bin/python probe_led.py                # 默认测 81 / 82（Looper 两键）
    .venv/bin/python probe_led.py --cc 81        # 只测一个键
    .venv/bin/python probe_led.py --no-input     # 不等回车，连续跑完
    sudo systemctl start kpa-sync

要看清三件事：

1. **发 CC=127 时对应键的灯是否亮、发 0 时是否灭** —— 效果块那一组（17~29）已经验证
   可以，但 81/82 是另一组键，固件里未必给它们留了灯控入口；
2. **连发 127/0 能不能做出闪烁** —— 若灯只在"按下"那一瞬亮、随即被固件清掉，闪烁就做不出来；
3. **发 CC81 时 KPA 有没有真的开始录音** —— 踏板若把收到的 CC 转发给 KPA（thru），
   "用同一路 CC 点灯"就会顺带触发功能。有声音就是 thru，这条方案得改。

本脚本按 config.yaml 的 `midi.device_name_keyword` 找端口、`midi.channel` 定通道，
与主程序完全一致；两块板端口同名，会一起发。
"""
from __future__ import annotations

import argparse
import os
import time

try:
    import mido
except Exception as exc:      # pragma: no cover - 仅现场脚本
    raise SystemExit(f"mido 未安装: {exc}")

try:
    import yaml
except Exception as exc:      # pragma: no cover
    raise SystemExit(f"yaml 未安装: {exc}")


def load_cfg() -> dict:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")
    try:
        with open(path, encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except Exception as exc:
        print(f"!! 读 config.yaml 失败: {exc}，回退默认值")
        return {}


def open_ports(keyword: str) -> list[tuple[str, object]]:
    names = list(mido.get_output_names())
    print("可用 MIDI 输出端口：")
    for i, name in enumerate(names):
        print(f"  [{i}] {name}")
    targets = [n for n in names if keyword and keyword.lower() in n.lower()]
    if not targets:
        print(f"!! 没有名字含 '{keyword}' 的端口（检查 USB 线，或改 config 的 device_name_keyword）")
        return []
    ports: list[tuple[str, object]] = []
    for name in targets:
        try:
            ports.append((name, mido.open_output(name)))
            print(f"  -> 已打开：{name}")
        except Exception as exc:
            print(f"  !! 打开失败 {name}: {exc}")
    return ports


def send_all(ports: list[tuple[str, object]], channel: int, cc: int, value: int) -> None:
    for _, port in ports:
        port.send(mido.Message("control_change", channel=channel, control=cc, value=value))


def main() -> int:
    ap = argparse.ArgumentParser(description="探测踏板 LED 是否能被外部 CC 驱动")
    ap.add_argument("--cc", default="81,82", help="要测的 CC，逗号分隔（默认 81,82 = Looper Start/Stop）")
    ap.add_argument("--hold", type=float, default=2.0, help="CC=127 保持秒数（默认 2.0）")
    ap.add_argument("--blink", type=int, default=6, help="闪烁次数（默认 6，0 = 跳过）")
    ap.add_argument("--no-input", action="store_true", help="不等待回车，连续跑完")
    args = ap.parse_args()

    cfg = load_cfg()
    midi_cfg = cfg.get("midi") or {}
    keyword = str(midi_cfg.get("device_name_keyword", "") or "")
    channel = max(1, min(16, int(midi_cfg.get("channel", 10) or 10))) - 1
    ccs = [int(tok) for tok in args.cc.replace(" ", "").split(",") if tok]

    ports = open_ports(keyword)
    if not ports:
        return 1

    print("=" * 70)
    print(f"端口 {len(ports)} 路 / MIDI Channel {channel + 1} / 测试 CC {ccs}")
    print("请盯着踏板：每个 CC 先亮 2 秒（127）、再灭 1 秒（0），然后闪 6 次。")
    print("同型号两块板端口同名，两边会一起收到 —— 只看你要测的那块即可。")
    print("！注意听：发 CC81 时若 KPA 开始录音，说明踏板把 CC 转发给了 KPA（thru），")
    print("  这条「用同一路 CC 点灯」的路子就不能用，得换方案。")
    print("=" * 70)

    for cc in ccs:
        print(f"\n--- CC {cc} ---")
        if not args.no_input:
            input("按回车开始 ...")

        send_all(ports, channel, cc, 127)
        print(f"  已发 CC{cc}=127，保持 {args.hold:.0f} 秒 —— 灯亮了吗？")
        time.sleep(args.hold)

        send_all(ports, channel, cc, 0)
        print(f"  已发 CC{cc}=0 —— 灯灭了吗？")
        time.sleep(1.0)

        if args.blink > 0:
            print(f"  开始闪烁 {args.blink} 次（每半周期 0.25 秒）—— 看得出闪吗？")
            for _ in range(args.blink):
                send_all(ports, channel, cc, 127)
                time.sleep(0.25)
                send_all(ports, channel, cc, 0)
                time.sleep(0.25)
            print("  闪烁结束。")

        send_all(ports, channel, cc, 0)

    for _, port in ports:
        try:
            port.close()
        except Exception:
            pass

    print("\n完成。请回答三件事：① 127 时亮不亮 ② 0 时灭不灭 ③ 闪烁看得出来吗；")
    print("另外确认：测 81 的时候 KPA 有没有真的开始录音。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
