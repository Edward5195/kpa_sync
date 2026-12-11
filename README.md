# KPA + 踏板的 MIDI 状态同步控制器

树莓派 4B（2GB）作为中间节点：读取 Kemper Profiler（KPA Head）的真实状态送到 7 寸 HDMI 屏，同时把外部踏板的踩踏翻译成网络命令驱动 KPA，让屏幕显示与实际音色始终一致。

**不接管音频链路**：音频通路不受影响。接线是 `踏板 MIDI OUT → Pi USB-MIDI IN`，Pi 再经网线控制 KPA（回退方式见下方说明）。

**当前版本 v1.7.1（2026-12-06）**：相对 v1.6.0 增加两块踏板（各一路 USB）的支持（4.18.1）、可配的效果块映射 `fx_map`（4.19），以及 Looper 三键的接法（4.20）。端口从"单路"改为"按集合收敛"，控制逻辑本身未变。

> v1.7.0 未发布：它里面把 X/MOD 的默认 CC 填成了 21/22（凭印象），与 KPA 官方文档冲突（**22 = X、24 = MOD**），当晚即修正并合入 v1.7.1。

**v1.6.0（2026-12-06）**：相对 v1.5.6 只增加两处**热插拔自愈**——HDMI 重插后按新分辨率重建画面（4.17）、USB-MIDI 重插后自动重新枚举（4.18）。控制逻辑与 v1.5.6 完全一致（那份代码已连续运行 138 小时零重连）。



https://github.com/user-attachments/assets/7f73f29c-80c9-480d-a930-4c1cd76f4356






---

## 1. 数据流

```
KPA RJ45 ──网线── Pi4B eth0
                    │  libkp（TCP，事件订阅，无轮询）
                    ├──> 7" HDMI：Rig / Performance / Slot / Stomp / Tuner
                    └──> 网络命令 ──> KPA（切 slot / 上下组 / tuner / tap，走 Navigator）

G-System MIDI OUT ──5针DIN──> Pi 的 USB-MIDI IN（v1.4 起：踩踏先到 Pi）
```

> v1.3 及以前是 `G-System OUT → KPA IN` 直连、Pi 只旁听状态。v1.4 把这根线改接到 Pi，由 Pi 把踩踏翻译成网络命令发给 KPA（见 4.4 节）。若要回退，把线插回 KPA 并把 `midi_in.enabled` 设为 `false` 即可，程序其余部分不需改动。

关键实现点：

- **状态获取**：`libkp` 的 `DeviceModel` 同时持有 MIDI3 stream（参数推送、效果开关、调音表 strobe/音高）和 CBOR control link（state dump、Morph）。FAST/SLOW 事件统一从 `model.events()` 消费；两处例外需主动读：TUNER 页内读 deviance（见第 4 节，Head 不推送），连接后读四个 Amp EQ 旋钮初值（见第 5 节，这些参数不在 state 树里）。
- **Amp 旋钮**：Gain/Rig Volume 在 state 树有字段，Bass/Middle/Treble/Presence 只有 NRPN 地址（`0x0B/4~7`），连接后主动 `request_param` 读一次初值，之后统一靠 `ParamChanged` 事件实时转动。读不到的路保持无灯，不画假指针。Amp/Cabinet 名称取 `state.amp.name`/`state.cabinet.name`，抓不到时界面回退显示 Performance 名（如 `001-Edward Practice`）。
- **MIDI 去重**：每个 CC 保存 `last_value`，值未变绝不发送，避免每次全量推送都刷灯。
- **MIDI 重连**：端口每 5s 重扫；打开/重开后强制补发一次全量状态。
- **单一长连接（关键）**：只允许一次 TCP 建连 + 一次 46 条 sync burst，运行期只消费 KPA 主动推送，不做任何周期性主动请求。已禁用 libkp 出厂默认的 600s 会话回收、周期性 `control_reopen`，并去掉 `_session` 内层重连循环；断线只在真断开时按退避自愈（详见 4.1 / 4.2 节）。这是为避免 KPA Head 14.2.2 的 "Connection churn wedges the device" 固件内存断言。
- **异常降级**：网络断开、端口丢失、配置非法、协议异常均不退出进程；屏幕给提示，后台自动重试。
- **屏幕**：`pygame` 直接写 framebuffer，不装 Desktop；状态变化立即重绘，另有 2Hz 兜底心跳。

---

## 2. 硬件与供电红线

| 设备 | 用途 | 要点 |
|---|---|---|
| Raspberry Pi 4B 2GB | 主控 | 散热片 + 静音风扇，封闭箱体内必需 |
| microSD ≥16GB | 系统盘 | Class 10 / A1 以上 |
| 7" HDMI 屏 | 状态显示 | 1024×600，5V USB 供电，舞台强光下可读 |
| 千兆网线 ≤3m | Pi ↔ KPA | CAT5e 以上，尽量短 |
| USB-MIDI 适配器 | 输出到 G-System | Class 兼容即可（UM-ONE mk2 / CH345 等） |
| 5 针 MIDI 线 | 接 G-System MIDI IN | 标准线 |
| 5V 3A 独立电源 | Pi + 屏 | 必须与 KPA / G-System 分回路 |

**供电红线（务必遵守）**

1. **严禁从 KPA 的 USB 口取电给 Pi**。KPA 后面板 USB-B 是 Device 口、前面板 USB-A 供电有限，带 Pi4B 会触发限流，可能导致 KPA USB 控制器复位甚至音频异常。
2. **严禁 Pi、HDMI 屏、KPA、G-System 共用一路非隔离电源**：这是典型的吉他地环路底噪来源。必须隔离，或至少用不同电源适配器。
3. HDMI 屏与 Pi 可共用一路隔离后的 5V，但总输出要 ≥3A。

---

## 3. 网络（开箱即用）

**默认方案：Pi 的 eth0 就是 DHCP 服务器，KPA 保持出厂 DHCP 设置，无需进面板改 IP。**

| 设备 | IP | 来源 |
|---|---|---|
| Pi eth0 | 192.168.10.11/24 | `setup.sh` 设为静态 |
| KPA | 192.168.10.10 | Pi 上的 `dnsmasq` 自动分配 |

`setup.sh` 会在 `/etc/dnsmasq.d/kpa.conf` 写入**单地址地址池** `192.168.10.10`（`port=0` 只做 DHCP 不做 DNS、`interface=eth0`、`dhcp-authoritative`）。专用链路上只有 KPA 一个 DHCP 客户端，因此它必然拿到这个地址，`config.yaml` 的 `kpa.host` 无需改动，也不用先查 MAC。

如需更严格的绑定，安装时可选传入 MAC：`KPA_MAC=aa:bb:cc:dd:ee:ff sudo bash setup.sh`；不传同样固定 IP，通常不必查。

验证：

```bash
ping 192.168.10.10
journalctl -u dnsmasq -n 20 --no-pager     # 应看到 DHCPDISCOVER / DHCPOFFER
journalctl -u kpa-sync -n 50 --no-pager
```

**边界**：

- eth0 上**不能再有另一个 DHCP 服务器**（例如还接着带 DHCP 的路由器）。这是 Pi ↔ KPA 专用网段，不要接入办公/家庭主网。
- 远程 SSH 安装时用 `CONFIGURE_NETWORK=0 sudo bash setup.sh` 跳过网络改动，否则 eth0 改为静态 IP 会断开 SSH；此时须自行保证 KPA 的 `192.168.10.10` 可达。
- KPA 只有 RJ45 网口，不能连 Wi‑Fi 热点；本方案不是开 Wi‑Fi AP。

**直连 vs 交换机**：首版按 `KPA ↔ Pi` 直连实现。直连在高频状态流（尤其调音表）下有丢包风险，表现与 iPad Rig Manager 直连卡顿一致。若现场出现调音表卡顿或频繁掉线，加一个 5 口无管理交换机改为 `KPA ↔ SW ↔ Pi`，上层代码无需改动。

> UDP 5727 是 Kemper 发现端口，**同一台设备上不要同时运行 Rig Manager**，否则会抢端口。本项目使用固定 IP 直连，不做发现，因此不受影响；但现场调试时若发现异常，先关掉 Rig Manager。

---

## 4. 软件依赖与 libkp 兼容性

- OS：Raspberry Pi OS Lite（Bookworm），不装 Desktop
- Python：3.11+（Bookworm 自带 3.11）
- `requirements.txt`：

```txt
pyyaml>=6.0
mido>=1.3.2
python-rtmidi>=1.5.8
pygame>=2.5.2
libkp>=0.3.0
```

**libkp 获取方式**：PyPI 直接安装 `pip install libkp`（本项目验证版本 **0.3.0**，MIT 协议，源码 https://github.com/gotwalt/libkp ）。库本身仅依赖标准库。`setup.sh` 会在项目 `.venv` 中安装，systemd 服务使用同一解释器。

**兼容性预警（必须知道）**：

- 上游仅在 **Profiler Player / 固件 14.2.1** 上验证过；**本项目目标 KPA Head 未被上游验证**。协议族据称通用，但 Head 上部分字段（实时音高、Rig 字符串等）可能缺失或频率更低。
- **必须在真实 Head 上跑通再验收**，不能基于文档假设交付。
- KPA 固件大版本升级可能破坏协议。届时等待社区跟进或重新适配 `kpa_client.py` 的 `_map()`；异常时程序会显示 `KPA 未连接` / 错误码并自动重试，不会崩溃或黑屏卡死。
- **调音表页面开关（已在真实 Head 实测确认）**：读 libkp 的 `ParamChanged(page=127, number=126)` 即 “Tuner Mode State”。实测 `value=3` = 未踩 TUNER（Performance 页），`value=1` = 踩下 TUNER 进入调音表页。只有该状态位为 1 时才切到 TUNER 界面——弹琴、strobe_active 都不会误触发。`strobe_active` 在 Head 固件上常年为 True，不可用作页面判断。
- **调音表音分（Head 实测限制）**：现场 `probe_deviance.py` 结果 `deviance_events=0`、快照 `deviance` 全为 `None`——**Head 不推送 deviance（$7C/15）**。libkp 官方协议文档明确：strobe_phase / strobe_segments 只是动画，**不能换算成音分**。因此控制器采取三级策略：① 连接后发 `send_beacon(tuner=True)` 请求推送；② 进入 TUNER 页后按 `tuner_deviance_poll_hz` 主动 `request_param(0x7C, 15)`；③ 两者都拿不到时显示 `cents --` + strobe 动画，**不显示假的 0 cents**。用 `probe_deviance_poll.py` 现场验证第 ② 步在你的固件上是否有效。
- **Amp 旋钮与名称（需现场验证）**：Gain=`state.amp.gain`、Rig Volume=`state.rig.volume` 有现成字段；Bass/Middle/Treble/Presence 不在 state 树，靠连接后主动 `request_param(0x0B, 4~7)` 读初值、`ParamChanged` 事件实时转动。Amp/Cabinet 名取 `state.amp.name` / `state.cabinet.name`。若 Head 对某地址不响应（类似 deviance 的情况），那一路旋钮不亮灯；名称抓不到则回退显示 Performance 名。程序**不画假指针、不填假名字**。
- Morph 只由 CBOR control 通道提供；control link 降级时 Morph 会停止更新，其他字段不受影响。
- **固件内存断言（已定位根因，见 4.1 节）**：KPA Head 14.2.2 长连接运行数小时后出现 `Something unexpected happened` / `_sbrk_r` / `heap_end < &stack - 44KB` 停机。现场 A/B 确认与 Pi 的 TCP 连接相关，与 beacon、旋钮、音分请求内容无关；本版已从 Pi 端消除连接抖动来缓解。

### 4.1 KPA 固件内存断言：根因与 Pi 端缓解

**现象**：KPA 运行数小时后弹出内存保护断言并停机；停掉 `kpa-sync` 服务则整晚不复现。关掉 tuner beacon 后反而更快复现，说明不是请求内容的问题。屏幕右上角 `RECONN n` 持续上涨。

**根因**：libkp 官方文档明确写着 *"Connection churn wedges the device. Not concurrency — churn."* 设备侧每次握手 / 46 条 sync burst 分配的堆不会随连接关闭而释放，反复开合 TCP 会累积到堆撞栈保留区。旧代码有四个叠加的 churn 源：

| # | 位置 | 问题 |
|---|---|---|
| 1 | `ConnectOptions()` 出厂默认 | `recycle=RecyclePolicy(max_age=600)`，每 10 分钟主动断链 + 重建 + 一次 46 条 burst |
| 2 | `_build_options()` | 主动设置 `control_reopen`，周期性重开 CBOR control link（官方默认关闭，且明确说重开节奏"故意没测"） |
| 3 | `_session()` | 内层 `while` 反复 `connect()`，与 libkp 内部 `ReconnectPolicy.stream` 重连并存、互相打架 |
| 4 | `_consume()` | 一看到 `disconnected` 就 `return`，瞬断也立刻重建整个会话（重放 burst 与旋钮初值读取） |

**本版缓解（Pi 端，全部可配置）**：

| 改动 | 配置项 | 效果 |
|---|---|---|
| 禁用会话回收 | `recycle_session_s: 0.0` | 显式传 `recycle=None`，覆盖出厂 600s 默认 |
| 不重开 control link | `control_reopen_s: 0` | 不传该参数，回到官方默认关闭 |
| 单一会话 | `_session()` 去掉内层 while | 只 connect 一次；瞬断由 libkp 内部 stream 在同一会话内自愈，不重放 burst |
| 断开宽限 | `disconnect_grace_s: 20.0` | 持续断开 20s 才退回外层单次重连，短抖动不新建 TCP |
| 退避放宽 | `reconnect_interval_s: 5.0` / `reconnect_max_s: 60.0` | 由 2s/30s 放宽，避免瞬断在短时间内反复建连 |
| 零周期主动请求 | `tuner_beacon: false`、`tuner_deviance_poll_hz: 0` | 运行期只收推送；TUNER 页识别靠 `ParamChanged(127,126)`，不受影响 |

**验收判据**：重启后 `RECONN` 数字应保持不变（只在真拔网线时才 +1）；`journalctl -u kpa-sync` 中不应频繁出现 `KPA 会话结束` / `KPA 会话重连中`。连续跑一晚不再报固件断言即视为缓解生效。

> 注意：这是**缓解**而非固件修复。上游 libkp 只在 Profiler Player 14.2.1 验证过，Head 14.2.2 属未测机型；设备侧堆泄漏本身只能由 Kemper 固件修复。本版把触发条件（连接抖动）降到最低，不要再开启 `recycle_session_s` / `control_reopen_s`，也不要加"定时自动重连"——那正好是致病原因。

### 4.2 断线检测与重连恢复（v1.2 回归修复）

v1.2 把"重建会话"收得过紧，现场出现三个回归症状：

| 症状 | 原因 |
|---|---|
| `RECONN` 指示消失 | 渲染器只在 `reconnect_count > 0` 时绘制；修完 churn 后计数归零，整块不画 |
| 拔网线后仍显示 `KPA LINKED` | 物理拔网线是 TCP **半开**，没有 FIN/RST，libkp 收不到 EOF / read error，`state().connection` 本地快照永远停在 `connected`，也不发 `Disconnected` 事件；而 v1.2 关掉了所有主动请求，没有任何东西能触发 `_on_stream_lost` |
| 插回网线也不重连 | `_consume()` 只在 `value == "disconnected"` 时启动宽限计时；libkp 内部 Backoff 让状态长期停在 `reconnecting`，该分支只计数、不计时、不 `return`；外层 `_run()` 因此永远不重建 |

修复内容：

1. **`RECONN` 常驻显示**：0 也画出来，正好作为现场验收判据（看它是否还在涨）。
2. **数据新鲜度兜底 `link_dead_after_s: 10.0`**：本会话曾收到过事件、且连续 N 秒再无任何事件 → 判定链路已死，置 `conn_ok=false`（界面切 `KPA OFFLINE`）并 `return`，由 `_run()` 退避重建。物理拔网线的唯一可检测信号就是"事件流停了"。
   - 只在 `ever_received=True` 时启用，避免 KPA 静默时误判并反复重建（反而制造 churn）。
   - 链路从 `disconnected` / `reconnecting` 恢复时重置新鲜度计时并重新等待首个事件，避免恢复瞬间被死链判定打断。
3. **`reconnecting` 纳入宽限计时**：状态持续 `disconnected` 或 `reconnecting` 超过 `disconnect_grace_s` 就退回外层重建，不再卡死在内部 Backoff 循环。
4. `stale_after_s`(3s) 先给 `DATA DELAY` 提示，`link_dead_after_s`(10s) 才切 OFFLINE 并重建。

4.2 的做法只能做到"几十秒级"恢复（`link_dead_after_s: 10s` + 5s 退避），演出中途磕掉网线不可接受。v1.3 改用链路层检测，见 4.3 节；`link_dead_after_s` 保留为**兜底**并放宽到 30s。

### 4.3 演出级快速拔插：网卡载波检测（v1.3）

**问题**：靠"KPA 不推数据"推断断线，本质上又慢又不可靠——检测精度受推送节奏限制，阈值调小会误判、误判就会重建会话，把 4.1 好不容易压下去的 churn 又放回来。

**方案**：直接读网卡载波 `/sys/class/net/<iface>/carrier`。拔线瞬间内核 PHY 层就知道（毫秒级），读 sysfs **不产生任何网络流量**，因此完全不碰 KPA、不制造 churn。

