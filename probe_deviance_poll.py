"""现场验证：Head 不主动推 deviance 时，beacon + 主动请求能否读到音分。

用法（Pi 上，先停 kpa-sync）：
    cd /home/admin/kpa_sync
    .venv/bin/python probe_deviance_poll.py

过程：连接后先发 tuner beacon，然后踩下 KPA 的 TUNER 键、持续弹琴 20 秒。
结束时看 SUMMARY：
  - polled_values 非空且中心约 8192 -> 主动读取成功，控制器可取音分；
  - 仍全是空 -> Head 固件不响应 $7C/15，界面只能显示 cents -- + strobe 动画。
Ctrl+C 可提前退出。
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
    from libkp.state import ParamChanged, TunerDeviance, TunerNote
except Exception as exc:
    print("libkp import failed:", exc)
    sys.exit(1)

DURATION = 20.0
TUNER_MODE_PAGE, TUNER_MODE_NUMBER = 0x7F, 126
DEVIANCE_PAGE, DEVIANCE_NUMBER = 0x7C, 0x0F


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

    try:
        await model.send_beacon(init=True, tuner=True, lease_secs=30)
        out("beacon sent (init=True tuner=True lease=30s)")
        out(f"Now PRESS KPA TUNER and PLAY for {int(DURATION)}s.")
        out("=" * 80)

        events = model.events()
        dev_values = []
        note_values = []
        tuner_mode_values = []
        polled = []
        poll_failures = 0
        phases = []
        snap_devs = []
        start = time.monotonic()
        last_hint = 0.0
        last_snap = 0.0
        tuner_on = False

        while time.monotonic() - start < DURATION:
            now = time.monotonic()
            remain = int(DURATION - (now - start))

            if now - last_hint >= 4.0:
                out(f"--- {remain}s left | tunerMode={tuner_on} "
                    f"events={len(dev_values)} polled={len(polled)} fail={poll_failures}")
                last_hint = now

            drained = 0
            while drained < 500:
                try:
                    ev = events.get_nowait()
                except Exception:
                    break
                if isinstance(ev, TunerDeviance):
                    dev_values.append(ev.value)
                elif isinstance(ev, TunerNote):
                    note_values.append(ev.note)
                elif isinstance(ev, ParamChanged):
                    if (getattr(ev, "page", None) == TUNER_MODE_PAGE and
                            getattr(ev, "number", None) == TUNER_MODE_NUMBER):
                        tuner_mode_values.append(ev.value)
                        tuner_on = int(ev.value) == 1
                drained += 1

            if tuner_on:
                try:
                    value = await asyncio.wait_for(
                        model.request_param(DEVIANCE_PAGE, DEVIANCE_NUMBER), timeout=0.5)
                    polled.append(int(value))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    poll_failures += 1

            if now - last_snap >= 1.0:
                snap = model.state()
                tuner = getattr(snap, "tuner", None)
                status = getattr(snap, "status", None)
                snap_devs.append(getattr(tuner, "deviance", None) if tuner else None)
                phases.append(getattr(status, "strobe_phase", 0) if status else 0)
                last_snap = now

            await asyncio.sleep(0.1)

        out("")
        out("=" * 80)
        out("SUMMARY")
        out(f"tunerMode_values(first40)={tuner_mode_values[:40]}")
        out(f"deviance_events={len(dev_values)} values(first40)={dev_values[:40]}")
        out(f"polled_values={len(polled)} first40={polled[:40]}")
        if polled:
            out(f"polled min={min(polled)} max={max(polled)} "
                f"center_8192_count={sum(1 for v in polled if v == 8192)}")
        out(f"poll_failures={poll_failures} note_events={len(note_values)}")
        out(f"snapshot_deviance(first20)={snap_devs[:20]}")
        out(f"strobe_phase(first20)={phases[:20]}")
        if polled or dev_values:
            out("RESULT: deviance available -> cents readout can work.")
        else:
            out("RESULT: Head does not answer $7C/15 -> UI shows 'cents --' + strobe only.")
    except KeyboardInterrupt:
        out("interrupted")
    finally:
        await model.close()
        out("disconnected")


if __name__ == "__main__":
    asyncio.run(main())
