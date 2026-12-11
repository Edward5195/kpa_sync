"""探测 KPA 的 Looper 是否响应 CC81 / CC82（绕过踏板与 MIDI 桥接，直接从 Pi 发）。

为什么要有这个脚本：现场"踩 Looper 键没反应"时，可能断在三段中的任意一段——

    踏板 → Pi（midi_in 解码/通道过滤）→ KPA（网络注入 raw MIDI）

把踏板和桥接都绕开，只留"Pi → KPA"这一段，就能一刀切开：
脚本有效 → 问题在踏板或桥接；脚本也无效 → 问题在 KPA 侧（模式/资源/状态）。

已验证的事实（2026-12-07，读 libkp 源码）：

* libkp 的 `send_control()` 与 `send_raw()` 在线上是**同一件事** —— 都把
  3 字节原始 MIDI 交给 `stream.send()`。`TapTempo().message(0)` 就是 `b0 1e 01`，
  而现场 Tap 是有效的，所以"注入路径本身通"这件事已经有证据。
* 效果块 A~D/X/MOD/DLY/REV **不走 CC**：`set_effect_enabled()` 是对槽页
  number 3 的 `$01` 参数写。所以 raw 透传这条路在本工程里此前其实没被
  任何功能真正跑过，Looper 是第一个吃螃蟹的。

Looper 的正确"脚法"（Kemper 官方论坛 2020-08-19，性能模式实测同样成立）：

    第 1 脚：开始录音
    第 2 脚：设定循环终点并立即播放
    第 3 脚：开始叠录（overdub）；再踩回到纯播放
    第 2 脚如果**按住不放**，则"设终点 + 直接进叠录"一步完成

本脚本按这个顺序发，每一脚都读一次 Looper 页（0x7d / 88~94）的参数，
用"值有没有变"给出客观证据，不用只靠耳朵。

用法（Pi 上，服务可以不停；它只发 CC，不抢端口）：

    cd /home/admin/kpa_sync
    .venv/bin/python probe_looper.py                 # 默认：CC81/82 全套（60ms 快速点按）
    .venv/bin/python probe_looper.py --compare       # 对照组：点按 vs 长按 vs 值 1（推荐先跑这个）
    .venv/bin/python probe_looper.py --hold 1.5      # 每脚按住 1.5 秒（走"按住=叠录"分支）
    .venv/bin/python probe_looper.py --nrpn          # 改用 NRPN 125/88 再试一遍
    .venv/bin/python probe_looper.py --selftest      # 先证明 raw 注入有效，再按住采样 CC81
    .venv/bin/python probe_looper.py --only-read     # 只读状态，什么都不发
    .venv/bin/python probe_looper.py --raw "b0 51 01|b0 51 00"   # 手搓任意字节

输出直接复制发回即可。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time

try:
    import yaml
except Exception:            # 没有 pyyaml 也能跑，用默认地址
    yaml = None

try:
    from libkp import DeviceModel, ConnectOptions, ControlPolicy, SyncStrategy
except Exception as exc:     # pragma: no cover - 仅现场脚本
    print("libkp import failed:", exc)
    sys.exit(1)

#: Looper 页（0x7d = 125）的参数号 → 名称。88~94 是按钮型参数。
LOOPER_PAGE = 0x7D
LOOPER_PARAMS: tuple[tuple[int, str], ...] = (
    (88, "Record/Playback/Overdub"),
    (89, "Stop"),
    (90, "Trigger"),
    (91, "Reverse"),
    (92, "Half Speed"),
    (93, "Cancel/Reactivate Overdub"),
    (94, "Erase Loop"),
)

CC_LOOPER_START = 0x51      # 81
CC_LOOPER_STOP = 0x52       # 82
NRPN_LOOPER_REC = 88


def load_cfg() -> dict:
    try:
        with open("config.yaml", encoding="utf-8") as fh:
            k = (yaml.safe_load(fh) or {}).get("kpa") or {}
        return {"host": k.get("host", "192.168.10.10"), "port": int(k.get("port", 5727))}
    except Exception:
        return {"host": "192.168.10.10", "port": 5727}


def out(*args) -> None:
    print(*args, flush=True)


def cc(control: int, value: int) -> bytes:
    """KPA 的 MIDI 通道恒为 1（libkp 的 CC_CHANNEL = 0 → 状态字节 0xB0）。"""
    return bytes((0xB0, control & 0x7F, max(0, min(127, value))))


def nrpn_press(page: int, number: int, release: bool = False) -> bytes:
    """NRPN 四连发：99=页、98=参数号、06=0(MSB)、38=值(LSB)。松开只发 38=0。"""
    if release:
        return bytes((0xB0, 0x26, 0x00))
    return bytes((0xB0, 0x63, page & 0x7F, 0xB0, 0x62, number & 0x7F,
                  0xB0, 0x06, 0x00, 0xB0, 0x26, 0x01))


async def read_num(model, page: int, number: int, timeout: float) -> str:
    try:
        value = await asyncio.wait_for(model.request_param(page, number), timeout=timeout)
        return str(value)
    except asyncio.TimeoutError:
        return "<超时，设备未应答>"
    except Exception as exc:
        return f"<{type(exc).__name__}: {exc}>"


#: 每次动作前后只读这四条：够判断"有没有动"，又不至于让每脚等 7 个请求。
TRACKED: tuple[int, ...] = (88, 89, 93, 94)


async def snapshot_looper(model, timeout: float,
                          numbers: tuple[int, ...] = TRACKED) -> dict[int, str]:
    got: dict[int, str] = {}
    for number in numbers:
        got[number] = await read_num(model, LOOPER_PAGE, number, timeout)
    return got


def show_snapshot(before: dict[int, str], after: dict[int, str] | None) -> None:
    for number, label in LOOPER_PARAMS:
        if number not in before:
            out(f"    {number:>3}  {label:<26}(本轮未采样)")
            continue
        b = before[number]
        if after is None:
            out(f"    {number:>3}  {label:<26}{b}")
            continue
        a = after.get(number, "(本轮未采样)")
        mark = "  <-- 变了" if b != a else ""
        out(f"    {number:>3}  {label:<26}{b}  ->  {a}{mark}")


async def step(model, name: str, payloads: list[bytes], hold: float,
               timeout: float) -> None:
    """发一组字节（按下 + 可选松开），前后各读一次 Looper 页，对比给结论。"""
    out("-" * 74)
    out(f"[{name}] 发送：{ ' / '.join(p.hex(' ') for p in payloads) }")
    before = await snapshot_looper(model, timeout)
    for p in payloads:
        await model.send_raw(p)
        if len(payloads) > 1:
            await asyncio.sleep(hold)      # 第一段是按下，中间按住 hold 秒
    await asyncio.sleep(0.8)
    after = await snapshot_looper(model, timeout)
    show_snapshot(before, after)
    changed = [n for n in before if before.get(n) != after.get(n)]
    if changed:
        out(f"  -> 设备有反应：参数 {', '.join(str(n) for n in changed)} 变化")
    else:
        out("  -> 设备无反应：Looper 页参数一条都没变（这一脚没被接受）")
    out("  请用耳朵确认一下：现在开始录音了吗？（录/放/叠录听感不同）")


async def sample_while_held(model, press: bytes, release: bytes, number: int = 88,
                            hold: float = 1.2, interval: float = 0.12,
                            timeout: float = 1.0) -> list[str]:
    """按住期间连续采样：按钮型参数若真的反映"按下"，只会在按住的一瞬为 1。

    之前那版是"发完 → 等 0.8s → 读一次"，而按钮型参数早就回到 0 了，
    所以"读回来恒为 0"不能当成"没被接受"的证据。这里改成按住期间连续读。
    """
    await model.send_raw(press)
    values: list[str] = []
    t0 = time.monotonic()
    while time.monotonic() - t0 < hold:
        values.append(await read_num(model, LOOPER_PAGE, number, timeout))
        await asyncio.sleep(interval)
    await model.send_raw(release)
    for _ in range(4):
        await asyncio.sleep(interval)
        values.append(await read_num(model, LOOPER_PAGE, number, timeout))
    return values


async def selftest(model, timeout: float) -> None:
    """先用三个"眼睛能看见"的已知有效 CC，证明 raw 注入这条路过不通。

    只有这步成立，"CC81 没反应"才能算到 KPA/Looper 头上；这步也不成立，
    说明 midi_in 的原样透传（26/28、33~35、68~73、81/82 全靠它）整体是坏的。
    """
    out("=" * 74)
    out("自检：先证明 raw 注入对'已知有效'的 CC 确实生效，再回头审 Looper。")
    out("这三步看的都是眼睛能看到的变化，不依赖读参数。")
    out("=" * 74)

    out("-" * 74)
    out("[1/4] raw CC31=127 → 打开调音表")
    await model.send_raw(bytes((0xB0, 0x1F, 127)))
    await asyncio.sleep(2.0)
    out("  -> 看两处：KPA 屏幕是否进 TUNER；Pi 这块屏是否也切到 TUNER 页")
    await model.send_raw(bytes((0xB0, 0x1F, 0)))
    await asyncio.sleep(1.0)
    out("  -> 已发 CC31=0（关掉调音表），两处都应恢复")

    out("-" * 74)
    out("[2/4] raw CC30=127 → TAP")
    await model.send_raw(bytes((0xB0, 0x1E, 127)))
    await asyncio.sleep(0.2)
    await model.send_raw(bytes((0xB0, 0x1E, 0)))
    await asyncio.sleep(1.2)
    out("  -> TAP 灯应闪一下；服务日志应出现 '设备 tempo：… BPM'")

    out("-" * 74)
    out("[3/4] raw CC17=1 → =0（模块 A 开→关）")
    await model.send_raw(bytes((0xB0, 0x11, 1)))
    await asyncio.sleep(1.5)
    out("  -> 此刻 Pi 屏幕的 A 方块应变化（原来是关就变开）")
    await model.send_raw(bytes((0xB0, 0x11, 0)))
    await asyncio.sleep(1.5)
    out("  -> 已发 CC17=0，A 方块应再变回去")

    out("-" * 74)
    out("[4/4] raw CC81：按下后按住 1.2 秒，期间每 120ms 读一次参数 88")
    seq = await sample_while_held(model, bytes((0xB0, 0x51, 127)),
                                  bytes((0xB0, 0x51, 0)), 88, hold=1.2, timeout=timeout)
    out(f"  读数序列（按住中 + 松开后共 4 次）：{' '.join(seq)}")
    out("  判读：序列里出现 1 → KPA 确实收到 CC81；全程 0 → 参数 88 不反映按钮态，")
    out("        这时只能靠耳朵/屏幕（是否开始录音）下结论，别拿 0 当'没收到'")

    out("=" * 74)
    out("结论怎么下：")
    out("  * 第 1~3 步都有可见反应，只有第 4 步没动静 → raw 注入没问题，问题在 KPA 侧")
    out("    （Looper 资源/DSP、或该状态下 Looper 不接受 CC81）→ 换一个轻 Rig 再试")
    out("  * 第 1~3 步也没反应 → 我们这条 raw 透传整体不通，需要改代码")
    out("    （改成走 $01 参数写，或按 NRPN 页 125 走），这跟 Looper 无关")


async def compare_tap_hold(model, timeout: float) -> None:
    """同一件事、三种发法各做一次：点按 / 长按 / 点按但值只用 1。

    依据（Kemper 官方论坛 2026-09-07 与 2024-10-05 两处答复）：

        #81/82 收到 1~127 = 按下，0 = 松开；
        "If the time gap between those is short, the function latches.
         If the time gap is longer, the function switches to momentary operation."

    也就是说"按下到松开"的间隔决定语义：点一下就松 = 闩锁（一次动作），
    按住再松 = 瞬时（只有按住期间有效）。踏板踩下去到松手通常 0.3~1.3 秒，
    正好落在"瞬时"一侧；Remote/Stage 的实体键是人手点一下就松，落在"闩锁"一侧。
    这足以解释"消息发出去了但设备没动静"。

    三组依次做，每次之前都用 CC82 连点三次清空 loop，保证起点一致。
    """
    out("=" * 74)
    out("对照实验：同一组 CC81，换三种发法，每种观察 2.5 秒。")
    out("先把琴插上、音量开一点——'到底录没录上'最终只能靠耳朵。")
    out("=" * 74)
    cases: tuple[tuple[float, int, str], ...] = (
        (0.06, 127, "快速点按 60ms（latch 一侧）+ 值 127"),
        (0.90, 127, "长按 900ms（momentary 一侧）+ 值 127"),
        (0.06, 1, "快速点按 60ms + 值 1（官方写法 1~127）"),
    )
    for gap, value, label in cases:
        for _ in range(3):                    # CC82 连点三次 = Erase Loop
            await model.send_raw(cc(CC_LOOPER_STOP, 1))
            await asyncio.sleep(0.04)
            await model.send_raw(cc(CC_LOOPER_STOP, 0))
            await asyncio.sleep(0.20)
        await asyncio.sleep(0.8)
        out("-" * 74)
        out(f"[{label}] 按下 CC81={value}，间隔 {gap * 1000:.0f}ms 后发 0")
        before = await snapshot_looper(model, timeout, (88, 89))
        await model.send_raw(cc(CC_LOOPER_START, value))
        await asyncio.sleep(gap)
        await model.send_raw(cc(CC_LOOPER_START, 0))
        await asyncio.sleep(2.5)
        after = await snapshot_looper(model, timeout, (88, 89))
        show_snapshot(before, after)
        out("  听：这一下有没有开始录音？（录/放/叠录的听感不同）")
    out("=" * 74)
    out("判读：")
    out("  * 只有'快速点按'有反应 -> 按法问题，不是固件问题；")
    out("    桥接改成'收到 CC81 的 127 后 60ms 自动补一条 0'即可（踏板不用重配）")
    out("  * 三种都有反应 -> 之前是踏板值形态/时序问题，回头查踏板键配置")
    out("  * 三种都没反应 -> KPA 侧确实不认 CC81：先看上面的 Looper Volume/Location,")
    out("    再试 --nrpn（页 125 / 88），两样都不动才怀疑固件或资源")
    out("  * 只响第一层、叠录不响 -> 典型 DSP 资源不足，换轻 Rig 再试")


async def _state_matrix_auto_deprecated(model, timeout: float, hold: float) -> None:
    """【已弃用，别再用】四态时间线（自动连发版）。

    2026-12-12 凌晨：这个版本连续发 CC81/CC82 把 KPA 的 Looper 状态机打崩过一次，
    只能断电恢复。保留代码只为记录，入口已切到 `state_matrix_manual`。

    上一版是"每个状态读一次 0x7d/88"，结论已经拿到：**四态读数全是 0**。
    88 是按钮型瞬时参数，`$41` 给它 0 并不代表它没在录。

    但同一次运行抓到 56 条 Looper 页（125）的主动推送，里面除了 `88=1/88=0`
    这种按钮事件，还有 **64~83、117~124 一批 libkp 没起名字的参数** ——
    真正的状态最可能躲在这批里（长度、位置、层数之类）。

    所以这一版改成：**一次都不读、只记、每条打时间戳、按阶段归并**。
    读参数本身会产生 `$01` 应答混进事件流当噪声，读不读都是 0，不如不读。
    """
    t0 = time.monotonic()
    events: list[tuple[float, int, int, int]] = []
    marks: list[tuple[float, str]] = []

    def _on_event(event) -> None:
        page = getattr(event, "page", None)
        number = getattr(event, "number", None)
        value = getattr(event, "value", None)
        if page is not None and number is not None:
            events.append((time.monotonic() - t0, int(page), int(number),
                           int(value if value is not None else -1)))

    model.add_event_listener(_on_event)

    async def tap(control: int, hold_s: float) -> None:
        await model.send_raw(cc(control, 127))
        await asyncio.sleep(hold_s)
        await model.send_raw(cc(control, 0))

    async def mark(label: str, settle: float) -> None:
        await asyncio.sleep(settle)
        marks.append((time.monotonic() - t0, label))

    out("清空 loop（CC82 连踩三次）…")
    for _ in range(3):
        await tap(CC_LOOPER_STOP, 0.05)
        await asyncio.sleep(0.25)
    await mark("空闲", 1.2)

    out(f"第 1 脚 CC81（按 {hold * 1000:.0f}ms）→ 开始录音，停 2.5 秒观察")
    await tap(CC_LOOPER_START, hold)
    await mark("录音", 2.5)

    out("第 2 脚 CC81 → 设终点并播放，停 3 秒观察")
    await tap(CC_LOOPER_START, hold)
    await mark("播放", 3.0)

    out("CC82 → 停止，停 1.5 秒观察")
    await tap(CC_LOOPER_STOP, 0.05)
    await mark("停止", 1.5)

    looper = [e for e in events if e[1] == LOOPER_PAGE]
    out("")
    out("=" * 74)
    out(f"Looper 页（125）推送共 {len(looper)} 条，按时间排列（+秒 = 从开始算）：")
    merged: list[tuple[str, float, object]] = (
        [("mark", t, label) for t, label in marks] + [("ev", e[0], e) for e in looper])
    merged.sort(key=lambda item: item[1])
    for kind, t, payload in merged:
        if kind == "mark":
            out("")
            out(f"  ---- +{t:6.2f}s ===== {payload} =====")
        else:
            _, _, number, value = payload  # type: ignore[misc]
            out(f"   +{t:6.2f}s   number={number:<4} value={value}")

    spans: list[tuple[str, float, float]] = []
    prev_t, prev_label = 0.0, "起手"
    for t, label in marks:
        spans.append((prev_label, prev_t, t))
        prev_t, prev_label = t, label
    spans.append((prev_label, prev_t, float("inf")))

    table: dict[int, dict[str, list[int]]] = {}
    for t, page, number, value in looper:
        for label, start, end in spans:
            if start <= t < end:
                table.setdefault(number, {}).setdefault(label, []).append(value)
                break

    out("")
    out("=" * 74)
    out("各阶段出现过的参数（同一阶段多个值用 / 分隔，- 表示该阶段没推）：")
    out("  number  " + "  ".join(f"{label:>10}" for label, _, _ in spans))
    for number in sorted(table):
        cells = []
        for label, _, _ in spans:
            vals = table[number].get(label)
            cells.append("/".join(str(v) for v in sorted(set(vals))) if vals else "-")
        out(f"  {number:>6}  " + "  ".join(f"{c:>10}" for c in cells))

    out("")
    out("判读：")
    out("  * 某 number 在「录音 / 播放 / 停止」之间给出不同的稳定值 → 这就是状态参数，可轮询或跟推送")
    out("  * 64~83、117~124 这批 libkp 没命名的，最可能是 loop 长度/位置/层数，重点看它们")
    out("  * 88 只出现 1 紧跟 0 → 那是按钮事件，不是状态，别拿它当证据")
    out("  * 若某参数在三个阶段值不同、但每阶段都在变（如位置在走） → 它可能是播放进度，也能反推在播")


async def wait_enter(prompt: str) -> None:
    """在线程里等回车，**不阻塞 asyncio 事件循环**。

    直接调 input() 会把整个循环卡住，libkp 的 ingest 任务也停摆，
    期间设备推的每一条都收不到 —— 那样手动测试就白做了。
    """
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, input, prompt)


async def state_matrix_manual(model, hold: float) -> None:
    """手动照步：Pi 全程只监听、**一个字节都不发**，由人踩真踏板，节奏自己掌握。

    为什么从自动改成手动（2026-12-12 凌晨）：

    - **安全**。自动版连续发 CC81/CC82（探灯时还闪了十几对），把 KPA 的 Looper
      状态机打崩过一次，只能断电恢复。手动模式下 Pi 物理上不可能触发任何动作。
    - **看得清**。自动版每脚只隔几十毫秒，人来不及看屏幕确认进没进状态，
      状态一旦错位，整条时间线就废了。
    - **信号真**。手踩走完整链路（踏板 → USB → Pi → KPA），自动发是 TCP 直灌，
      两者在状态推送上未必完全一样。

    用法：每段之间等回车，想停多久停多久；Pi 只记录这一段里 KPA 主动推了什么。
    """
    out("等 6 秒，让连接时的全量同步推完 —— 否则初始快照会混进第一段…")
    await asyncio.sleep(6.0)

    t0 = time.monotonic()
    events: list[tuple[float, int, int, int]] = []
    marks: list[tuple[float, str]] = []

    def _on_event(event) -> None:
        page = getattr(event, "page", None)
        number = getattr(event, "number", None)
        value = getattr(event, "value", None)
        if page is not None and number is not None:
            events.append((time.monotonic() - t0, int(page), int(number),
                           int(value if value is not None else -1)))

    model.add_event_listener(_on_event)

    async def phase(label: str, hint: str) -> None:
        await wait_enter(f"\n[{label}] 准备好后按回车，开始记录这一段 …")
        marks.append((time.monotonic() - t0, label))
        out(f"  -> 现在：{hint}")
        await wait_enter("  这一步做完后按回车结束本段 …")
        out(f"  本段结束（+{time.monotonic() - t0:.1f}s）")

    out("")
    out("=" * 74)
    out("手动照步：**Pi 不会发任何命令**，全部由你踩踏板完成，节奏你定。")
    out("")
    out("！kpa-sync 服务要**保持运行** —— 踏板信号是它转发给 KPA 的。")
    out("  本脚本只当第二个客户端连 KPA 听状态，不碰 MIDI、不发命令。")
    out("=" * 74)

    await phase("① 清空", "踩 SW14 三次（间隔约 1 秒），把 loop 清空")
    await phase("② 空闲", "什么都不踩，确认 KPA 处于空 loop 状态")
    await phase("③ 录音", "踩一下 SW13（B 板第 3 键），开始录音")
    await phase("④ 播放", "再踩一下 SW13，设终点并开始循环播放")
    await phase("⑤ 停止", "踩一下 SW14，停止播放（loop 应仍保留）")

    looper = [e for e in events if e[1] == LOOPER_PAGE]

    # 先落盘再打印：万一后面打印出岔子，数据也不会跟着进程一起没掉。
    dump_path = f"looper_states_{time.strftime('%m%d_%H%M%S')}.tsv"
    try:
        with open(dump_path, "w", encoding="utf-8") as fh:
            fh.write("t\tpage\tnumber\tvalue\n")
            for t, page, number, value in events:
                fh.write(f"{t:.3f}\t{page}\t{number}\t{value}\n")
            for t, label in marks:
                fh.write(f"{t:.3f}\tMARK\t{label}\t\n")
        out("")
        out(f"原始事件已存盘：{dump_path}（全部 {len(events)} 条，含非 Looper 页）")
    except Exception as exc:          # pragma: no cover - 仅现场脚本
        out(f"!! 写 {dump_path} 失败：{exc}")

    out("")
    out("=" * 74)
    out(f"Looper 页（125）推送共 {len(looper)} 条，按时间排列（+秒 = 从开始算）：")
    merged: list[tuple[str, float, object]] = (
        [("mark", t, label) for t, label in marks] + [("ev", e[0], e) for e in looper])
    merged.sort(key=lambda item: item[1])
    for kind, t, payload in merged:
        if kind == "mark":
            out("")
            out(f"  ---- +{t:6.2f}s ===== {payload} =====")
        else:
            _, _, number, value = payload  # type: ignore[misc]
            out(f"   +{t:6.2f}s   number={number:<4} value={value}")

    spans: list[tuple[str, float, float]] = []
    for i, (t, label) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else float("inf")
        spans.append((label, t, end))

    table: dict[int, dict[str, list[int]]] = {}
    for t, page, number, value in looper:
        for label, start, end in spans:
            if start <= t < end:
                table.setdefault(number, {}).setdefault(label, []).append(value)
                break

    out("")
    out("=" * 74)
    out("各阶段出现过的参数（同一阶段多个值用 / 分隔，- 表示该阶段没推）：")
    out("  number  " + "  ".join(f"{label:>9}" for label, _, _ in spans))
    for number in sorted(table):
        cells = []
        for label, _, _ in spans:
            vals = table[number].get(label)
            cells.append("/".join(str(v) for v in sorted(set(vals))) if vals else "-")
        out(f"  {number:>6}  " + "  ".join(f"{c:>9}" for c in cells))

    out("")
    out("判读：")
    out("  * 某 number 在「录音 / 播放 / 停止」之间给出不同的稳定值 → 这就是状态参数，可以跟推送")
    out("  * 64~83、117~124 这批 libkp 没命名的，最可能是 loop 长度/位置/层数，重点看它们")
    out("  * 只在「播放」段持续变化、其余段不动的，多半是播放位置，也能反推“正在播”")
    out("  * 88 只出现 1 紧跟 0 → 按钮事件，不是状态，别拿它当证据")


async def send_raw_spec(model, spec: str, gap: float) -> None:
    """手搓字节：`--raw "b0 51 01|b0 51 00"`，`|` 分隔多条，按 gap 秒依次发。"""
    payloads: list[bytes] = []
    for chunk in spec.split("|"):
        chunk = chunk.strip()
        if not chunk:
            continue
        payloads.append(bytes(int(tok, 16) for tok in chunk.replace(",", " ").split()))
    for p in payloads:
        out(f"  -> {p.hex(' ')}")
        await model.send_raw(p)
        await asyncio.sleep(gap)


async def main() -> int:
    ap = argparse.ArgumentParser(description="探测 KPA Looper 是否响应 CC81/CC82")
    ap.add_argument("--hold", type=float, default=0.06,
                    help="按下到松开的间隔（秒）。≤0.12 = 快速点按（固件判为 latch）；"
                         "≥0.3 = 长按（判为 momentary，走'设终点+叠录'分支）。默认 0.06")
    ap.add_argument("--timeout", type=float, default=1.0, help="单次参数请求超时（默认 1.0）")
    ap.add_argument("--nrpn", action="store_true", help="改用 NRPN 125/88 而不是 CC81 再走一遍")
    ap.add_argument("--only-read", action="store_true", help="只读一次 Looper 状态，什么都不发")
    ap.add_argument("--compare", action="store_true",
                    help="只对 CC81 做对照：点按 60ms / 长按 900ms / 点按但值 1，各观察 2.5 秒（推荐先跑）")
    ap.add_argument("--states", action="store_true",
                    help="手动照步：Pi 只监听、不发任何命令，由你踩踏板走 清空/空闲/录音/播放/停止 "
                         "五段，每段等回车。记录 KPA 在这五段里主动推了什么（做 Looper 灯之前跑这个）")
    ap.add_argument("--raw", default="", metavar="HEX",
                    help="直接发任意字节，多条用 | 分隔，例如 \"b0 51 01|b0 51 00\"")
    ap.add_argument("--selftest", action="store_true",
                    help="先自检 raw 注入是否有效（CC31/CC30/CC17 三个可见动作），再按住采样 CC81")
    args = ap.parse_args()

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

        snap = model.state()
        out(f"当前位置：bank={getattr(snap, 'current_bank', None)} "
            f"slot={getattr(snap, 'current_rig_slot', None)} "
            f"rig={getattr(getattr(snap, 'rig', None), 'name', None)!r}")
        tuner = getattr(snap, "tuner_active", None)
        if tuner is not None:
            out(f"调音表：{'打开（会静音，Looper 自然没声）' if tuner else '关闭'}")

        # 基准：读一个必然存在的参数，确认"请求通道"通。不通时后面的读数全都会超时，
        # 那种情况下先别下"Looper 不响应"的结论。
        base = await read_num(model, 0x04, 0x01, timeout)
        out(f"基准检查 $41 page=4/1（Rig Volume）：{base}")
        if base.startswith("<"):
            out("!! 基准就读不到：请求通道不通，先别管 Looper，检查网络/libkp 会话")

        out("=" * 74)
        out("当前 Looper 页状态（0x7d，全 7 条）：")
        show_snapshot(await snapshot_looper(model, timeout,
                                           tuple(n for n, _ in LOOPER_PARAMS)), None)
        # 两个全局项：Looper Volume / Looper Location（0x7f = 127 System/Global）
        out(f"    Looper Volume  (0x7f/52)   {await read_num(model, 0x7F, 52, timeout)}")
        out(f"    Looper Location(0x7f/53)   {await read_num(model, 0x7F, 53, timeout)}")
        out("=" * 74)
        if args.raw:
            out(f"[原始发送] {args.raw}")
            await send_raw_spec(model, args.raw, args.hold)
            out("已发送。观察 KPA 屏幕与听感；要复核参数就再跑一次 --only-read。")
            return 0

        if args.only_read:
            return 0

        if args.compare:
            await compare_tap_hold(model, timeout)
            return 0

        if args.states:
            await state_matrix_manual(model, args.hold)
            return 0

        if args.selftest:
            await selftest(model, timeout)
            return 0

        if args.nrpn:
            seq = [
                ("NRPN 88 按下（38=1，录/放/叠）", [nrpn_press(LOOPER_PAGE, NRPN_LOOPER_REC),
                                                 nrpn_press(LOOPER_PAGE, NRPN_LOOPER_REC, True)]),
                ("NRPN 88 再按一次（设终点+播放）", [nrpn_press(LOOPER_PAGE, NRPN_LOOPER_REC),
                                               nrpn_press(LOOPER_PAGE, NRPN_LOOPER_REC, True)]),
                ("NRPN 89 停止", [nrpn_press(LOOPER_PAGE, 89), nrpn_press(LOOPER_PAGE, 89, True)]),
            ]
        else:
            seq = [
                ("CC81 第 1 脚（开始录音）", [cc(CC_LOOPER_START, 127), cc(CC_LOOPER_START, 0)]),
                ("CC81 第 2 脚（设终点 + 播放）", [cc(CC_LOOPER_START, 127), cc(CC_LOOPER_START, 0)]),
                ("CC81 第 3 脚（叠录 / 回播放）", [cc(CC_LOOPER_START, 127), cc(CC_LOOPER_START, 0)]),
                ("CC82 停止", [cc(CC_LOOPER_STOP, 127), cc(CC_LOOPER_STOP, 0)]),
                ("CC82 连踩三次（清空 loop）", [cc(CC_LOOPER_STOP, 127), cc(CC_LOOPER_STOP, 0)] * 3),
            ]

        out(f"下面按 Looper 的标准脚法走一遍，每脚'按下到松开'间隔 {args.hold * 1000:.0f}ms"
            f"（≥300ms 才算长按，可用 --hold 调）。")
        out("建议先把音箱音量调小、琴插着——不插琴只能看出参数有没变，听不出录没录上。")
        for name, payloads in seq:
            await step(model, name, payloads, args.hold, timeout)

        out("=" * 74)
        out("判读：")
        out("  * 有脚'参数变了' -> KPA 收得到、Looper 在工作；没声音就查调音表/音量/接线")
        out("  * 全部'无反应'  -> 别急着怪固件：先跑 --compare 换按法（点按 60ms vs 长按 900ms）")
        out("                      官方说间隔短=latch、间隔长=momentary，按法不对就会'发了没动静'")
        out("  * --compare 也不动 -> 再试 --nrpn（页 125 / 88）；两样都不动才怀疑固件/资源")
        out("  * 只有第 1 脚有效、第 3 脚无效 -> 典型的 DSP 资源不足（双 delay/双 reverb 吃太狠）")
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
