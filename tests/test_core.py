"""无硬件、无 libkp / pygame / mido 也能跑的核心逻辑测试：
    cd kpa_sync && python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import struct
import sys
import tempfile
import time
import unittest
import zlib
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import kpa_client
import main as app_main
import midi_in
import midi_out
from state import AppState

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.yaml")


class FakePort:
    def __init__(self, name):
        self.name = name
        self.sent = []
        self.closed = False

    def send(self, msg):
        self.sent.append(msg)

    def close(self):
        self.closed = True


class FakeMido:
    def __init__(self, names):
        self.names = names
        self.ports = []

    def get_output_names(self):
        return list(self.names)

    def open_output(self, name):
        port = FakePort(name)
        self.ports.append(port)
        return port

    def Message(self, kind, **kwargs):
        return SimpleNamespace(kind=kind, **kwargs)


class ConfigTests(unittest.TestCase):
    def test_default_config_valid(self):
        cfg = app_main.load_config(CONFIG_PATH)
        app_main.validate_config(cfg)

    def test_reject_illegal_cc(self):
        cfg = app_main.load_config(CONFIG_PATH)
        cfg["cc_mapping"]["slot"]["cc"] = 200
        with self.assertRaises(app_main.ConfigError):
            app_main.validate_config(cfg)

    def test_reject_duplicate_cc(self):
        cfg = app_main.load_config(CONFIG_PATH)
        cfg["cc_mapping"]["mod"]["cc"] = cfg["cc_mapping"]["slot"]["cc"]
        with self.assertRaises(app_main.ConfigError):
            app_main.validate_config(cfg)

    def test_reject_bad_channel(self):
        cfg = app_main.load_config(CONFIG_PATH)
        cfg["midi"]["channel"] = 0
        with self.assertRaises(app_main.ConfigError):
            app_main.validate_config(cfg)


class LoggingTests(unittest.TestCase):
    """日志轮转的权限兜底（现场 PermissionError 的回归测试）。"""

    @staticmethod
    def _close_root_handlers() -> None:
        """关掉 basicConfig 装上的文件句柄，否则 Windows 上临时目录删不掉。"""
        root = logging.getLogger()
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

    def tearDown(self) -> None:
        self._close_root_handlers()

    def test_rollover_failure_truncates_instead_of_spamming(self):
        """/var/log 归 root 时 rename 必然失败；此时应改为原地截断，不抛异常。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "kpa-sync.log")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("old" * 20)
            # 用一个同名目录占住轮转目标 "kpa-sync.log.1" -> os.remove/rename 必失败
            os.mkdir(path + ".1")

            handler = app_main.SafeRotatingFileHandler(
                path, maxBytes=16, backupCount=1, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(message)s"))
            record = logging.LogRecord("t", logging.WARNING, __file__, 1,
                                       "hello-%s", ("world",), None)
            handler.emit(record)        # 第一次写就超过 maxBytes -> 触发轮转失败
            handler.emit(record)
            handler.close()

            self.assertTrue(handler._rollover_warned, "轮转失败必须被识别并降级")
            with open(path, encoding="utf-8") as fh:
                self.assertIn("hello-world", fh.read(), "降级后仍要继续写日志")

    def test_setup_logging_falls_back_when_dir_unusable(self):
        """目录建不出来（相当于无写权限）时应退回 stderr，不抛异常。"""
        with tempfile.TemporaryDirectory() as tmp:
            blocker = os.path.join(tmp, "blocker")
            with open(blocker, "w", encoding="utf-8") as fh:
                fh.write("i am a file")
            target = os.path.join(blocker, "sub", "kpa-sync.log")
            app_main.setup_logging({"logging": {"file": target,
                                                "use_memory_only": False,
                                                "level": "WARNING"}})
            app_main.log.warning("降级日志测试")      # 不应抛
            self.assertFalse(os.path.exists(target))

    def test_logging_writes_file_in_writable_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "kpa_sync", "kpa-sync.log")
            app_main.setup_logging({"logging": {"file": target,
                                                "use_memory_only": False,
                                                "level": "WARNING"}})
            app_main.log.warning("进文件测试")
            for handler in logging.getLogger().handlers:
                handler.flush()
            with open(target, encoding="utf-8") as fh:
                self.assertIn("进文件测试", fh.read())
            self._close_root_handlers()     # 必须先释放句柄，Windows 才能删临时目录


class SnapshotTests(unittest.TestCase):
    """抓屏工具：像素换算与 PNG 编码（Pi 上无 X，只能读 /dev/fb0）。"""

    RGB565 = {"red": (11, 5), "green": (5, 6), "blue": (0, 5)}

    def test_rgb565_to_rgb(self):
        import snapshot
        raw = struct.pack("<HH", 0xF800, 0x07E0)      # 纯红、纯绿
        rows = snapshot.convert_frame(raw, 2, 1, 4, 16, self.RGB565)
        self.assertEqual(rows, [b"\xff\x00\x00\x00\xff\x00"])

    def test_bgrx_to_rgb(self):
        import snapshot
        info = {"red": (16, 8), "green": (8, 8), "blue": (0, 8)}
        raw = struct.pack("<I", 0x00FF0000)           # B=0,G=0,R=255
        rows = snapshot.convert_frame(raw, 1, 1, 4, 32, info)
        self.assertEqual(rows, [b"\xff\x00\x00"])

    def test_stride_padding_is_skipped(self):
        """行尾有 padding 时，第二行不能串到第一行的补位字节上。"""
        import snapshot
        raw = struct.pack("<HH", 0xF800, 0x0000) + b"\x00\x00\x00\x00"   # 2 像素 + 4 字节 padding
        raw += struct.pack("<HH", 0x001F, 0x0000) + b"\x00\x00\x00\x00"  # 纯蓝
        rows = snapshot.convert_frame(raw, 2, 2, 8, 16, self.RGB565)
        self.assertEqual(rows[1][:3], b"\x00\x00\xff")

    def test_png_roundtrip(self):
        import snapshot
        rows = [b"\xff\x00\x00" * 2, b"\x00\x00\xff" * 2]
        data = snapshot.encode_png(2, 2, rows)
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        # 顺着 chunk 走一遍，确认 IHDR 尺寸与 IDAT 能被 zlib 还原
        pos, chunks = 8, {}
        while pos < len(data):
            length = struct.unpack_from(">I", data, pos)[0]
            tag = data[pos + 4:pos + 8]
            chunks[tag] = data[pos + 8:pos + 8 + length]
            pos += 12 + length
        self.assertEqual(struct.unpack(">II", chunks[b"IHDR"][:8]), (2, 2))
        raw = zlib.decompress(chunks[b"IDAT"])
        self.assertEqual(raw, b"\x00" + rows[0] + b"\x00" + rows[1])


class StateTests(unittest.TestCase):
    def test_dedup_and_nested_stomps(self):
        s = AppState()
        s.apply({"rig_name": "Rig A", "stomps": {"delay": True, "amp": False}})
        first = s.drain_changes()
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["stomps"], {"delay": True, "amp": False})

        s.apply({"rig_name": "Rig A", "stomps": {"delay": True, "amp": False}})
        self.assertEqual(s.drain_changes(), [])

        s.apply({"stomps": {"delay": False}})
        second = s.drain_changes()
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["stomps"], {"delay": False})
        self.assertEqual(s.snapshot()["stomps"], {"delay": False, "amp": False})

    def test_force_full(self):
        s = AppState()
        s.apply({"slot": 3, "rig_name": "X"})
        s.drain_changes()
        s.force_full()
        full = s.drain_changes()[0]
        self.assertEqual(full["slot"], 3)
        self.assertEqual(full["rig_name"], "X")
        self.assertIn("stomps", full)

    def test_take_dirty(self):
        s = AppState()
        self.assertTrue(s.take_dirty())
        self.assertFalse(s.take_dirty())
        s.apply({"slot": 1})
        self.assertTrue(s.take_dirty())


class MidiTests(unittest.TestCase):
    def setUp(self):
        self.cfg = app_main.load_config(CONFIG_PATH)
        # 假端口名跟着配置里的关键字走，换踏板只改配置时测试不会误报"打不开端口"。
        keyword = str((self.cfg.get("midi") or {}).get("device_name_keyword") or "MIDI")
        keyword = keyword.split(",")[0].strip() or "MIDI"
        self.fake = FakeMido([f"{keyword} [test]"])
        self.old_mido = midi_out.mido
        midi_out.mido = self.fake

    def tearDown(self):
        midi_out.mido = self.old_mido

    def test_cc_dedup(self):
        sender = midi_out.MidiSender(self.cfg)
        self.assertTrue(sender.ready)
        sender.send_state_change({"slot": 3, "tuner_active": True})
        port = self.fake.ports[0]
        # independent: slot3 => CC52=127，其余 preset CC=0；tuner=CC31
        self.assertEqual([(m.control, m.value) for m in port.sent],
                         [(50, 0), (51, 0), (52, 127), (53, 0), (54, 0), (31, 127)])

        sender.send_state_change({"slot": 3, "tuner_active": True})
        self.assertEqual(len(port.sent), 6)         # 值未变，不发送

        sender.send_state_change({"stomps": {"delay": True}})
        self.assertEqual((port.sent[-1].control, port.sent[-1].value), (27, 127))
        sender.send_state_change({"stomps": {"delay": False}})
        self.assertEqual((port.sent[-1].control, port.sent[-1].value), (27, 0))

    def test_slot_independent_switch(self):
        """切换 slot 时只有旧/新两路真正变化（去重生效）。"""
        sender = midi_out.MidiSender(self.cfg)
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 1})
        self.assertEqual([(m.control, m.value) for m in port.sent],
                         [(50, 127), (51, 0), (52, 0), (53, 0), (54, 0)])
        port.sent.clear()
        sender.send_state_change({"slot": 2})
        self.assertEqual([(m.control, m.value) for m in port.sent], [(50, 0), (51, 127)])

    def test_slot_value_mode_compat(self):
        """slot_mode=value 时退回单 CC 带值（旧方式）。"""
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["slot_mode"] = "value"
        sender = midi_out.MidiSender(cfg)
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 4})
        self.assertEqual([(m.control, m.value) for m in port.sent], [(100, 4)])

    def test_slot_pc_mode_sends_pc_not_cc(self):
        """slot_pc_mode=true 时 slot 变化只发 PC，不发独立 slot CC。"""
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["slot_pc_mode"] = True
        sender = midi_out.MidiSender(cfg)
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 3})
        # program = slot-1 = 2；没有任何 CC（slot CC 被 PC 取代）
        self.assertEqual([(m.kind, getattr(m, "program", None)) for m in port.sent],
                         [("program_change", 2)])
        self.assertFalse(any(getattr(m, "control", None) in (50, 51, 52, 53, 54)
                             for m in port.sent))

    def test_slot_pc_dedup_and_offset(self):
        """同一 slot 不重发 PC；offset 影响 program；端口重开补发。"""
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["slot_pc_mode"] = True
        cfg["midi"]["slot_pc_offset"] = 5
        sender = midi_out.MidiSender(cfg)
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 1})      # program = 0+5 = 5
        self.assertEqual([getattr(m, "program", None) for m in port.sent], [5])
        sender.send_state_change({"slot": 1})      # 去重，不重发
        self.assertEqual(len(port.sent), 1)
        sender.send_state_change({"slot": 2})      # program = 1+5 = 6
        self.assertEqual([getattr(m, "program", None) for m in port.sent], [5, 6])

        # 端口关闭重开后强制补发
        port.closed = True
        sender.tick()
        port = self.fake.ports[-1]
        sender.send_state_change({"slot": 2})
        self.assertEqual([getattr(m, "program", None) for m in port.sent], [6])

    def test_multi_port_broadcast(self):
        """两块踏板各一路：同一份灯状态发给每一路，同名不同 client 也能区分。"""
        self.fake.names = ["MIDI Adapter:MIDI Adapter MIDI 1 20:0",
                           "MIDI Adapter:MIDI Adapter MIDI 1 32:0"]
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["device_name_keyword"] = "MIDI Adapter"
        sender = midi_out.MidiSender(cfg)
        self.assertTrue(sender.ready)
        self.assertEqual(len(self.fake.ports), 2)
        sender.send_state_change({"stomps": {"a": True}})
        for port in self.fake.ports:
            self.assertEqual([(m.control, m.value) for m in port.sent], [(17, 127)])

    def test_second_port_hotplug(self):
        """第二路后插上：只给新路补发全量，已在的那路不重发。"""
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["device_name_keyword"] = "MIDI Adapter"
        self.fake.names = ["MIDI Adapter:MIDI Adapter MIDI 1 20:0"]
        sender = midi_out.MidiSender(cfg)
        first = self.fake.ports[0]
        sender.send_state_change({"slot": 1})
        before = len(first.sent)
        self.assertEqual(before, 5)

        self.fake.names.append("MIDI Adapter:MIDI Adapter MIDI 1 32:0")
        sender._next_scan = 0.0
        sender.tick()
        self.assertTrue(sender.consume_reopened())
        second = self.fake.ports[-1]
        sender.send_state_change({"slot": 1})
        self.assertEqual(len(second.sent), 5)        # 新路补发全量
        self.assertEqual(len(first.sent), before)    # 老路值未变，一条不重发

    def test_skip_midi_through_and_own_client(self):
        """关键字留空时也不能往 Midi Through / 自家监听客户端发（会自环）。"""
        self.fake.names = ["Midi Through:Midi Through Port-0 14:0",
                           "RtMidiIn Client:RtMidi input 128:0",
                           "MIDI Adapter:MIDI Adapter MIDI 1 20:0"]
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["device_name_keyword"] = ""
        sender = midi_out.MidiSender(cfg)
        self.assertEqual(len(self.fake.ports), 1)
        self.assertIn("MIDI Adapter", self.fake.ports[0].name)

    def test_reassert_resends_after_delay(self):
        """到点原样重发一次（绕过去重），把被固件清掉的灯钉回去。"""
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["reassert_ms"] = 300
        sender = midi_out.MidiSender(cfg)
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 2})
        self.assertEqual(len(port.sent), 5)
        sender.tick()
        self.assertEqual(len(port.sent), 5)           # 还没到点
        sender._reassert_at = 0.0
        sender.tick()
        self.assertEqual(len(port.sent), 10)          # 重发一轮
        self.assertEqual([(m.control, m.value) for m in port.sent[5:]],
                         [(50, 0), (51, 127), (52, 0), (53, 0), (54, 0)])

    def test_reassert_can_be_disabled(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["reassert_ms"] = 0
        sender = midi_out.MidiSender(cfg)
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 2})
        sender._reassert_at = 0.0
        sender.tick()
        self.assertEqual(len(port.sent), 5)

    def test_reassert_repeats_for_long_press(self):
        """按住超过 reassert_ms 时不能只补一枪：连发 reassert_times 轮。"""
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["reassert_ms"] = 300
        cfg["midi"]["reassert_times"] = 3
        sender = midi_out.MidiSender(cfg)
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 2})
        for _ in range(3):
            sender._reassert_at = 0.0
            sender.tick()
        self.assertEqual(len(port.sent), 5 + 3 * 5)
        sender._reassert_at = 0.0
        sender.tick()                                  # 第 4 次不该再发
        self.assertEqual(len(port.sent), 5 + 3 * 5)

    def test_pedal_input_triggers_full_resend(self):
        """踩踏板（含"踩的是当前 slot、状态没变"）后全量重钉一次灯。"""
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["reassert_input_delay_ms"] = 120
        sender = midi_out.MidiSender(cfg)
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 3})
        n = len(port.sent)
        self.assertEqual(n, 5)

        sender.note_pedal_input()
        self.assertEqual(len(sender._full_queue), 2)   # 两枪：+120ms / +470ms
        sender.tick()
        self.assertEqual(len(port.sent), n)            # 延迟未到，不发

        sender._full_queue = [0.0]
        sender.tick()
        self.assertEqual(len(port.sent), n + 5)        # 全量重发
        self.assertEqual([(m.control, m.value) for m in port.sent[n:]],
                         [(50, 0), (51, 0), (52, 127), (53, 0), (54, 0)])

    def test_pedal_input_resend_can_be_disabled(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["midi"]["reassert_on_input"] = False
        sender = midi_out.MidiSender(cfg)
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 3})
        n = len(port.sent)
        sender.note_pedal_input()
        self.assertEqual(sender._full_queue, [])       # 没安排重发
        sender.tick()
        self.assertEqual(len(port.sent), n)

    def test_reopen_triggers_full_resend(self):
        sender = midi_out.MidiSender(self.cfg)
        self.assertTrue(sender.consume_reopened())
        port = self.fake.ports[0]
        sender.send_state_change({"slot": 2})
        self.assertEqual(len(port.sent), 5)         # 5 路 preset CC

        port.closed = True
        sender.tick()
        self.assertTrue(sender.consume_reopened())
        # 补发全量前的去重缓存已清空（多路时按端口分开记，全部为空）
        self.assertEqual([len(v) for v in sender._last.values()], [0])
        self.assertFalse(sender.consume_reopened())


