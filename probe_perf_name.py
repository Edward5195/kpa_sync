"""探测 Performance 名称的读取地址（现场诊断，不参与正常运行）。

背景：libkp 0.3.0 的 state 树只有 rig / amp / cabinet 名称，没有 performance
名称。设备支持 $47（扩展字符串）按地址读取，地址是 5×7bit 编码后的平铺值
（等价于 page*128 + number）：

    0x4000          当前 performance 名称（如 "Guthrie amps"）
    0x4001~0x4005   该组 5 个 slot 的 rig 名
    0x4B00~0x4B04   libkp 的"组预览"页（PAGE_BANK_PREVIEW = 150）rig 名
    0x4B05~0x4B09   同一页的 amp 名
    0x4B0A~0x4B0E   同一页的 cabinet 名

**0x10000 是错的**：现场实测该地址无应答（RequestTimeoutError, address 65536）。
它等于 1<<16，而协议里 0x4000 才是 1<<14 那一组；两种编码在报文里分别是
``47 00 | 00 00 04 00 00`` 和 ``47 00 | 00 00 01 00 00``。

脚本先做两项"基准检查"（读一个必然存在的参数、一个必然存在的字符串），用来
区分两种失败：请求通道根本不通 vs 地址不对。然后再把候选地址全试一遍。

用法（Pi 上，建议先 sudo systemctl stop kpa-sync）：

    cd /home/admin/kpa_sync
    .venv/bin/python probe_perf_name.py                 # 基准检查 + 候选地址全试
    .venv/bin/python probe_perf_name.py --addr 0x4000 --count 6
    .venv/bin/python probe_perf_name.py --product 2     # 基准检查失败时试 product=0x02

输出直接复制发回即可。
"""
from __future__ import annotations

import argparse
import asyncio
import sys

try:
    import yaml
except Exception:            # 没有 pyyaml 也能跑，用默认地址
    yaml = None

try:
    from libkp import DeviceModel, ConnectOptions, ControlPolicy, SyncStrategy
    from libkp import nrpn
except Exception as exc:     # pragma: no cover - 仅现场脚本
    print("libkp import failed:", exc)
    sys.exit(1)

#: 候选地址表：(地址, 说明)。顺序即输出顺序。
CANDIDATES: tuple[tuple[int, str], ...] = (
    (0x4000, "当前 performance 名称"),
    (0x4001, "slot 1 rig 名"),
    (0x4002, "slot 2 rig 名"),
    (0x4003, "slot 3 rig 名"),
    (0x4004, "slot 4 rig 名"),
    (0x4005, "slot 5 rig 名"),
    (0x4B00, "组预览 rig 名 1"),
    (0x4B01, "组预览 rig 名 2"),
    (0x4B02, "组预览 rig 名 3"),
    (0x4B03, "组预览 rig 名 4"),
    (0x4B04, "组预览 rig 名 5"),
    (0x4B05, "组预览 amp 名 1"),
    (0x4B0A, "组预览 cabinet 名 1"),
)


def load_cfg() -> dict:
    try:
        with open("config.yaml", encoding="utf-8") as fh:
            k = (yaml.safe_load(fh) or {}).get("kpa") or {}
        return {"host": k.get("host", "192.168.10.10"), "port": int(k.get("port", 5727))}
    except Exception:
        return {"host": "192.168.10.10", "port": 5727}


def out(*args) -> None:
    print(*args, flush=True)


def request_bytes(addr: int, product: int | None = None) -> str:
    """把 $47 请求报文打成十六进制，便于直接对照协议文档/论坛报文。"""
    prod = nrpn.PRODUCT_PROFILER if product is None else int(product)
    try:
        msg = nrpn.request_extended_string(prod, nrpn.DEVICE_OMNI, addr)
    except Exception:
        return ""
    return " ".join(f"{b:02X}" for b in msg)


async def read_str(model, addr: int, timeout: float) -> tuple[bool, str]:
    try:
        text = await asyncio.wait_for(model.request_ext_string(addr), timeout=timeout)
    except asyncio.TimeoutError:
        return False, "<超时，设备未应答>"
    except Exception as exc:
        return False, f"<{type(exc).__name__}: {exc}>"
    text = str(text or "")
    return True, repr(text) if text else "<应答但内容为空>"


async def read_num(model, page: int, number: int, timeout: float) -> tuple[bool, str]:
    try:
        value = await asyncio.wait_for(model.request_param(page, number), timeout=timeout)
    except asyncio.TimeoutError:
        return False, "<超时，设备未应答>"
    except Exception as exc:
        return False, f"<{type(exc).__name__}: {exc}>"
    return True, str(value)


async def read_name(model, page: int, number: int, timeout: float) -> tuple[bool, str]:
    try:
        text = await asyncio.wait_for(model.request_string(page, number), timeout=timeout)
    except asyncio.TimeoutError:
        return False, "<超时，设备未应答>"
    except Exception as exc:
        return False, f"<{type(exc).__name__}: {exc}>"
    text = str(text or "")
    return True, repr(text) if text else "<应答但内容为空>"


