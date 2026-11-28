"""探测 KPA 调音表音分（deviance）数据源与量程（现场诊断，不参与正常运行）。

用法（Pi 上，先停 kpa-sync）：
    cd /home/admin/kpa_sync
    .venv/bin/python probe_deviance.py

脚本跑约 20 秒，只做一个阶段：踩 KPA 的 TUNER 键进入调音表，持续弹琴。
打印每个 TunerDeviance 事件的 value，以及快照 tuner.deviance 的变化。
结束后打印 value 的 min/max/分布，用于校准音分满量程。
把整段输出复制发回即可。Ctrl+C 退出。
"""
from __future__ import annotations

import asyncio
import sys
import time

try:
    import yaml
except Exception:
    yaml = None

try:
    from libkp import DeviceModel, ConnectOptions, ControlPolicy, SyncStrategy
    from libkp.state import TunerDeviance, TunerNote
except Exception as exc:
    print("libkp import failed:", exc)
    sys.exit(1)

DURATION = 20.0


def load_cfg():
    if yaml is None:
        return {"host": "192.168.10.10", "port": 5727}
    try:
        with open("config.yaml", encoding="utf-8") as f:
            k = (yaml.safe_load(f) or {}).get("kpa") or {}
        return {"host": k.get("host", "192.168.10.10"), "port": int(k.get("port", 5727))}
    except Exception:
        return {"host": "192.168.10.10", "port": 5727}


def out(*args):
    print(*args, flush=True)


async def main():
    cfg = load_cfg()
    host, port = cfg["host"], cfg["port"]
    out(f"connecting {host}:{port} ...")
    options = ConnectOptions(port=port, control=ControlPolicy.BEST_EFFORT,
                             sync=SyncStrategy.STREAM_BURST)
    model = await asyncio.wait_for(
        DeviceModel.connect(host, port, options=options), timeout=6.0)
    out(f"connected. Now PRESS KPA TUNER button and PLAY for {int(DURATION)}s.")
    out("Watch: deviance events and snapshot values. Ctrl+C to quit.")
    out("=" * 80)

    events = model.events()
    dev_values = []
    note_values = []
    snap_devs = []
    start = time.monotonic()
    last_hint = 0.0
    last_snap = 0.0

    try:
        while time.monotonic() - start < DURATION:
            now = time.monotonic()
            remain = int(DURATION - (now - start))

            if now - last_hint >= 4.0:
                out(f"--- {remain}s left | press TUNER and PLAY | "
                    f"dev_events={len(dev_values)} note_events={len(note_values)}")
                last_hint = now

            drained = 0
            while drained < 500:
                try:
                    ev = events.get_nowait()
                except Exception:
                    break
                if isinstance(ev, TunerDeviance):
                    dev_values.append(ev.value)
                    out(f"  [DEV] value={ev.value}")
                elif isinstance(ev, TunerNote):
                    note_values.append(ev.note)
                    out(f"  [NOTE] note={ev.note}")
                drained += 1

            if now - last_snap >= 1.0:
                snap = model.state()
                tuner = getattr(snap, "tuner", None)
                sd = getattr(tuner, "deviance", None) if tuner else None
                sn = getattr(tuner, "note", None) if tuner else None
                snap_devs.append(sd)
                out(f"  [SNAP] t={int(now-start)}s deviance={sd} note={sn}")
                last_snap = now

            await asyncio.sleep(0.05)

        out("")
        out("=" * 80)
        out("SUMMARY")
        out(f"deviance_events={len(dev_values)} values(first60)={dev_values[:60]}")
        if dev_values:
            out(f"deviance min={min(dev_values)} max={max(dev_values)} "
                f"center_8192_count={sum(1 for v in dev_values if v == 8192)}")
        out(f"note_events={len(note_values)} values(first60)={note_values[:60]}")
        out(f"snapshot_deviance(first60)={snap_devs[:60]}")
        out("If deviance_events=0 -> KPA Head does not stream deviance; must derive cents from strobe_segments.")
    except KeyboardInterrupt:
        out("interrupted")
    finally:
        await model.close()
        out("disconnected")


if __name__ == "__main__":
    asyncio.run(main())