class RendererTests(unittest.TestCase):
    """用最小 pygame 替身覆盖三种界面状态，避免依赖真实 SDL。"""

    def test_draw_all_views(self):
        import renderer

        class FakeSurf:
            def __init__(self, size=(1024, 600)):
                self._size = size

            def get_rect(self):
                return SimpleNamespace(left=0, top=0, right=0, centerx=0,
                                       width=self._size[0], height=self._size[1])

            def get_width(self):
                return self._size[0]

            def get_height(self):
                return self._size[1]

            def fill(self, *a, **k):
                pass

            def blit(self, *a, **k):
                pass

        rendered_texts = []

        class FakeFont:
            def size(self, text):
                return (len(str(text)) * 10, 20)

            def render(self, text, aa, color):
                rendered_texts.append(str(text))
                return FakeSurf((len(str(text)) * 10, 20))

        fake_pygame = SimpleNamespace(
            Surface=FakeSurf,
            Rect=lambda x, y, w, h: SimpleNamespace(x=x, y=y, w=w, h=h),
            display=SimpleNamespace(
                init=lambda: None,
                set_mode=lambda size: FakeSurf(size),
                set_caption=lambda text: None,
                flip=lambda: None,
            ),
            font=SimpleNamespace(init=lambda: None, Font=lambda *a, **k: FakeFont()),
            draw=SimpleNamespace(rect=lambda *a, **k: None,
                                 line=lambda *a, **k: None,
                                 circle=lambda *a, **k: None),
            event=SimpleNamespace(pump=lambda: None),
            quit=lambda: None,
        )
        cfg = app_main.load_config(CONFIG_PATH)
        cfg["display"]["driver"] = "dummy"
        cfg["display"]["font_path"] = ""

        old = renderer.pygame
        renderer.pygame = fake_pygame
        try:
            screen = renderer.ScreenRenderer(cfg)
            self.assertIsNotNone(screen.screen)
            base = dict(AppState().snapshot(), conn_ok=True, midi_ok=True,
                        rig_name="Crunchy Vox", perf_name="Guthrie amps",
                        perf=3, slot=2, morph=64,
                        amp_name="MARK V", cabinet_name="MESA 212",
                        knobs={"gain": 0.7, "bass": 0.4, "middle": 0.5,
                               "treble": 0.6, "presence": 0.3, "volume": 0.8},
                        stomps={"a": True, "b": False, "c": False, "d": True,
                                "x": True, "mod": False, "delay": True, "reverb": False},
                        stomp_names={"a": "Kemper Drive", "b": "Vintage Chorus",
                                     "c": "Graphic Equalizer", "d": "Vintage Chorus",
                                     "x": "Wah Wah", "mod": "Vintage Chorus",
                                     "delay": "Single Delay", "reverb": "Hall Reverb"})
            screen.draw(base)
            self.assertTrue(any("RECONN 0" in t for t in rendered_texts),
                            "RECONN 应在计数为 0 时常驻显示，方便现场观察抖动")
            self.assertIn("Guthrie amps", rendered_texts,
                          "Performance 名称应画在标题下方")
            screen.draw(dict(base, tuner_active=True, tuner_note="A4",
                             tuner_cents=-12, tuner_cents_valid=True))
            self.assertIn("FLAT", rendered_texts)
            self.assertIn("SHARP", rendered_texts)
            self.assertFalse([t for t in rendered_texts if "cents" in t],
                             "调音页不再输出 cents 诊断文字（只留绿区与指针）")
            screen.draw(dict(base, tuner_active=True, tuner_note="A4",
                             tuner_cents=0, tuner_cents_valid=False,
                             tuner_strobe_phase=9000))
            screen.draw(dict(base, conn_ok=False, data_delay=True, temp_c=82.0,
                             error_code="E_KPA_LINK"))
            screen.draw(dict(base, conn_ok=False, data_delay=True, link_down=True))
            self.assertTrue(any("CABLE UNPLUGGED" in t for t in rendered_texts),
                            "拔网线应显示等待网线，不能误显示 RETRYING（程序刻意不重试）")
            screen.pump()
            screen.close()
        finally:
            renderer.pygame = old


class _FakeLinkModel:
    """最小 libkp 替身：可控的 connection 快照值 + 可选的首个事件。

    用于模拟"物理拔网线"：TCP 半开时 libkp 收不到 EOF，state().connection
    会一直停在 connected，且 events() 里再无任何事件。
    """
    def __init__(self, values, first_event=None):
        self.values = list(values)
        self.n = 0
        self.queue = asyncio.Queue()
        if first_event is not None:
            self.queue.put_nowait(first_event)

    def events(self):
        return self.queue

    def state(self):
        i = min(self.n, len(self.values) - 1)
        self.n += 1
        return SimpleNamespace(
            rig=SimpleNamespace(name="X", volume=None),
            amp=SimpleNamespace(name=None, gain=None),
            cabinet=SimpleNamespace(name=None),
            current_bank=0, current_rig_slot=0,
            tuner=SimpleNamespace(note=None, deviance=None),
            status=SimpleNamespace(strobe_phase=0, strobe_segments=()),
            morph=None,
            effect=lambda _name: None,
            connection=SimpleNamespace(value=self.values[i]),
        )


class ConnectionStabilityTests(unittest.TestCase):
    """KPA Head 固件内存断言的 Pi 端缓解：默认禁止任何周期性会话重建。

    根因：libkp 的 ConnectOptions 出厂默认 recycle=RecyclePolicy(max_age=600)，
    旧代码又主动打开 control_reopen，并在 _session 里套了一层 while 重连循环。
    三者叠加造成 TCP 反复开合（churn），Head 14.2.2 上每次握手泄漏一点堆，
    累积数小时后触发 heap/stack 保护断言停机。
    """
    def _build(self, **overrides):
        try:
            from libkp import RecyclePolicy  # noqa: F401  仅用于判断是否可用
        except Exception as exc:
            self.skipTest(f"libkp 不可用: {exc}")
        cfg = {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"], **overrides)}
        client = kpa_client.KpaClient(cfg, AppState(), lambda _x: None)
        return client._build_options()

    def test_default_config_disables_churn(self):
        cfg = app_main.load_config(CONFIG_PATH)["kpa"]
        self.assertEqual(float(cfg["recycle_session_s"]), 0.0)
        self.assertEqual(float(cfg["control_reopen_s"]), 0.0)
        self.assertFalse(bool(cfg["tuner_beacon"]))
        self.assertEqual(float(cfg["tuner_deviance_poll_hz"]), 0.0)
        self.assertGreaterEqual(float(cfg["reconnect_interval_s"]), 5.0)
        self.assertGreater(float(cfg["link_dead_after_s"]), float(cfg["stale_after_s"]))

    def test_options_have_no_periodic_rebuild(self):
        o = self._build()
        self.assertIsNone(o.recycle, "默认不得启用 600s 会话回收")
        self.assertIsNone(o.reconnect.control_reopen, "默认不得周期性重开 control link")
        self.assertIsNotNone(o.reconnect.stream, "仍需保留真断线时的内部自愈")

    def test_recycle_and_control_reopen_are_opt_in(self):
        o = self._build(recycle_session_s=600.0, control_reopen_s=30.0)
        self.assertIsNotNone(o.recycle)
        self.assertEqual(o.recycle.max_age, 600.0)
        self.assertEqual(o.reconnect.control_reopen, 30.0)

    def test_disconnect_grace_prevents_immediate_session_rebuild(self):
        """链路短时断开后自愈：_consume 不返回；持续断开超宽限才允许重建。"""
        try:
            import libkp  # noqa: F401
        except Exception as exc:
            self.skipTest(f"libkp 不可用: {exc}")

        async def run():
            class FakeModel:
                def __init__(self, values):
                    self.values = list(values)
                    self.n = 0
                    self.queue = asyncio.Queue()

                def events(self):
                    return self.queue

                def state(self):
                    i = min(self.n, len(self.values) - 1)
                    self.n += 1
                    return SimpleNamespace(
                        rig=SimpleNamespace(name="X", volume=None),
                        amp=SimpleNamespace(name=None, gain=None),
                        cabinet=SimpleNamespace(name=None),
                        current_bank=0, current_rig_slot=0,
                        tuner=SimpleNamespace(note=None, deviance=None),
                        status=SimpleNamespace(strobe_phase=0, strobe_segments=()),
                        morph=None,
                        effect=lambda _name: None,
                        connection=SimpleNamespace(value=self.values[i]),
                    )

            cfg = {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"],
                               disconnect_grace_s=0.2,
                               tuner_deviance_poll_hz=0, knob_poll=False,
                               tuner_beacon=False, status_poll_hz=20)}
            seen = []
            client = kpa_client.KpaClient(cfg, AppState(), seen.append)

            # 前 2 帧 disconnected，之后恢复 connected：宽限期内自愈，不该 return
            model = FakeModel(["disconnected", "disconnected", "connected"])
            task = asyncio.create_task(client._consume(model))
            try:
                await asyncio.sleep(0.5)
                self.assertFalse(task.done(), "短时断开自愈后不应重建会话")
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            # 持续 disconnected 超过宽限：才允许退回外层单次重连
            model2 = FakeModel(["disconnected"])
            await asyncio.wait_for(client._consume(model2), timeout=2.0)

        asyncio.run(run())

    def test_link_dead_detects_unplugged_cable(self):
        """拔网线：TCP 半开、libkp 快照仍报 connected，靠事件流停摆判定死链。

        v1.2 回归：旧代码永远 return 不了，界面一直 KPA LINKED，插回也不重连。
        """
        try:
            import libkp  # noqa: F401
        except Exception as exc:
            self.skipTest(f"libkp 不可用: {exc}")

        async def run():
            cfg = {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"],
                               link_dead_after_s=1.0, stale_after_s=0.1,
                               disconnect_grace_s=5.0,
                               tuner_deviance_poll_hz=0, knob_poll=False,
                               tuner_beacon=False, status_poll_hz=20)}
            seen = []
            client = kpa_client.KpaClient(cfg, AppState(), seen.append)
            # 先来一个事件代表连接正常，随后彻底静默 = 拔掉网线
            model = _FakeLinkModel(["connected"], first_event=object())
            await asyncio.wait_for(client._consume(model), timeout=3.0)
            self.assertTrue(any(d.get("conn_ok") is False for d in seen),
                            "死链时必须把 conn_ok 置 False，界面才会显示 KPA OFFLINE")
            self.assertTrue(any(d.get("data_delay") for d in seen))

        asyncio.run(run())

    def test_silent_kpa_from_start_does_not_rebuild(self):
        """KPA 从头静默（本会话从未收到事件）不得误判死链，避免反复重建。"""
        try:
            import libkp  # noqa: F401
        except Exception as exc:
            self.skipTest(f"libkp 不可用: {exc}")

        async def run():
            cfg = {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"],
                               link_dead_after_s=1.0, stale_after_s=0.1,
                               disconnect_grace_s=5.0,
                               tuner_deviance_poll_hz=0, knob_poll=False,
                               tuner_beacon=False, status_poll_hz=20)}
            client = kpa_client.KpaClient(cfg, AppState(), lambda _x: None)
            model = _FakeLinkModel(["connected"])   # 无任何事件
            task = asyncio.create_task(client._consume(model))
            try:
                await asyncio.sleep(1.5)
                self.assertFalse(task.done(), "从未收到事件时不应触发死链重建（防 churn）")
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(run())