async def baseline(model, timeout: float) -> bool:
    """读一个必然存在的数值与一个必然存在的字符串，判断请求通道是否通。

    Rig Volume（$41 page 4 / number 1）与 Rig Name（$43 page 0 / number 1）都是
    Head 一直提供的参数；两者都超时，说明问题在"请求发不出去/设备不收"，
    而不是地址——那时改地址永远试不出来，应改 --product 再试。
    """
    out("基准检查（判断请求通道是否通，与地址无关）")
    out("-" * 74)
    ok_num, num_text = await read_num(model, 0x04, 0x01, timeout)
    out(f"  $41 page=4/1  Rig Volume   {num_text}")
    ok_str, str_text = await read_name(model, 0, 1, timeout)
    out(f"  $43 page=0/1  Rig Name     {str_text}")
    out("-" * 74)
    if ok_num or ok_str:
        out("  -> 请求通道通，说明后面的超时是地址问题\n")
        return True
    out("  -> 两项都无应答：请求通道可能不通（product 字节/设备 ID），先跑 --product 2 对比\n")
    return False


async def probe(model, items: list[tuple[int, str]], timeout: float) -> dict[int, str]:
    snap = model.state()
    bank = getattr(snap, "current_bank", None)
    slot = getattr(snap, "current_rig_slot", None)
    rig = getattr(getattr(snap, "rig", None), "name", None)
    out(f"当前位置：bank={bank} slot={slot} rig={rig!r}")
    out("=" * 74)
    out(f"  {'地址':<10}{'含义':<26}应答")
    out("-" * 74)
    answered: dict[int, str] = {}
    for addr, label in items:
        ok, text = await read_str(model, addr, timeout)
        if ok:
            answered[addr] = text
        out(f"  0x{addr:05X}   {label:<26}{text}")
    out("=" * 74)
    return answered


async def main() -> int:
    ap = argparse.ArgumentParser(description="探测 performance 名称地址（$47 扩展字符串）")
    ap.add_argument("--addr", default="", help="起始地址，如 0x4000；给了就只扫这一段")
    ap.add_argument("--count", type=int, default=6, help="配合 --addr，从起始地址连续读几个（默认 6）")
    ap.add_argument("--timeout", type=float, default=1.0, help="单次请求超时秒数（默认 1.0）")
    ap.add_argument("--product", default="", help="覆盖 product 字节（默认用 libkp 的 0x00；试 2）")
    args = ap.parse_args()

    product = None
    if args.product:
        product = int(args.product, 0)
        try:
            import libkp.model as km
            km.PRODUCT = product
            out(f"已将请求 product 字节改为 0x{product:02X}（仅本次运行）")
        except Exception as exc:
            out(f"设置 product 失败：{exc}")

    cfg = load_cfg()
    host, port = cfg["host"], cfg["port"]
    out(f"连接 {host}:{port} ...")
    model = None
    try:
        model = await asyncio.wait_for(
            DeviceModel.connect(
                host, port,
                options=ConnectOptions(port=port, control=ControlPolicy.BEST_EFFORT,
                                       sync=SyncStrategy.STREAM_BURST),
            ),
            timeout=6.0,
        )
        out("已连接。")
        timeout = max(0.3, args.timeout)
        await baseline(model, timeout)
        if args.addr:
            base = int(args.addr, 0)
            items = [(base + i, f"自定义 +{i}") for i in range(max(1, args.count))]
        else:
            items = list(CANDIDATES)
        answered = await probe(model, items, timeout)

        out("判读：")
        perf = answered.get(0x4000)
        if perf:
            out("  * 0x4000 有应答 -> 这就是 performance 名称，config 保持 perf_name_address: 0x4000")
        else:
            out("  * 0x4000 无应答 -> 若基准检查通过，说明该固件不提供 performance 名称；")
            out("    把 config.yaml 的 perf_name_enabled 设为 false，界面就不显示这一行（别的都不受影响）")
        if any(a in answered for a in (0x4B00, 0x4B01, 0x4B05)):
            out("  * 0x4B00 组有应答 -> 组预览（rig/amp/cabinet）可用；它给的是各 slot 的 rig 名，")
            out("    不是 performance 名称，本工程没有用它，仅供你核对内容是否对得上")
        if not answered:
            out("  * 全部无应答 -> 先看上面的基准检查：基准也失败就试 --product 2；")
            out("    基准通过则是地址问题（可 --addr 0x4000 --count 16 扩一段扫）")
        out("")
        out(f"  参考报文（0x4000, product=0x{(nrpn.PRODUCT_PROFILER if product is None else product):02X}）："
            f"{request_bytes(0x4000, product)}")
        return 0
    except KeyboardInterrupt:
        out("已中断")
        return 130
    except Exception as exc:
        out(f"失败: {type(exc).__name__}: {exc}")
        return 1
    finally:
        if model is not None:
            try:
                await model.close()
            except Exception:
                pass
            out("已断开")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