| 事件 | 检测方式 | 界面表现 | 是否重建会话 |
|---|---|---|---|
| 拔网线 | carrier 由 1→0（连续 2 次采样确认，去抖） | 0.5s 出 `DATA DELAY`，1.0s 切 `KPA OFFLINE`（大字 + `CABLE UNPLUGGED - WAITING FOR LINK`） | **否**（网线还拔着，重建必然失败） |
| 网线仍拔着 | carrier 持续为 0 | 保持 OFFLINE，不刷日志 | **否**（静默等待，零握手） |
| 插回网线 | carrier 由 0→1 且断开时长 ≥ 0.5s | 立即重建，连上即 `KPA LINKED` | **是，仅一次**（人工动作触发，`relink_retry_s=0.25s` 密集重试，窗口 3s） |
| 极短闪断（磕接头，< 0.5s） | carrier 掉一格即回 | 不闪屏 | **否**（TCP 多半已自愈，不自作主张） |
| 网线插着但 KPA 死机 | 无事件 + carrier 仍为 1 | 30s 后切 OFFLINE 并重建 | 是（`link_dead_after_s` 兜底） |
| 载波不可用（Windows / 未配网卡） | `read_link_carrier` 返回 `None` | 退回 4.2 的应用层兜底 | 按 4.2 逻辑 |

关键设计约束：

1. **拔线期间绝不重试**。这是与 4.1 防 churn 的直接呼应：网线没插回时任何 `connect()` 都必然失败，只会白白制造 TCP 握手（正是 Head 固件堆泄漏的诱因）。
2. **插回才重建，且只重建一次**。`_consume()` 在 carrier 0→1 时置 `_relink_fast_until = now + 3s` 并返回，`_run()` 在该窗口内以 0.25s 间隔快速重试，连上后立刻清窗口、恢复正常退避。这是人工拔插触发的一次性重连，不是周期性重建。
3. **去抖**。连续 `link_confirm_samples=2` 次读到无载波才认定拔线，避免 sysfs 偶发抖动引发误判误重建。
4. **有载波时不再用"事件静默"推断 `DATA DELAY`**，避免演奏间隙 KPA 不推送时底部一直闪提示。
5. **`link_iface` 必须指向连 KPA 的那块网卡**（本工程为 `eth0`，静态 `192.168.10.11` + dnsmasq 给 KPA 分 `192.168.10.10`）。配错网卡会读不到载波 → 自动降级为应用层兜底，不会误报。

时序验收（现场）：

```bash
# 拔网线：应该 0.5s 左右出 DATA DELAY，1s 左右切 KPA OFFLINE
# 插回：           应该在 1s 左右回到 KPA LINKED
journalctl -u kpa-sync -n 50 --no-pager | grep -E "载波|网线"
```

日志应有成对的「网线载波丢失」→「网线恢复（断开 N.NNs），立即重建会话」，且**拔线期间没有任何 `KPA 会话结束` 或连接重试日志**——这正是"不制造 churn"的证据。

---

### 4.4 MIDI 桥接：G-System 踩踏 → Pi → KPA（v1.4）

**接线变更**：G-System 原本接 KPA 的那根 MIDI 线，改接到 Pi 的 USB-MIDI IN。KPA 不再直接收 MIDI，所有踩踏先到 Pi。

**为什么不让 Pi 直接发 MIDI 给 KPA**：不需要。libkp 已把 KPA 的远程控制完整封装成命令（`select_slot` / `step_rig` / `step_bank` / `navigate_to` / `tuner_mode` / `tap_tempo` / `morph_*` / 踏板系列），全部走现有那条 TCP 主参数流——`send_control` 内部只调 `_enqueue`，而 `_enqueue` 只要求 `stream` 通道 OPEN，与 CBOR 控制链路无关，因此与 4.1 的防 churn 策略不冲突。多加一根 MIDI 线只会多一个故障点。

**硬约束（libkp 源码级）**：
- `send_raw()` / `send_control()` 对 **Program Change** 与 **CC48~54** 直接抛 `RigLoadRequiresNavigatorError`（`_generated.RIG_LOAD_CONTROLLERS = (48..54)`）。切音色只能走 Navigator，否则两条加载指令同时在途会让机器状态错乱。
- 效果块 / Delay / Reverb / Tap / Tuner 全部改用 libkp 原生接口，不再透传原始字节（原因见 4.5 节的现场修正）。

**现场抓包确认的 G-System 输出（ch10，2026-11-28）**：

| CC | 含义 | Pi 的处理 |
|---|---|---|
| 48 / 49 | Up / Down | `step_bank(±1)` —— **上一组 / 下一组**（`updown_mode: rig` 时才逐音色） |
| 50~54 | slot 1~5 | `select_slot(1~5)`，即 `navigate_to(bank*5+slot-1)` |
| Program Change | 音色号 | `navigate_to(program)` |
| 17/18/19/20 | 效果块 A~D | `set_effect_enabled(slot, value ≥ 64)` —— **按值下发**，不翻转 |
| 27 / 29 | Delay / Reverb | 同上（槽位 DLY / REV） |
| 30 / 31 | Tap / Tuner | `tap_tempo()` / `tuner_mode()` |
| 其他 CC（7/11 等踏板） | 连续控制 | `send_raw()` 透传，通道位改写为 1 |
| 0xFF（每条前夹一个） | System Reset | **丢弃**（不转给 KPA） |

**为什么切音色类只在 `value ≥ 64` 时触发**：G-System 的踩踏是 press/release 成对发送（127 然后 0），若两条都触发，一次踩踏会连切两次。

**效果块为什么按值下发、不做翻转**：这 6 个 CC 在 G-System 上是标准 **Toggle 模式**——踩一下发 `127`，再踩一下发 `0`，一次踩踏只发一条消息（不像 CC48~54 那样 127/0 成对）。所以 CC 值本身就是目标状态：`127` 开、`0` 关。翻转语义要多读一次 KPA 当前状态再取反，多一趟往返，而且读到旧值就会把块按反；按值写是幂等的，重复报文不会反向。`fx_debounce_ms`（默认 300ms，按槽位计）只用来吞掉偶发重复报文，正常踩踏间隔 ≥0.5s，不会误伤。

**指令有效期 `kpa.midi_action_ttl_s`（默认 1.5s）**：踩踏投递后若超过该时长仍未连上 KPA，指令直接丢弃。断线时踩的那一脚不会在重连后补执行，否则音色会跳回几秒前那一首。

**`midi.enabled` 默认改为 `false`**：桥接模式下 Pi 的 MIDI OUT 与 G-System 的 OUT 在同一根线上，继续回发 CC50~54 有形成 MIDI 环路的真实风险（G-System 转出 → Pi 再转给 KPA → 又发一次）；且踏板 LED 同步已实测无效，这条输出没有收益。要恢复旧行为改 `true`。

**副作用与风险（如实说明）**：Pi 成为脚控的唯一通道，Pi 断电/服务挂了脚上就切不了音色。演出现场建议保留一根备用的 G-System → KPA 直连 MIDI 线（拔插即可切换），或接受该风险。

---

### 4.5 桥接首轮实测修正（v1.4.1）

v1.4 上线后现场反馈三件事：CC50~54 正常；CC48/49 是"上一个/下一个音色"而不是"上一组/下一组"；CC17~20、27、29、30、31 踩了没有任何反应。逐条定因：

| 现象 | 根因 | 修正 |
|---|---|---|
| CC48/49 逐音色 | v1.4 默认 `updown_mode: rig`，走的是 `step_rig(±1)` | 默认改 `bank`，走 `step_bank()`；libkp 内部即 `step_rig(±BANK_SLOTS)`，正是"整组跳、保住当前 slot" |
| 效果块 / Delay / Reverb 无反应 | 透传的是 G-System 的原始字节 `0xB9`（ch10），而 libkp 自己的控制消息一律用 `CC_CHANNEL = 0`（MIDI 通道 1）发送，且走同一条 stream 通道切 slot 是有效的 → **KPA 参数流按通道 1 认消息，ch10 的原始字节被丢弃** | 改用 `set_effect_enabled()` 走参数写，库自己决定通道 |
| Tap / Tuner 无反应 | 同上（`0xB9 0x1E`、`0xB9 0x1F` 被丢） | 改用 `tap_tempo()` / `tuner_mode()` 原生控制 |
| 未知 CC（踏板类） | 同上 | 保留透传，但把状态字节通道位改写为 `midi_in.kpa_channel`（默认 1）；`0` = 不改写 |

判断依据是**内部一致性**：Navigator 发出的 CC47 + CC50~54 用的就是通道 1，而切 slot 在你这台 Head 上是生效的；同一通道、同一 socket，说明设备认的是通道 1。若现场想验证，把 `kpa_channel` 改成 `10`（与 G-System 相同）再踩音量踏板，两者对比即可；效果块/Tap/Tuner 不受该项影响，它们已不走原始字节。

---

### 4.6 效果块改为按值下发（v1.4.2）

v1.4.1 把 CC17~20/27/29 当成"只发 0"的踏板，用"读当前状态再取反"实现开关。二次抓包（每路踩 4 下）推翻了这一假设：

```
 3.012s CC ch10 cc=17 value=0      <- 第 1 脚
 5.132s CC ch10 cc=17 value=127    <- 第 2 脚
 6.243s CC ch10 cc=17 value=0      <- 第 3 脚
 7.597s CC ch10 cc=17 value=127    <- 第 4 脚
```

四脚四条消息、值严格交替，且相邻两脚间隔 0.7~2s——这是标准 **Toggle 踏板**的行为（踏板自己记住开/关，每次踩踏只上报新状态），不是 press/release 成对。对比 CC48/49：每脚都是 `127` 紧跟 `0`（约 0.2s），四条消息才是一脚。

| 项目 | v1.4.1（错） | v1.4.2（正） |
|---|---|---|
| 语义 | 翻转：读 `state().effect(slot).on` 再写反值 | 按值：`value ≥ 64` → 开，否则关 |
| 依赖 | 需要先读到 KPA 当前状态 | 不读状态，直接写目标值 |
| 重复报文 | 会被翻转两次（靠去抖兜） | 幂等，写两次仍是同一个状态 |
| 第一脚 | 若 KPA 本来是开，值 0 反而被读成"关→开" | 值 0 就是关，行为与踏板指示一致 |

代码改动：`midi_in.decode()` 返回 `("fx", (槽名, 是否开启))`；`KpaClient._apply_actions()` 直接 `set_effect_enabled(slot, on)`，不再调用 `model.state()`。`midi_in.fx_mode` 配置项随之废弃（旧配置留着只会打印一条提示，不影响启动）。

**这也顺带解释了一个 v1.4.1 无法解释的现象**：翻转语义下，只要 G-System 与 KPA 的状态不同步（换了 rig、手拧了面板上的块），踩第一脚的结果就不可预测——现在按值下发，值与踏板指示灯永远一致。

---

### 4.7 日志轮转权限（v1.4.3）

v1.4.2 上机后 journal 里刷出一屏：

```
--- Logging error ---
Traceback (most recent call last):
  File "/usr/lib/python3.13/logging/handlers.py", line 121, in rotate
    self.rotate(self.baseFilename, dfn)
PermissionError: [Errno 13] Permission denied: '/var/log/kpa_sync.log' -> '/var/log/kpa_sync.log.1'
```

**根因**：`RotatingFileHandler` 轮转靠 `rename`，而 rename 改的是**目录项**，需要 `/var/log` 目录本身的写权限。`/var/log` 归 root 且 0755，服务用户 `admin` 即使拥有 `kpa_sync.log` 也改不了名。日志一满 `max_bytes`（1MB），此后**每写一条**日志都会再试一次、再失败一次，于是 journal 被 traceback 刷满，而磁盘上的日志再也不滚动。

这也解释了为什么"以前没事"：WARNING 级别下 1MB 要攒很久，MIDI 桥接上线后日志变多才撞到阈值。

| 层面 | v1.4.3 的做法 |
|---|---|
| 根本解（setup.sh） | 建 `/var/log/kpa_sync/` 并 `chown` 给服务用户，日志改为 `/var/log/kpa_sync/kpa-sync.log`；旧路径的文件自动迁入 |
| 代码兜底（main.py） | `setup_logging()` 先判目录是否可写，不可写就退回 stderr-only；`SafeRotatingFileHandler` 在轮转失败时**原地截断**继续写，只在第一次打印一句提示 |
| 配置 | `logging.file` 改新路径；`max_bytes`/`backup_count` 语义不变 |

代价说明：兜底路径下会丢历史日志（截断而非归档），但当前日志不丢、journal 不刷屏。只要按 setup.sh 装好目录，走的就是正常轮转。

### 4.8 Performance 名称与调音页改版（v1.4.5；地址修正 v1.4.6；换组保持 v1.4.7）

**① 标题下的 performance 名称**

屏幕大字是 `003-01 Cornford GG clean`（bank-slot + rig 名），但演出时更想一眼看到这组音色属于哪套 performance，例如 `Guthrie amps`。

难点在数据源：libkp 0.3.0 的 state 树只有 `rig.name` / `amp.name` / `cabinet.name`，**没有 performance 名称**（协议里 bank 只是编号）。设备本身支持按扩展地址读字符串（`$47`），地址是 **5×7bit 编码后的平铺值**（等价于 `page*128 + number`）：

| 地址 | 内容 | 报文（产品字节用 libkp 默认 `0x00`） |
|---|---|---|
| **`0x4000`** | 当前 performance 名称（本工程用的就是它） | `F0 00 20 33 00 7F 47 00 00 00 01 00 00 F7` |
| `0x4001`~`0x4005` | 该组 5 个 slot 的 rig 名 | 末字节 `01`~`05` |
| `0x4B00`~`0x4B0E` | libkp 的"组预览"页（page 150）rig/amp/cabinet 名 | 备选，仅供核对 |

> **踩过的坑（v1.4.6 修正）**：v1.4.5 把地址写成 `0x10000`，现场日志是
> `RequestTimeoutError: no reply to the request at address 65536 after 300 ms` ——
> 设备完全不应答。`0x10000` 等于 `1<<16`，而协议里这一组是 `1<<14 = 0x4000`；
> 报文会变成地址段 `00 00 04 00 00`（错误）而不是 `00 00 01 00 00`（正确）。
> 教训：**Kemper 的扩展地址只能按 5×7bit 分组推算，不能按"1 后面加零"猜**；
> 单元测试现在直接断言地址段的字节，防止再改回去。

所以客户端在**换组或首次连接**后发一条 `$47`（请求扩展字符串），把回包缓存下来：

- 只在 perf 变化时读，不周期轮询——KPA 的敌人是连接抖动，不是读参数，但没必要一直问；
- **换组后先等 `perf_name_after_bank_s`（默认 1.2s）再发第一个请求**：切组瞬间 KPA 正在加载 rig、参数流刷满链路，此时 300ms 必超时；
- 失败按 `3s / 6s / 12s / 20s` 递增重试，超过 `perf_name_max_attempts` 后转**每分钟兜底一次**，永不彻底放弃；
- 换组时**不清空**旧名字，只标成"待刷新"（界面画暗绿色），读到新名字再转亮——整行消失比暗一两秒更像服务挂了；
- 现场想先确认固件是否响应，跑 `probe_perf_name.py`：它先做**基准检查**（读 Rig Volume / Rig Name，能区分"通道不通"和"地址不对"），再把 `0x4000` 与 `0x4B00` 两组地址全试一遍。若基准检查也失败，用 `--product 2` 再对比一次（协议文档写 Profiler 的产品字节是 `0x02`，而 libkp 用的是 `0x00`）。

> **踩过的坑（v1.4.7 修正）**：v1.4.6 换组后名字会**永久消失**，必须
> `systemctl restart` 才能找回。三个原因叠加：换组瞬间清空名字、首个请求
> 撞上 rig 加载（300ms 超时）、`max_attempts=3` 之后彻底放弃。现在改成
> "延迟首读 + 递增重试 + 暗色占位 + 兜底重试"，切组后约 2 秒内名字自动更新，
> 读不到也不会消失。

**字号可调**：performance 名称、Amp/Cabinet 的值都不用改代码，改 `display.font_perf_px` / `display.font_amp_px` 写死即可（`0` = 按屏高自适应）；Amp 面板高度会按字体实高自动撑开，不会压到面板边线。

> **坑：配置里的 px 是"字号"，不是屏幕上的"字高"**（v1.4.7 现场踩过）。
> `display.font_path` 默认指 `/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf`，但
> Raspberry Pi OS **Lite 默认不装这个字体**，`_font()` 找不到文件就会回退 pygame
> 内置的 `freesansbold`，而该字体字高只有字号的 **50%**（DejaVu 是 72%）。
> 于是"配 32px、屏上只有 16px"，怎么调都显得小，且没有任何报错。
> 内置字体下的实测字高（1360×768）：

| 字号 | 36 | 40 | 46 | 52 | 56 |
|---|---|---|---|---|---|
| 内置字体字高 | 17px | 20px | 23px | 26px | 28px |
| DejaVu 字高 | 26px | 29px | 33px | 37px | 40px |

> v1.4.7 起 `renderer.py` 在首次回退时会打一条 WARNING（含换算提示），
> `setup.sh` 也会在字体缺失时提示。想恢复"常规比例"，装一次字体即可：
> `sudo apt-get install -y fonts-dejavu-core`——注意这会让**全屏所有文字**一起
> 变大变细（约 +44%），布局需重新确认；只调某一行字大小时，直接按上表把字号填大。


**② 调音页只留"准/不准"**

旧版调音页有三行诊断文字（`cents -3 cents`、`HEAD: NO DEVIANCE - STROBE ONLY`）。演出时看屏幕的人只关心准不准，这些都是噪声，v1.4.5 全部删掉，改为**图形语言**：

- 指示条中间画一段**绿色准音区**（半宽 `tuner_in_tune_cents`，默认 ±5 cents）；
- 指针压进绿区：指针由暗黄转**明黄**（`color_warn_hot`，默认 `#FFD400`）并加宽到 14px、补 2px 白描边，绿区同时提亮；
- 指针在绿区外：绿区保持半亮绿（目标窗口），指针暗黄细条；
- 中间的白色竖线标出正中位置，`FLAT` / `SHARP` 保留。