class LinkLayerTests(unittest.TestCase):
    """演出级快速拔插：用网卡载波检测替代"事件静默"推断。

    目标时序（config 默认值）：拔线 0.5s 提示 DATA DELAY、1.0s 切 KPA OFFLINE；
    插回后进入零退避快速重连窗口，目标 1s 内恢复。
    硬约束：拔线期间绝不重建会话——网线没插回时重建必然失败，只会制造 churn。
    """

    def test_carrier_timing_matches_show_requirement(self):
        f = kpa_client.carrier_link_state
        self.assertEqual(f(0.0, 0.5, 1.0), (False, True), "未到 0.5s 不该提示延迟")
        self.assertEqual(f(0.49, 0.5, 1.0), (False, True))
        self.assertEqual(f(0.5, 0.5, 1.0), (True, True), "0.5s 起提示 DATA DELAY")
        self.assertEqual(f(0.99, 0.5, 1.0), (True, True))
        self.assertEqual(f(1.0, 0.5, 1.0), (True, False), "1s 起切 KPA OFFLINE")
        self.assertEqual(f(9.0, 0.5, 1.0), (True, False))
        # 参数顺序错位时必须仍满足"先延迟、后离线"
        self.assertEqual(f(0.5, 0.5, 0.5), (True, False))

    def test_config_link_layer_defaults(self):
        cfg = app_main.load_config(CONFIG_PATH)["kpa"]
        self.assertEqual(str(cfg["link_iface"]), "eth0",
                         "必须指向连 KPA 的网卡，否则载波检测会失效")
        self.assertLessEqual(float(cfg["data_delay_after_s"]), 0.5)
        self.assertLessEqual(float(cfg["link_offline_after_s"]), 1.0)
        self.assertGreater(float(cfg["link_offline_after_s"]),
                           float(cfg["data_delay_after_s"]))
        self.assertGreaterEqual(int(cfg["link_confirm_samples"]), 1)
        self.assertLessEqual(float(cfg["relink_retry_s"]), 0.5,
                             "快速窗口内重试要够密，1s 内才能试多次")
        self.assertGreaterEqual(float(cfg["link_dead_after_s"]), 10.0,
                                "应用层兜底要比演出阈值保守，避免安静间隙误判死链")
        self.assertGreater(float(cfg["link_dead_after_s"]), float(cfg["stale_after_s"]))

    # ------------------------------------------------------------------
    def _client(self, **overrides):
        cfg_kpa = dict(app_main.load_config(CONFIG_PATH)["kpa"],
                       link_iface="eth0", link_poll_ms=20, link_confirm_samples=1,
                       data_delay_after_s=0.1, link_offline_after_s=0.2,
                       tuner_deviance_poll_hz=0, knob_poll=False,
                       tuner_beacon=False, status_poll_hz=20)
        cfg_kpa.update(overrides)
        seen = []
        client = kpa_client.KpaClient({"kpa": cfg_kpa}, AppState(), seen.append)
        return client, seen

    def _with_carrier(self, carrier_fn, body):
        old = kpa_client.read_link_carrier
        kpa_client.read_link_carrier = carrier_fn
        try:
            asyncio.run(body())
        finally:
            kpa_client.read_link_carrier = old

    def test_unplugged_cable_never_rebuilds(self):
        """拔线期间 _consume 常驻不返回，并按阈值渐进提示。"""
        try:
            import libkp  # noqa: F401
        except Exception as exc:
            self.skipTest(f"libkp 不可用: {exc}")

        counter = {"i": 0}

        def fake_carrier(_iface):
            i = counter["i"]
            counter["i"] += 1
            return i == 0          # 首帧有载波，随后一直无载波

        async def body():
            client, seen = self._client()
            task = asyncio.create_task(client._consume(_FakeLinkModel(["connected"])))
            try:
                await asyncio.sleep(0.6)
                self.assertFalse(task.done(), "网线仍拔着时不允许重建会话（那只会制造 churn）")
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self.assertTrue(any(d.get("data_delay") is True for d in seen),
                            "拔线超阈值后应提示 DATA DELAY")
            self.assertTrue(any(d.get("conn_ok") is False for d in seen),
                            "拔线超阈值后应切 KPA OFFLINE")
            self.assertTrue(any(d.get("link_down") is True for d in seen),
                            "界面需要知道是拔线，显示等待网线而不是 RETRYING")

        self._with_carrier(fake_carrier, body)

    def test_replug_returns_for_zero_backoff_rebuild(self):
        """插回网线：_consume 立即返回并置快速重连窗口，外层零退避重建。"""
        try:
            import libkp  # noqa: F401
        except Exception as exc:
            self.skipTest(f"libkp 不可用: {exc}")

        counter = {"i": 0}

        def fake_carrier(_iface):
            i = counter["i"]
            counter["i"] += 1
            return i >= 8          # 约 8×20ms 拔线，之后插回

        async def body():
            client, _seen = self._client(relink_fast_window_s=3.0)
            await asyncio.wait_for(client._consume(_FakeLinkModel(["connected"])),
                                   timeout=2.0)
            self.assertGreater(client._relink_fast_until, 0.0,
                               "插回网线后应进入零退避快速重连窗口")

        self._with_carrier(fake_carrier, body)

    def test_short_blip_keeps_session(self):
        """极短闪断（低于提示阈值）不重建会话，避免磕接头造成 churn。"""
        try:
            import libkp  # noqa: F401
        except Exception as exc:
            self.skipTest(f"libkp 不可用: {exc}")

        counter = {"i": 0}

        def fake_carrier(_iface):
            i = counter["i"]
            counter["i"] += 1
            return i != 1          # 仅 1 帧无载波（20ms）后恢复

        async def body():
            client, _seen = self._client()
            task = asyncio.create_task(client._consume(_FakeLinkModel(["connected"])))
            try:
                await asyncio.sleep(0.3)
                self.assertFalse(task.done(), "闪断不应导致会话重建")
                self.assertEqual(client._relink_fast_until, 0.0,
                                 "闪断不应进入快速重连窗口")
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        self._with_carrier(fake_carrier, body)

    def test_carrier_unavailable_falls_back_to_app_layer(self):
        """载波不可用（Windows / link_iface 留空）时保持原有兜底，不阻塞不误判。"""
        async def body():
            client, _seen = self._client(link_dead_after_s=1.0, stale_after_s=0.1)
            model = _FakeLinkModel(["connected"], first_event=object())
            await asyncio.wait_for(client._consume(model), timeout=3.0)
            self.assertEqual(client._relink_fast_until, 0.0,
                             "载波不可用时不得启用快速重连")

        self._with_carrier(lambda _iface: None, body)


class LibkpIntegrationTests(unittest.TestCase):
    def test_fake_device_roundtrip(self):
        """用 libkp 自带的假 Profiler 验证连接/订阅/字段映射（不依赖真实硬件）。"""
        try:
            import asyncio
            from libkp.testing import FakeDevice, answer_requests
        except Exception as exc:
            self.skipTest(f"libkp 不可用: {exc}")

        async def run():
            fake = await FakeDevice(responder=answer_requests).start()
            cfg = {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"],
                               host="127.0.0.1", port=fake.port,
                               timeout_s=3.0, reconnect_interval_s=0.5,
                               reconnect_max_s=2.0, recycle_session_s=0)}
            state = AppState()
            seen = []
            client = kpa_client.KpaClient(cfg, state, lambda d: (seen.append(d), state.apply(d)))
            client.start()
            try:
                await asyncio.sleep(2.0)
            finally:
                client.stop()
                await fake.stop()
            self.assertTrue(seen, "没有收到任何状态事件")
            self.assertTrue(any(item.get("conn_ok") for item in seen))
            self.assertEqual(state.snapshot()["rig_name"], "X")

        asyncio.run(run())


class MappingTests(unittest.TestCase):
    def test_note_name(self):
        self.assertEqual(kpa_client.note_name(69), "A4")
        self.assertEqual(kpa_client.note_name(None), "--")

    def test_map_device_state(self):
        cfg = {"kpa": app_main.load_config(CONFIG_PATH)["kpa"]}
        client = kpa_client.KpaClient(cfg, AppState(), lambda _x: None)
        effect = lambda on, name=None: SimpleNamespace(on=on, is_empty=False, type_name=name)
        snap = SimpleNamespace(
            rig=SimpleNamespace(name="  Crunchy Vox  "),
            current_bank=2,
            current_rig_slot=3,
            tuner=SimpleNamespace(note=69, deviance=9000),
            status=SimpleNamespace(strobe_active=True),
            morph=16383,
            effect=lambda name: {
                "A": effect(True, "Kemper Drive"), "B": effect(False, "Vintage Chorus"),
                "C": effect(False, "Graphic Equalizer"), "D": effect(True, "Vintage Chorus"),
                "X": effect(True, "Wah Wah"), "MOD": effect(None, "Vintage Chorus"),
                "DLY": effect(True, "Single Delay"), "REV": effect(False, None),
            }.get(name),
        )
        # 未收到 Tuner Mode State 前，tuner_active 应为 False（弹琴/strobe 不再触发）
        mapped = client._map(snap)
        self.assertEqual(mapped["rig_name"], "Crunchy Vox")
        self.assertEqual(mapped["perf"], 3)
        self.assertEqual(mapped["slot"], 4)
        self.assertEqual(mapped["tuner_note"], "A4")
        self.assertEqual(mapped["tuner_cents"], 5)
        self.assertFalse(mapped["tuner_active"])
        self.assertEqual(mapped["morph"], 127)
        self.assertEqual(mapped["stomps"], {
            "a": True, "b": False, "c": False, "d": True,
            "x": True, "delay": True, "reverb": False,
        })
        # 抓取到的效果类型名单独走 stomp_names，不污染 MIDI 用的 stomps 布尔字典
        self.assertEqual(mapped["stomp_names"], {
            "a": "Kemper Drive", "b": "Vintage Chorus", "c": "Graphic Equalizer",
            "d": "Vintage Chorus", "x": "Wah Wah", "mod": "Vintage Chorus",
            "delay": "Single Delay",
        })
        self.assertNotIn("reverb", mapped["stomp_names"])  # None 名字不写入

        # 收到 Tuner Mode State value=1 后应打开（模拟踩 TUNER 键）
        client._tuner_mode_open = True
        self.assertTrue(client._map(snap)["tuner_active"])
        # value=3 后应关闭
        client._tuner_mode_open = False
        self.assertFalse(client._map(snap)["tuner_active"])

    def test_tuner_mode_state_event(self):
        """Tuner Mode State (page=127, number=126) 事件驱动页面开关。"""
        cfg = {"kpa": app_main.load_config(CONFIG_PATH)["kpa"]}
        client = kpa_client.KpaClient(cfg, AppState(), lambda _x: None)
        self.assertFalse(client._tuner_mode_open)

        if not hasattr(kpa_client, "ParamChanged") or kpa_client.ParamChanged == ():
            self.skipTest("libkp 未安装，跳过真实事件类测试")

        from libkp.state import ParamChanged
        # 踩 TUNER：value=1 -> 打开
        for ev in (ParamChanged(127, 126, 1),):
            if getattr(ev, "page", None) == kpa_client.TUNER_MODE_PAGE and \
               getattr(ev, "number", None) == kpa_client.TUNER_MODE_NUMBER and \
               int(ev.value) == kpa_client.TUNER_MODE_OPEN_VALUE:
                client._tuner_mode_open = True
        self.assertTrue(client._tuner_mode_open)
        # 其他参数不应影响
        client._tuner_mode_open = False
        ev = ParamChanged(127, 125, 1)
        if getattr(ev, "page", None) == kpa_client.TUNER_MODE_PAGE and \
           getattr(ev, "number", None) == kpa_client.TUNER_MODE_NUMBER:
            client._tuner_mode_open = True
        self.assertFalse(client._tuner_mode_open)


