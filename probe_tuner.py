"""探测 KPA 调音表页面开关信号（现场诊断用，不参与正常运行）。

关键：libkp 协议里 (page=127, number=126) = "Tuner Mode State"，
这是踩 TUNER 键时真正变化的状态位。本脚本专盯它，并列出所有 ParamChanged。

用法（Pi 上，先停 kpa-sync）：
    cd /home/admin/kpa_sync
    .venv/bin/python probe_tuner.py

三阶段（约 29 秒）：
  1 BASELINE  —— 什么都不做
  2 PLAY      —— Performance 页面弹琴，不踩 TUNER
  3 TUNER     —— 踩 TUNER 键进调音表，边弹琴
结束后打印每个阶段所有 ParamChanged 的 (page, number) -> values。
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
    from libkp.state import ParamChanged
except Exception as exc:
    print("libkp import failed:", exc)
    sys.exit(1)

TUNER_PAGE, TUNER_NUM = 0x7F, 126  # Tuner Mode State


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


STAGES = [
    ("BASELINE", 9,  "BASELINE: do NOT play, do NOT press any button"),
    ("PLAY",     10, "PLAY: play guitar on Performance page, do NOT press TUNER"),
    ("TUNER",    10, "TUNER: press KPA TUNER button, then play guitar"),
]


def new_stat():
    return {"params": {}, "tuner_values": [], "tuner_events": 0, "notes": 0}


def record(d, ev):
    if isinstance(ev, ParamChanged):
        key = (ev.page, ev.number)
        slot = d["params"].setdefault(key, {"count": 0, "values": set()})
        slot["count"] += 1
        slot["values"].add(ev.value)
        if key == (TUNER_PAGE, TUNER_NUM):
            d["tuner_events"] += 1
            d["tuner_values"].append(ev.value)
    elif type(ev).__name__ == "TunerNote":
        d["notes"] += 1


def dump_stat(name, d):
    out(f"--- {name}: ParamChanged total={sum(v['count'] for v in d['params'].values())} "
        f"tunerMode(127,126)_events={d['tuner_events']} values={d['tuner_values'][:40]} notes={d['notes']}")
    for (page, num), v in sorted(d["params"].items()):
        tag = " <== TUNER MODE STATE" if (page, num) == (TUNER_PAGE, TUNER_NUM) else ""
        out(f"      page={page:3d} num={num:3d} count={v['count']:4d} values={sorted(v['values'])[:12]}{tag}")


async def main():
    cfg = load_cfg()
    host, port = cfg["host"], cfg["port"]
    out(f"connecting {host}:{port} ...")
    options = ConnectOptions(port=port, control=ControlPolicy.BEST_EFFORT,
                             sync=SyncStrategy.STREAM_BURST)
    model = await asyncio.wait_for(
        DeviceModel.connect(host, port, options=options), timeout=6.0)
    out("connected. ~29s auto stages. Ctrl+C to quit.")
    out("=" * 92)

    events = model.events()
    stats = {}
    stage_idx = 0
    stage_start = time.monotonic()
    last_hint = 0.0

    try:
        while True:
            now = time.monotonic()
            elapsed = now - stage_start

            if stage_idx < len(STAGES) and elapsed >= STAGES[stage_idx][1]:
                name = STAGES[stage_idx][0]
                dump_stat(name, stats.setdefault(name, new_stat()))
                out("")
                stage_idx += 1
                stage_start = now
                elapsed = 0.0
                last_hint = 0.0
                if stage_idx < len(STAGES):
                    out(">>> NEXT: " + STAGES[stage_idx][2])
                else:
                    out(">>> DONE - summary below")
                    break

            if stage_idx >= len(STAGES):
                break

            name = STAGES[stage_idx][0]
            d = stats.setdefault(name, new_stat())

            if now - last_hint >= 3.0:
                remain = max(0, int(STAGES[stage_idx][1] - elapsed))
                cur = d["tuner_values"][-1] if d["tuner_values"] else None
                out(f"--- [{name}] {remain}s left | {STAGES[stage_idx][2]} | tunerMode={cur}")
                last_hint = now

            drained = 0
            while drained < 500:
                try:
                    ev = events.get_nowait()
                except Exception:
                    break
                record(d, ev)
                drained += 1

            await asyncio.sleep(0.05)

        out("")
        out("=" * 92)
        out("SUMMARY (Tuner Mode State = page 127 / number 126)")
        out("Look at 'tunerMode' per stage: OFF vs ON is the real page signal.")
        for name, d in stats.items():
            dump_stat(name, d)
    except KeyboardInterrupt:
        out("interrupted")
    finally:
        await model.close()
        out("disconnected")


if __name__ == "__main__":
    asyncio.run(main())