**注意判定依据是"位置"不是 cents**：本机 Head 不推送 deviance（`tuner_cents_valid` 恒 False），若按 cents 判高亮，这段逻辑永远不会触发。所以 `_draw_tuner` 用指针实际像素位置与绿区比较（`abs(marker_x - w//2) <= half`），有音分和没音分两种情况下都能亮。

> 7 寸屏上"指针变绿"是错的选择：绿指针压在绿区上等于消失。v1.4.8 改成明黄 + 白描边，黄绿互为补色，缩略一眼可见。

### 4.9 整晚运行后 RECONN 涨到 23：静默误判与重建上限（v1.4.9）

**现象**：2026-11-29 放一晚，屏幕 `RECONN 23`，KPA 又弹 `_sbrk_r` 堆断言。当晚没有任何操作、没拔线，服务也没重启过。

**根因**：

1. **"事件静默"被当成"链路已断"**（主因）。`link_dead_after_s: 30` 的兜底判据是"30 秒没收到任何 KPA 事件"。但整晚没人碰设备时，KPA 本来就不推送——静默恰恰是正常状态。旧逻辑一旦判定就 `return`，外层重建整个会话（握手 + 46 条 sync burst），于是"越安静越重建，越重建越给固件添堆"。
2. 重建本身没有节流（常规退避 5s 起翻倍、封顶 60s，连上即重置回 5s），所以只要第 1 条持续触发，就会以 5~60 秒的节奏整夜握手。

`RECONN` 的 23 是 `_reconnects` + `_session_rebuilds` 的和；此前它被误读成"偶发"，实际是定时器在无人值守时自己跑出来的。

**本版改动**：

| 改动 | 配置项 | 效果 |
|---|---|---|
| 静默先探活 | `link_dead_probe: true` | 有载波时先读一次 `$41` Rig Volume；有应答就只刷新计时，**绝不动会话**；连续 2 次探不到才判死 |
| 原因可追溯 | — | 每次重建日志都带原因（`网线恢复` / `事件静默 Ns 且探活失败` / `libkp reconnecting 超过 20s`）与"近 1 小时第 N 次"，不必再靠时间线反推 |

**刻意没做：重建次数上限。** 起初加了"每小时最多 4 次 + 900s 冷却"，试算后发现它会在最需要的时候把能力锁死：设备重启后如果 Pi 正在冷却期，屏上会一直显示 OFFLINE 等到冷却结束——演出中不可接受。抖动的**起因**是静默误判，探活已经把它堵在源头；重连能力必须保持随时可用。次数只写日志、不参与限流。

**为什么探活比重建划算**：一次 `$41` 读请求只占一个参数通道来回；重建会话要 TCP 握手 + 46 条 burst + 重读六个旋钮初值。前者对 KPA 固件几乎无成本，后者是堆泄漏的唯一已知来源。**判断"死没死"要用手电筒照一下，不是把房子推倒重建。**

**验收判据**：整晚不操作，`RECONN` 应停在 0；真断线时仍应在 1s 内恢复；日志里每条 `会话结束` 都带原因。

### 4.10 那 23 次的真凶：600 秒周期（v1.5.0）

同一晚的日志摊开看，`KPA 链路 reconnecting` 出现的时刻是：

| 时刻 | 距上一次 |
|---|---|
| 01:34:09.394 | 距会话建立 600.2s |
| 01:44:15.262 | 605.868s |
| 01:54:21.070 | 605.808s |
| … 共 23 次，直到 05:16:14 | 每次 605.8s |

**600 秒不是随机数**：libkp 的 `SESSION_MAX_AGE_MS = 600000`，即 `RecyclePolicy` 的出厂默认——每 10 分钟主动断链重建一次，附一次 46 条 burst。第一个间隔正好 600.2s（年龄计时器到点），之后每个 605.8s ≈ 600 + 5.8s，多出来的 5.8s 与 libkp 首次重开的 5s 退避吻合（重开的第一次几乎必失败，设备还没放掉旧 socket）。

05:16:52 之后日志变成 `ConnectError [Errno 113]`，`ping` 100% 丢包——固件彻底停机，网络栈也没了。**23 次握手就是 23 份不归还的堆，攒到 05:16 顶穿。**

两个候选一度无法区分：libkp 在替我们回收，或者设备自己在 600s 时掐断。v1.5.0 先让它自己说话——建连时打印 `会话回收策略：…`，收到 `SessionRecycled` 时单独记一条 `libkp 主动回收会话（本会话已存活 …s）`。

**现场一查就定了**：

```
kpa_client.py:354:  recycle = RecyclePolicy(max_age=recycle_age) if recycle_age > 0 else None
config.yaml:146:    recycle_session_s: 0.0
```

`recycle=None` 时 libkp 根本不 spawn 年龄回收任务（`model.py:1047`），所以 **600 秒来自设备侧**：KPA 在"客户端 600 秒没发过任何报文"之后主动关掉这个会话。修法因此不是压重建，而是别让它觉得我们走了——见 4.11。

---

### 4.11 空闲保活：每 240 秒说一句话（v1.5.1）

判断依据来自同一份日志的**参照点**，而不是周期本身：

| 会话 | 最后一次客户端报文 | 会话中断时刻 | 差 |
|---|---|---|---|
| pid 2279 | 01:24:09（`$47` 读名字） | 01:34:09.394 | **600.0s** |
| pid 2279（重连后） | 01:34:15 左右握手完成 | 01:44:15.262 | 605.9s |
| pid 2154 | 01:11:07（换组） | 未中断（01:14:09 被重启，只隔 182s） | — |

三个点都吻合"**从最后一次客户端报文起算 600 秒**"，而不是"从建连起算"：pid 2154 建于 01:03:23，若按建连计时，01:13:23 就该断，但它活到 01:14:09 被 `systemctl restart` 杀掉，中间没有任何 `reconnecting`。

所以改动是**加一句话，不加限制**：

```yaml
keepalive_idle_s: 240.0    # 每 4 分钟读一次 $41；0 = 关闭
keepalive_beacon: true     # 同时发一条 tuner=False 的 beacon（走 stream 写通道）
```

- 内容只是 `$41` Rig Volume 一次读 + 一条 `init=False` 的 beacon，**不改设备状态、不重扫参数树、不动会话**；
- 读成功顺手刷新静默计时，所以它同时也是探活，不会再触发"静默 30s 判死"；
- 读失败**不升级**成重建（只记一行日志，交给 libkp 的 stream 判链），避免又造出"读不到就推倒会话"的老毛病；
- 日志只在第 1/10/20… 次打一行，不会刷满 journal。

240s 相对 600s 留了 2.5 倍余量：即使设备计时器有几十秒抖动，也不会漏拍。一年下来多出的流量是 15 条/小时，可以忽略，而省掉的是每小时 6 次握手。

**验收判据**：整晚不操作，`RECONN` 停在 0，日志里每 4 分钟一行 `空闲 Ns，已发保活第 k 次`，**不再出现** `KPA 链路 reconnecting`。若仍出现，说明设备掐流与时间无关（例如按字节数或按连接年龄），则退一步用 `sync_burst: false` 把单次重连的代价压到 1 次握手。

**实测（2026-11-30 00:05 → 23:44，v1.5.6，空闲为主）**：进程连续运行 **23 小时 38 分**，屏幕 `RECONN` 全程 **0**；保活第 1~350 次，`00:09:29 → 23:25:47` **严格每 40 分钟一行、一次不缺**（日志只打第 10 次，缺行即代表事件循环卡过）；`grep -cE 'reconnecting|会话结束|无应答'` = **0**。当天另有 70 脚踏板操作、4 次换 rig，`写入未生效` 与 `效果块对账` 均为 0。

> 一个易误读点：`grep -E '会话回收'` 会命中启动那行 `会话回收策略：已禁用（recycle=None…）`。它是**正常启动信息**，不是故障；要查真正的回收事件请 grep `libkp 主动回收会话`。

### 4.12 顶部 TAP 拍灯（v1.5.2）

位置：屏幕右上角 `RECONN` 文字左边，直径约 10px 的实心圆（`1024×600` 下垂约 2mm），刻意做小，不抢主界面。

两个用途：**节拍参考**，以及**"设备还在推数据"的旁证**——它由 FAST 块驱动，灯不闪说明事件流停了，比翻日志直观。

灯态来源是 `libkp.BeatPulse`（`on` = value != 0），**不是**按 BPM 自己算相位：

| 方案 | 后果 |
|---|---|
| 跟随 BeatPulse | 与 KPA 面板同一路信号，中途改 tempo、切换不同 BPM 的 rig 都不错拍 |
| 本地按 BPM 算相位 | 只要 tempo 在运行中变了，相位基准就错，灯与设备长期不同步 |

兜底只有一条：`tempo_bpm` 已知（事件 `TempoBpm` 或快照 `rig.tempo_bpm`）且连续 **2.5 拍**没收到任何脉冲时，按 BPM 本地补一个 120ms 短闪。理由是这颗灯首先是"设备还在正常工作"的指示，灯死掉就失去意义；但**BPM 未知时绝不闪**——那是编一个不存在的节拍。补拍的相位取自最后一次真实脉冲，所以恢复推送后不会跳变。

```yaml
tap_led: true          # false = 完全不画这颗灯
tap_led_scale: 0.34    # 半径 = small_px × 该系数（7 寸屏 small_px≈15 → 半径 5px）
```

灭态保留 30% 亮度而不是全黑：全黑会让灯不闪时被当成"界面缺一块"，和 v1.2 之前 `RECONN 0` 整块消失被误判为功能损坏是同一类问题。

![TAP 灯亮](docs/tap-on.png)

节拍事件走单独通道推送，**不触发完整 `_map()`**：120 BPM 下每秒 4 个脉冲，每次都去查 8 个 effect 槽毫无意义。

---

### 4.13 效果块状态同步：设备会推，别用本地记账遮住它（v1.5.3）

现场最初的现象是：踩踏板音色确实变了，但屏幕上 A/B/C/D/X/MOD/DLY/REV 八个方块不跟着亮灭。

**结论与最初的判断相反：Head 会把 `set_effect_enabled` 的结果推回来。** 2026-11-29 17:33 的现场日志，A / DLY / REV 各踩"关"和"开"，六条诊断全部 `已回推`，`设备侧效果块变化` 与诊断在同一秒一一对应，`is_empty=False`、`type=Noise Gate 4:1 / Legacy Delay / Legacy Reverb`。0.5s 内必定到达。

所以正确做法是**让设备值直接驱动屏幕**。v1.5.3 中间版本先用过"本地记账永久优先"，那是错的：

```python
stomps[semantic] = local if local is not None else device_on   # 错
```

在设备不推的前提下这叫兜底；在实际会推的前提下这叫**遮蔽**——用户在 KPA 面板上手动开关效果块，设备推了新值，local 还停在旧值，屏幕就永远不动。屏幕说谎比屏幕不动更糟。

最终实现是"过渡窗口"：

| 状态 | 行为 |
|---|---|
| 踩下瞬间 | local 立即生效，方块不用等 0.5s 轮询就亮（实测提前约 400ms） |
| 设备回推且值一致 | **立刻删除 local**，交还设备控制 |
| 超过 `stomp_echo_hold_s`（默认 3.0s）仍不对齐 | 交还设备值并打 WARNING：宁可显示真实状态，不要长假灯 |

现场验证（2026-11-29 17:37，pid 3324）：

```
屏幕收到 stomps 变化：{'delay': True}      ← 踩踏板
屏幕收到 stomps 变化：{'delay': False}
屏幕收到 stomps 变化：{'x': True}          ← KPA 面板按键控制 X
屏幕收到 stomps 变化：{'x': False}
```

第二组是决定性证据：X **没有** MIDI CC 映射（`FX_SLOTS` 只有 17/18/19/20/27/29），屏幕照样跟——这条路径完全是"设备推 → 快照 → `_map` → 屏幕"，中间没有任何本地记账。也就是说，只要设备推，即使某个槽没有踏板映射，屏幕也能正确显示。

排查用的两条日志现在默认关闭（每踩一脚会刷 2~3 行 WARNING，演出时无价值）：

```yaml
kpa.stomp_echo_diag: false      # FX 回显诊断 + 设备侧效果块变化
display.stomp_draw_diag: false  # 屏幕收到 stomps 变化
```

复查时两项都改 `true`。诊断的判定必须三点对比（下发前 / 下发值 / 0.5s 后），只看"下发值和后值相等"会得到假阳性——现场那条 `下发 DLY=False，0.5s 后 on=False → 已回推` 就是踩在了本来已经灭的槽上，零信息。

---

### 4.14 不能只靠推送：让程序主动去问（v1.5.4）

2026-11-29 晚排练再次出现，且现象被说得很清楚：

> 踩踏板切效果、控制 stomps，KPA 都能正常执行；换音色（整组或单槽）屏幕也同步。**唯独单独开关一个 stomp，KPA 收到了，树莓派屏幕没反应。**

这三句话把范围压得很窄。换音色能同步 = 事件流、`_map`、状态推送、屏幕重绘全都正常；KPA 能执行 = 命令确实发到了设备。剩下的只可能是"屏幕用到的那个值没有变"。而 `_map` 读的是 **libkp 的本地快照**，不是设备——设备一旦不再推 `EffectChanged`，快照就冻在最后一次的值上，而且**不会报错**：在快照里，"值没变"和"没收到更新"完全一样。

v1.5.3 有三处会在这种情况下把屏幕钉死或打回旧值，本版全部改掉：

| 位置 | 旧行为 | 为什么是错的 | 现在 |
|---|---|---|---|
| `_map` 的过渡窗口 | 3s 后"交还设备值" | 那个"设备值"正是冻住的旧值，等于踩完 3 秒把方块弹回去 | **保持本地值**，改由回读裁决，只告警一次 |
| `_forget_fx` 触发条件 | (perf, slot) 一变就清空 | 设备瞬时读不到 bank/slot 会给 0，这个抖动也会被当成换 rig，刚点亮的方块立刻被抹掉 | 只在**换到另一个确定的 rig**（两值都 > 0 且不同）时清 |
| `EffectChanged` 处理 | 无条件丢弃本地回显 | 推送不稳时设备可能先重发一条旧值，一下就把方块打回去 | 只在快照与本地**一致**时交还，其余交给回读确认 |

光改这三处还不够——根子是"只能被动等推送"。所以本版让程序能主动去问：

```
$41 请求 page×128+3     page: A=50 B=51 C=52 D=53 X=56 MOD=58 DLY=60 REV=61
```

它是效果块的开关状态，而且 libkp 的 `request_param` 文档明确写着应答会 `folds into the tree`——一次读请求同时拿到真值**并修好被冻住的快照**。三处使用：

1. **踩下后回读**（`stomp_confirm_s`，默认 1.0s）：确认这次写入真的落到了设备上。推送正常时它冗余；推送断掉时它是唯一能在一秒内把屏幕校正过来的手段。若回读与写入不符，再等 0.6s 复读一次才以设备为准，避免把"设备慢半拍"误判成"指令丢了"。
2. **周期对账**（`stomp_poll_s`，默认 4.0s）：把 8 个槽读一遍，发现与快照不一致就打一行
   `效果块对账：设备值变了但没推给我们 {'dly': 'True→False'} —— 已按设备值刷新屏幕（屏幕此前停在旧值，最多晚 4s）`。
   这条日志就是"推送漏了"的直接证据，不用再靠猜。四种措辞不要混读：
   - `建连 Ns 首轮校准`：刚连上，burst 初始值与实际状态对不齐，**正常**，不是故障；
   - `快照陈旧（该槽此前按本地回显显示）`：屏幕本来就是对的（回显值 = 设备值），只是快照落后；
   - `与本轮对账擦肩（设备推送恰好在取快照后才到）`：推送在"取快照"和"读回"之间到达，屏幕最多错不到 1s，**不是掉推**（v1.5.6 新增）；
   - `设备值变了但没推给我们`：这才是真漏推，屏幕此前停在旧值，最多晚一个对账间隔。
3. **读不通就退避，不放弃**：连续 3 轮无应答把间隔退到 16s、8 轮退到 60s，但仍会一直试。早先写过"连续 3 轮就永久停"，那是个错误——一旦停掉，设备后来又"不说话"，屏幕就又冻住了，而这正是本版要治的病。

两条刻意的自我约束：

- **跳过刚踩过的槽**（本地回显有效期内）。这时设备可能还没处理完，抢着读会读到旧值，把屏幕打回原状态——那是自伤。
- **调音页期间让路**。调音页 20Hz 读 strobe，主界面本来也不显示，没必要争同一条请求通道。

另外新增 `stomp_trace`（默认 `true`）逐个踩踏留痕，因为现场日志级别是 WARNING，`log.info` 看不见：

```
效果块指令：A → 开（本地回显 A=True，semantic=a）      ← 走了效果块分支
透传原始 CC：b9 1b 7f（未经效果块映射，屏幕不会主动回显）  ← 走了透传分支（CC 没匹配上）
换 rig（(1, 1) → (1, 2)），丢弃效果块本地回显
```

踩一下就能分辨"命令有没有经过映射"。演出前可置 `false`。

---

### 4.15 回读确认的"陈旧期望值"误报（v1.5.5）

v1.5.4 上了回读确认后，第一次排练就打出 12 条 `效果块 X 写入未生效：想要 …, 设备回读 …（踏板指令可能丢了）`。**这 12 条全是假警报，一条指令都没丢。**

原因不在设备，在确认函数自己的时序：

```
22:44:09.624  踩 A → 开      确认捕获 want=True，开始睡 1.0s
22:44:10.224  踩 A → 关      确认还在睡
22:44:11.293  确认醒来并复读  得到 False，拿去比 want=True → 判定"写入未生效"
```