class PerfNameTests(unittest.TestCase):
    """Performance 名称（$47 @0x4000）：换组后延迟读、失败递增重试、永不放弃。

    0x4000 才是 Kemper 扩展地址 1<<14 那一组；0x10000 现场实测无应答
    （RequestTimeoutError, address 65536），别改回去。
    """

    def _client(self, **overrides):
        kpa = dict(app_main.load_config(CONFIG_PATH)["kpa"], **overrides)
        seen = []
        client = kpa_client.KpaClient({"kpa": kpa}, AppState(), seen.append)
        return client, seen

    def test_address_parses_hex_and_default(self):
        client, _ = self._client()
        self.assertEqual(client._perf_name_address(), 0x4000)
        self.assertEqual(self._client(perf_name_address="0x4000")[0]._perf_name_address(), 0x4000)
        self.assertEqual(self._client(perf_name_address=0)[0]._perf_name_address(), 0)
        # 非法值退回默认，不抛异常（配置写错不该让演出开不了机）
        self.assertEqual(self._client(perf_name_address="abc")[0]._perf_name_address(), 0x4000)

    def test_address_encodes_like_forum_capture(self):
        """0x4000 的 5×7bit 地址段必须是 00 00 01 00 00。

        现场踩过的坑：把地址写成 0x10000（1<<16）时设备完全不应答，报文地址段
        变成 00 00 04 00 00。这条断言把"正确的 1<<14"钉死，避免以后又改回去。
        """
        try:
            from libkp import nrpn
        except Exception:                       # pragma: no cover
            self.skipTest("libkp 不可用")
        msg = nrpn.request_extended_string(nrpn.PRODUCT_PROFILER, nrpn.DEVICE_OMNI,
                                           kpa_client.PERF_NAME_ADDRESS_DEFAULT)
        self.assertEqual(bytes(msg[8:13]), bytes([0x00, 0x00, 0x01, 0x00, 0x00]))
        self.assertEqual(msg[6], 0x47)          # Request Extended String
        # slot rig 名紧邻其后：0x4001 的最后一字节是 01
        slot1 = nrpn.request_extended_string(nrpn.PRODUCT_PROFILER, nrpn.DEVICE_OMNI,
                                            kpa_client.PERF_NAME_SLOT_RIG_BASE)
        self.assertEqual(bytes(slot1[8:13]), bytes([0x00, 0x00, 0x01, 0x00, 0x01]))

    def test_reads_name_once_per_bank(self):
        import asyncio
        client, seen = self._client(perf_name_after_bank_s=0)
        calls = []

        class FakeModel:
            async def request_ext_string(self, addr):
                calls.append(addr)
                return "Guthrie amps"

        model = FakeModel()

        async def run():
            client._maybe_refresh_perf_name(model, 3)
            await client._perf_name_task
            # 同一组再触发：名字已在，不该再发请求（省一次往返，也不打扰设备）
            client._maybe_refresh_perf_name(model, 3)
            await asyncio.sleep(0)

        asyncio.run(run())
        self.assertEqual(calls, [0x4000])
        self.assertEqual(client._perf_name, "Guthrie amps")
        self.assertTrue([x for x in seen if x.get("perf_name") == "Guthrie amps"])

    def test_switching_bank_marks_old_name_stale(self):
        """换组不清空旧名字，只标 stale：整行消失比"暗一会儿"更像服务挂了。

        现场问题（v1.4.6）：切整组音色后那行绿字直接没了，必须重启服务才回来。
        根因是换组瞬间清空 + 首次请求几乎必然超时 + 3 次后永久放弃。
        """
        import asyncio
        client, seen = self._client(perf_name_after_bank_s=0)

        class FakeModel:
            async def request_ext_string(self, addr):
                return "Jazz cleans"

        client._perf_name = "Guthrie amps"
        client._perf_name_bank = 3
        asyncio.run(self._refresh(client, FakeModel(), 4))
        # 没有推送空名字（否则界面会闪一下"无此行"），而是标 stale 让界面画暗色
        self.assertFalse([x for x in seen if x.get("perf_name") == ""])
        self.assertTrue([x for x in seen if x.get("perf_name_stale") is True])
        self.assertEqual(client._perf_name, "Jazz cleans")
        self.assertFalse(client._perf_name_stale, "读到新名字后必须转亮")

    async def _refresh(self, client, model, perf):
        client._maybe_refresh_perf_name(model, perf)
        await client._perf_name_task

    def test_new_bank_waits_for_rig_load(self):
        """换组后第一个请求要等 KPA 加载完 rig，否则 300ms 必超时。"""
        import asyncio
        client, _ = self._client(perf_name_after_bank_s=1.2)

        class FakeModel:
            def __init__(self):
                self.calls = 0

            async def request_ext_string(self, addr):
                self.calls += 1
                return "Jazz cleans"

        model = FakeModel()

        async def run():
            client._maybe_refresh_perf_name(model, 4)
            self.assertIsNone(client._perf_name_task,
                              "换组瞬间不该发请求（KPA 正在加载）")
            client._perf_name_next_try = 0.0      # 模拟延迟已过
            client._maybe_refresh_perf_name(model, 4)
            await client._perf_name_task

        asyncio.run(run())
        self.assertEqual(model.calls, 1)
        self.assertEqual(client._perf_name, "Jazz cleans")

    def test_backoff_grows_then_falls_into_idle(self):
        """3/6/12/20s 递增，超过 max_attempts 后固定每分钟——永不放弃。"""
        client, _ = self._client(perf_name_retry_s=3.0, perf_name_retry_max_s=20.0,
                                 perf_name_max_attempts=4, perf_name_idle_retry_s=60.0)
        self.assertEqual([client._perf_name_backoff(n) for n in (1, 2, 3, 4)],
                         [3.0, 6.0, 12.0, 20.0])
        self.assertEqual(client._perf_name_backoff(5), 60.0)
        self.assertEqual(client._perf_name_backoff(99), 60.0)

    def test_failure_keeps_retrying_instead_of_giving_up(self):
        """读不到也不能永久放弃：现场一次超时就要重启服务才算"修好"。"""
        import asyncio
        client, seen = self._client(perf_name_max_attempts=2, perf_name_after_bank_s=0)

        class FailingModel:
            def __init__(self):
                self.calls = 0

            async def request_ext_string(self, addr):
                self.calls += 1
                raise TimeoutError("no reply")

        model = FailingModel()

        async def run():
            for _ in range(5):
                client._perf_name_next_try = 0.0   # 跳过退避，只验证"不放弃"
                client._maybe_refresh_perf_name(model, 3)
                await client._perf_name_task

        asyncio.run(run())
        self.assertEqual(model.calls, 5, "超过 max_attempts 后应转低频兜底而不是停止")
        self.assertEqual(client._perf_name, "")
        # 失败不推送空名字，界面保持不画这一行（不占位、不闪）
        self.assertFalse([x for x in seen if x.get("perf_name") == ""])


