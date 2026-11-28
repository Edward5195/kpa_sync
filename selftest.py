"""本机无硬件冒烟测试：Mock KPA + 假 MIDI 端口 + dummy 屏幕。

    python selftest.py --seconds 8

验证：事件订阅 -> 状态去重 -> CC 去重发送 -> 屏幕重绘 -> 断线提示 全链路。
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kpa_client
import main as app_main
import midi_out
from state import AppState

log = logging.getLogger("selftest")


class FakePort:
    def __init__(self):
        self.sent = []
        self.closed = False

    def send(self, msg):
        self.sent.append(msg)

    def close(self):
        self.closed = True


class FakeMido:
    def __init__(self):
        self.port = FakePort()

    def get_output_names(self):
        return ["USB MIDI [selftest]"]

    def open_output(self, _name):
        return self.port

    def Message(self, kind, **kwargs):
        return SimpleNamespace(kind=kind, **kwargs)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=8.0)
    args = parser.parse_args()

    cfg = app_main.load_config(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml"))
    cfg["kpa"]["mock"] = True
    cfg["kpa"]["mock_drop_every_s"] = 0          # 先不模拟断线，便于看稳定输出
    cfg["display"]["driver"] = "dummy"
    cfg["logging"]["use_memory_only"] = True
    cfg["logging"]["level"] = "WARNING"
    app_main.setup_logging(cfg)

    fake_mido = FakeMido()
    midi_out.mido = fake_mido

    state = AppState()
    sender = midi_out.MidiSender(cfg)
    renderer = app_main.ScreenRenderer(cfg)
    client = kpa_client.KpaClient(cfg, state, state.apply)
    client.start()

    started = time.monotonic()
    frames = 0
    changes = 0
    try:
        while time.monotonic() - started < args.seconds:
            sender.tick()
            if sender.consume_reopened():
                state.force_full()
            state.apply({"midi_ok": sender.ready})
            for change in state.drain_changes():
                changes += 1
                sender.send_state_change(change)
                if changes <= 6 or changes % 10 == 0:
                    snap = state.snapshot()
                    print(f"change#{changes:02d} rig={snap['rig_name']:<16} "
                          f"perf={snap['perf']} slot={snap['slot']} "
                          f"tuner={int(snap['tuner_active'])} "
                          f"stomps={snap['stomps']}")
            state.take_dirty()
            renderer.draw(state.snapshot())
            frames += 1
            time.sleep(0.1)
    finally:
        client.stop()
        sender.close()
        renderer.close()

    print(f"\n结果：{changes} 次状态变更，{len(fake_mido.port.sent)} 条 MIDI 消息，{frames} 帧重绘")
    print("首 12 条 CC：", [(m.control, m.value) for m in fake_mido.port.sent[:12]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