等待是 `stomp_confirm_s`(1.0s)，不符再等 `stomp_confirm_retry_s`(0.6s) 复读，合计 **1.6s**；而连踩同一槽的间隔只有 0.5s。它读到的是**后一脚**的结果，却拿去比**前一脚**的期望值——正常连踩被判成丢指令。日志里每一条都落在相反指令之后 1.6~1.8s，可以逐条算出来。

修法是给指令编号：

- 每次踩踏 `_stomp_cmd_tick += 1` 并记到 `_stomp_cmd_seq[slot]`；
- 确认在 sleep 之后、复读之后各校验一次序号，**不一致就静默作废**（不告警、不改屏幕、不动本地回显）；
- `_forget_fx` 清空序号表，等于换 rig 时作废全部在途确认（它们读的是新音色的槽，比旧音色的期望值只会误报）；
- 顺带省请求通道：确认醒来先看内存快照，若已等于期望值（设备已推回，或本来就是这个值、写入幂等）就直接交还，不发 `$41`。

**教训**：带延时的异步校验要带"期望值的有效期"，否则它会把两次操作的结果混在一起判断。凡是"捕获一个值 → 睡一会儿 → 拿它比"，都要问一句"睡醒时这个值还成立吗"。

现场验证（2026-11-29 22:53）：连踩 A/B/C/DLY/REV 数十次，屏幕方块逐脚跟随，`grep -cE '写入未生效'` 返回 `0`。

---

### 4.16 连踩时的一秒闪回：确认在 await 之后才落地（v1.5.6）

v1.5.5 之后还剩一个尾巴。2026-11-29 23:43 的排练日志：

```
23:42:59.953  效果块指令：A → 关（本地回显 A=False）
23:43:00.981  效果块指令：A → 开（本地回显 A=True）
23:43:00.982  设备侧效果块变化：A True→False（设备推送）
23:43:01.896  设备侧效果块变化：A False→True（设备推送）
23:43:02.048  效果块对账：设备值与本地快照不一致 {'a': 'False→True'} —— 设备推送已中断，已按设备值刷新屏幕
```

**结论：推送没断，屏幕也没真错，这条"推送已中断"是误判。** 但误判背后有一个真 bug。

一、`A True→False` 出现在 `A → 开` 之后 **1ms**，是前一脚（关）的推送迟到；`False→True` 在 0.9s 后到，是后一脚的推送。两次推送都在，只是各慢约 1s。

二、对账为什么报漂移？对账是**先取一次快照（before）再发 `$41`**。如果设备恰好在两者之间推来这次变化，`before` 还是旧值、读回已是新值，就记成一次漂移。这种"擦肩"漂移屏幕最多错不到 1s，和"掉推"完全是两件事。

三、为什么当时屏幕"本来就对"却还是报了掉推？因为前一脚的**回读确认**把后一脚的本地回显抹掉了：

```
23:42:59.95  踩 A → 关   本地回显 False，序号=1，确认开始睡 1.0s
23:43:00.98  踩 A → 开   本地回显 True，序号=2
23:43:00.95  前一脚的确认醒来：快照还是 True（推送没到）→ 发 $41 读设备
23:43:01.0   读回 False == want=False → 直接 pop 本地回显、on_state(A=False)
             ↑ 后一脚刚点亮的方块被打回旧值（约 0.9s）
```

`_superseded()` 原本只在**睡醒时**和**复读等待后**各查一次，而 `await self._read_stomp(...)` 本身是一次几十到几百毫秒的 await——序号就在这段里被改写，却没人再查。于是旧结论照常落地：抹掉新回显、把旧值推给屏幕，顺带让下一轮对账失去本地回显这层掩护。

修法（v1.5.6）：

- 确认函数在**每一个 await 之后**都复查序号（读回之后、复读之后各一处），被接管就静默返回，不 pop 回显、不 `on_state`；
- 对账新增"擦肩"措辞：若漂移的槽在近 1.5s（或半个对账周期）内观测到过设备翻转，日志写成 `与本轮对账擦肩（设备推送恰好在取快照后才到）—— 已按设备值对齐，屏幕本来就对（无需处理）`，不再说"推送已中断"。**只有所有漂移槽都符合才算擦肩**；有一个是沉默的漂移，仍旧按掉推报。

**教训**：`_superseded()` 这类"有效期检查"要跟着**每一个 await 点**走，而不是跟着"函数入口"。异步函数里两次 await 之间就是别人改状态的机会。

现场验证（部署 v1.5.6 后待测）：连踩 A/B/C/DLY/REV 数十脚，屏幕逐脚跟随、无闪回；`journalctl -u kpa-sync --since '今天起' | grep -cE '写入未生效|会话结束|reconnecting|无应答'` 应为 `0`，对账日志不再出现"设备推送已中断"（擦肩会写成"擦肩"）。

---

### 4.17 HDMI 热插拔后"分辨率不对"：fd 不失效，几何会变（v1.6.0）

**现象（2026-12-06 现场）**：屏幕面板原生 1360×768。运行中把 HDMI 线拔下再插回，画面变成"只刷出左上角一块"——大标题还在，右侧的 D、REV 方块和底部整行被裁掉，看起来像分辨率设错了。

**根因**：KMS 在 HDMI 重新连接时会重新协商模式，`/dev/fb0` 的 `var screeninfo` 随之变化，但**已经打开的 fd 照旧有效、不报错**。进程只在启动时读了一次尺寸，于是：

- 离屏 `Surface` 仍是旧几何，布局也按旧宽高算；
- `present()` 按旧 stride 整块 memcpy，只覆盖了新 fb 的前半部分。

两者叠加就是"左上角一块"。这不是屏参问题，是进程没跟上模式切换。

**修法（v1.6.0）**：每 `display.fb_recheck_s`（默认 1.0s）用 `FBIOGET_VSCREENINFO` 重读一次 `(width, height, bpp, vwidth)`，四元组任一变化就重建：新开 `_Framebuffer` → 成功后关旧的（热插拔瞬间新 fd 可能开不出来，先关旧的就连最后一帧都没了）→ 新建 `Surface` → **清空字体缓存**（字号按 `h/600` 缩放，模式变了必须重算）。日志：

```
显示几何变化 (1920, 1080, 16, 1920) → (1360, 768, 16, 1360)（HDMI 热插拔或模式切换），重建绘制缓冲
显示已按新几何重建：1360x768 16bpp（热插拔自愈，无需重启服务）
```

**验证**：运行中反复插拔 HDMI 3~5 次，每次都应出现上述两行、画面立即满屏且八个方块齐全；`RECONN` 不受影响（显示与 KPA 链路互不相干）。

**但是：程序只能"跟着 fb 走"，管不了 KMS 选哪个模式。** 现场又发现第二种表现——`/sys/class/graphics/fb0/virtual_size` 报 `1360,768`，屏幕却只显示 1024×768 的残缺画面（右侧 336 列根本没被扫出去）。这次连重启服务都没用，说明 fb 缓冲是 1360×768 而 **CRTC 卡在 1024×768**，纯系统层。

根因：HDMI 热插拔瞬间读不到 EDID 时，KMS 回落到默认 1024×768；此刻 fbdev 缓冲与扫描模式脱节，程序写哪里都不对。

**现场处置（2026-12-06 已验证有效，纯系统配置，不涉及代码）**——把这块屏的 EDID 固化给内核，让它永远读到同一个身份：

```bash
# 1) 必须在"画面正常"时导出，否则拿到的是全 0 假 EDID
sudo mkdir -p /lib/firmware/edid
sudo cp /sys/class/drm/card1-HDMI-A-1/edid /lib/firmware/edid/panel.bin
ls -l /lib/firmware/edid/panel.bin                # 必须是 256 字节
od -An -tx1 -N 16 /lib/firmware/edid/panel.bin    # 应以 00 ff ff ff ff ff ff 00 开头

# 2) cmdline.txt 必须单行：这条 sed 在行尾追加，不会换行
sudo cp /boot/firmware/cmdline.txt /boot/firmware/cmdline.txt.pre-edid
sudo sed -i '1s|$| drm.edid_firmware=HDMI-A-1:edid/panel.bin|' /boot/firmware/cmdline.txt
cat /boot/firmware/cmdline.txt
sudo reboot
```

连接器名以 `ls /sys/class/drm/` 为准——Pi 4 上是 **`card1-HDMI-A-1`**（`card0` 是 v3d 渲染节点，`card1` 才是显示控制器）；内核参数里只写 `HDMI-A-1`，**不带** `card1-` 前缀。

结果（2026-12-06 22:35 现场确认）：重启后 `virtual_size` 恒为 `1360,768`、`modes` 首项恒为 `1360x768`，清理重复参数后再次重启、反复拔插，画面**每次都满屏**，问题关闭。

四个坑：

1. **顺序不能反**——先重启回正常画面再导 EDID；残缺状态下导出的多半是全 0。
2. **`sed '1s|$|…|'` 不幂等，跑两次就是两段**。现场踩过：cmdline 里出现两段一模一样的 `drm.edid_firmware=…`（内核取同一个值、行为不变，但基线难看）。别用"去重"的 `sed` 去修，最省事的是**清空再追加，每步断言**：

   ```bash
   sudo sed -i 's| drm\.edid_firmware=[^ ]*||g' /boot/firmware/cmdline.txt
   grep -o 'drm.edid_firmware=[^ ]*' /boot/firmware/cmdline.txt | wc -l    # 必须 0
   sudo sed -i '1s|$| drm.edid_firmware=HDMI-A-1:edid/panel.bin|' /boot/firmware/cmdline.txt
   grep -o 'drm.edid_firmware=[^ ]*' /boot/firmware/cmdline.txt | wc -l    # 必须 1
   ```

3. **备份可能本身就不干净**。现场那份 `cmdline.txt.pre-edid` 是在第一次 `sed` **之后**拍的，里面已经含一段参数——于是"还原（1 段）+ 追加（1 段）"得到 2 段，白忙一次。改之前先 `grep` 确认备份里没有该参数；已经晚了就按第 2 条清空重加，并另留一份真正干净的基线：

   ```bash
   sudo sed 's| drm\.edid_firmware=[^ ]*||g' /boot/firmware/cmdline.txt > /tmp/cmdline.no-edid
   sudo cp /tmp/cmdline.no-edid /boot/firmware/cmdline.txt.no-edid
   ```

4. **这是给屏"撒谎"**：换显示器/接电视时必须回退——`sudo cp /boot/firmware/cmdline.txt.no-edid /boot/firmware/cmdline.txt && sudo reboot`。若 EDID 那条路走不通，退而求其次用 `video=HDMI-A-1:1360x768@60e` 强制时序（`e` = 强制使能，无 EDID 也按此输出）。

### 4.18 USB-MIDI 热插拔不重新枚举：等不到异常，就得主动查（v1.6.0）

**现象（2026-12-06 现场）**：拔掉 G-System 的 USB-MIDI 线再插回，踏板全部失效，日志没有任何"中断"，必须 `systemctl restart` 才恢复。

**根因**：`mido` / RtMidi 的端口对象在设备消失后**不会抛异常**，`iter_pending()` 只是永远返回空。原来的重开逻辑挂在 `except` 分支上，等一个永远不会来的异常 —— 进程就这么抱着一根死端口跑到重启。

**修法（v1.6.0）**：每 `midi_in.port_check_s`（默认 2s）重枚举一次 `get_input_names()`，三条判据：

| 情况 | 判定 | 动作 |
|---|---|---|
| 没有端口名匹配 `device_name_keyword` | 设备已拔出 | 关端口，回落 5s 重扫 |
| 名字变了（ALSA 客户端号会变，`… MIDI 1 28:0` → `… MIDI 1 32:0`） | 重新枚举过 | 关掉重开 |
| 枚举本身抛异常 | 后端异常，不是拔线 | **什么都不做**，避免端口抖动漏报文 |

日志：`MIDI 输入中断：设备已拔出（无端口匹配关键字 'usb midi'），每 5s 重扫，插回即恢复`；插回后 ≤5s 出现 `MIDI 输入已连接：…`。

**为什么不按"多久没收到消息"判断**：踩踏间隔可以是几分钟，静默和拔线同形 —— 这和 4.14 里"值没变"与"没收到"同形是同一类陷阱。

#### 4.18.1 两块踏板各占一路 USB（v1.7.0）

现场新踏板是 20 键、分成两块板各 10 键，**各自一路 USB**。只开一路等于半块板子失灵，所以端口管理从"单个端口"改成"端口名集合"：

- 枚举一次，把所有名字**匹配关键字**的输入端口都打开，记在 `name → port` 里；
- 每 `port_check_s` 再枚举，用"应开的集合 − 已开的集合"做差：多的关掉、少的补开；
- 拔掉一路只关那一路，另一路继续收报文，`MIDI READY` 也不会误灭（`ready` = 至少还有一路在）。

`device_name_keyword` 因此支持**多个**（`"MIDI Adapter, board"` 或 YAML 列表）；**留空则接收全部输入端口** —— 专用机器上两块踏板名字不同也不用逐个填。

日志：启动时一行 `MIDI 输入桥接启动：关键字 …，接收通道 …`；每路连上时 `MIDI 输入已连接：…（共 N 路，接收通道 …）`；拔掉一路 `MIDI 输入断开：…（剩 N 路，每 5s 重扫，插回即恢复）`。

**现场实测（2026-12-07）**：两块踏板是**同型号**设备（`cafe:4008 Rene Stange MIDI Adapter`），`lsusb` 里是两个 Device（`Bus 001 Device 006 / 007`），`/proc/asound/cards` 里是 card1 / card4，mido 给出的端口名**一模一样**（`MIDI Adapter:MIDI Adapter MIDI 1`），只有 ALSA 客户端号不同（`20:0` / `32:0`）。

- 同名不影响多路：`_ports` 以**完整端口名（含 `client:port`）**为键，两路各自打开、各自热插拔，日志里的 `共 2 路` 是真实计数。
- 报文按到达顺序合流进同一个解码器，所以**两块板不能用相同的 CC 号**（否则谁踩的分不出来）。20 键映射表已按 A/B 分号：A = 30/80/81/82/31/48/17~20，B = 49/22/24/27/29/50~54，无重复。
- 若将来需要区分"哪块板踩的"，唯一可靠手段是两块板发**不同 MIDI 通道**，再配 `midi_in.channel: "10,11"`（端口名相同，无法靠名字区分）。
- 别指望 `sudo modprobe -r snd-usb-audio` 清客户端：两块板都被它占着，会报 `Module snd_usb_audio is in use`（现场实测）。看到两个 client 先查 `lsusb` 有几个 Device，是两块板就别乱清。
- 两块板同时在线时，`aconnect -l` 里会出现两个 `RtMidiIn Client`（同一 pid），各接一路 —— 这是正常的，不是重复订阅。

### 4.19 效果块 CC 映射搬进配置：换踏板不改代码（v1.7.0）

**动机**：`FX_SLOTS` 原本硬编码着 G-System 的编号（17/18/19/20/27/29），既没 X 也没 MOD。换踏板时 CC 号全变，改代码意味着"验证过的二进制被替换掉"。

**改法**：`midi_in.fx_map`（`CC: 槽位名`）。`decode()` 用这张表判断"这个 CC 属于哪个效果块"，其余逻辑（按值下发、去抖、回读确认、对账）完全不变。

**默认值一律用 KPA 官方编号**（KEMPER *MIDI Parameter Documentation*，Table 1 开关类 CC）——好处是踏板按这套配，**即便 Pi 掉线、踏板直插 KPA 也照样能用**：

```yaml
  fx_map:
    17: A
    18: B
    19: C
    20: D
    22: X          # 官方：22 = X，24 = MOD
    24: MOD
    27: DLY        # 27 = 带 spillover；26 是不带的版本
    29: REV        # 29 = 带 spillover；28 是不带的版本
```

> **踩过的坑**：v1.7.0 里写的是 `21: X / 22: MOD`，纯凭印象。官方文档里 21 未定义、22 是 X、24 是 MOD —— 照那张表编程，X 键会把 MOD 点开。凡是"KPA 的 CC 号"这类硬事实，一律先查文档，不靠记忆。

想排得整齐可以整体换成连续段（`60: A … 67: REV`），只改配置、跑一遍测试即可。**未映射 CC 的处置不变**：落在 21~29 且不在表里时仍打一行"未映射的效果块候选"提示并透传——但透传的槽屏幕不会回显，所以 8 个块一定要进表。

**踩踏模式必须按功能分开**（换踏板时最容易出事的一点）：

| 功能 | 踏板按键模式 | 原因 |
|---|---|---|
| A~D / X / MOD / DLY / REV / TUNER | **toggle**（按一下 127、再按一下 0） | 代码按值下发，松手发 0 会把刚开的块又关掉 |
| TAP / PREV / NEXT / Preset1~5 | **momentary 或 press-only** | 只认 `≥64`，松开消息被忽略 |
| Looper Start / Stop（CC81/82） | **momentary**（按下 1~127、松开 0） | KPA 按"按住时长"区分点动与自锁，缺 release 会行为错乱 |

另外解码只认 `control_change` 与 `program_change`：踏板若发 **Note On**，会被静默丢弃（日志一个字都没有），表现就像"踏板坏了"。

### 4.20 Looper 三键：两个直通 + 一个宏（v1.7.1）

KPA 的 Looper 只有 **Start / Stop** 两个单 CC 入口，其余功能全是 NRPN：

| 功能 | 踏板该发什么 | 本工程的处理 |
|---|---|---|
| Record / Play / Overdub | `CC81`，按下 1~127、松开 0 | 未映射 → **原样透传**（仅把通道改写为 1），KPA 自己执行 |
| Stop（连踩 3 次 = Erase） | `CC82`，按下 1~127、松开 0 | 同上 |
| Trigger / Undo / Erase / Reverse / 半速 | NRPN：`CC99=125, CC98=<参数号>, CC06=0, CC38=1`（松开 `CC38=0`） | **软件宏**：踏板发 `CC80`，Pi 代发这四连发 |