class TunerCentsTests(unittest.TestCase):
    """Head 不发 deviance 时的降级与主动读取。"""

    def _client(self, **kpa_overrides):
        cfg = {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"], **kpa_overrides)}
        return kpa_client.KpaClient(cfg, AppState(), lambda _x: None)

    def _snap(self, deviance):
        return SimpleNamespace(
            rig=SimpleNamespace(name="Rig"),
            current_bank=0,
            current_rig_slot=0,
            tuner=SimpleNamespace(note=69, deviance=deviance),
            status=SimpleNamespace(strobe_phase=4321, strobe_segments=(1, 2, 3)),
            morph=None,
            effect=lambda _name: None,
        )

    def test_no_deviance_is_not_reported_as_zero_cents(self):
        client = self._client()
        mapped = client._map(self._snap(None))
        self.assertFalse(mapped["tuner_cents_valid"])
        self.assertEqual(mapped["tuner_cents_source"], "")
        self.assertEqual(mapped["tuner_strobe_phase"], 4321)
        self.assertEqual(mapped["tuner_strobe_segments"], (1, 2, 3))

    def test_requested_deviance_marks_cents_valid(self):
        client = self._client()
        client._tuner_deviance = 9000
        client._deviance_source = "request"
        mapped = client._map(self._snap(None))
        self.assertTrue(mapped["tuner_cents_valid"])
        self.assertEqual(mapped["tuner_cents"], 5)
        self.assertEqual(mapped["tuner_cents_source"], "request")

    def test_beacon_requested_on_connect(self):
        calls = []

        class FakeModel:
            async def send_beacon(self, **kwargs):
                calls.append(kwargs)

        async def run(client):
            await client._send_tuner_beacon(FakeModel(), init=True)

        # 2026-11-28 起默认关闭 beacon；显式打开时发送逻辑仍需正常
        asyncio.run(run(self._client(tuner_beacon=True)))
        self.assertEqual(calls, [{"init": True, "tuner": True, "lease_secs": 30}])

        calls.clear()
        asyncio.run(run(self._client()))
        self.assertEqual(calls, [], "默认配置下不应再发任何 tuner beacon")

    def test_poll_loop_reads_deviance_in_tuner_page(self):
        class FakeModel:
            def __init__(self):
                self.calls = []

            async def request_param(self, page, number):
                self.calls.append((page, number))
                return 9000

        async def run():
            client = self._client(tuner_deviance_poll_hz=20)
            client._tuner_mode_open = True
            model = FakeModel()
            task = asyncio.create_task(client._deviance_poll_loop(model))
            await asyncio.sleep(0.25)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return client, model

        client, model = asyncio.run(run())
        self.assertGreater(len(model.calls), 0)
        self.assertTrue(all(call == (0x7C, 0x0F) for call in model.calls))
        self.assertEqual(client._tuner_deviance, 9000)
        self.assertEqual(client._deviance_source, "request")

    def test_emit_status_publishes_strobe_fields(self):
        seen = []
        client = self._client()
        client.on_state = seen.append

        class FakeModel:
            def status(self):
                return SimpleNamespace(strobe_phase=16384 + 123,
                                       strobe_segments=(7, 8, 9))

        client._emit_status(FakeModel())
        self.assertEqual(seen[-1], {
            "tuner_strobe_phase": 123,
            "tuner_strobe_segments": (7, 8, 9),
        })

    def test_poll_loop_stops_after_repeated_failures(self):
        class FailingModel:
            def __init__(self):
                self.calls = 0

            async def request_param(self, page, number):
                self.calls += 1
                raise TimeoutError("no reply")

        async def run():
            client = self._client(tuner_deviance_poll_hz=50,
                                  tuner_deviance_poll_max_failures=3)
            client._tuner_mode_open = True
            model = FailingModel()
            await asyncio.wait_for(client._deviance_poll_loop(model), timeout=2.0)
            return model

        model = asyncio.run(run())
        self.assertEqual(model.calls, 3)


class AmpKnobTests(unittest.TestCase):
    """Amp 名称读取/回退与六旋钮参数解析。"""

    def _client(self):
        cfg = {"kpa": app_main.load_config(CONFIG_PATH)["kpa"]}
        return kpa_client.KpaClient(cfg, AppState(), lambda _x: None)

    def _snap(self, amp_name=None, cab_name=None, gain=None, volume=None):
        return SimpleNamespace(
            rig=SimpleNamespace(name="Edward Practice", volume=volume),
            amp=SimpleNamespace(name=amp_name, gain=gain),
            cabinet=SimpleNamespace(name=cab_name),
            current_bank=0,
            current_rig_slot=0,
            tuner=SimpleNamespace(note=0, deviance=None),
            status=SimpleNamespace(strobe_phase=0, strobe_segments=()),
            morph=None,
            effect=lambda _name: None,
        )

    def test_map_amp_names_and_knobs(self):
        client = self._client()
        mapped = client._map(self._snap(amp_name=" MARK V ", cab_name=" MESA 212 ",
                                        gain=8191, volume=16383))
        self.assertEqual(mapped["amp_name"], "MARK V")
        self.assertEqual(mapped["cabinet_name"], "MESA 212")
        self.assertAlmostEqual(mapped["knobs"]["gain"], 0.5, delta=0.01)
        self.assertAlmostEqual(mapped["knobs"]["volume"], 1.0, delta=0.01)

    def test_names_blank_when_unavailable(self):
        """抓不到名称时留空，由渲染器回退 Performance 名。"""
        mapped = self._client()._map(self._snap())
        self.assertEqual(mapped["amp_name"], "")
        self.assertEqual(mapped["cabinet_name"], "")

    def test_param_changed_updates_knobs(self):
        if not hasattr(kpa_client, "ParamChanged") or kpa_client.ParamChanged == ():
            self.skipTest("libkp 未安装，跳过真实事件类测试")
        from libkp.state import ParamChanged
        client = self._client()
        # Bass = page 0x0B, number 4
        self.assertTrue(client._apply_knob_event(ParamChanged(0x0B, 4, 8191)))
        self.assertAlmostEqual(client._knobs["bass"], 0.5, delta=0.01)
        # 非旋钮参数不命中
        self.assertFalse(client._apply_knob_event(ParamChanged(127, 126, 1)))
        # 越界值被裁剪
        client._apply_knob_event(ParamChanged(0x04, 1, 99999))
        self.assertEqual(client._knobs["volume"], 1.0)

    def test_read_knobs_initializes_all_six(self):
        class FakeModel:
            def __init__(self):
                self.calls = []

            async def request_param(self, page, number):
                self.calls.append((page, number))
                return 8191

        async def run():
            client = self._client()
            model = FakeModel()
            await client._read_knobs(model)
            return client, model

        client, model = asyncio.run(run())
        self.assertEqual(len(model.calls), 6)
        self.assertEqual(set(client._knobs), set(kpa_client.KNOB_PARAMS))
        self.assertTrue(client._knobs_initialized)

    def test_state_knob_field_roundtrip(self):
        s = AppState()
        s.apply({"knobs": {"gain": 0.6}, "amp_name": "MARK V"})
        self.assertEqual(s.snapshot()["knobs"], {"gain": 0.6})
        self.assertEqual(s.snapshot()["amp_name"], "MARK V")
        self.assertIn("knobs", s.drain_changes()[0])


class MidiBridgeTests(unittest.TestCase):
    """G-System 踩踏 -> Pi -> KPA（网络）。

    接线：G-System MIDI OUT -> Pi 的 USB-MIDI IN，KPA 不再直接收 MIDI。
    硬约束（libkp 源码）：PC 与 CC48~54 被拒收，必须走 Navigator；
    其余 CC 原样透传，字节与直连时一致，因此行为一致。
    """

    def _client(self, **overrides):
        kpa = {"mock": False, "midi_action_ttl_s": 1.5}
        kpa.update(overrides)
        return kpa_client.KpaClient({"kpa": kpa}, None, lambda _x: None)

    # ---- 解码 ----------------------------------------------------------
    def test_updown_steps_bank_by_default(self):
        """现场要的是"上一组/下一组"，不是逐个音色；默认必须是 bank。"""
        import midi_in
        import mido
        up = mido.Message("control_change", channel=9, control=48, value=127)
        down = mido.Message("control_change", channel=9, control=49, value=127)
        self.assertEqual(midi_in.decode(up, channel=10), [("bank", 1)])
        self.assertEqual(midi_in.decode(down, channel=10), [("bank", -1)])
        # 松开消息必须忽略，否则一次踩踏会连切两次
        self.assertEqual(
            midi_in.decode(mido.Message("control_change", channel=9, control=48, value=0),
                           channel=10),
            [])

    def test_updown_rig_mode_opt_in(self):
        """updown_mode=rig 时才逐音色。"""
        import midi_in
        import mido
        msg = mido.Message("control_change", channel=9, control=48, value=127)
        self.assertEqual(midi_in.decode(msg, channel=10, updown_mode="rig"), [("step", 1)])
        self.assertEqual(
            midi_in.decode(mido.Message("control_change", channel=9, control=49, value=127),
                           channel=10, updown_mode="rig"),
            [("step", -1)])

    def test_updown_bank_mode(self):
        import midi_in
        import mido
        msg = mido.Message("control_change", channel=9, control=48, value=127)
        self.assertEqual(midi_in.decode(msg, channel=10, updown_mode="bank"), [("bank", 1)])

    def test_slots_1_to_5(self):
        import midi_in
        import mido
        for cc in range(50, 55):
            msg = mido.Message("control_change", channel=9, control=cc, value=127)
            self.assertEqual(midi_in.decode(msg, channel=10), [("slot", cc - 49)])
        # 松开=0 不能触发切档
        self.assertEqual(
            midi_in.decode(mido.Message("control_change", channel=9, control=52, value=0),
                           channel=10),
            [])

    def test_program_change_goes_through_navigator(self):
        import midi_in
        import mido
        msg = mido.Message("program_change", channel=9, program=7)
        self.assertEqual(midi_in.decode(msg, channel=10), [("nav", 7)])

    def test_other_cc_passthrough_retargets_channel(self):
        """未识别的 CC（如音量踏板 CC7）透传时必须把通道位改写为 KPA 认的通道。

        G-System 发 ch10（0xB9），但 KPA 参数流按 libkp 的 CC_CHANNEL=0
        （通道 1）认消息；照抄 0xB9 会被设备丢弃——现场"踩了没反应"即此。
        """
        import midi_in
        import mido
        msg = mido.Message("control_change", channel=9, control=7, value=100)
        actions = midi_in.decode(msg, channel=10)
        self.assertEqual(len(actions), 1)
        kind, payload = actions[0]
        self.assertEqual(kind, "raw")
        self.assertEqual(payload, bytes([0xB0, 7, 100]),
                         "通道位应改写为 1（状态字节 0xB0），其余字节不变")
        # 关掉透传则只剩空
        self.assertEqual(midi_in.decode(msg, channel=10, passthrough_others=False), [])

    def test_passthrough_channel_can_be_disabled_or_matched(self):
        """kpa_channel=0 原样透传；kpa_channel=10 与源通道相同则字节不变。"""
        import midi_in
        import mido
        msg = mido.Message("control_change", channel=9, control=11, value=127)
        self.assertEqual(midi_in.decode(msg, channel=10, kpa_channel=0)[0][1],
                         bytes([0xB9, 11, 127]))
        self.assertEqual(midi_in.decode(msg, channel=10, kpa_channel=10)[0][1],
                         bytes([0xB9, 11, 127]))
        self.assertEqual(midi_in.decode(msg, channel=10, kpa_channel=1)[0][1],
                         bytes([0xB0, 11, 127]))

    def test_realtime_and_wrong_channel_ignored(self):
        import midi_in
        import mido
        # G-System 每条消息前夹一个 0xFF（System Reset），不能转给 KPA
        self.assertEqual(midi_in.decode(mido.Message("reset")), [])
        self.assertEqual(midi_in.decode(mido.Message("clock")), [])
        wrong = mido.Message("control_change", channel=0, control=48, value=127)
        self.assertEqual(midi_in.decode(wrong, channel=10), [])

    def test_effect_blocks_decode_to_levels(self):
        """CC17~20/27/29 是 Toggle 踏板：值本身就是目标状态，不做翻转。

        现场抓包（每个踩 4 下）：CC17 依次为 0/127/0/127，一次踩踏只发一条消息。
        因此 127 必须映射为"开"、0 映射为"关"；若按翻转处理，第一次踩踏
        （值为 0）就会把本来就开着的块关掉，语义正好相反。
        """
        import midi_in
        import mido
        expect = {17: "A", 18: "B", 19: "C", 20: "D", 27: "DLY", 29: "REV"}
        for cc, slot in expect.items():
            on = mido.Message("control_change", channel=9, control=cc, value=127)
            off = mido.Message("control_change", channel=9, control=cc, value=0)
            self.assertEqual(midi_in.decode(on, channel=10), [("fx", (slot, True))],
                             f"CC{cc}=127 应打开 {slot}")
            self.assertEqual(midi_in.decode(off, channel=10), [("fx", (slot, False))],
                             f"CC{cc}=0 应关闭 {slot}")
            # 幂等：重复同值不能反向
            self.assertEqual(midi_in.decode(on, channel=10), [("fx", (slot, True))])

    def test_effect_blocks_never_fall_back_to_raw(self):
        """效果块必须走原生接口：ch10 原始字节会被 KPA 丢弃（v1.4.1 现场结论）。"""
        import midi_in
        import mido
        msg = mido.Message("control_change", channel=9, control=17, value=0)
        kinds = [k for k, _ in midi_in.decode(msg, channel=10)]
        self.assertEqual(kinds, ["fx"])

    def test_tap_and_tuner_use_native_controls(self):
        import midi_in
        import mido
        tap_on = mido.Message("control_change", channel=9, control=30, value=127)
        tap_off = mido.Message("control_change", channel=9, control=30, value=0)
        self.assertEqual(midi_in.decode(tap_on, channel=10), [("tap", None)])
        self.assertEqual(midi_in.decode(tap_off, channel=10), [])
        self.assertEqual(
            midi_in.decode(mido.Message("control_change", channel=9, control=31, value=127),
                           channel=10),
            [("tuner", True)])
        self.assertEqual(
            midi_in.decode(mido.Message("control_change", channel=9, control=31, value=0),
                           channel=10),
            [("tuner", False)])

    def test_effect_debounce_ignores_duplicate_burst(self):
        """同一效果块的重复报文（USB 重传 / 127+0 成对发）在去抖窗口内只下发第一条。"""
        import midi_in
        import mido
        calls = []
        bridge = midi_in.MidiBridge({"midi_in": {"enabled": False, "fx_debounce_ms": 300}},
                                   lambda k, a: calls.append((k, a)))
        press = mido.Message("control_change", channel=9, control=17, value=127)
        echo = mido.Message("control_change", channel=9, control=17, value=0)
        bridge._dispatch(press)
        bridge._dispatch(echo)
        self.assertEqual(calls, [("fx", ("A", True))])
        # 去抖窗口过期后，同一条消息应重新生效
        bridge._fx_last["A"] -= 1.0
        bridge._dispatch(echo)
        self.assertEqual(calls, [("fx", ("A", True)), ("fx", ("A", False))])

    # ---- 指令下发 ------------------------------------------------------
    def test_apply_actions_dispatches_to_navigator(self):
        class FakeModel:
            def __init__(self):
                self.calls = []

            def select_slot(self, n):
                self.calls.append(("slot", n))

            def step_rig(self, d):
                self.calls.append(("step", d))

            def step_bank(self, forward):
                self.calls.append(("bank", forward))

            def navigate_to(self, i):
                self.calls.append(("nav", i))

            async def send_raw(self, payload):
                self.calls.append(("raw", bytes(payload)))

            async def set_effect_enabled(self, slot, on):
                self.calls.append(("fx", slot, on))

            async def tap_tempo(self):
                self.calls.append(("tap",))

            async def tuner_mode(self, open_):
                self.calls.append(("tuner", open_))

        async def run():
            client = self._client()
            client._actions = asyncio.Queue()
            now = time.monotonic()
            for item in [("slot", 3), ("step", 1), ("step", -1), ("bank", True),
                         ("nav", 12), ("raw", b"\xb9\x11\x00"),
                         ("fx", ("A", False)), ("fx", ("DLY", True)),
                         ("tap", None), ("tuner", True)]:
                client._actions.put_nowait((item[0], item[1], now))
            model = FakeModel()
            await client._apply_actions(model)
            return model

        model = asyncio.run(run())
        self.assertEqual(model.calls, [
            ("slot", 3), ("step", 1), ("step", -1), ("bank", True),
            ("nav", 12), ("raw", b"\xb9\x11\x00"),
            # 按 CC 值下发：127=开、0=关，不读当前状态、不取反
            ("fx", "A", False), ("fx", "DLY", True),
            ("tap",), ("tuner", True)])

    def test_expired_action_is_dropped(self):
        """断线时踩的那一脚，重连后不能再执行——否则音色会跳回上一首。"""

        class FakeModel:
            def __init__(self):
                self.calls = []

            def select_slot(self, n):
                self.calls.append(("slot", n))

        async def run():
            client = self._client()
            client._actions = asyncio.Queue()
            client._actions.put_nowait(("slot", 1, time.monotonic() - 10))
            model = FakeModel()
            await client._apply_actions(model)
            return model

        self.assertEqual(asyncio.run(run()).calls, [])

    def test_action_error_does_not_kill_session(self):
        """单条指令失败（未连接/越界）不能把会话带走，后续指令照常执行。"""

        class FakeModel:
            def __init__(self):
                self.calls = []

            def select_slot(self, n):
                raise RuntimeError("RigLoadRequiresNavigatorError")

            def step_rig(self, d):
                self.calls.append(("step", d))

        async def run():
            client = self._client()
            client._actions = asyncio.Queue()
            now = time.monotonic()
            client._actions.put_nowait(("slot", 2, now))
            client._actions.put_nowait(("step", 1, now))
            model = FakeModel()
            await client._apply_actions(model)
            return model

        self.assertEqual(asyncio.run(run()).calls, [("step", 1)])

    def test_submit_returns_false_without_live_session(self):
        self.assertFalse(self._client().submit("slot", 1))

    def test_submit_enqueues_when_session_live(self):
        async def run():
            client = self._client()
            client._loop = asyncio.get_running_loop()
            client._actions = asyncio.Queue()
            ok = client.submit("slot", 4)
            await asyncio.sleep(0)     # call_soon_threadsafe 是排程，让出一拍才落地
            kind, arg, ts = client._actions.get_nowait()
            return ok, kind, arg, ts

        ok, kind, arg, _ts = asyncio.run(run())
        self.assertTrue(ok)
        self.assertEqual((kind, arg), ("slot", 4))

    # ---- 配置 ----------------------------------------------------------
    def test_config_bridge_defaults(self):
        cfg = app_main.load_config(CONFIG_PATH)
        self.assertTrue(bool(cfg["midi"].get("enabled", False)),
                        "v1.8.0 起 LED 同步启用：自制踏板是双向 gadget，能收 CC 点灯")
        self.assertIn("MIDI Adapter", str(cfg["midi"]["device_name_keyword"]),
                      "输出端口关键字要匹配现场踏板的 mido 端口名")
        self.assertTrue(bool(cfg["midi_in"]["enabled"]))
        self.assertIn("MIDI Adapter", str(cfg["midi_in"]["device_name_keyword"]))
        self.assertEqual(int(cfg["midi_in"]["channel"]), 10)
        self.assertEqual(int(cfg["midi_in"].get("looper_macro_param", 0)), 90,
                         "宏 CC80 现场配的是 Trigger（页 125 参数 90）")
        self.assertEqual(str(cfg["midi_in"]["updown_mode"]), "bank",
                         "Up/Down 默认应是上一组/下一组")
        self.assertEqual(int(cfg["midi_in"]["kpa_channel"]), 1,
                         "透传改写的目标通道必须是 libkp 自己用的通道 1")
        self.assertTrue(bool(cfg["midi_in"]["passthrough_others"]))
        self.assertGreater(float(cfg["kpa"]["midi_action_ttl_s"]), 0.2)

    def test_bridge_disabled_is_inert(self):
        import midi_in
        calls = []
        bridge = midi_in.MidiBridge({"midi_in": {"enabled": False}}, lambda k, a: calls.append(k))
        bridge.start()
        bridge._dispatch  # 存在即可
        bridge.stop()
        self.assertFalse(bridge.ready)
        self.assertEqual(calls, [])


class RebuildBudgetTests(unittest.TestCase):
    """会话重建节奏与"静默先探活"（v1.4.9）。

    背景：2026-11-29 放一晚，RECONN 涨到 23，KPA 固件再次 _sbrk_r 断言。
    先试过"每小时最多 4 次 + 900s 冷却"，但冷却期内设备已恢复也连不上，
    演出不可接受，已撤掉——重连永远不被拦，只把起因（静默误判）堵住。
    """

    def _client(self, **kpa_overrides):
        cfg = {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"], **kpa_overrides)}
        return kpa_client.KpaClient(cfg, AppState(), lambda _x: None)

    def test_normal_backoff_when_idle(self):
        client = self._client()
        delay, kind = client._rebuild_decision(now=time.monotonic())
        self.assertEqual(kind, "normal")
        self.assertAlmostEqual(delay, client._backoff)

    def test_fast_window_uses_short_retry(self):
        client = self._client()
        now = time.monotonic()
        client._relink_fast_until = now + 3.0
        delay, kind = client._rebuild_decision(now)
        self.assertEqual(kind, "fast")
        self.assertLessEqual(delay, 0.5)

    def test_fast_window_is_capped(self):
        client = self._client()
        now = time.monotonic()
        client._relink_fast_until = now + 3.0
        client._relink_attempts = 3
        _delay, kind = client._rebuild_decision(now)
        self.assertEqual(kind, "normal", "快速重连试满 3 次必须回常规退避，不能无限握手")

    def test_many_rebuilds_never_block_recovery(self):
        """近一小时重建 20 次也不许冷却：设备重启后必须能立刻恢复。"""
        client = self._client()
        now = time.monotonic()
        client._rebuild_times = [now - 60 * i for i in range(0, 20)]
        delay, kind = client._rebuild_decision(now)
        self.assertEqual(kind, "normal")
        self.assertLessEqual(delay, client._max_backoff,
                             "退避仍受 reconnect_max_s 约束，但绝不进入长冷却")

    def test_silence_with_carrier_probes_instead_of_rebuilding(self):
        """有载波且探活成功 → 不判死、不重建，只刷新计时。"""
        calls = []

        class SilentModel:
            async def request_param(self, page, number):
                calls.append((page, number))
                return 100

        client = self._client(link_dead_probe=True)
        ok = asyncio.run(client._probe_alive(SilentModel()))
        self.assertTrue(ok)
        self.assertEqual(calls, [(0x04, 0x01)], "探活应读 Rig Volume $41")

    def test_probe_failure_returns_false(self):
        class DeadModel:
            async def request_param(self, page, number):
                raise asyncio.TimeoutError()

        client = self._client()
        self.assertFalse(asyncio.run(client._probe_alive(DeadModel())))


class RecyclePolicyTests(unittest.TestCase):
    """会话回收必须真的关掉（2026-11-29 一整晚 23 次握手的元凶）。

    libkp 的 ConnectOptions 出厂默认是 RecyclePolicy(max_age=600)：每 10 分钟
    主动断链重建 + 一次 46 条 burst。日志里只表现为"KPA 链路 reconnecting"，
    与设备断流长得一模一样。
    """

    def _opts(self, **overrides):
        cfg = {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"], **overrides)}
        return kpa_client.KpaClient(cfg, AppState(), lambda _x: None)._build_options()

    def test_recycle_disabled_by_default(self):
        self.assertIsNone(self._opts().recycle,
                          "recycle=None 才是关闭；传默认值就等于每 600s 重建一次")

    def test_nonzero_config_really_enables_recycle(self):
        opts = self._opts(recycle_session_s=600.0)
        self.assertIsNotNone(opts.recycle)
        self.assertEqual(opts.recycle.max_age, 600.0,
                         "显式配了非 0 值就是真的会回收，日志里不该再出现意外")

    def test_sync_burst_on_by_default(self):
        self.assertEqual(self._opts().sync, kpa_client.SyncStrategy.STREAM_BURST)


class KeepaliveTests(unittest.TestCase):
    """空闲保活（v1.5.1）。

    现场证据：2026-11-29 整晚无人操作，重连间隔精确 600.0s、共 23 次；
    同时 `recycle_session_s=0.0` 已确认 libkp 的 10 分钟回收没开。结论是
    设备侧在"客户端 600s 没发过报文"之后主动掐会话。修法是定时说句话，
    不是把会话推倒重建——重建才是固件堆只增不减的那一步。
    """

    def _client(self, **overrides):
        cfg = {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"], **overrides)}
        return kpa_client.KpaClient(cfg, AppState(), lambda _x: None)

    def test_keepalive_reads_param_and_sends_beacon(self):
        calls = []

        class Model:
            async def request_param(self, page, number):
                calls.append(("read", page, number))
                return 100

            async def send_beacon(self, init, tuner, lease_secs):
                calls.append(("beacon", init, tuner, lease_secs))

        client = self._client()
        ok = asyncio.run(client._send_keepalive(Model()))
        self.assertTrue(ok)
        self.assertEqual(calls[0], ("read", 0x04, 0x01), "保活应读 Rig Volume $41")
        self.assertEqual(calls[1][0], "beacon")
        self.assertFalse(calls[1][1], "保活 beacon 必须是 init=False（不重开会话）")
        self.assertFalse(calls[1][2], "空闲保活不该顺手把设备切进 tuner 推送模式")
        self.assertEqual(client._keepalives, 1)

    def test_beacon_can_be_switched_off(self):
        calls = []

        class Model:
            async def request_param(self, page, number):
                return 100

            async def send_beacon(self, **_kw):
                calls.append("beacon")

        client = self._client(keepalive_beacon=False)
        self.assertTrue(asyncio.run(client._send_keepalive(Model())))
        self.assertEqual(calls, [], "keepalive_beacon=false 时只读参数，不发 beacon")

    def test_failure_is_reported_but_never_raises(self):
        class DeadModel:
            async def request_param(self, page, number):
                raise asyncio.TimeoutError()

        client = self._client()
        self.assertFalse(asyncio.run(client._send_keepalive(DeadModel())),
                         "保活失败只返回 False，由 libkp 判定链路，不在这里升级成重建")

    def test_beacon_error_does_not_lose_the_successful_read(self):
        class HalfModel:
            async def request_param(self, page, number):
                return 100

            async def send_beacon(self, **_kw):
                raise RuntimeError("stream 写失败")

        client = self._client()
        self.assertTrue(asyncio.run(client._send_keepalive(HalfModel())),
                        "读成功就算保活成功；beacon 失败只降级为 debug")

    def test_default_interval_leaves_margin_under_device_timeout(self):
        kpa = app_main.load_config(CONFIG_PATH)["kpa"]
        idle = float(kpa.get("keepalive_idle_s", 0) or 0)
        self.assertGreater(idle, 0.0, "默认必须开着，否则整晚又是每 10 分钟一次握手")
        self.assertLessEqual(idle, 300.0,
                             "间隔必须明显小于设备 600s 的空闲阈值，留出至少一倍余量")


class TapLedTests(unittest.TestCase):
    """顶部 TAP 拍灯（v1.5.2）。

    灯态来源必须是设备 FAST 块的 BeatPulse：按 BPM 自己算相位，一旦中途改
    tempo（或切到不同 BPM 的 rig）就会和 KPA 面板错拍。本地推算只作兜底，
    而且只在**知道 BPM** 时启用——未知节拍下让灯凭空闪等于编数据。
    """

    def _lit(self, **state):
        import renderer
        obj = renderer.ScreenRenderer.__new__(renderer.ScreenRenderer)
        return obj._tap_lit(state)

    def test_follows_device_pulse_exactly(self):
        now = time.monotonic()
        self.assertTrue(self._lit(tap_beat=True, tap_ts=now, tempo_bpm=120))
        self.assertFalse(self._lit(tap_beat=False, tap_ts=now, tempo_bpm=120),
                         "刚收到脉冲时必须以设备给的 on/off 为准，不能自作主张补拍")

    def test_falls_back_to_local_beat_when_device_goes_quiet(self):
        stale = time.monotonic() - 10.0        # 远超 2.5 拍
        seen = set()
        for _ in range(40):                    # 40 × 10ms = 0.4s，覆盖 0.5s 周期的大半
            seen.add(self._lit(tap_beat=False, tap_ts=stale, tempo_bpm=120))
            time.sleep(0.01)
        self.assertIn(True, seen,
                      "设备不再推脉冲时灯还得继续闪——它是'设备正常工作'的指示，不能死")

    def test_never_blinks_without_tempo(self):
        for _ in range(5):
            self.assertFalse(self._lit(tap_beat=False, tap_ts=0.0, tempo_bpm=0),
                             "BPM 未知时画亮就是在编一个不存在的节拍")
            time.sleep(0.01)

    def test_map_carries_tap_fields_to_state(self):
        client = kpa_client.KpaClient(
            {"kpa": dict(app_main.load_config(CONFIG_PATH)["kpa"])},
            AppState(), lambda _x: None,
        )
        client._beat_on = True
        client._beat_ts = 123.0

        class Rig:
            name = "Crunch"
            tempo_bpm = 96

        class Snap:
            rig = Rig()

        out = client._map(Snap())
        self.assertTrue(out["tap_beat"])
        self.assertEqual(out["tap_ts"], 123.0)
        self.assertEqual(out["tempo_bpm"], 96, "快照里的 rig.tempo_bpm 应作为兜底带出去")


class StompEchoTests(unittest.TestCase):
    """效果块本地回显（v1.5.3）。

    现场 2026-11-29：next/prev 换组、slot1~5、tuner、tap 全部能同步，
    唯独 A/B/C/D/X/MOD/DLY/REV 八个方块不跟。说明状态流本身是通的
    （tap 都能同步），缺的是"效果块 on/off 不在推送里"这一项。

    既然我们写下去的是确定值（不是翻转），就可以直接本地记账：
    屏幕立刻正确，换 rig / 重连时清空，让设备值重新接管。
    """

    def _client(self, **overrides):
        base = dict(app_main.load_config(CONFIG_PATH)["kpa"], stomp_echo_diag=False,
                    stomp_confirm_s=0, stomp_poll_s=0)
        base.update(overrides)
        return kpa_client.KpaClient({"kpa": base}, AppState(), lambda _x: None)

    def test_fx_action_echoes_locally_and_pushes_state(self):
        calls = []

        class Model:
            async def set_effect_enabled(self, slot, on):
                calls.append(("model", slot, on))

        client = self._client()
        client.on_state = lambda d: calls.append(("state", d))
        client._actions = asyncio.Queue()
        client._actions.put_nowait(("fx", ("A", True), time.monotonic()))
        asyncio.run(client._apply_actions(Model()))

        self.assertEqual(calls[0], ("model", "A", True), "指令必须照旧写给设备")
        self.assertIn(("state", {"stomps": {"a": True}}), calls,
                      "下发后要立刻把方块点亮，不能等设备回推（它不推）")
        self.assertTrue(client._stomp_local.get("A"))

    def test_map_prefers_local_echo_over_stale_snapshot(self):
        class Eff:
            type_name = "Kemper Drive"
            on = 0                    # 设备快照停在旧值
            is_empty = False

        class Rig:
            name = "Crunch"
            volume = None
            tempo_bpm = 120

        class Snap:
            rig = Rig()
            current_bank = 0
            current_rig_slot = 0

            def effect(self, slot):
                return Eff() if str(slot).upper() == "A" else None

        client = self._client()
        client._map(Snap())           # 先让 perf/slot 基准稳定，避免被判成换 rig
        client._stomp_local["A"] = True
        out = client._map(Snap())
        self.assertTrue(out["stomps"].get("a"),
                        "设备快照 on=0 时，本地回显必须优先，否则踩了踏板方块不动")

    def test_diag_verdict_rejects_undecidable_case(self):
        """现场那条 `下发 DLY=False，0.5s 后 on=False → 已回推` 是假阳性。

        下发前就是 False，设备什么也没做，快照自然还是 False。
        没有 prev 参与比较，就等于拿"没变化"当"证据"。
        """
        v = kpa_client._fx_diag_verdict(False, False, False)
        self.assertIn("无区分度", v)
        self.assertNotIn("已回推", v)

    def test_diag_verdict_detects_real_push(self):
        """下发前 True、下发 False、之后 False，才是真回推。"""
        v = kpa_client._fx_diag_verdict(True, False, False)
        self.assertIn("已回推", v)
        # 反面：设备没跟，快照仍是旧值
        v2 = kpa_client._fx_diag_verdict(False, True, False)
        self.assertIn("未回推", v2)

    def test_forget_fx_clears_echo_and_device_observation(self):
        client = self._client()
        client._stomp_local["A"] = True
        client._stomp_local_ts["A"] = time.monotonic()
        client._last_device_stomp["A"] = True
        client._forget_fx()
        self.assertEqual(client._stomp_local, {})
        self.assertEqual(client._stomp_local_ts, {})
        self.assertEqual(client._last_device_stomp, {},
                         "换 rig 后若留着旧的设备观测值，第一次对比会打出一堆假变化")

    def _snap_on(self, on: bool):
        class Eff:
            type_name = "Noise Gate 4:1"
            is_empty = False

        Eff.on = on

        class Rig:
            name = "Crunch"
            volume = None
            tempo_bpm = 120

        class Snap:
            rig = Rig()
            current_bank = 0
            current_rig_slot = 0

            def effect(self, slot):
                return Eff() if str(slot).upper() == "A" else None
        return Snap()

    def test_local_echo_handed_back_once_device_agrees(self):
        """设备回推值与 local 一致时必须删掉 local。

        实测 Head 在写入后 0.5s 内必定回推（2026-11-29 17:33 日志六个槽全部
        `已回推`）。若此时还留着 local，就会永久压住设备值 —— 后果是用户在
        KPA 面板上手动开关效果块，屏幕再也不跟。
        """
        client = self._client()
        client._map(self._snap_on(False))          # 先建立 perf/slot 基准
        client._stomp_local["A"] = True
        client._stomp_local_ts["A"] = time.monotonic()
        out = client._map(self._snap_on(True))     # 设备已推成 True
        self.assertTrue(out["stomps"]["a"])
        self.assertNotIn("A", client._stomp_local, "设备已对齐，local 必须交还")

    def test_local_echo_survives_when_snapshot_frozen(self):
        """设备推送停了、快照冻在旧值：**不许**把方块退回旧状态。

        2026-11-29 排练现场：KPA 收到并执行了效果块开关，屏幕却不动。
        旧写法在 3s 后"交还设备值"，而设备值正是那个冻住的旧值——于是
        每踩一下方块闪一下又灭回去，看起来就是"屏幕没反应"。现在改为
        继续按本地显示，由轮询对账去设备上问真值来裁决。
        """
        client = self._client()
        client._map(self._snap_on(False))
        client._stomp_local["A"] = True
        client._stomp_local_ts["A"] = time.monotonic() - 999   # 远超 echo_hold(3s)
        out = client._map(self._snap_on(False))    # 快照仍旧是 False
        self.assertTrue(out["stomps"]["a"], "快照冻住时必须保持本地值，否则踩了不跟")
        self.assertIn("A", client._stomp_local, "等轮询对账裁决，不能提前交还")
        self.assertIn("A", client._stomp_local_warned, "超时只告警一次，别每 0.5s 刷一行")

    def test_rig_change_drops_local_echo(self):
        class Rig:
            name = "Crunch"
            volume = None
            tempo_bpm = 120

        def snap(slot0):
            class Snap:
                rig = Rig()
                current_bank = 0
                current_rig_slot = slot0

                def effect(self, _slot):
                    return None
            return Snap()

        client = self._client()
        client._map(snap(0))
        client._stomp_local["A"] = True
        client._map(snap(1))
        self.assertEqual(client._stomp_local, {},
                         "换 rig 后旧音色的块状态必须作废，否则会把上一首的灯带过来")


class StompReconcileTests(unittest.TestCase):
    """效果块轮询对账（v1.5.4）。

    `_map` 读的是 libkp 本地快照，不是设备。设备一旦停止推 EffectChanged，
    快照就冻在最后一次的值上，屏幕随之冻住，而且不报错——"没变化"和
    "没收到"在快照里长得一样。只能主动去问：$41 读 page×128+3。
    """

    PAGE_A = 50          # libkp EFFECT_SLOTS: A=50 … REV=61
    STATE_NUM = 3

    def _client(self, **overrides):
        base = dict(app_main.load_config(CONFIG_PATH)["kpa"], stomp_echo_diag=False,
                    stomp_confirm_s=0, stomp_poll_s=0)
        base.update(overrides)
        return kpa_client.KpaClient({"kpa": base}, AppState(), lambda _x: None)

    class _Model:
        def __init__(self, snap, answers=None, raises=False):
            self._snap = snap
            self.answers = answers or {}
            self.raises = raises
            self.calls = []

        def state(self):
            return self._snap

        async def request_param(self, page, number):
            self.calls.append((page, number))
            if self.raises:
                raise RuntimeError("RequestTimeoutError")
            return self.answers.get(page, 0)

    def _snap(self, a_on):
        class Eff:
            type_name = "Legacy Delay"
            is_empty = False

            def __init__(self, on):
                self.on = on

        class Rig:
            name = "Crunch"
            volume = None
            tempo_bpm = 120

        class Snap:
            rig = Rig()
            current_bank = 0
            current_rig_slot = 0

            def effect(self, slot):
                return Eff(a_on) if str(slot).upper() == "A" else None
        return Snap()

    def test_reconcile_detects_frozen_snapshot(self):
        """快照说 True、设备回读 False → 必须报漂移并按设备刷新。"""
        client = self._client()
        model = self._Model(self._snap(True), answers={self.PAGE_A: 0})
        drift, ok = asyncio.run(client._reconcile_stomps_once(model))
        self.assertTrue(ok)
        self.assertEqual(drift, {"a": (True, False)})

    def test_reconcile_skips_fresh_local_echo(self):
        """刚踩下去的槽不许抢读：设备可能还没处理完，读到旧值会把屏幕打回去。"""
        client = self._client()
        client._stomp_local["A"] = True
        client._stomp_local_ts["A"] = time.monotonic()
        model = self._Model(self._snap(False), answers={self.PAGE_A: 1})
        drift, ok = asyncio.run(client._reconcile_stomps_once(model))
        self.assertEqual(drift, {})
        self.assertTrue(ok)
        self.assertNotIn((self.PAGE_A, self.STATE_NUM), model.calls,
                         "本地回显有效期内不该去问设备")

    def test_reconcile_reports_unreadable_device(self):
        """设备不应答 → read_ok=False（与"没有漂移"必须区分开）。"""
        client = self._client()
        model = self._Model(self._snap(True), raises=True)
        drift, ok = asyncio.run(client._reconcile_stomps_once(model))
        self.assertEqual(drift, {})
        self.assertFalse(ok, "读不通不能当成「一切正常」")

    def test_confirm_hands_back_device_value_when_write_lost(self):
        """写入没生效（设备回读仍是旧值）→ 以设备为准，并交还本地回显。"""
        async def run_case():
            client = self._client(stomp_confirm_s=0.01, stomp_confirm_retry_s=0.01)
            seen = []
            client.on_state = lambda d: seen.append(d)
            client._stomp_local["A"] = True
            client._stomp_local_ts["A"] = time.monotonic()
            client._spawn_stomp_confirm(
                self._Model(self._snap(False), answers={self.PAGE_A: 0}), "A", True)
            await asyncio.sleep(0.3)
            return client, seen

        client, seen = asyncio.run(run_case())
        self.assertNotIn("A", client._stomp_local, "回读到真值后必须交还")
        self.assertIn({"stomps": {"a": False}}, seen)

    def test_confirm_keeps_state_when_write_landed(self):
        """设备回读等于刚写的值 → 正常交还，屏幕保持亮着。"""
        async def run_case():
            client = self._client(stomp_confirm_s=0.01, stomp_confirm_retry_s=0.01)
            seen = []
            client.on_state = lambda d: seen.append(d)
            client._stomp_local["A"] = True
            client._stomp_local_ts["A"] = time.monotonic()
            client._spawn_stomp_confirm(
                self._Model(self._snap(True), answers={self.PAGE_A: 1}), "A", True)
            await asyncio.sleep(0.3)
            return client, seen

        client, seen = asyncio.run(run_case())
        self.assertNotIn("A", client._stomp_local)
        self.assertIn({"stomps": {"a": True}}, seen)

    def test_confirm_is_void_when_same_slot_restomped(self):
        """连踩同一槽：先那条的确认必须静默作废，不许报"指令丢了"。

        2026-11-29 22:44 排练日志里每一条"写入未生效"都是这个时序：
        确认睡 1.0~1.6s 才落地，而两次踩踏间隔只有 0.5s，读回的是后一条
        指令的结果，却拿它比前一条的期望值 —— 正常连踩被报成丢指令。
        """
        async def run_case():
            client = self._client(stomp_confirm_s=0.01, stomp_confirm_retry_s=0.01)
            seen = []
            client.on_state = lambda d: seen.append(d)
            client._stomp_local["A"] = True
            client._stomp_local_ts["A"] = time.monotonic()
            client._stomp_cmd_seq["A"] = 1
            model = self._Model(self._snap(False), answers={self.PAGE_A: 0})
            with self.assertNoLogs("kpa_client", level="WARNING"):
                client._spawn_stomp_confirm(model, "A", True, 1)
                client._stomp_cmd_seq["A"] = 2       # 期间又踩了一脚
                await asyncio.sleep(0.3)
            return client, seen, model

        client, seen, model = asyncio.run(run_case())
        self.assertEqual(seen, [], "作废的确认不许改屏幕")
        self.assertIn("A", client._stomp_local, "也不许丢掉新指令的本地回显")
        self.assertEqual(model.calls, [], "既然已作废，就不该再去读设备")

    def test_confirm_void_when_restomp_lands_during_read(self):
        """回读请求在途时又踩了一脚：旧结论必须作废，不许覆盖新回显。

        2026-11-29 23:43:02 现场：连踩 A（关 → 开），前一脚的确认在读请求
        的 await 期间返回，把后一脚的本地回显 pop 掉、把屏幕设回旧值；
        紧接着一轮对账把"推送还在路上"报成"设备值变了但没推给我们"。
        序号必须在**每次 await 之后**复查，而不只是睡醒时查一次。
        """
        async def run_case():
            client = self._client(stomp_confirm_s=0.01, stomp_confirm_retry_s=0.01)
            seen = []
            client.on_state = lambda d: seen.append(d)
            gate = asyncio.Event()

            class SlowModel(self._Model):
                async def request_param(self, page, number):
                    self.calls.append((page, number))
                    await gate.wait()
                    return 0                      # 前一脚（关）的结果

            model = SlowModel(self._snap(True), answers={self.PAGE_A: 0})
            client._stomp_local["A"] = False
            client._stomp_local_ts["A"] = time.monotonic()
            client._stomp_cmd_seq["A"] = 1
            client._spawn_stomp_confirm(model, "A", False, 1)
            await asyncio.sleep(0.05)             # 确认已醒，读请求挂在 await 上
            client._stomp_local["A"] = True       # 期间踩了下一脚：开
            client._stomp_local_ts["A"] = time.monotonic()
            client._stomp_cmd_seq["A"] = 2
            gate.set()
            await asyncio.sleep(0.2)
            return client, seen, model

        client, seen, model = asyncio.run(run_case())
        self.assertTrue(model.calls, "这一脚应触发一次回读")
        self.assertEqual(seen, [], "过期回读不许改屏幕（会把刚亮起的方块打回旧值）")
        self.assertIs(client._stomp_local.get("A"), True, "更不许丢掉后一脚的本地回显")

    def test_drift_raced_with_push_is_not_reported_as_dropped_push(self):
        """推送在"取快照"与"读回"之间到达：措辞不能说成掉推。

        对账先取 before 再发 $41；设备正好在这中间推来这次变化，before 仍是
        旧值、读回已是新值，于是记成漂流。屏幕最多错不到 1s，推送没断。
        """
        client = self._client()
        client._last_device_stomp_ts["A"] = time.monotonic()
        self.assertTrue(client._drift_raced_with_push({"a": (False, True)}, 4.0))
        client._last_device_stomp_ts["A"] = time.monotonic() - 30
        self.assertFalse(client._drift_raced_with_push({"a": (False, True)}, 4.0))
        client._last_device_stomp_ts["A"] = time.monotonic()
        self.assertFalse(
            client._drift_raced_with_push({"a": (False, True), "b": (True, False)}, 4.0),
            "有一个槽沉默地漂了，就不能把整条说成擦肩")

    def test_confirm_skips_request_when_snapshot_already_agrees(self):
        """设备已推回（快照 == 期望值）→ 不再占用单线程的请求通道。"""
        async def run_case():
            client = self._client(stomp_confirm_s=0.01, stomp_confirm_retry_s=0.01)
            model = self._Model(self._snap(True), answers={self.PAGE_A: 0})
            client._stomp_local["A"] = True
            client._stomp_local_ts["A"] = time.monotonic()
            client._stomp_cmd_seq["A"] = 1
            client._spawn_stomp_confirm(model, "A", True, 1)
            await asyncio.sleep(0.2)
            return client, model

        client, model = asyncio.run(run_case())
        self.assertEqual(model.calls, [], "快照已对齐就不该再发 $41 读请求")
        self.assertNotIn("A", client._stomp_local, "对齐即交还控制权")


class HotplugTests(unittest.TestCase):
    """2026-12-06 现场两个热插拔问题：HDMI 分辨率错、USB-MIDI 不重新枚举。

    两者的共同点都是"设备层变了，进程里的旧句柄却不会自己报错"：
      - framebuffer 的 fd 在 HDMI 重插后依然有效，只是 var screeninfo 变了；
      - mido 的输入端口在 USB 拔出后 iter_pending() 既不抛异常也不来消息。
    """

    def test_fb_geometry_change_detected(self):
        from renderer import _fb_geometry_changed

        base = (1360, 768, 16, 1360)
        self.assertFalse(_fb_geometry_changed(base, base), "几何没变不能白重建")
        self.assertTrue(_fb_geometry_changed(base, (1920, 1080, 16, 1920)), "分辨率变了要重建")
        self.assertTrue(_fb_geometry_changed(base, (1360, 768, 32, 1360)), "色深变了要重建")
        self.assertTrue(_fb_geometry_changed(base, (1360, 768, 16, 1408)), "stride 变了要重建")

    # --- USB-MIDI 热插拔（单路 / 双路） ----------------------------------
    def _bridge(self, names, keyword="USB MIDI", raises=False, channel=None):
        conf = {"enabled": True, "device_name_keyword": keyword, "port_check_s": 0}
        if channel is not None:
            conf["channel"] = channel
        bridge = midi_in.MidiBridge({"midi_in": conf}, lambda k, a: None)

        def _names():
            if raises:
                raise RuntimeError("alsa seq 掉了")
            return list(names)

        fake = SimpleNamespace(get_input_names=_names,
                               open_input=lambda n: FakePort(n))
        original = midi_in.mido
        midi_in.mido = fake
        self.addCleanup(setattr, midi_in, "mido", original)
        return bridge

    def test_opens_every_matching_port(self):
        """两块踏板各一路 USB：两路都匹配就必须都打开，只开第一路等于半块板子失灵。"""
        bridge = self._bridge(["FootBoard A MIDI 1 28:0", "FootBoard A MIDI 1 29:0"],
                              keyword="footboard")
        self.assertTrue(bridge._open_all())
        self.assertEqual(len(bridge._ports), 2)
        self.assertTrue(bridge.ready)

    def test_keyword_can_be_a_list(self):
        bridge = self._bridge(["Board A MIDI 1 28:0", "Board B MIDI 1 29:0"],
                              keyword=["board a", "board b"])
        self.assertTrue(bridge._open_all())
        self.assertEqual(len(bridge._ports), 2)

    def test_no_keyword_opens_all_inputs(self):
        """不配关键字 = 专用机器，插上就认（两块踏板名字不同也不用逐个填）。"""
        bridge = self._bridge(["Foo MIDI 1 28:0", "Bar MIDI 1 29:0"], keyword="")
        self.assertTrue(bridge._open_all())
        self.assertEqual(len(bridge._ports), 2)

    def test_one_port_unplugged_keeps_the_other(self):
        """拔掉一路只关那一路：另一路必须继续收，界面也不能报 MIDI 全断。"""
        bridge = self._bridge(["Board A MIDI 1 28:0", "Board A MIDI 1 29:0"], keyword="board a")
        bridge._open_all()
        gone = "Board A MIDI 1 29:0"
        midi_in.mido.get_input_names = lambda: ["Board A MIDI 1 28:0"]
        bridge._last_check = 0.0
        bridge._hotplug_check()
        self.assertNotIn(gone, bridge._ports)
        self.assertIn("Board A MIDI 1 28:0", bridge._ports)
        self.assertTrue(bridge.ready)

    def test_port_reopened_when_client_id_changed(self):
        """插回后 ALSA 客户端号会变（29:0 → 33:0），旧的必须关、新的必须开。"""
        bridge = self._bridge(["Board A MIDI 1 28:0", "Board A MIDI 1 29:0"], keyword="board a")
        bridge._open_all()
        old = bridge._ports["Board A MIDI 1 29:0"]
        midi_in.mido.get_input_names = lambda: ["Board A MIDI 1 28:0", "Board A MIDI 1 33:0"]
        bridge._last_check = 0.0
        bridge._hotplug_check()
        self.assertTrue(old.closed, "旧端口必须关掉，否则会一直抱着死端口")
        self.assertIn("Board A MIDI 1 33:0", bridge._ports)
        self.assertEqual(len(bridge._ports), 2)

    def test_all_ports_gone_clears_ready(self):
        bridge = self._bridge(["Board A MIDI 1 28:0"], keyword="board a")
        bridge._open_all()
        midi_in.mido.get_input_names = lambda: []
        bridge._last_check = 0.0
        bridge._hotplug_check()
        self.assertEqual(bridge._ports, {})
        self.assertFalse(bridge.ready, "ready 必须跟着关，界面上的 MIDI READY 才不撒谎")

    def test_enumeration_error_keeps_ports(self):
        """枚举本身失败（后端异常）不能判成拔线，否则会无谓抖动。"""
        bridge = self._bridge(["Board A MIDI 1 28:0"], keyword="board a")
        bridge._open_all()
        port = bridge._ports["Board A MIDI 1 28:0"]
        midi_in.mido.get_input_names = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        bridge._last_check = 0.0
        bridge._hotplug_check()
        self.assertFalse(port.closed)
        self.assertEqual(len(bridge._ports), 1)

    # --- 效果块 CC 映射可配 ----------------------------------------------
    def test_fx_default_matches_kemper_official(self):
        """默认表必须等于 KPA 官方编号：22=X、24=MOD（21 官方未定义）。

        2026-12-06 对照官方 MIDI Parameter Documentation 修正过一次：
        v1.7.0 里填的是 21=X / 22=MOD，照那张表编程会把 X 键点成 MOD。
        """
        self.assertEqual(midi_in.FX_SLOTS[22], "X")
        self.assertEqual(midi_in.FX_SLOTS[24], "MOD")
        self.assertNotIn(21, midi_in.FX_SLOTS)
        self.assertEqual(midi_in.FX_SLOTS[27], "DLY")     # 带 spillover
        self.assertEqual(midi_in.FX_SLOTS[29], "REV")

    def test_looper_macro_sends_nrpn_sequence(self):
        """宏 CC80 默认代发 Trigger（页 125 / 参数 90）：99/98/06/38 四条，顺序不能换。"""
        import mido
        press = midi_in.decode(
            mido.Message("control_change", channel=9, control=80, value=127),
            channel=10, kpa_channel=1)
        self.assertEqual(len(press), 1)
        kind, seq = press[0]
        self.assertEqual(kind, "raw_seq")
        self.assertEqual([b.hex(" ") for b in seq],
                         ["b0 63 7d", "b0 62 5a", "b0 06 00", "b0 26 01"])
        release = midi_in.decode(
            mido.Message("control_change", channel=9, control=80, value=0),
            channel=10, kpa_channel=1)
        self.assertEqual(release, [("raw_seq", [bytes.fromhex("b0 26 00")])])

    def test_looper_macro_param_configurable(self):
        """参数号可配：93 = Undo/Redo、94 = Erase，不用改代码。"""
        import mido
        msg = mido.Message("control_change", channel=9, control=80, value=127)
        for param, hex_lsb in ((93, "b0 62 5d"), (94, "b0 62 5e")):
            actions = midi_in.decode(msg, channel=10, kpa_channel=1, looper_param=param)
            self.assertEqual(actions[0][1][1].hex(" "), hex_lsb)
        # bridge 从 config 读同一个值
        bridge = midi_in.MidiBridge({"midi_in": {"enabled": False, "looper_macro_param": 93}},
                                    lambda kind, arg: None)
        self.assertEqual(bridge.looper_param, 93)
        default = midi_in.MidiBridge({"midi_in": {"enabled": False}},
                                     lambda kind, arg: None)
        self.assertEqual(default.looper_param, 90)

    def test_looper_undo_respects_kpa_channel(self):
        """代发的 NRPN 必须落在 KPA 认的通道（默认 1），否则设备静默丢弃。"""
        import mido
        actions = midi_in.decode(
            mido.Message("control_change", channel=9, control=80, value=127),
            channel=10, kpa_channel=1)
        for raw in actions[0][1]:
            self.assertEqual(raw[0] & 0xF0, 0xB0)
            self.assertEqual(raw[0] & 0x0F, 0, "通道位应为 1（0-based 0）")
        no_rewrite = midi_in.decode(
            mido.Message("control_change", channel=9, control=80, value=127),
            channel=10, kpa_channel=0)
        self.assertEqual(no_rewrite[0][1][0][0] & 0x0F, 0,
                         "kpa_channel=0 时退回默认通道 1，不能是 ch10")

    def test_fx_map_overridden_by_config(self):
        """踏板可编程：把 8 个块排成连续 CC60~67，改配置就生效，不动代码。"""
        bridge = midi_in.MidiBridge({"midi_in": {"enabled": False, "fx_map": {
            60: "A", 61: "B", 62: "C", 63: "D", 64: "X", 65: "MOD", 66: "DLY", 67: "REV"}}},
            lambda k, a: None)
        self.assertEqual(bridge.fx_map[64], "X")
        self.assertNotIn(17, bridge.fx_map, "配了 fx_map 就应完全替换默认表")
        import mido
        msg = mido.Message("control_change", channel=9, control=64, value=127)
        self.assertEqual(midi_in.decode(msg, channel=10, fx_slots=bridge.fx_map),
                         [("fx", ("X", True))])

    def test_channel_list_accepts_several(self):
        """两块踏板各设一个通道时，channel 可以给列表。"""
        import mido
        on_ch10 = mido.Message("control_change", channel=9, control=17, value=127)
        on_ch11 = mido.Message("control_change", channel=10, control=17, value=0)
        self.assertEqual(midi_in.decode(on_ch10, channel=[10, 11]), [("fx", ("A", True))])
        self.assertEqual(midi_in.decode(on_ch11, channel="10,11"), [("fx", ("A", False))])
        self.assertEqual(midi_in.decode(on_ch11, channel=10), [])


class LooperLedTests(unittest.TestCase):
    """Looper 状态推演 + SW13/SW14 灯。

    KPA 不提供状态回读（2026-12-12 实测：手动踩一遍，它只推 88/89 的按钮事件，
    五个阶段里没有任何参数给出稳定状态值），所以状态由 CC81/CC82 的按下序列
    推出来，灯只是它的显示。
    """

    def test_state_advances_on_start(self):
        import looper_state
        ls = looper_state.LooperState()
        self.assertEqual(ls.state, looper_state.EMPTY)
        self.assertEqual(ls.on_event("start"), looper_state.RECORDING)
        self.assertEqual(ls.on_event("start"), looper_state.PLAYING)
        self.assertEqual(ls.on_event("start"), looper_state.DUBBING)
        self.assertEqual(ls.on_event("start"), looper_state.PLAYING)

    def test_stop_then_resume(self):
        import looper_state
        ls = looper_state.LooperState()
        ls.on_event("start")
        ls.on_event("start")                       # 播放中
        self.assertEqual(ls.on_event("stop"), looper_state.STOPPED)
        self.assertEqual(ls.on_event("start"), looper_state.PLAYING)

    def test_triple_stop_clears_within_window(self):
        import looper_state
        ls = looper_state.LooperState(triple_window_s=1.0)
        ls.on_event("start", now=0.0)
        self.assertEqual(ls.on_event("stop", now=10.0), looper_state.STOPPED)
        self.assertEqual(ls.on_event("stop", now=10.3), looper_state.STOPPED)
        self.assertEqual(ls.on_event("stop", now=10.6), looper_state.EMPTY)

    def test_triple_stop_window_expires(self):
        import looper_state
        ls = looper_state.LooperState(triple_window_s=1.0)
        ls.on_event("start", now=0.0)
        ls.on_event("stop", now=10.0)
        ls.on_event("stop", now=12.0)              # 距上一次 2s，已在窗口外
        self.assertEqual(ls.on_event("stop", now=12.4), looper_state.STOPPED)

    def test_start_breaks_stop_streak(self):
        """按下 Start 说明人已经从"停止"里出来了，三连计数必须清零。"""
        import looper_state
        ls = looper_state.LooperState(triple_window_s=1.0)
        ls.on_event("start", now=0.0)              # 录音
        ls.on_event("stop", now=1.0)               # 第 1 次停
        ls.on_event("start", now=1.2)              # 播起来 -> 清零
        ls.on_event("stop", now=1.5)               # 第 1 次
        self.assertEqual(ls.on_event("stop", now=1.8), looper_state.STOPPED)

    def test_stop_on_empty_stays_empty(self):
        import looper_state
        ls = looper_state.LooperState()
        self.assertEqual(ls.on_event("stop"), looper_state.EMPTY)

    # ---- 解码 ----------------------------------------------------------
    def test_decode_emits_raw_and_looper_event(self):
        import mido
        msg = mido.Message("control_change", channel=9, control=81, value=127)
        acts = midi_in.decode(msg, channel=10)
        self.assertIn(("looper", "start"), acts)
        self.assertIn("raw", [k for k, _ in acts])

    def test_decode_release_has_no_looper_event(self):
        """松开对灯毫无意义 —— 只有按下算一步，否则一次踩踏会走两步。"""
        import mido
        msg = mido.Message("control_change", channel=9, control=82, value=0)
        acts = midi_in.decode(msg, channel=10)
        self.assertNotIn("looper", [k for k, _ in acts])

    # ---- 灯 ------------------------------------------------------------
    def _sender(self):
        cfg = app_main.load_config(CONFIG_PATH)
        keyword = str((cfg.get("midi") or {}).get("device_name_keyword") or "MIDI")
        keyword = keyword.split(",")[0].strip() or "MIDI"
        fake = FakeMido([f"{keyword} [test]"])
        old = midi_out.mido
        midi_out.mido = fake
        self.addCleanup(setattr, midi_out, "mido", old)
        sender = midi_out.MidiSender(cfg)
        return sender, fake.ports[0]

    def test_led_by_state(self):
        sender, port = self._sender()
        for state, expected in (
            ("playing", [(81, 127), (82, 0)]),
            ("stopped", [(81, 0), (82, 127)]),
            ("empty", [(81, 0), (82, 0)]),
        ):
            port.sent.clear()
            sender.set_looper(state)
            sender.tick()
            self.assertEqual([(m.control, m.value) for m in port.sent], expected)

    def test_led_blinks_while_recording(self):
        """录音与叠录都让 SW13 闪、SW14 灭；相位由 looper_blink_ms 决定。"""
        from unittest import mock
        sender, port = self._sender()
        sender.set_looper("recording")
        with mock.patch("midi_out.time.monotonic", return_value=0.0):
            port.sent.clear()
            sender.tick()
            self.assertEqual([(m.control, m.value) for m in port.sent],
                             [(81, 0), (82, 0)])           # 相位 0 -> 灭
        with mock.patch("midi_out.time.monotonic", return_value=0.6):
            port.sent.clear()
            sender.tick()
            self.assertEqual([(m.control, m.value) for m in port.sent],
                             [(81, 127), (82, 0)])         # 相位 1 -> 亮

    def test_led_can_be_disabled(self):
        cfg = app_main.load_config(CONFIG_PATH)
        cfg["midi"]["looper_led"] = False
        keyword = str((cfg.get("midi") or {}).get("device_name_keyword") or "MIDI")
        keyword = keyword.split(",")[0].strip() or "MIDI"
        fake = FakeMido([f"{keyword} [test]"])
        old = midi_out.mido
        midi_out.mido = fake
        self.addCleanup(setattr, midi_out, "mido", old)
        sender = midi_out.MidiSender(cfg)
        sender.set_looper("playing")
        sender.tick()
        self.assertEqual(fake.ports[0].sent, [])

    def test_led_steady_is_reasserted_periodically(self):
        """常亮态必须周期性重钉，且周期不能慢于闪烁半周期。

        现场两轮（2026-12-12）：完全不重钉 → 抬键被清一次就永久灭；
        改成 2s 心跳 → 仍然"在闪"，只是占空比从约 50% 掉到不到 10%（状态确认是
        playing，Pi 侧没算错）。说明踏板固件会周期性把灯刷回自己的开关状态，
        我们发的电平只活到下一次扫描。所以稳态重钉必须跟闪烁一样勤。
        """
        from unittest import mock
        sender, port = self._sender()
        sender.set_looper("playing")
        with mock.patch("midi_out.time.monotonic", return_value=100.0):
            port.sent.clear()
            sender.tick()
            self.assertEqual([(m.control, m.value) for m in port.sent],
                             [(81, 127), (82, 0)])
        with mock.patch("midi_out.time.monotonic", return_value=100.05):
            port.sent.clear()
            sender.tick()
            self.assertEqual(port.sent, [], "还没到重钉周期，不该重复发")
        with mock.patch("midi_out.time.monotonic", return_value=100.3):
            port.sent.clear()
            sender.tick()
            self.assertEqual([(m.control, m.value) for m in port.sent],
                             [(81, 127)], "到周期必须重钉；灭的那颗只在变化时发")
        self.assertLessEqual(sender.looper_reassert_ms,
                             sender.looper_blink_ms / 2,
                             "稳态重钉必须不慢于闪烁半周期，否则稳态会变成闪")

    def test_led_reasserted_after_pedal_input(self):
        """`_resend_all` 只覆盖 `_last`，81/82 不在里面，所以要单独补钉。"""
        sender, port = self._sender()
        sender.set_looper("stopped")
        port.sent.clear()
        sender._resend_all()
        self.assertIn((81, 0), [(m.control, m.value) for m in port.sent])
        self.assertIn((82, 127), [(m.control, m.value) for m in port.sent])


if __name__ == "__main__":
    unittest.main()