为什么这些要做成宏：NRPN 是"四连发"，而单 CC 踏板一键只能发一条消息（一个 CC 号 + 按下值/松开值）。`CC80` 在官方文档里未定义，专用于本宏；**脱机（踏板直插 KPA）时这一键无效**，其余键仍然可用。

**参数号由 `midi_in.looper_macro_param` 决定**：默认 **`90` = Trigger**（按住播、松开停；2026-12-12 现场所配），可改 `93` = Undo/Redo、`94` = Erase、`91` = Reverse、`92` = Half Speed。换功能只改这一行配置，不动代码、不重编踏板。

日志（Trigger 时第 2 条是 `62 5a`；Undo 则是 `62 5d`）：

```
Looper 宏：代发 4 条 CC（NRPN）b0 63 7d / b0 62 5a / b0 06 00 / b0 26 01
```

顺带记一笔：Looper 的状态（录/放/叠加）**不会回显到屏幕**——KPA 不把它放进参数流，本工程也不假装知道。屏幕上那三个键只是发命令。

### 4.21 自制 20 键踏板实测核对（2026-12-07）

两块自制板（各 10 键、各占一路 USB）替换 G-System 后，60 秒内把 20 键全部踩一遍、原样抓包核对。结论：

**① 20 个键全在、通道全对。** 20 个互不重复的 CC，全部为 ch10，与 `midi_in.channel: 10` 一致，没有一条被丢弃。

**② 48/49 是我文档写反了，实物是对的。** 抓包：A 板第 6 键发 `49`，B 板第 1 键发 `48`。代码 `CC_UP=48 → step_bank(+1)`、`CC_DOWN=49 → step_bank(-1)`（4.4 节的 "48 Up / 49 Down" 同此）—— 即 **48 = 下一组、49 = 上一组**，与 KEMPER 官方一致。踏板按"左脚上一组、右键下一组"配，没有问题。v1.7.1 的映射表把这两行的 CC 与方向写反了（SW6 标 PREV 给 48、SW11 标 NEXT 给 49），v1.7.2 已改表，**踏板不用重编**。

**③ press-only 键的值形态。** CC30 / 48 / 49 / 50~54 与 Looper 的 81/82 都是 `127` 紧跟 `0`（约 0.2s）—— 标准 momentary 形态；松开那条对 30/48/49/50~54 被忽略，对 81/82 必须保留。

**④ 8 个 Toggle 键一次踩踏只发一条。** 抓包时 17/18/19/20/22/24/27/29 都只出现一条 `value=0` —— 踩之前它们都是"开"，自锁踏板上报的就是"关"。这是**正确的自锁行为**，也正是"按值下发"的前提。反之若把它们配成"按下 127 / 松开 0"，300ms 去抖会吞掉松开那条，结果是**只能开、永远关不掉**。

**⑤ 自锁踏板有个固有时序盲区（不是软件缺陷）。** 踏板记着自己的开/关，KPA 换 rig 时会把块改掉（4.13 的 `设备侧效果块变化` 日志即此）。两边一旦不一致，换组后第一脚往往是"关"（踏板以为在关，KPA 本来就关）——**表现为踩了没反应、第二脚才生效**。要让第一脚必生效，只能改成"踏板发瞬间态 + Pi 按 KPA 当前状态取反下发"，需要读回状态、有竞态风险，当前版本不做；现场按"换组后看一眼屏幕再踩"即可。

**⑥ client 号会变，别写进任何配置。** 这次一块是 card1 / `20:0`，另一块是 card4 / `32:0`；拔插或换 USB 口后编号重排，两块端口名却完全相同。区分 A/B 只能靠 CC 号（或给两块板分不同 MIDI 通道）。2026-12-12 再测同一套硬件，重启后变成 `28:0` / `32:0` —— 第二次反例，说明这个号连"插口不动 + 只重启服务"都保不住，只有按名字匹配能活。

### 4.22 把 KPA 状态推回踏板 LED

`midi_out.py` 里"状态 → CC"的完整通路本来就有（v1.4 为 G-System 做的）：端口自动重扫、按 CC 号去重、端口重新打开时 `force_full()` 补发全量。当时实测 G-System 的 LED 只跟随本地踩踏、不吃外部 CC（4.4 / 4.5），所以 `midi.enabled` 一直关着。自制踏板是唯一真有可能收得到的设备，**唯一前提是它有一个"主机 → 踏板"的接收端点**。

**现场确认（2026-12-07）**：这块 `cafe:4008` gadget 是**双向**的 —— `amidi -l` 两个设备都标 `IO`（不是 `I`），`mido.get_output_names()` 里 `20:0` / `32:0` 与输入端口同名同号（ALSA 把它建成一个 duplex 端口）。所以"主机 → 踏板"这条路天然存在，不必改固件。

v1.8.0 起 `MidiSender` 从单端口改成**多路**（与 4.18.1 的输入侧对称）：`name → port`，同一份灯状态广播给每一路，每路各自记 `last_value`、各自热插拔；新插上的一路只补发它自己那份，已在的那路一条不重发。另外**永久排除** `Midi Through` 与自家的 `RtMidiIn Client`（关键字留空时会一并命中，往那儿发会自环）。

发送规则（与 `cc_mapping` / `slot_ccs` 一致，通道 = `midi.channel`，当前 10）：

| 目标灯 | CC | 值 |
|---|---|---|
| 效果键 A / B / C / D | 17 / 18 / 19 / 20 | 127 亮，0 灭 |
| 效果键 X / MOD / DLY / REV | 22 / 24 / 27 / 29 | 同上 |
| Preset 1~5 | 50~54 | 选中 127，其余 0（`slot_mode: independent`） |
| TUNER（可选） | 31 | 127 / 0 |
| morph（可选） | 106 | 0~127 |

去重键是 **CC 号**：同一个 CC 值没变就不重发，所以 libkp 全量推送不会刷灯。

三条注意：

- **`cc_mapping.x / mod` 在 G-System 时代是 110 / 105**（那台机器上没有这两个键）。换自制踏板后必须改回官方 **22 / 24**，否则 X、MOD 的灯永远收不到东西。
- **踏板固件不能把收到的 CC 再转发出去**（soft thru）。一条回环就是"自己踩自己"：Pi 发 127 → 踏板转回 Pi → Pi 再发一次，和 4.4 里 G-System 的环路风险同源。
- **灯只该由收到的 CC 决定**。如果按下时先自己翻转 LED、再被 Pi 的 CC 纠正，会出现"先亮后灭"的双击感。推荐：按下只发消息、不改灯，等 CC 回来再亮。

固件若没有 host→device 端点，三条补法：

| 方案 | 改动 | 代价 |
|---|---|---|
| USB-MIDI 加 OUT 端点 | 固件加一个 playback endpoint | 一根线，最干净，Pi 侧零改动 |
| UART 回传 | Pi GPIO14(TXD) → 踏板 RX，115200 8N1，直接发原始 MIDI 三字节 | 多一根线，Pi 侧要加 serial 后端 |
| DIN MIDI IN | 踏板加光耦收口 + 一个 USB-MIDI 转接器 | 硬件最重 |

**不可行**：KPA 的 MIDI OUT → 踏板 MIDI IN。KPA 的参数流只走网络（libkp），它在 MIDI OUT 上只转发 MIDI IN 收到的字节，**不会把网络侧的状态变化吐出来**。

### 4.23 LED 同步首轮现场修正（2026-12-07）

开启后暴露两件事。

**① X / MOD 不同步，A~D 与 DLY / REV 正常。**

原因是**改配置的脚本写错了**，不是代码问题：脚本用 `l.strip()=='cc: 110'` 做匹配，而这两行后面带着注释（`cc: 110   # G-System 无对应踏板…`），`strip()` 之后是整行含注释的字符串，永远不相等 —— 于是"改了两处"的 `assert` 以 `n=0` 通过，Pi 上的 `x / mod` **仍然是 110 / 105**，踏板自然收不到。改用 `s.startswith('cc: 110')` 后一次改对。

教训与 4.19 同源：**凡"配置已被改好"的脚本，必须把改动后的值 grep 出来看**，不能只信脚本打印的 `ok`；断言要断言"结果正确"，而不是"改动次数"。

**② 从踏板上切 slot，Preset 灯有时亮、有时不亮；从面板切则稳定常亮。**

踏板按键是 press-only（发 `127` 后紧跟 `0`），固件在**按键抬起**时会把刚点亮的灯清掉；而 Pi 的反应只要几毫秒，CC 往往**早于抬起**到达 —— 于是"亮一下又被固件清掉"。从面板切没有抬起事件，所以稳定。这也解释了"有时亮"：KPA 加载 rig 慢的时候，Pi 的 CC 恰好晚于抬起到达，就留住了。

修法（v1.8.0）：`midi.reassert_ms`（默认 300ms）—— 一批 CC 发完再过 300ms **原样重发一次**，绕过去重。固件清灯在前、重发在后，灯就被钉回正确状态；300ms 足以盖住一次按键动作，人眼看不到两次切换。`0` = 关闭。

> 这是"幂等重发"而非"改固件"：不要求踏板配合，换任何一台"抬起会清灯"的踏板都自动生效。

**③ 单发一枪仍有偶发丢失（2026-12-07 深夜）。**

一次 300ms 的重发盖不住三种真实情况：

1. **按住超过 300ms**：重发落在按住期间，松手再清一次，然后就再没人补了。人手切音色常在 0.4~1s；
2. **踩的是当前 slot**：KPA 状态没变化 → 主循环根本不产生 change → 一枪也不会发，灯被清后永久黑着；
3. 固件刷灯是异步的，偶尔晚于我们那一枪。

修法（v1.8.0 定稿）改成**三重保险**，全部绕过去重缓存：

| 机制 | 配置 | 作用 |
|---|---|---|
| 连发 | `reassert_times`（默认 6，间隔 `reassert_ms` 300ms → 约 1.8s） | 盖住长按 |
| **收到踏板报文就重钉** | `reassert_on_input`（默认 true，`reassert_input_delay_ms` 120ms，共两枪 +120 / +470ms） | 抬起清灯发生在固件里，我们从"收到它发来的报文"倒推重钉，按住多久都不怕；顺带覆盖"踩当前 slot、状态没变" |
| 全量重发 | 上面这条即是：把每路 `_last` 的**全部** CC 原样再发一遍 | 不只补本次变化的那几路 |

关键点是第二条：**松开消息对 KPA 无意义（`decode()` 里直接丢弃），但"踏板刚清过灯"这件事只有它知道**。所以 `midi_in` 在通道过滤之后、decode 之前把 `control_change` / `program_change` 计数（`consume_input_seq()`），主循环一看到计数就把 LED 端排进重发表。`reassert_input_delay_ms` 让它先处理完自己的灯，我们再补，避免抢在前面又被清。

排查用 `midi.log_led: true`：每次灯同步与全量重发都会打一行 `LED 同步：CC53=127, …`，一眼能看出"是 Pi 没发，还是发了但踏板没认"。

### 4.24 Looper 不响应？先分清"模式"和"脚法"（2026-12-07）

**结论：Performance 模式不是原因。** Looper 在 Performance 模式下照常工作：

* Kemper 官方 *MIDI Parameter Documentation* 里带 `Performance Mode only*` 标注的只有 **CC47~54**，CC81/82 没有任何模式限制；
* 官方论坛 2020-08-19 的答复："Record/Playback/Overdub 按钮在 Performance Mode 下也与手册一致"；
* 2015 年那个 looper bug 帖本身就是在 Performance 模式里录的音。

**真正的坑是"按多久"，不是"在哪个模式"。**

| 脚的形态 | KPA 的行为 |
|---|---|
| 第 1 脚 | 开始录音 |
| 第 2 脚（快按快松） | 设循环终点 → 立即循环播放 |
| 第 2 脚（**按住**再松） | 设终点 **+ 直接进叠录**，一步完成 |
| 第 3 脚 | 叠录 ⇄ 纯播放 来回切 |
| CC82 一脚 / 连三脚 | 停止 / 清空 loop |

所以"按住"在 Looper 上是有语义的，不像效果块那样只看值。我们透传的是 `127 → 按住 → 0`，按住时长由人手决定，天然符合。**踏板侧必须 Momentary**：若做成 Toggle、且当前"状态为开"，第一脚只发 `0`，KPA 只会把它当成"松开"，表现就是**踩了完全没反应**。

**另一半是 DSP 资源。** Kemper 官方支持与论坛都确认：Rig 里效果吃满 DSP 时，Looper 常常只允许第一层录音，叠录直接不响（双 delay / 双 reverb / transpose 最典型），极端情况会硬崩。"第一脚能录、第三脚不叠"就是这个症状，换个轻 Rig 试一脚即可分辨，与本工程无关。

**一条只有读 libkp 源码才知道的事（对以后加功能很重要）**

* `send_control()` 与 `send_raw()` 在线上是**同一件事**：都把 3 字节原始 MIDI 交给 `stream.send()`（`TapTempo().message(0)` 就是 `b0 1e 01`），而 Tap 现场有效 → "注入路径本身通"本来就有证据；
* 但效果块 A~D / X / MOD / DLY / REV **根本不走 CC**：`set_effect_enabled()` 是对槽页 `number 3` 的 `$01` 参数写。也就是说 `midi_in.passthrough_others` 那条路在 Looper 之前**没被任何功能真正跑过**，Looper 是第一个吃螃蟹的。

**现场排查顺序（`probe_looper.py` 就是为这一步写的）**

1. 踩着 Looper 键时 `journalctl -u kpa-sync --since '2 min ago' | grep '透传原始 CC'`，应出现 `b0 51 7f` / `b0 51 00`。没有 → 消息没进桥接（通道、端口、踏板值形态三者之一）。
2. 有日志但仍无声 → 跑 `probe_looper.py`：**绕过踏板和桥接**，直接从 Pi 按标准脚法发一遍，每脚前后读 Looper 页（`0x7d` / 88~94）对比，用"参数变没变"给客观证据，不靠耳朵。
3. 脚本也不动 → 先跑 `--compare` 换按法（见下节），再换一个轻 Rig，最后 `--nrpn`（NRPN 125/88）换条路；都不动才怀疑固件/DSP。

**这一步踩过的坑：这些参数读不回来（2026-12-07 深夜）**

第一版探针是"发完 → 等 0.8s → 读一次 88~94 对比"，现场结果是**五脚全部 `0 → 0`，一条都没变**。当时的解读是"设备没接受"，但那是错的：88/89/93/94 是**按钮型瞬时参数**，只在按下那一瞬为 1，松开就回 0 —— 发之前读是 0，松开 0.8s 后读还是 0，**这个"仪器"天生看不见任何东西**，它的"无变化"不构成证据。

同一次运行还有两个旁证说明读数要小心：`bank=None slot=None rig=None`（连上就立刻读 state，同步尚未完成，属时序而非故障），以及 `$41 page=4/1` 返回 `9767`（设备原始单位，不是 0~100 的值）。

所以探针改成两条腿走路：

* `--selftest` 先用三个**眼睛能看见**的已知有效 CC 证明 raw 注入通不通（`CC31` 开调音表、`CC30` TAP、`CC17` 模块 A 开关），这一步不成立就说明 `passthrough_others` 整体坏了，跟 Looper 无关；
* `CC81` 改成**按住期间每 120ms 连续采样**，抓那一瞬的 1；读数仍全 0 就明确写成"参数 88 不反映按钮态"，不再冒充证据，改用耳朵/屏幕判定。

教训与 4.18.1、A7、HDMI 同一条：**先确认你的测量手段能看见现象，再拿它下结论**。

**第二轮：自检 1~3 步通过后，问题收窄到"按多久"**

现场 `--selftest` 的结果是：CC31 调音表、CC30 TAP、CC17 模块 A **三步都有可见反应，只有第 4 步（CC81 按住采样）全 0**。

这一步的价值不是"Looper 坏了"，而是**判掉了一半的可能**：`passthrough_others` 这条 raw 通路对已知有效的 CC 确实生效 → 26/28、33~35、68~73、81/82 的"送不出去"不是原因，问题只剩"KPA 认不认这条命令"和"该怎么发"。

据此重读官方答复，找到此前漏掉的一句（Kemper 官方论坛 2026-09-07；同帖 2024-10-05 另有补充）：

> #81/82 Looper Start / Looper Stop：send value **1-127** when button gets hit and **0** at release。
> If the time gap between those is **short**, the function **latches**. If the time gap is **longer**, the function switches to **momentary** operation。

配合 2024-10-05 那位用户的实测（"Always send 127 and 0" 之后行为才一致），可以确定两件事：

1. **值形态 `127 → 0` 是对的**，不是"必须发 1"；`1` 也算按下，两个值都值得各试一次；
2. **按下到松开的间隔决定语义**：点一下就松（几十毫秒）= 闩锁；按住再松（几百毫秒以上）= 瞬时。Remote / Stage 的实体键是人手点一下就松，落在闩锁一侧；**踏板踩下去到松手通常 0.3~1.3 秒，正好落在"瞬时"一侧** —— 这与"日志里 `b0 51 7f` / `b0 51 00` 齐全、设备却毫无动静"完全吻合，比"固件不认"更可能。

所以 `probe_looper.py` 默认间隔由 350ms 改为 **60ms**，并新增 `--compare`：同一组 CC81 依次做「点按 60ms / 长按 900ms / 点按但值 1」，每组之前用 CC82 连点三次清空 loop，保证起点一致。

| 结果 | 结论 |
|---|---|
| 只有"快速点按"有反应 | 按法问题，不是固件问题 → 桥接改成"收到 CC81 的 127 后 60ms 自动补一条 0"，**踏板不用重配** |
| 三种都有反应 | 之前是踏板值形态/时序问题 → 回查踏板键配置（81/82 必须 Momentary） |
| 三种都没反应 | KPA 侧确实不认 CC81 → 先看 `Looper Volume` / `Looper Location`，再 `--nrpn` |
| 只响第一层、叠录不响 | DSP 资源不足 → 换轻 Rig |

另加 `--raw "b0 51 01\|b0 51 00"` 这个手搓口子：怀疑某条报文形态时直接发，不用改脚本。

顺带三个"听不出反应"的坑，都与命令无关：调音表开着会静音；`Looper Volume` 为 0 只录不放；**不插琴时录进去的是静音，回放自然也听不见** —— 判"有没有反应"时琴必须插着。


### 4.25 踏板重新排布（2026-12-12）：A 板全效果块，B 板全音色/走带

现场按手的习惯把 20 个键重排：**A 板专做效果与换组，B 板专做音色、调音与 Looper**。映射表改为 `docs/踏板CC映射表_v1.8.1.csv`（v1.7.2 作废）。

| 板 | 键 | 功能 | CC |
|---|---|---|---|
| A | SW1 | PREV（上一组） | 49 |
| A | SW2~SW5 | A / B / C / D | 17 / 18 / 19 / 20 |
| A | SW6 | NEXT（下一组） | 48 |
| A | SW7~SW10 | X / MOD / DLY / REV | 22 / 24 / 27 / 29 |
| B | SW11 | TAP | 30 |
| B | SW12 | LOOPER（Trigger，2026-12-12 实测通过） | 80（宏） |
| B | SW13 / SW14 | Record/Play、Stop/Delete（2026-12-12 实测通过） | 81 / 82 |
| B | SW15 | TUNER | 31 |
| B | SW16~SW20 | Preset1~5 | 50 / 51 / 52 / 53 / 54 |

**软件侧只有一处实质变化**：宏 CC80 代发的 NRPN 参数号由 `93`（Undo/Redo）改为 **`90`（Trigger）**，落在配置项 `midi_in.looper_macro_param`，默认即 90 —— 想换回 Undo 只改这一行。

两点不变，别改错：

* **CC 号仍全部用 KPA 原生编号**（17/18/19/20、22/24/27/29、30、31、48/49、50~54、81/82），所以 Pi 掉线、踏板直插 KPA 时，除 CC80 那一键外其余照常可用；
* **两块板端口名完全相同**，Pi 只按 CC 号区分，不看"哪块板"。A/B 分工纯粹是手的习惯，配置里没有"板"的概念。

### 4.26 Looper 三键打通（2026-12-12）：不是模式，也不是透传，是"按法"

4.24 把问题收窄到"按多久"，但那轮没有能用的观测手段（`--selftest` 第 4 步读数恒为 0），结论停在"搁置"。2026-12-12 重新上手实测，**Trigger（CC80 宏 → NRPN 125/90）、Play（81）、Stop（82）三键全部正常**，4.24 的推测成立：**Performance 模式无关、透传通路无关，卡点在按下/松开的形态与时长。**

这一轮真正的收获不是"能用了"，而是**两条互不相干的链路被同一次测试同时验证**：

| 键 | 走的路径 | 证明了什么 |
|---|---|---|
| SW13 Play（81）/ SW14 Stop（82） | `passthrough_others` **原样透传**，Pi 只改写通道位 | 这条"只转发、不改语义"的路是通的。4.24 说过它是该项目里第一个真正吃螃蟹的功能，现在有实证 |
| SW12 Trigger（80） | `decode` 识别 CC80 → **Pi 代发 NRPN 四连发** `99=125, 98=90, 06=0, 38=1`，松开补 `38=0` | NRPN 组包顺序、`kpa_channel` 通道改写、按下与松开分离，三件事都对 |

两条路同时通，4.24 列的四种可能一次砍掉三种：不是 `passthrough_others` 坏了、不是 KPA 不认 CC81、也不是 Performance 模式。

**Trigger 能停，本身就是一条证据。** Trigger 的语义是"按住播、松开停"，只发 `127` 不发 `0` 的自锁踏板会让它播起来停不下来。现场踩得正常 → 说明踏板确实发出了松开那条 `0`。所以 `docs/踏板CC映射表_v1.8.1.csv` 里 80 / 81 / 82 三行"松开值必须发 0"是**硬要求**，不是建议。

**复现这个功能要同时满足四条，缺一条就是"踩了没反应"：**

1. 踏板侧 80 / 81 / 82 **必须是 Momentary**（按下 127、松开 0）。配成 Toggle 且当前为"开"时，第一脚只发 `0`，KPA 只当它是"松开" → 完全没反应；配成 Press-only 则 Trigger 播起来停不下来。
2. **琴必须插着。** 不插琴录进去的是静音，回放自然也听不见——这是最容易误判成"命令没生效"的一条。
3. `Looper Volume` 不能为 0（只录不放）。
4. Rig 别把 DSP 吃满（双 delay / 双 reverb / transpose 最典型）。吃满的典型症状是"第一脚能录、第三脚不叠"，与命令无关，换个轻 Rig 立刻能分辨。

**"读数全 0"那个坑要留着。** 88 / 89 / 93 / 94 是按钮型瞬时参数，只在按下那一瞬为 1，发完再读永远读到 0。4.24 第一版探针据此判"设备没接受"是错的；这轮改成用耳朵和屏幕判定就通了。同 4.18.1、A7：**先确认测量手段能看见现象，再拿它下结论。**

### 4.27 Looper 状态灯（2026-12-12）：设备不给状态，Pi 自己记账

需求：SW13/SW14 两颗灯显示 Looper 状态——录音闪、播放亮、停止亮 SW14、清空双灭。

**先说结论：KPA 不提供 Looper 状态回读，灯只能靠推演。** 这不是没试：

| 试法 | 结果 |
|---|---|
| `$41` 请求 `$7D/88`，在空闲/录音/播放/停止四态各读一次 | **四态全是 0**，而同一时刻基准 `$41 page=4/1` 正常应答 9285 → 请求通道没问题，是 88 本身读不出状态 |
| 监听设备主动推送，手动踩一遍（`probe_looper.py --states`） | 五段里只推 **12 条**，全是 `88=1→0`（Rec/Play/Dub 键）和 `89=1→0`（Stop 键）——**按钮事件，不是状态** |
| 那批 libkp 未命名的 `64~83`、`117~124` | 手动操作下**一条都没推**；上一轮自动连发时看到的那 40 多条，是自动连发自己制造的噪声 |

所以路径只有一条：**Pi 按 CC81/CC82 的按下序列推演状态**（`looper_state.py`）。

```
空 ──81──> 录音 ──81──> 播放 ──81──> 叠录 ──81──> 播放 ──…
                        │              │
                        └──────82──────┴──> 停止 ──81──> 播放
                                              │
                        82 三连（1.0s 内）──> 空
```

灯语义：录音/叠录 → SW13 闪、SW14 灭；播放 → SW13 常亮；停止 → SW14 常亮；空 → 双灭。SW12（Trigger）不接管，那颗灯保持踏板固件的"踩一下亮、松开灭"。

**两条简化，都是实测逼出来的：**

1. **不判按下时长**。官方说"第 2 脚按住 = 设终点并直接进叠录"，但现场踩踏 0.3~1.3s，KPA 依然按"点一下"处理（踩完正常进播放）。所以每按一次就是一步。真要支持长按叠录，得把 press/release 两端时刻都传进来，状态机再分支。
2. **三连窗口取 1.0s**。现场抓到的三连间隔是 0.29~0.33s，留足余量；KPA 自己的窗口没公开，1.0s 是"不会把两次独立停止误合并"的最小值。

**已知不覆盖：面板操作。** 在 KPA 面板上按 Looper 不经过 Pi，状态机会停在旧值、灯也就停旧值。这是推演方案的固有限制。

**实现上有一个坑必须绕开：这两颗灯的 CC 不进 `_last`。** `_resend_all()` 会在每次踏板报文后重发 `_last` 里的全部 CC（4.22 的三重保险），如果 81/82 也在里面，重发就等于**替人踩 Looper**——尤其当踏板会把收到的 CC 转发给 KPA（thru）时，会变成"点一次灯、Looper 走一步"的死循环。所以 Looper 灯走 `_send_cc_plain()`：只发、不记账、不参与重发。

**同一条风险也决定了上电验证的第一步**：部署后踩一下 SW13，如果**状态直接跳到"播放"**而不是停在"录音"，说明踏板确实 thru，回声被当成了第二次按下。此时把 `midi.looper_led` 置 false 立即止血，再换方案（按通道隔离，或改用不产生动作的 CC 点灯）。

配置：

```yaml
midi:
  looper_led: true        # false = 完全不碰这两颗灯
  looper_blink_ms: 450    # 录音闪烁的半周期
  looper_reassert_ms: 2000  # 常亮态的心跳重钉周期（见 4.28，别调大太多）
midi_in:
  looper_triple_window_s: 1.0   # 三次 Stop 判为"清空"的时间窗
```

---

### 4.28 常亮态必须重钉：踏板固件在抬键时清灯（2026-12-12 现场）

4.27 部署后现场第一脚就暴露了一个不对称的坏症状：

| 踩踏 | 期望 | 实际 |
|---|---|---|
| 第 1 脚（进录音） | SW13 闪 | **闪**，正常 |
| 第 2 脚（进播放） | SW13 常亮 | **灭**，而且不再亮 |

**原因不是状态机算错，而是重发机制漏了这两颗灯。**

`_resend_all()` 只重发 `_last` 里的 CC，而 4.27 为了防"重发等于替人踩 Looper"把 81/82 明确排除在 `_last` 之外。于是：

1. 第二脚按下 → 状态变 `playing` → `_drive_looper` 发一次 `CC81=127`，灯亮；
2. 松脚 → 踏板固件**按 4.22 那条老规矩把灯清掉**（它抬键时会清自己的灯）；
3. 这时 `note_pedal_input()` 安排的全量重发只补 `_last` 里的 CC，**81/82 不在里面，没人补**；
4. 灯就这样留在灭的状态，直到下一次状态变化。

**闪烁态为什么看不出这个问题**：它每 `looper_blink_ms/2`（默认 225ms）就发一轮 127/0，抬键清灯最多 225ms 后就被下一轮盖回来。所以"会闪的都对、常亮的不对"——这个不对称本身就是证据。

修法两条，都是小改：

- **心跳重钉**：`_drive_looper` 对常亮态（playing / stopped / empty）每 `looper_reassert_ms`（默认 2s）无条件下发一次，不再只依赖"相位变化"这个触发条件。
- **踩踏后补钉**：`_resend_all()` 末尾加一次 `_drive_looper(force=True)`，正好落在松开报文之后 120ms，把被清掉的灯抢回来。

**通用教训（同 4.22、4.23）**：只要灯是"电平型、固件会在别处清"，就不能指望"状态变化时发一次"够用；**任何一次性下发的稳态指示，都要有周期性重钉**。反过来说，这类 bug 只会出现在稳态，闪烁/动画永远不会暴露它——所以验证时**必须专门看稳态**。

#### 第二轮、第三轮：追错了方向（留作反面教材）

第二轮：把重钉周期定成 2s，现场回报"第二脚也闪，且两次闪烁的占空比不一样"，但**状态确认是 `playing`，Pi 侧没算错**。
第三轮：据此推断"固件是按固定周期扫描刷灯，我们的电平只活到下一次扫描"，于是把周期压到 200ms，再压到 60ms（快于人眼闪烁融合阈值）。**这条推理是错的。**

#### 第四轮（结论）：闪来自踏板配置软件里那颗灯的 LED 模式

现场自己发现的：**踏板配置软件把 SW13 的灯设成了"闪烁"模式**。Pi 下发的确实是常亮 `CC81=127`，是踏板自己把它显示成闪的。改回常亮（电平）模式后一切正常。

所以 4.28 前两轮"心跳/扫描"的结论全部作废，`looper_reassert_ms` 默认值退回 **2000ms，只当安全网**（覆盖 4.22 那条"踏板固件在按键抬起时清灯"；真正抢灯的是 `_resend_all()` 里的强制补钉，落在松开报文后 120ms）。

留了两条经验：

1. **"灯闪"先查灯的模式，再查代码。** 这套踏板每颗灯在配置软件里都有独立的显示模式（常亮 / 闪烁 / 关），我们下发的只是电平。任何"灯不按预期"的排查，第一步就该确认**被控对象本身的设置**，而不是从发送侧找频率。
2. **加大重发频率是"症状驱动"的典型错误。** 它能让现象变弱（占空比变化）、看起来像"有效"，但根因不动就永远不会好；而且这类改动会把总线变吵、把代码变复杂。这跟 4.18.1、A7 记的是同一个毛病：**先确认测量/控制链路上每一环是什么，再动手。**

配置（现场一般不用改）：

```yaml
midi:
  looper_reassert_ms: 2000   # 安全网。灯闪不要调这个，去查踏板软件里 LED 模式
```



---

## 5. 安装

把工程目录拷到 Pi 上任意位置（例如 `/home/admin/kpa_sync`），然后一条命令：

```bash
cd ~/kpa_sync
sudo bash setup.sh
```

脚本自动识别当前登录用户（如 `admin`）和所在目录，无需手工指定；若你就是 `pi` 用户且放在 `/home/pi/kpa_sync`，同样直接跑。

脚本完成：安装运行文件（自动排除自测/开发文件）→ apt 依赖（含 `dnsmasq`）→ `.venv` + requirements → 关闭 bluetooth/avahi/cups/triggerhappy/wpa_supplicant → eth0 静态 IP → DHCP 服务器（KPA 自动拿到 `192.168.10.10`）→ `/var/log/kpa_sync/` 目录与日志权限 → systemd 服务注册并启动。**KPA 侧什么都不用设。**

远程 SSH 安装（保留现有网络，不启用 DHCP）：

```bash
CONFIGURE_NETWORK=0 sudo bash setup.sh
```

常用运维：

```bash
sudo systemctl restart kpa-sync
sudo systemctl status kpa-sync
journalctl -u kpa-sync -n 100 --no-pager
```

**抓屏（截图）**：这台 Pi 跑的是 framebuffer 控制台，没有 X/Wayland，`scrot`、`import`、`grim` 都用不了。用自带的小工具直接读 `/dev/fb0`（纯标准库，不依赖 ffmpeg/Pillow）：

```bash
# 在 Pi 上抓一帧（服务运行中也能抓，只是 read() 一次，不写 framebuffer）
sudo python3 ~/kpa_sync/snapshot.py -o /tmp/screen.png
# 已抓屏 1360x768 16bpp stride=2720 -> /tmp/screen.png（12 KB）

# 自动识别失败（极少见）时手填几何，值从启动日志 "framebuffer 已打开: ... WxH bpp stride=" 里抄
sudo python3 ~/kpa_sync/snapshot.py -o /tmp/screen.png --size 1360x768 --bpp 16 --stride 2720
```

```powershell
# 在 PowerShell 里跑：把抓好的图拉回本机
scp admin@192.168.3.26:/tmp/screen.png "H:\AI输出\screen.png"
```

`snapshot.py` 用 `sudo` 运行后会把 PNG 的所有者改回调用者（`SUDO_UID`），所以随后的 `scp` 不需要 sudo。若不想用 sudo，把用户加进 `video` 组也可以：`sudo usermod -aG video admin`（重新登录生效）。

---

## 6. 配置说明

所有可变项都在 `config.yaml`，改后重启生效。重点：

| 配置项 | 含义 |
|---|---|
| `kpa.host` / `kpa.port` | KPA 地址与 TCP 端口（默认 **5727**，libkp 发现/会话共用）；host 由 `setup.sh` 的 DHCP 固定分配，无需手改 |
| `kpa.reconnect_interval_s` / `reconnect_max_s` | 断线退避（**5s** 起，翻倍，上限 **60s**；见 4.1 节，勿调回 2s/30s） |
| `kpa.control_reopen_s` | 周期性重开 CBOR control link 的间隔，**0 = 关闭（必须）**；非 0 仅供受控实验 |
| `kpa.recycle_session_s` | libkp 会话回收周期，**0 = 禁用（必须）**；非 0 会每 N 秒重建 TCP，触发 Head 固件内存断言 |
| `kpa.disconnect_grace_s` | 链路 `disconnected` / `reconnecting` 后等待内部自愈的宽限（默认 20s），超时才重建会话 |
| `kpa.link_iface` | 连 KPA 的网卡名（默认 **eth0**），用于读载波判断拔插网线；留空 = 禁用链路层检测，退回应用层兜底。**配错会读不到载波自动降级，不会误报** |
| `kpa.link_poll_ms` | 载波采样周期（默认 **100ms**），同时作为事件轮询上限，保证拔线在 ~100ms 内被发现 |
| `kpa.link_confirm_samples` | 连续 N 次读到无载波才判定拔线（默认 **2**），防 sysfs 抖动误判 |
| `kpa.data_delay_after_s` | 拔线后多久提示 `DATA DELAY`（默认 **0.5s**，演出要求） |
| `kpa.link_offline_after_s` | 拔线后多久切 `KPA OFFLINE`（默认 **1.0s**，演出要求） |
| `kpa.relink_fast_window_s` / `relink_retry_s` | 插回网线后的快速重连窗口（默认 **3s**）与重试间隔（默认 **0.25s**），目标 1s 内恢复；超窗才回常规退避 |
| `kpa.link_dead_after_s` | **兜底**：连续 N 秒收不到任何 KPA 事件即判定链路已断（默认 **30s**，须大于 `stale_after_s`）；覆盖"载波不可用"与"网线插着但 KPA 死机"两种场景，见 4.2 / 4.3 节 |
| `kpa.link_dead_probe` | 静默判死前先读一次 `$41` 探活（默认 **true**）；有应答只刷新计时、绝不动会话，连续 2 次无应答才判死，见 4.9 节 |
| `kpa.keepalive_idle_s` | **空闲保活间隔（默认 240s）**：每 N 秒读一次 `$41`（+beacon），因为设备约 600s 收不到客户端报文就掐会话；`0` = 关闭（回到整晚每 10 分钟一次握手），见 4.11 节 |
| `kpa.keepalive_beacon` | 保活时是否连一条 `init=False`、`tuner=False` 的 beacon 一起发（默认 **true**），防设备只认 stream 写通道 |
| `kpa.mock` | `true` 时用内置模拟状态源，不上真机也能验证全链路 |
| `kpa.performance_offset` | KPA bank 是 0-based；默认 +1 显示 Performance 1~N |
| `kpa.tuner_hold_s` | 兼容保留项，不用于页面判断（只认 page=127/number=126） |
| `kpa.status_poll_hz` | TUNER 页内高频读 strobe 相位的频率（默认 20Hz；只在调音页启用），决定动画流畅度 |
| `kpa.tuner_beacon` / `tuner_beacon_lease_s` | 连接后请求 Head 推送 tuner 参数；**2026-11-28 起默认关**，A/B 已排除它是固件断言诱因，关闭可减少周期性请求 |
| `kpa.tuner_deviance_poll_hz` / `tuner_deviance_poll_max_failures` | TUNER 页内主动读 $7C/15 的频率与连续失败上限；**默认 0 = 关闭**（Head 完全不响应该地址，音分不可用）；若固件支持可临时调高并跑 `probe_deviance_poll.py` |
| `kpa.tuner_cents_full_scale` | deviance 偏离满量程折算的音分（近似，需实机校准） |
| `kpa.tuner_in_tune_cents` | 调音条中间**绿色准音区**的半宽（默认 **±5 cents**）。指针进入即提亮转绿；调音页不再显示任何 cents 文字 |
| `kpa.perf_name_enabled` / `perf_name_address` | 标题下的 performance 名称（如 `Guthrie amps`）。地址默认 **`0x4000`**（`$47` 扩展字符串，5×7bit 编码；`0x10000` 实测无应答），`0` = 关闭；读不到就整行不画，见 4.8 节 |
| `kpa.perf_name_timeout_s` | 单次请求超时（默认 0.3s，与 libkp 内部固定 300ms 一致）。只读不写，不构成 churn |
| `kpa.perf_name_after_bank_s` | 换组后延迟多久发第一个请求（默认 1.2s，等 KPA 加载完 rig） |
| `kpa.perf_name_retry_s` / `perf_name_retry_max_s` / `perf_name_max_attempts` | 失败重试基数 3s，按 2 倍递增、上限 20s，递增 5 次 |
| `kpa.perf_name_idle_retry_s` | 递增重试用完后的兜底间隔（默认 60s）；**永不放弃**，所以换组读不到也不需重启服务 |
| `kpa.stomp_slots` | Stomp 语义 → libkp 效果槽名；amp 默认取 A 槽，按实际改 |
| `kpa.midi_action_ttl_s` | MIDI 桥接指令有效期（默认 **1.5s**）；过期丢弃，避免重连后补执行旧踩踏把音色跳回去 |
| `midi.enabled` | MIDI **输出**总开关，**默认 false**（桥接模式下与 G-System 的 OUT 有环路风险，且 LED 同步已证实无效）；改 `true` 恢复向 G-System 回发 CC |
| `midi_in.enabled` | MIDI **输入**桥接开关（默认 **true**）。接线改为 G-System OUT → Pi 的 MIDI IN 后才有消息；没接也不会报错 |
| `midi_in.device_name_keyword` | 输入端口名关键字，可给多个（`"a, b"` 或 YAML 列表）；**留空 = 打开全部输入端口**（两块踏板各一路 USB 时最省事，见 4.18.1） |
| `midi_in.channel` | 接收通道（默认 **10**）；可写 `[10, 11]` 或 `"10,11"`（两块板各设一个通道时）；0 = 不过滤 |
| `midi_in.fx_map` | 效果块 `CC: 槽位名` 映射（默认 = KPA 官方编号 17/18/19/20/22/24/27/29 → A/B/C/D/X/MOD/DLY/REV）。换踏板只改这里，见 4.19 |
| `midi_in.kpa_channel` | 透传未知 CC 时改写的目标通道（默认 **1**，即 libkp `CC_CHANNEL=0`）；`0` = 不改写。见 4.5 节 |
| `midi_in.updown_mode` | `bank`（默认，**上一组/下一组**，整组跳 5 个 slot、保住当前 slot）/ `rig`（逐音色） |
| `midi_in.fx_debounce_ms` | 同一效果块的重复报文去抖（默认 300ms，按槽位计）。正常踩踏间隔 ≥0.5s，不会误伤 |
| `midi_in.passthrough_others` | 未识别 CC 是否透传（默认 true）；关掉则只有 CC48~54/PC/效果块/Tap/Tuner 生效 |
| `midi.device_name_keyword` | USB-MIDI 端口名关键字（输出用），留空匹配第一个端口 |
| `midi.channel` | 发送通道 1~16，必须与 G-System MIDI IN 接收通道一致（现场设为 **10**） |
| `midi.send_program_change` | P1：Performance 变化时发 PC（program = perf-1）；与 `slot_pc_mode` 二者不可同时开 |
| `midi.slot_pc_mode` / `slot_pc_offset` | PC 同步方案（slot 变化发 PC、不再发 slot CC）；**实测 LED 不随 PC 切换，保持 false 不要开启**（见 7.3）。offset 用于对齐 G-System 预设号 |
| `midi.tuner_lock_cc` | P1：调音表激活时锁脚钉的 CC，0 = 禁用 |
| `midi.slot_mode` / `slot_ccs` | 仅 `slot_pc_mode=false` 时生效：`independent`（Preset 各占一 CC，值 127/0）/ `value`（单 CC 带值 1~5）；独立模式 CC 默认 `[50,51,52,53,54]` |
| `midi.reassert_ms` | 发完再过 N ms 把同一批 CC 原样重发一次（绕过去重，默认 **300**，0 = 关）。用于"踏板按键抬起时清灯"的固件（见 4.23） |
| `midi.reassert_times` | 连发轮数（默认 **6**，约 1.8s）。盖住"按住超过一轮"的踩踏 |
| `midi.reassert_on_input` | 收到踏板任何报文后全量重发灯状态（默认 **true**）。这一条同时修掉"踩当前 slot、状态没变 → 灯被清后没人补" |
| `midi.reassert_input_delay_ms` | 上面那枪的延迟（默认 **120**），让固件先处理完自己的灯 |
| `midi.log_led` | **true** = 每次灯同步 / 全量重发都打一行日志（排查"Pi 没发"还是"踏板没认"） |
| `display.driver` | `auto`（默认，优先直接写 `/dev/fb0`，失败退回 SDL dummy）/ `fbdev` / `dummy`；无屏自测用 `dummy` |
| `display.redraw_hz` | 心跳重绘频率（默认 **20Hz**）；状态变化会立即重绘。配合 `kpa.status_poll_hz` 决定 tuner 动画是否流畅 |
| `display.log_fps` | 临时诊断开关：每 5 秒打印实际 fps、每 100 帧打印「单帧 / 绘制 / 提交fb」三段耗时；调完改回 `false` |
| `kpa.knob_poll` / `knob_read_timeout_s` | 连接后主动读取四个 Amp EQ 旋钮初值（默认 true，超时 0.6s）；读不到的路不画灯 |
| `display.amp_background` | Amp 区统一背景色（默认 `#121212`，不分区块） |
| `display.knob_led_on` / `knob_led_off` / `knob_cap` | 旋钮 15 颗 LED 的亮色/灭色、中心旋钮帽颜色 |
| `display.stomp_colors` | 8 个 stomp 方块各自的亮色（a/b/c/d/x/mod/delay/reverb）；关闭态自动压暗 |
| `display.stomp_name_overrides` | 官方效果类型名 → 界面短标签，如 `Kemper Drive: Drive`；未列出则原样显示 |
| `logging.file` | 日志文件（默认 **`/var/log/kpa_sync/kpa-sync.log`**）。**必须放在服务用户可写的目录**：轮转靠 rename，需要目录写权限；`/var/log` 归 root 0755，文件直接放进去即使 chown 过也转不动（v1.4.3 起由 `setup.sh` 建目录） |
| `logging.max_bytes` / `backup_count` | 轮转阈值（默认 1MB / 保留 3 份）。轮转若因权限失败会自动降级为原地截断，只丢历史不刷屏 |
| `logging.use_memory_only` | `true` 时不写 SD 卡，只输出到 journal |

**刷新率说明（重要）**：渲染器直接写 `/dev/fb0`。**离屏 Surface 用与 framebuffer 完全相同的像素格式（bpp + RGBA masks）创建**，因此提交时只做一次内存整块拷贝——**没有 Python 逐像素循环**。这是关键：旧实现只在 32bpp 下走整块拷贝，16/24bpp 会退化成每帧 60 万次 Python 迭代，实测单帧高达 ~937ms（≈1fps）。现在任何位深都只做 memcpy。启动时日志会打印 framebuffer 的实际格式（如 `32bpp stride=4096 (R:ff0000 G:ff00 B:ff A:0)`）便于核对。

TUNER 页内以 `kpa.status_poll_hz`（默认 20Hz）只更新 strobe 字段；完整状态映射仍是事件即时触发 + 2Hz 心跳。若仍掉帧，把 `display.log_fps` 临时设为 `true`，重启后 `journalctl -u kpa-sync -f` 会每 5 秒打印实际 fps，渲染器每 100 帧分段打印「单帧 avg/max、绘制 avg、提交fb avg」：若「提交fb」占大头，说明该屏 stride 与行宽不一致走了逐行拷贝；若「绘制」占大头，则是字体/图形填充开销。调完记得改回 `false`。

**Stomp 方块与效果名**：每个方块下方的小字来自 KPA 真实状态——`libkp` 的 `Effect.type_name`（效果类型名，如 `Kemper Drive`、`Vintage Chorus`、`Graphic Equalizer`），经 `kpa.stomp_slots` 映射到 A/B/C/D/X/Mod/Dly/Rev。这是**效果类型名，不是用户在 KPA 面板上给槽位自定义的名字**（libkp 不暴露后者）；抓不到时该行留空，不影响其他显示。可用 `display.stomp_name_overrides` 把官方全名改成短标签（如 `Kemper Drive → Drive`），未列出的名字原样显示。注意 KPA Head 上有些效果类型 ID 可能不在 libkp 内置表里，此时 `type_name` 为 `None`，界面不显示小字——属正常降级。方块配色见 `display.stomp_colors`；开启态为亮描边 + 同色辉光底 + 亮字，关闭态为黑底 + 暗灰描边 + 暗字，亮暗对比明显。

**Amp 区与六旋钮**：标题下方是紧凑的 Amp 面板，统一背景色不分区块。左侧显示 `AMP` / `CABINET` 名称（来自 `state.amp.name` / `state.cabinet.name`），抓不到时回退显示 Performance 名（如 `001-Edward Practice`）。右侧六个旋钮 `GAIN / BASS / MIDDLE / TREBLE / PRESENCE / VOLUME`，每个按 Kemper 实体机风格画 15 颗 LED 沿 270° 弧排布（底部缺口），亮灯从起点连续亮到当前值。参数来源：Gain=`state.amp.gain`、Rig Volume=`state.rig.volume`；Bass/Middle/Treble/Presence 无 state 字段，连接后主动读 `0x0B/4~7` 初值，之后靠 `ParamChanged` 事件实时转动。**读不到的路保持无灯**（不画假指针），旋钮下方只显示英文名、不显示数值。若你希望六个灯全部跟随，需现场确认 Head 是否响应这些 NRPN 地址（类似 deviance 的排查方式）。

**实机验证记录（KPA Head + Pi 4B + 1280x720 HDMI）**：该屏 framebuffer 为 `/dev/fb0 1280x720 16bpp stride=2560 (R:f800 G:7e0 B:1f A:0)`，即标准 RGB565。修复前旧实现在此位深走 Python 逐像素循环，实测单帧 937ms / 1.1fps；改为「同格式离屏 Surface + memcpy」后，实测**单帧 7.3~7.6ms（绘制 ~4.8ms、提交fb ~2.7ms），实际重绘 17.6~19.2fps**，动画流畅。颜色掩码为标准 RGB565，无需调色。此为本机最终交付状态。

启动前校验：

```bash
cd ~/kpa_sync
python3 -c "import main; main.validate_config(main.load_config())"
```

CC 号非法（>127 / 负数 / 重复）、通道越界、缺少必需映射都会拒绝启动并在日志里明确报错。

---

## 7. CC 映射与 G-System 侧设置

### 7.1 关键实测结论：G-System LED 不响应外部 CC

默认 CC 映射已按现场 G-System 踏板设置表对齐（表里的 MIDI CC 列）。那张表是 **G-System 踩下踏板时发给 KPA 的 CC**（G-System → KPA 方向）。

**实机验证结论（2026-11-27）**：Pi 反方向发同号 CC 给 G-System，**踏板 LED 不跟随**。查 TC 官方手册确认这是硬件限制而非配置问题：

- G-System 的 MIDI 菜单只有 `MIDI Channel`、`Program Change In/Out`、`Prg.Map`、`SysEx ID`，**没有"收到 CC → 点亮某踏板 LED"的映射项**；
- switch 功能表里的 `MIDI CC #0~119` 是**发送方向**（踩下时上行 0/127），不是接收；
- MIDI 实现表虽写 `CC 0~127 Recognized`，但没有列出 CC 号到效果开关/LED 的对应关系，属固件固定行为。

**因此，正常弹奏时（控制从 G-System 踏板发起）LED 本来就跟随本地踩踏**；Pi 回发 CC 只能在"直接操作 KPA 面板改状态"时想补亮 LED，这条路已确认走不通。验证脚本 `probe_led.py`（模糊匹配端口）可复现此结论。

### 7.2 默认 CC 映射（效果块可由 `midi_in.fx_map` 覆盖）

下表是**默认值**；效果块 8 项取自 KEMPER 官方 MIDI Parameter Documentation（即 KPA 原生编号），其余几项（CC48/49、CC50~54、CC30、CC31、CC80/81/82）语义固定。

| 语义 | CC | 值 | 说明 |
|---|---|---|---|
| 当前 Slot（1~5） | 50 / 51 / 52 / 53 / 54 | 按下 127，松开忽略 | 走 `select_slot`，现场已验证屏幕同步 |
| 上一组 / 下一组 | 49 / 48 | 按下 127 | `updown_mode: bank` 整组跳 |
| 调音表开关 | 31 | 127 = 开，0 = 关（**必须 toggle**） | 走 `tuner_mode` |
| Tap | 30 | 按下 ≥64 即触发 | 走 `tap_tempo`，屏幕拍灯跟设备脉冲 |
| Stomp A / B / C / D | 17 / 18 / 19 / 20 | 127 / 0（**必须 toggle**） | `fx_map` 可改 |
| X / MOD | **22 / 24** | 127 / 0（**必须 toggle**） | 官方编号；21 未定义，勿用 |
| Delay / Reverb | 27 / 29 | 127 / 0（**必须 toggle**） | 带 spillover 的版本（26/28 不带） |
| Looper Start / Stop | 81 / 82 | 按下 1~127，松开 0（**必须 momentary**） | 原样透传，见 4.20 |
| Looper 宏（Trigger / Undo / Erase） | 80 | 按下 ≥64 / 松开 0 | 软件宏，代发 NRPN `99=125, 98=<参数号>, 06=0, 38=1`；参数号由 `looper_macro_param` 决定（默认 **90 = Trigger**），见 4.20 |

### 7.3 让 G-System LED 跟随 KPA 状态 —— 已实测确认不可行（硬件/固件限制，历史记录）

> G-System 已于 2026-12-06 换下（改为自制 20 键踏板），本节保留作为"为什么不再做 LED 同步"的依据。

先后尝试了两条路，**均实测失败**，结论是这台 G-System 的踏板 LED 无法被外部 MIDI 驱动：

| 方案 | 现场结果 | 判定 |
|---|---|---|
| Pi 发同号 CC（17/18/27/29…） | LED 不跟 | ❌（`probe_led.py` 实测） |
| Pi 发 PC 切预设（program 0~4） | **预设成功切到 A01~A05**，但踏板 LED 不跟 | ❌（`probe_pc.py` 实测） |

PC 那一路尤其有说服力：预设能切，证明 **MIDI Channel=10、Program Change In=On、Pi→G-System 发送链路全部正确**；唯独 LED 不跟。

**根因（G-System 官方手册确认）**：踏板功能设为 `MIDI CC #` 时，手册原文是"每次按下在 0 和 127 之间 toggle 并发送到 MIDI OUT"——**LED 反映的是本地踩踏的 toggle 状态**，与外部收到的任何 MIDI 无关。只有把踏板改成 `Delay On/Off`、`Loop 1 On/Off`、`Boost On/Off` 这类**内部效果开关**功能时，LED 才由内部效果状态驱动。你的踏板当前正是"MIDI CC 输出"功能，所以无论外部发 CC 还是切预设，LED 都不会跟。

**因此**：
- `midi.slot_pc_mode` 保持 **false**（默认），不要开启——开启只会让 G-System 切到错误预设而 LED 仍不变，反而造成状态误导；
- `midi.channel=10` 保留（已验证正确，若日后改踏板功能仍需要）；
- Pi 专注它真正有价值的部分：**屏幕显示**（真实效果名、亮暗对比、tuner、slot/rig），不再追求驱动 G-System LED。

**唯一可能让 LED 跟随的方向（改动大，需谨慎）**：把 G-System 踏板功能从 `MIDI CC #` 改为对应的内部效果开关（如 DELAY 踏板改 `Delay On/Off`），LED 由内部效果状态驱动。但这会改变你现有"踩踏板 → 发 CC 控制 KPA"的控制流，需要重新配置 G-System 效果路由并备份，风险较高。若确实要做，务必先 SysEx/MIDI Backup 备份全局设置与预设，逐个踏板改，改一个验证一个。正常情况下（控制从 G-System 发起）本地踩踏时 LED 本来就会亮，大多数场景无需此改动。

程序不解析文本、不能让 G-System 显示 Rig 名。

验证 MIDI 是否到达（在 Pi 上）：

```bash
python3 -c "import mido; print(mido.get_output_names())"
sudo journalctl -u kpa-sync -n 100 --no-pager | grep -i 'MIDI 端口'
```

---

## 8. 本机自检（无硬件）

```bash
cd kpa_sync
python -m unittest discover -s tests -v   # 配置校验 / 状态去重 / CC 去重 / 字段映射
python selftest.py --seconds 8            # Mock KPA + 假 MIDI + dummy 屏幕全链路
```

`selftest.py` 会打印每次状态变更与最终发出的 CC 序列，可在没有 KPA / G-System 的情况下验证逻辑与去重。这两个文件只在开发/交付包中保留，`setup.sh` 安装到 Pi 时会自动排除，演出机上只留运行必需文件。

---

## 9. 验收记录（A1~A11）

以下为验收项与测试方法；**实测结果需在真实 KPA Head + G-System 环境下填写**，不得用 Mock 结果代替。

| 编号 | 验收项 | 测试方法 | 通过条件 | 实测结果 |
|---|---|---|---|---|
| A1 | 冷启动 | 断电重启，计时到屏幕显示 | ≤60s 自动进入工作状态 | **通过（约 21s）**：2026-12-06 21:50:04 上电 → 21:50:25 进入 `KPA LINKED`，无黑屏、无需人工干预。中间 21:50:17 首次握手在 `timeout_s` 3s 后失败（Pi 刚起、eth0 未就绪；`reason` 停在默认值「启动」说明没有具体探测器触发过），5s 退避后第二次成功——属已知行为，共 8s 开销 |
| A2 | 屏幕状态同步 | G-System 踩钉切 KPA 音色 | ≤1s 更新 Rig / Perf / Slot | **通过**：2026-12-06 现场切换音色（如 `001-04 MarkV Rhythm`）屏幕 ≤1s 跟上，Perf/Rig/Slot 全对；单踩八个 stomp 逐脚跟随；KPA 面板手动开关效果同样跟随（v1.5.6 的"交还控制权"有效） |
| A3 | LED 同步 | 连续快速切 10 次，间隔 ≥0.3s | 10 次全对、无残留错灯 | **不可达**：LED 由 G-System 本地踩踏驱动，外部 CC/PC 均不跟（见 7.3） |
| A4 | Stomp 反馈 | KPA 面板手动开关 Delay | G-System 对应 LED 跟随 | **不可达**：同上，硬件/固件限制 |
| A5 | 调音表 | KPA 打开调音表并弹音 | ≤1s 切调音界面并显示音名；绿色准音区居中，指针落入即转绿（v1.4.5 起不再显示 cents 文字） | 页面切换/音名待测；本机 Head 无 deviance，指针仅动画 |
| A6 | 断网恢复 | 拔网线 10s 后插回 | 显示断开，≤10s 重连并全量重刷 | **通过（重建 0.25s）**：2026-12-06 21:50:39.473 `网线恢复（断开 5.17s），立即重建会话` → 39.727 建连完成，远快于 10s。屏显 `KPA OFFLINE`/`CABLE UNPLUGGED` 待目视复核 |
| A7 | MIDI 断开恢复 | 拔 USB-MIDI 再插回 | ≤10s 重开端口并补发全量 CC | **通过（v1.6.0 现场复测）**：v1.5.6 及以前拔插后端口不重新枚举、踏板全失效，必须重启服务（`iter_pending()` 不抛异常，重开逻辑挂在 `except` 上永远等不到）；v1.6.0 改为每 2s 主动重枚举（4.18）后，插回即自动恢复、踩踏生效，无需重启 |
| A8 | 进程自愈 | `sudo systemctl kill -s SIGSEGV kpa-sync` | ≤5s 自启并恢复 | **通过（约 2s）**：2026-12-06 21:53，pid 787 被 SIGSEGV 后由 `Restart=always`/`RestartSec=2` 拉起 pid 900（21:53:20.994），屏幕恢复完整状态 |
| A9 | 参数可配 | 改任一 CC 号或 IP 后重启 | 生效且无需改代码 | **通过**：2026-12-06 21:53 把 `midi_in.channel` 10→11 后重启，日志打印 `接收通道 11`；还原为 10 后回 `接收通道 10`。全程未改代码 |
| A10 | 长稳 | 连续运行 4 小时 | 内存增长 <50MB，无掉线累积、无日志爆量 | **通过（138h39m，四项阈值均满足）**：2026-11-30 00:05 → 12-05 18:44 单进程连续运行，`RECONN`=0、`reconnecting`/`会话结束`/`无应答`=0、`写入未生效`=0、对账漂移=0，保活 350 次无缺行，日志无爆量。内存四点：32h52m **60912KB** → 47h42m **61072KB** → 95h17m **67056KB** → 138h39m **67128KB**（全程 +6.2MB，远低于 50MB 阈值）；`VmHWM` 恒等于 `VmRSS`，无"涨上去又降回"的锯齿。**末段 43h22m 仅 +72KB（≈1.7KB/h），已收敛** |
| A11 | Looper 状态灯 | SW13 连踩三脚（录音→播放→叠录）、SW14 停止、SW14 连踩三次清空 | SW13：录音/叠录闪、播放常亮；SW14：停止时常亮、其余灭；清空后双灭 | **通过（2026-12-12，v1.9.4）**：四步逐项确认，"录音闪 / 播放常亮 / 叠录转闪 / 停止亮 SW14 / 三连清空双灭"全部正确，无残留灯、无需重启。**前提**：踏板配置软件里 SW13/SW14 两颗灯的 LED 模式必须是"常亮（电平）"——设成"闪烁"会让播放态显示成闪，与软件无关（见 4.28 第四轮，这一条曾让我们连改三版）。**已知限制**：在 KPA 面板上操作 Looper，灯不跟（面板按键不经过 Pi，状态靠 Pi 推演） |

> A10 内存的测法（供复现）：`MemoryCurrent` 在本机为 `[not set]`（unit 未开 cgroup 记账，非故障），改用
> `ps -o rss=,etime= -p $(systemctl show -p MainPID --value kpa-sync); grep -E 'VmRSS|VmHWM' /proc/$(systemctl show -p MainPID --value kpa-sync)/status`。
> `VmHWM` 是运行期峰值：**HWM == RSS** 说明当前值就是历史最高，没有锯齿；配合多点的 RSS 差值，足够判定趋势。若想让 `MemoryCurrent` 可用：`sudo systemctl set-property kpa-sync MemoryAccounting=yes`。
>
> **内存趋势已定案（2026-12-05，138h39m）**：四点数据 60912 → 61072 → 67056 → 67128KB，末段 43h22m 只涨 **72KB**（≈1.7KB/h，若线性外推约 40KB/天），说明 47h42m→95h17m 那 5.8MB 是**一次性分配器扩张**（每 4s × 8 槽的对账应答对象、字体/PIL 缓存等把内存池撑到稳态后即停），不是持续泄漏。按当前速率一年不到 15MB，对 2GB 的 Pi 无风险。**结论：`VmHWM`=`VmRSS` 且速率已归零级，判为"分配器稳态"，不是泄漏。**（此前 95h17m 时"未判定为泄漏也未判定为稳定"的存疑，由第四点消除。）

---

## 10. 现场排错清单

1. `ping 192.168.10.10` —— KPA 是否拿到 DHCP 地址、同网段通不通
2. `ethtool eth0 | grep -i speed` —— 网口协商是否正常
3. `python3 -c "import mido; print(mido.get_output_names())"` —— USB-MIDI 是否被识别
4. LED 不跟 —— 实测 G-System 踏板 LED 不响应外部 CC，也不随 PC 切预设变化（硬件/固件限制，见 7.3）。根因是踏板功能为"MIDI CC 输出"型，LED 只反映本地踩踏 toggle 状态。正常弹奏时 LED 由本地踩踏驱动本就会亮，属正常；不要再尝试外部 CC/PC 驱动，`slot_pc_mode` 保持 false
5. `vcgencmd measure_temp` —— >80℃ 先改善散热
6. `journalctl -u kpa-sync -n 100 --no-pager` —— 看错误码
7. 调音表卡顿 —— 优先加交换机改星型拓扑
8. 调音页没有音分数字 —— **v1.4.5 起调音页刻意不显示任何 cents 文字**（只留绿区、指针、`FLAT`/`SHARP`）。若你确实想确认固件是否给音分：停服务（`sudo systemctl stop kpa-sync`），跑 `.venv/bin/python probe_deviance_poll.py`，踩 TUNER 并弹琴 20 秒。**本机 Head 实测**：`tunerMode=[3,1,...]`（页面判断正常）、`polled_values=0`、`poll_failures=41`、strobe_phase 有变化，即固件不响应 $7C/15。属硬件限制：此时指针只做 strobe 动画并压暗，不要把 strobe 当音分；程序连续失败 20 次后会停止无效轮询。若 `polled_values` 非空，说明你的固件支持主动读取，把 `tuner_deviance_poll_hz` 调回 10 即可拿到真实音分（绿区随之生效）。
9. 出现吉他底噪 —— 检查 Pi / 屏电源是否与音频设备共地
10. KPA 报 `Something unexpected happened` / `_sbrk_r` / `heap_end < &stack - 44KB` 并停机 —— 先按 EXIT 恢复并 USB 备份音色；确认 `config.yaml` 里 `recycle_session_s: 0.0`、`control_reopen_s: 0`，看屏幕 `RECONN` 是否还在涨，查 `journalctl -u kpa-sync` 有无频繁的 `KPA 会话结束`。详见 4.1 节：这是连接抖动触发的 Head 固件堆泄漏，本版已从 Pi 端消除 churn 缓解；`RECONN` 仍在涨说明现场跑的不是本版或链路物理不稳（换网线/加交换机）。
11. 拔网线后屏幕仍显示 `KPA LINKED`、插回也不恢复 —— 确认现场是 **v1.2.1 及以后**：v1.2 的 `_consume()` 卡在 `reconnecting` 分支永不返回。再确认 `config.yaml` 里 `link_iface` 指向的确实是连 KPA 的网卡（默认 `eth0`）：执行 `cat /sys/class/net/eth0/carrier`，拔线应为 `0`、插着应为 `1`；若该文件报错或不存在，说明网卡名不对或载波不可用，会降级为应用层兜底（反应变慢，见 4.2）。日志应有「网线载波丢失」→「网线恢复」成对出现。见 4.3 节。
12. 拔插网线反应慢（超过 1~2 秒）—— 先确认跑的是 v1.3：`grep link_iface config.yaml`。再确认 `cat /sys/class/net/eth0/carrier` 在拔线瞬间确实变 `0`（个别 USB 网卡驱动不更新 carrier，此时只能用 operstate，仍不可用则退回 30s 兜底）。若载波正常但恢复慢，看日志「网线恢复」后是否紧跟 `KPA 连接异常`——那是 KPA 侧握手慢或 DHCP 未就绪，属设备侧耗时，Pi 端已做到零等待。
13. 踩 G-System 踏板没反应（v1.4.2 桥接）—— 按顺序查：① 屏幕上应显示 `MIDI READY`（桥接模式下它指**输入**就绪）；② `journalctl -u kpa-sync | grep "MIDI 输入"`，看是否报「没有端口匹配关键字」或「无法枚举端口」，注意 Pi 上是 `python3 -c "import mido; print(mido.get_input_names())"`；③ 确认 MIDI 线方向是 **G-System 的 OUT → 线的 IN 头**（接反了完全收不到）；④ 跑 `probe_midi_in.py` 直接看有没有消息进来，能收到说明问题在桥接配置，收不到就是接线/端口问题；⑤ 收到但切不了音色，看日志有没有 `MIDI 指令 slot N 已过期（…s），丢弃`——那是当时 KPA 未连接（`midi_action_ttl_s=1.5s` 内没连上）；⑥ 只有效果块/Delay/Reverb/Tap/Tuner 没反应，先确认跑的是 **v1.4.2**（`grep -c fx_mode config.yaml` 应为 0，v1.4.1 有该行）：效果块按 CC 值下发（`value ≥ 64` 开），Tap/Tuner 走 `tap_tempo` / `tuner_mode`，都不再受通道影响；若踩了没反应而日志里有 `MIDI 指令已下发：fx ...`，说明 KPA 侧没接受这次写，用 `probe_midi_in.py` 确认该 CC 是否真的发来了（G-System 上要选中对应的 Stomp 开关且设为 Toggle 模式）；⑦ 未知 CC（音量/表情踏板）无效时把 `midi_in.kpa_channel` 在 `1` 与 `10` 之间切换对比。
14. journal 里反复出现 `--- Logging error ---` + `PermissionError: ... '/var/log/kpa_sync.log' -> '.1'` —— 这是日志轮转没有目录写权限（见 4.7 节）。要么重跑 `sudo bash setup.sh`（会建 `/var/log/kpa_sync/` 并 chown），要么手工修：`sudo mkdir -p /var/log/kpa_sync && sudo chown admin:admin /var/log/kpa_sync && sudo mv /var/log/kpa_sync.log /var/log/kpa_sync/kpa-sync.log 2>/dev/null; sudo systemctl restart kpa-sync`，同时确认 config.yaml 的 `logging.file` 已改成 `/var/log/kpa_sync/kpa-sync.log`。v1.4.3 起即使权限再被改坏也只会降级为原地截断，不再刷屏。
15. 标题下没有 performance 名称那一行 —— **先分清是"读不到"还是"不该有"**：`journalctl -u kpa-sync | grep Performance`。① 有 `Performance 名称：Guthrie amps` → 正常，检查是否被大字行挤掉（本版会整体下移 Amp 面板，不会重叠）；② 有 `读取 Performance 名称失败（$47 @0x4000）` → 先跑 `.venv/bin/python probe_perf_name.py`：它先做基准检查（Rig Volume / Rig Name 能不能读），基准也失败就试 `--product 2`；基准通过而 `0x4000` 超时，说明该固件不提供 performance 名称，把 `kpa.perf_name_enabled` 设为 `false`（界面不显示这一行、也不再有重试日志）；③ 什么都没打印 → 当前组的 `perf` 还是 0（KPA 位置未知）或 `perf_name_address: 0`。注意这一行缺失**不影响任何控制**，只是少一行字。

---

## 11. 风险与边界（不得承诺超出范围的能力）

1. **私有协议风险**：KPA TCP 状态协议无官方文档，是社区逆向成果。KPA 固件大版本升级可能导致协议失效；程序只做降级与提示。
2. **KPA Head 兼容性**：上游 libkp 只在 Profiler Player 14.2.1 上验证，Head 部分字段可能缺失或频率低。已实测 Head 不推送 deviance；即使发 beacon + 主动请求，也不保证所有固件都返回有效值。音分不可用时不伪造读数，只能显示音名 + strobe 动画。**另**：Head 14.2.2 存在连接抖动触发的堆内存泄漏（见 4.1 节），本版只能从 Pi 端消除 churn 来缓解，无法修复设备固件；该问题需 Kemper 官方固件更新才能根治。
3. **MIDI 只是单向反馈**：只发标准 CC + 可选 PC；**实测 G-System 踏板 LED 既不响应外部 CC，也不随 PC 切预设变化**（手册确认：踏板为 MIDI CC 功能时 LED 只跟本地踩踏 toggle，见 7.3）。这是硬件/固件限制，非配置问题。正常弹奏时 LED 由本地踩踏驱动本就会亮；Pi 的 CC/PC 输出对 LED 无效果，仅保留不启用。G-System 不能显示文本。
4. **网络抖动**：直连有丢包风险，备选方案是加交换机；代码有断流检测与恢复后全量重刷。
5. **供电与地环路是硬件问题**：代码无法解决，见第 2 节红线。
6. **性能取舍**：优先稳定性与状态一致性，允许 50~200ms 级状态滞后，但不允许 LED 长期与实际不符。
7. **不能做的事**：不能替代 G-System 主控；不能反向控制 KPA 音色参数（P2 未立项）；不能输出音频。

---

## 12. 交付物

- `main.py` / `state.py` / `kpa_client.py` / `midi_in.py` / `midi_out.py` / `renderer.py`
- `config.yaml`（完整注释样例）、`requirements.txt`
- `setup.sh`（默认含 DHCP 服务器配置）、`kpa-sync.service`
- `tests/test_core.py`、`selftest.py`
- `probe_tuner.py`（页面开关探测）、`probe_deviance.py`（推送探测）、`probe_deviance_poll.py`（beacon + 主动读取验证）
- `probe_led.py`（G-System LED 是否响应外部 CC 验证）、`probe_pc.py`（G-System 是否响应 PC 切预设验证）
- `probe_midi_in.py`（监听 G-System 发来的 CC/PC，抓出踩踏映射；桥接功能上线前先跑它）
- `probe_perf_name.py`（探测 performance 名称地址：基准检查 + `0x4000`/`0x4B00` 两组地址全试，`--product 2` 可换产品字节对比）
- `probe_looper.py`（Looper 是否响应 CC81/82：绕过踏板与桥接直连 KPA，按"第1脚录音/第2脚设终点/按住=叠录/CC82 停止"走一遍，每脚前后读 `0x7d` 参数对比；`--nrpn` 换 NRPN 125/88，`--only-read` 只读状态）
- `snapshot.py`（无 X 环境下的抓屏工具：直接读 /dev/fb0 编码成 PNG，纯标准库）
- 本 README（含排错清单与验收表）

> 注：需求书中部分背景内容由豆包 AI 生成；本实现基于 libkp 0.3.0 的公开 Python API 编写。
