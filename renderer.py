"""屏幕渲染：优先直接写 /dev/fb0（离屏渲染，不依赖 SDL 视频驱动）。

Debian 12/13 (Bookworm/Trixie) 采用 KMS/DRM，SDL 的 kmsdrm/fbcon 驱动
在服务进程里会阻塞或报 "fbcon not available"。本实现用 pygame 仅做离屏
绘制 + 字体，最终把像素直接 mmap 写入 Linux framebuffer，绕开整套 SDL
显示驱动。dummy 模式保留 SDL 离屏路径，供无屏幕的本机自测使用。
"""
from __future__ import annotations

import logging
import math
import os
import struct
import time

log = logging.getLogger(__name__)

try:
    import pygame
except Exception as exc:                       # 无 pygame 时降级为“只跑逻辑”
    pygame = None
    _PYGAME_IMPORT_ERROR = exc
else:
    _PYGAME_IMPORT_ERROR = None


def _color(value: str, default=(255, 255, 255)) -> tuple[int, int, int]:
    try:
        text = str(value).lstrip("#")
        return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
    except Exception:
        return default


def _dim(color: tuple[int, int, int], factor: float) -> tuple[int, int, int]:
    """把颜色按比例压暗，用于关闭态方块，拉开亮暗对比。"""
    return tuple(max(0, min(255, int(c * factor))) for c in color)


def _fb_geometry_changed(old: tuple, new: tuple) -> bool:
    """framebuffer 几何是否变了（width, height, bpp, vwidth 四元组）。

    HDMI 热插拔 / KMS 模式切换后，/dev/fb0 的 fd 依然有效，但 var screeninfo
    里的尺寸会变。若继续用旧尺寸绘制并整块 memcpy，画面只会刷出左上角一块，
    右侧和底部被裁掉 —— 现场表现就是"重新插拔 HDMI 后分辨率不对"。
    """
    return tuple(old) != tuple(new)


class _CachedFont:
    """按 (文本, 颜色) 缓存字形栅格化结果。

    静态标签（KPA LINKED / STOMPS / A B C D…）在 20Hz 重绘下每帧都重新
    render 是纯浪费；同一串文字只需画一次。
    """

    def __init__(self, font):
        self._font = font
        self._cache = {}

    def render(self, text, antialias, color, *args, **kwargs):
        key = (str(text), color, args, tuple(sorted(kwargs.items())) if kwargs else ())
        surf = self._cache.get(key)
        if surf is None:
            surf = self._font.render(text, antialias, color, *args, **kwargs)
            if len(self._cache) >= 256:
                self._cache.clear()
            self._cache[key] = surf
        return surf

    def size(self, text):
        return self._font.size(text)

    def get_height(self):
        return getattr(self._font, "get_height", lambda: 20)()

    def get_linesize(self):
        return getattr(self._font, "get_linesize", lambda: 24)()


class _Framebuffer:
    """通过 ioctl + mmap 直接写 Linux framebuffer。"""

    FBIOGET_VSCREENINFO = 0x4600
    # fb_var_screeninfo 前 8 个 u32 + 4 个 fb_bitfield(各 3 个 u32)
    _FMT = "<8I12I"

    def __init__(self, path: str = "/dev/fb0"):
        import fcntl
        import mmap

        self.fd = os.open(path, os.O_RDWR)
        try:
            info = bytearray(struct.calcsize(self._FMT))
            fcntl.ioctl(self.fd, self.FBIOGET_VSCREENINFO, info)
        except Exception:
            os.close(self.fd)
            raise
        v = struct.unpack(self._FMT, bytes(info))
        self.width = int(v[0])
        self.height = int(v[1])
        self.vwidth = int(v[2])
        self.vheight = int(v[3])
        self.bpp = int(v[6])
        self.red_off = int(v[8])
        self.green_off = int(v[11])
        self.blue_off = int(v[14])

        def _mask(offset: int, length: int) -> int:
            return ((1 << int(length)) - 1) << int(offset) if int(length) else 0

        self.red_mask = _mask(v[8], v[9])
        self.green_mask = _mask(v[11], v[12])
        self.blue_mask = _mask(v[14], v[15])
        self.alpha_mask = _mask(v[17], v[18]) if self.bpp == 32 else 0
        # pygame 的 masks 顺序为 (R, G, B, A)；让离屏 Surface 与 fb 像素格式
        # 完全一致，present() 就只剩纯内存拷贝，不再有 Python 逐像素循环。
        self.masks = (self.red_mask, self.green_mask, self.blue_mask, self.alpha_mask)

        bytes_pp = max(1, self.bpp // 8)
        self.stride = self.vwidth * bytes_pp
        size = max(self.stride * self.vheight, 1)
        try:
            self.mem = mmap.mmap(self.fd, size, offset=0)
        except Exception:
            os.close(self.fd)
            raise
        log.warning("framebuffer 已打开: %s %dx%d %dbpp stride=%d "
                    "(R:%x G:%x B:%x A:%x)",
                    path, self.width, self.height, self.bpp, self.stride,
                    self.red_mask, self.green_mask, self.blue_mask, self.alpha_mask)

    def geometry(self) -> tuple[int, int, int, int]:
        """重新读一次 var screeninfo：(width, height, bpp, vwidth)。

        热插拔 HDMI 后 KMS 会换模式，这个 fd 不会失效，所以必须主动重读才
        能发现尺寸变了；读不到（设备正在掉线）就抛异常，由调用方决定是否重建。
        """
        import fcntl

        info = bytearray(struct.calcsize(self._FMT))
        fcntl.ioctl(self.fd, self.FBIOGET_VSCREENINFO, info)
        v = struct.unpack(self._FMT, bytes(info))
        return int(v[0]), int(v[1]), int(v[6]), int(v[2])

    def present(self, surface) -> None:
        """把离屏 Surface 的像素写入 framebuffer。

        离屏 Surface 在初始化时用与 fb 完全相同的 masks/bpp 创建，像素布局
        已经一致，因此这里只做 memcpy —— 没有 Python 逐像素循环。这是把
        单帧耗时从 ~900ms 降到毫秒级的关键（旧实现对 16/24bpp 每帧做
        60 万次 Python 迭代）。
        """
        w, h = surface.get_size()
        pitch = surface.get_pitch()
        raw = bytes(surface.get_buffer())
        mem = self.mem
        bytes_pp = max(1, self.bpp // 8)
        nbytes = w * bytes_pp
        total = nbytes * h
        if pitch == nbytes and self.stride == nbytes:
            mem[:total] = raw
        elif pitch == self.stride:
            # stride 一致但行内有 padding，整块拷同样安全
            mem[:pitch * h] = raw
        else:
            for y in range(h):
                src = raw[y * pitch: y * pitch + nbytes]
                if len(src) != nbytes:
                    continue
                mem[y * self.stride: y * self.stride + nbytes] = src

    def close(self) -> None:
        try:
            self.mem.close()
        finally:
            try:
                os.close(self.fd)
            except Exception:
                pass


class ScreenRenderer:
    """按状态变化重绘；不使用 60fps 空转。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg["display"] or {}
        self.kpa_cfg = cfg.get("kpa") or {}
        self.screen = None
        self._fonts: dict[tuple[int, bool], object] = {}
        # 字体回退只需要提示一次：缺字体是全屏性问题，每帧刷日志会把 journal 淹掉。
        self._font_fallback_logged = False
        # 调音指针"已进准音区"的迟滞状态（见 _draw_tuner）
        self._tuner_marker_hot = False
        self._size = (1024, 600)
        self._fb = None
        self._mode = None
        # 显示热插拔监视：HDMI 重插后 /dev/fb0 的 fd 不失效但几何会变，
        # 必须定期重读 var screeninfo，否则只在左上角刷出一块（见 4.17）。
        self._fb_path = ""
        self._fb_geo: tuple[int, int, int, int] | None = None
        self._fb_check_s = max(0.2, float(self.cfg.get("fb_recheck_s", 1.0) or 1.0))
        self._fb_checked_at = 0.0
        self._fb_err = ""
        self._log_fps = bool(self.cfg.get("log_fps", False))
        self._frame_times: list[float] = []
        self._draw_times: list[float] = []
        self._present_times: list[float] = []

        if pygame is None:
            log.error("pygame 未安装，屏幕输出不可用: %s", _PYGAME_IMPORT_ERROR)
            return

        driver = str(self.cfg.get("driver", "auto")).lower()
        try:
            pygame.font.init()
        except Exception as exc:
            log.warning("字体初始化失败: %s", exc)

        # 1) 优先 FB 直写（fbcon / auto / kmsdrm / fbdev 都走这条）
        if driver != "dummy":
            fb_path = str(self.cfg.get("fbdev_path", "") or "/dev/fb0")
            if os.path.exists(fb_path):
                try:
                    self._fb = _Framebuffer(fb_path)
                    self._size = (self._fb.width, self._fb.height)
                    self._fb_path = fb_path
                    self._fb_geo = (self._fb.width, self._fb.height,
                                    self._fb.bpp, self._fb.vwidth)
                    # 用与 fb 完全相同的像素格式创建离屏 Surface：pygame 直接
                    # 按 fb 通道绘制，present() 只需整块 memcpy。
                    self.screen = pygame.Surface(
                        self._size, depth=self._fb.bpp, masks=self._fb.masks)
                    self._mode = "fbdev"
                    log.info("屏幕驱动已启用: fbdev (%s)", fb_path)
                except Exception as exc:
                    log.warning("framebuffer 直写不可用: %s", exc)
                    self._fb = None
                    self.screen = None
            else:
                log.warning("framebuffer 设备不存在: %s", fb_path)

        # 2) SDL 回退：dummy 模式，或 FB 直写不可用时的最后兜底
        if self.screen is None:
            os.environ.setdefault("SDL_NOMOUSE", "1")
            candidates = ["dummy"] if driver != "kmsdrm" else ["kmsdrm", "dummy"]
            last_exc = None
            for drv in candidates:
                try:
                    quit_fn = getattr(pygame.display, "quit", None)
                    if callable(quit_fn):
                        quit_fn()
                    os.environ["SDL_VIDEODRIVER"] = drv
                    pygame.display.init()
                    w = int(self.cfg.get("width", 1024))
                    h = int(self.cfg.get("height", 600))
                    self._size = (w, h)
                    self.screen = pygame.display.set_mode(self._size)
                    self._mode = "sdl"
                    log.info("屏幕驱动已启用: %s", drv)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    self.screen = None
            if last_exc is not None:
                log.error("屏幕初始化失败（已尝试 %s）: %s", "/".join(candidates), last_exc)

        if self.screen is not None:
            self.bg = _color(self.cfg.get("background", "#000000"), (0, 0, 0))
            self.on = _color(self.cfg.get("color_on", "#00FF66"), (0, 255, 102))
            self.off = _color(self.cfg.get("color_off", "#707070"), (112, 112, 112))
            self.text = _color(self.cfg.get("color_text", "#FFFFFF"), (255, 255, 255))
            self.warn = _color(self.cfg.get("color_warn", "#FFB000"), (255, 176, 0))
            # 调音指针进入准音区时的颜色（明黄）。黄配绿是 7 寸屏上对比最强的一对，
            # 指针变绿会"融进"绿区看不出来，所以这里刻意不用主题绿（v1.4.8）。
            self.warn_hot = _color(self.cfg.get("color_warn_hot", "#FFD400"), (255, 225, 77))
            self.error = _color(self.cfg.get("color_error", "#FF4444"), (255, 68, 68))
            self.color_a = _color(self.cfg.get("color_a", "#FF3B30"), (255, 59, 48))
            self.color_x = _color(self.cfg.get("color_x", "#FFB000"), (255, 176, 0))
            # Amp 旋钮 LED 颜色：亮=青色（Kemper 实机风格），灭=暗灰。
            self.knob_led_on = _color(self.cfg.get("knob_led_on", "#22D3EE"), (34, 211, 238))
            self.knob_led_off = _color(self.cfg.get("knob_led_off", "#30363D"), (48, 54, 61))
            self.knob_cap = _color(self.cfg.get("knob_cap", "#C9D1D9"), (201, 209, 217))

            # 每个 stomp 的独立配色（参考 KP Viewer：8 个方块颜色各异）。
            raw_colors = self.cfg.get("stomp_colors") or {}
            default_colors = {
                "a": "#FF5A36", "b": "#2E86FF", "c": "#B14CFF", "d": "#00D2D2",
                "x": "#FF3B8E", "mod": "#3D7BFF", "delay": "#00B8D4", "reverb": "#00E676",
            }
            self.stomp_colors = {
                key: _color(raw_colors.get(key, default_colors[key]), self.on)
                for key in ("a", "b", "c", "d", "x", "mod", "delay", "reverb")
            }
            # 可选：把抓到的官方效果名换算成短标签（如 Kemper Drive -> Drive）。
            self.stomp_name_overrides = dict(self.cfg.get("stomp_name_overrides") or {})

    # ------------------------------------------------------------------
    def _font(self, px: int, bold: bool = False):
        key = (int(px), bold)
        if key in self._fonts:
            return self._fonts[key]
        path = str(self.cfg.get("font_path", "") or "")
        font = None
        if path and os.path.exists(path):
            try:
                font = pygame.font.Font(path, int(px))
            except Exception:
                font = None
        if font is None:
            font = pygame.font.Font(None, int(px))
            # 内置 freesansbold 的字面只有字号的约一半，字号会"看着不对"，
            # 这类问题在现场排查时极难想到（v1.4.7 踩过：配 32 只画出 16px 的字）。
            if not self._font_fallback_logged:
                self._font_fallback_logged = True
                log.warning(
                    "字体文件不可用（%s），已回退 pygame 内置 freesansbold："
                    "该字体字高约为字号的 50%%，按此换算字号（想要 26px 字高需配 52）。"
                    "想恢复常规比例请装 fonts-dejavu-core。",
                    path or "(未配置)")
        wrapped = _CachedFont(font)
        self._fonts[key] = wrapped
        return wrapped

    def _fit(self, text: str, font, max_width: int, color=None):
        color = self.text if color is None else color
        text = str(text)
        if font.size(text)[0] <= max_width:
            return font.render(text, True, color)
        while len(text) > 1 and font.size(text + "…")[0] > max_width:
            text = text[:-1]
        return font.render(text + "…", True, color)

    def _blit(self, surf, xy, right=False, center=False) -> None:
        if self.screen is None:
            return
        rect = surf.get_rect()
        x, y = xy
        if right:
            rect.right = int(x)
        elif center:
            rect.centerx = int(x)
        else:
            rect.left = int(x)
        rect.top = int(y)
        self.screen.blit(surf, rect)

    def _drop_fb(self) -> None:
        """丢弃当前 framebuffer 句柄，下一帧由 `_maintain_display` 重新打开。

        模式切换时内核会重建 framebuffer，旧 mmap 可能已失效：继续往里面写要么
        报 `ValueError`/`OSError`，要么（更糟）写进一块已经不对应的显存，画面
        就停在"半幅旧帧"上。主动丢掉它，让它按当前几何重开一次最省事。
        """
        fb = self._fb
        self._fb = None
        self._fb_geo = None
        self._fb_checked_at = 0.0
        if fb is not None:
            try:
                fb.mem.close()
            except Exception:
                pass
            try:
                os.close(fb.fd)
            except Exception:
                pass

    def _flip(self) -> None:
        if self.screen is None:
            return
        if self._mode == "fbdev" and self._fb is not None:
            try:
                self._fb.present(self.screen)
            except Exception as exc:
                self._note_fb_error(f"写入 framebuffer 失败，丢弃旧缓冲待重建: {exc}")
                self._drop_fb()
        else:
            try:
                pygame.display.flip()
            except Exception:
                pass

    # ------------------------------------------------------------------
    def _tap_lit(self, s: dict) -> bool:
        """TAP 灯这一帧是否点亮。

        主路径：设备 FAST 块推的 BeatPulse，收到 on/off 就画什么（真同步，
        中途改 BPM 也不会错拍——本地按周期推算就会）。

        兜底：tempo 已知但超过 2.5 拍没再收到脉冲（固件不推、或事件流刚恢复），
        按 BPM 本地补拍。这颗灯首先是"设备还在正常工作"的指示，灯死掉就失去了意义；
        但只在**知道 BPM** 时才补，绝不在未知节拍下凭空闪。
        """
        try:
            bpm = int(s.get("tempo_bpm") or 0)
        except (TypeError, ValueError):
            bpm = 0
        try:
            ts = float(s.get("tap_ts") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        if bpm > 0:
            period = 60.0 / max(bpm, 1)
            now = time.monotonic()
            if ts <= 0.0 or (now - ts) > period * 2.5:
                # 短闪（最长 120ms）：真机的拍灯是"点"一下，不是半拍长亮。
                phase = (now % period) if ts <= 0.0 else ((now - ts) % period)
                return phase < min(0.12, period * 0.35)
        return bool(s.get("tap_beat"))

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    def _maintain_display(self) -> None:
        """定期检查 framebuffer 几何，热插拔 / 模式切换后重建离屏缓冲。

        只对 fbdev 生效。检查间隔 `display.fb_recheck_s`（默认 1s），一次
        ioctl 的开销可以忽略；检测到尺寸、色深或 stride 变化就整块重建。
        """
        if self._mode != "fbdev":
            return
        now = time.monotonic()
        if (now - self._fb_checked_at) < self._fb_check_s:
            return
        self._fb_checked_at = now
        if self._fb is None:
            # 上次重建失败（热插拔瞬间 /dev/fb0 短暂不可用），继续重试
            self._reopen_fb()
            return
        try:
            geo = self._fb.geometry()
        except Exception as exc:
            self._note_fb_error(f"读取 framebuffer 几何失败（可能正在热插拔）: {exc}")
            self._reopen_fb()
            return
        if not _fb_geometry_changed(self._fb_geo or geo, geo):
            self._fb_err = ""
            return
        log.warning("显示几何变化 %s → %s（HDMI 热插拔或模式切换），重建绘制缓冲",
                    self._fb_geo, geo)
        self._reopen_fb()

    def _reopen_fb(self) -> None:
        """按当前 /dev/fb0 几何重建 mmap + 离屏 Surface，失败则保留旧对象。

        先开新的、成功后再关旧的：热插拔瞬间新 fd 可能开不出来，若先关旧的就
        会连最后一帧都丢掉，屏幕一直黑到下次重启。
        """
        path = self._fb_path or str(self.cfg.get("fbdev_path", "") or "/dev/fb0")
        try:
            fb = _Framebuffer(path)
        except Exception as exc:
            self._note_fb_error(f"重建 framebuffer 失败（下次重试）: {exc}")
            return
        old = self._fb
        self._fb = fb
        self._fb_path = path
        self._fb_geo = (fb.width, fb.height, fb.bpp, fb.vwidth)
        self._size = (fb.width, fb.height)
        try:
            self.screen = pygame.Surface(self._size, depth=fb.bpp, masks=fb.masks)
        except Exception as exc:
            self._note_fb_error(f"按新几何重建 Surface 失败: {exc}")
            return
        # 字号是按高度算的（scale = h/600），模式变了必须让字体缓存失效
        self._fonts.clear()
        self._fb_err = ""
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        log.warning("显示已按新几何重建：%dx%d %dbpp（热插拔自愈，无需重启服务）",
                    fb.width, fb.height, fb.bpp)

    def _note_fb_error(self, text: str) -> None:
        """同一错误只报一次：HDMI 拔着不插时不要让日志被刷满。"""
        if text != self._fb_err:
            self._fb_err = text
            log.warning("%s", text)

    def draw(self, s: dict) -> None:
        self._maintain_display()
        if self.screen is None:
            return
        t0 = time.perf_counter() if self._log_fps else 0.0
        w, h = self._size
        scale = h / 600.0
        pad = int(w * 0.035)
        main_px = max(18, int(int(self.cfg.get("font_main_px", 72)) * scale))
        sub_px = max(14, int(int(self.cfg.get("font_sub_px", 36)) * scale))
        small_px = max(12, int(sub_px * 0.55))
        f_main = self._font(main_px)
        f_sub = self._font(sub_px)
        f_small = self._font(small_px)
        f_huge = self._font(int(main_px * 1.7))

        self.screen.fill(self.bg)

        # ---- KP Viewer 顶部三栏：左=状态 中=标题 右=连接/温度 ----
        header_y = int(h * 0.015)
        conn_text = "KPA LINKED" if s.get("conn_ok") else "KPA OFFLINE"
        conn_surf = f_small.render(conn_text, True, self.on if s.get("conn_ok") else self.error)
        self._blit(conn_surf, (pad, header_y))
        midi_text = "MIDI READY" if s.get("midi_ok") else "MIDI NO PORT"
        midi_surf = f_small.render(midi_text, True, self.on if s.get("midi_ok") else self.off)
        self._blit(midi_surf, (pad + conn_surf.get_width() + int(w * 0.02), header_y))

        title_surf = f_small.render("KPA VIEWER", True, self.on)
        self._blit(title_surf, (w // 2, header_y), center=True)

        # RECONN 常驻显示：0 也画出来，方便现场确认连接是否稳定（不再抖动）。
        # v1.2 修完 churn 后计数归零会整块消失，被误认为功能坏了。
        right_parts = [f"RECONN {int(s.get('reconnect_count', 0) or 0)}"]
        temp_c = s.get("temp_c")
        if temp_c is not None:
            right_parts.append(f"{float(temp_c):.0f}°C")
        if right_parts:
            color = self.warn if (
                temp_c is not None and float(temp_c) >= float(self.cfg.get("temp_warn_c", 80))
            ) else self.off
            right_surf = f_small.render("  ".join(right_parts), True, color)
            # TAP 拍灯：紧贴 RECONN 左边的实心小圆，跟随设备拍脉冲亮灭。
            # 它兼作"数据流还活着"的旁证——FAST 块停了灯就不闪，比看日志直观。
            if bool(self.cfg.get("tap_led", True)):
                r = max(3, int(small_px * float(self.cfg.get("tap_led_scale", 0.34) or 0.34)))
                cx = w - pad - right_surf.get_width() - int(r * 2.6)
                cy = header_y + right_surf.get_height() // 2
                lit = self._tap_lit(s)
                # 灭态保留 30% 亮度：既拉开亮暗对比，又能看出"这里有一颗灯"
                # （全黑的话灯不闪时会被当成界面缺块，2026-11-29 现场教训同类问题）。
                pygame.draw.circle(self.screen, self.on if lit else _dim(self.on, 0.30),
                                   (cx, cy), r)
                if lit:
                    # 亮时加一圈细白描边：小圆在 7 寸屏上更容易被余光捕捉到。
                    pygame.draw.circle(self.screen, _dim(self.text, 0.8), (cx, cy), r, 1)
            self._blit(right_surf, (w - pad, header_y), right=True)
        pygame.draw.line(self.screen, (45, 45, 45),
                         (pad, header_y + small_px + int(h * 0.012)),
                         (w - pad, header_y + small_px + int(h * 0.012)), 1)

        status_bottom = header_y + small_px + int(h * 0.03)

        if not s.get("conn_ok"):
            self._draw_disconnected(s, f_main, f_sub, w, h, pad, status_bottom)
        elif s.get("tuner_active"):
            self._draw_tuner(s, f_huge, f_small, w, h, pad, status_bottom)
        else:
            self._draw_main(s, f_main, f_sub, f_small, w, h, pad, status_bottom)

        if s.get("data_delay"):
            warn_surf = f_small.render("DATA DELAY - HOLDING LAST KNOWN STATE", True, self.warn)
            self._blit(warn_surf, (pad, h - small_px - pad * 0.4))
        if s.get("error_code"):
            err_surf = f_small.render(f"ERR {s['error_code']}", True, self.error)
            self._blit(err_surf, (w - pad, h - small_px - pad * 0.4), right=True)

        t_flip = time.perf_counter() if self._log_fps else 0.0
        self._flip()
        if self._log_fps:
            t_end = time.perf_counter()
            self._frame_times.append((t_end - t0) * 1000.0)
            self._draw_times.append((t_flip - t0) * 1000.0)
            self._present_times.append((t_end - t_flip) * 1000.0)
            if len(self._frame_times) >= 100:
                def _avg(v):
                    return sum(v) / len(v)
                log.warning(
                    "单帧 avg=%.1fms max=%.1fms | 绘制 avg=%.1fms | 提交fb avg=%.1fms",
                    _avg(self._frame_times), max(self._frame_times),
                    _avg(self._draw_times), _avg(self._present_times))
                self._frame_times = []
                self._draw_times = []
                self._present_times = []

    # ------------------------------------------------------------------
    def _draw_amp(self, s, f_small, f_label, w, h, pad, amp_y, amp_h) -> None:
        """紧凑 Amp 区：统一背景 + 左侧 Amp/Cabinet 名称 + 右侧六旋钮。

        每个旋钮按 Kemper 实体机风格画 15 颗 LED：270° 弧（底部缺口），
        从起点连续亮到当前值。参数缺失时一颗都不亮，不画假的指针。
        """
        amp_bg = _color(self.cfg.get("amp_background", "#121212"), (18, 18, 18))
        pygame.draw.rect(self.screen, amp_bg,
                         pygame.Rect(pad, amp_y, w - 2 * pad, amp_h), border_radius=6)

        name_w = int(w * 0.23)
        amp_name = str(s.get("amp_name", "") or "").strip()
        cab_name = str(s.get("cabinet_name", "") or "").strip()
        perf = int(s.get("perf", 0) or 0)
        perf_text = f"{perf:03d}" if perf else "---"
        rig_name = str(s.get("rig_name", "") or "").strip() or "--"

        label_x = pad + int(w * 0.008)
        if amp_name or cab_name:
            rows = [("AMP", amp_name or "--"), ("CABINET", cab_name or "--")]
        else:
            # 抓不到 Amp/Cabinet 名时回退显示 Performance 名（如 001-Edward Practice）
            rows = [("PERF", f"{perf_text}-{rig_name}")]
        # 按字体实际高度排布两行，垂直居中于 Amp 区，避免名称压到下方分隔线
        label_h = getattr(f_small, "get_height", lambda: 12)()
        value_h = getattr(f_label, "get_height", lambda: 12)()
        row_gap = max(2, int(amp_h * 0.04))
        row_h = label_h + value_h + row_gap
        top_y = amp_y + max(2, (amp_h - row_h * len(rows)) // 2)
        for i, (label, value) in enumerate(rows):
            y = top_y + i * row_h
            self._blit(f_small.render(label, True, self.off), (label_x, y))
            self._blit(self._fit(value, f_label, name_w - int(w * 0.02), self.text),
                       (label_x, y + label_h))

        # 右侧六旋钮：均分剩余宽度
        knob_x0 = pad + name_w + int(w * 0.015)
        knob_w = (w - pad - knob_x0) // 6
        if knob_w < 20:
            return
        radius = min(int(knob_w * 0.36), int(amp_h * 0.36))
        radius = max(8, radius)
        led_r = max(2, int(radius * 0.10))
        cap_r = max(4, int(radius * 0.52))
        knob_cy = amp_y + int(amp_h * 0.42)
        knobs = s.get("knobs") or {}
        key_order = ("gain", "bass", "middle", "treble", "presence", "volume")
        label_text = self.cfg.get("knob_labels") or {
            "gain": "GAIN", "bass": "BASS", "middle": "MIDDLE",
            "treble": "TREBLE", "presence": "PRESENCE", "volume": "VOLUME",
        }

        for i, key in enumerate(key_order):
            cx = knob_x0 + knob_w * i + knob_w // 2
            raw = knobs.get(key)
            # 15 颗 LED 沿 270° 弧：起点 225°（左下）-> 顶点 90° -> 终点 -45°（右下）
            lit_count = 0
            if raw is not None:
                try:
                    lit_count = int(round(max(0.0, min(1.0, float(raw))) * 14)) + 1
                except (TypeError, ValueError):
                    lit_count = 0
            for j in range(15):
                angle = math.radians(225.0 + j * (270.0 / 14.0))
                lx = cx + radius * math.sin(angle)
                ly = knob_cy - radius * math.cos(angle)
                color = self.knob_led_on if j < lit_count else self.knob_led_off
                pygame.draw.circle(self.screen, color,
                                   (int(lx), int(ly)), led_r)
            # 中心旋钮帽
            pygame.draw.circle(self.screen, self.knob_cap, (cx, knob_cy), cap_r)
            cap_label = str(label_text.get(key, key.upper()))
            label_surf = self._fit(cap_label, f_small, knob_w - 4, self.off)
            lh = getattr(label_surf, "get_height", lambda: 12)()
            self._blit(label_surf, (cx, knob_cy + radius + int(h * 0.012) - lh // 2),
                       center=True)

    # ------------------------------------------------------------------
    def _draw_main(self, s, f_main, f_sub, f_small, w, h, pad, top) -> None:
        # ---- 中间大字区：绿色 BANK-SLOT + 白色 RIG 名（KP Viewer 风格）----
        perf = int(s.get("perf", 0) or 0)
        slot = int(s.get("slot", 0) or 0)
        perf_text = f"{perf:03d}" if perf else "---"
        slot_text = f"{slot:02d}" if slot else "--"
        bs_text = f"{perf_text}-{slot_text}"
        f_bs = self._font(int(self.cfg.get("font_main_px", 72) * (h / 600.0) * 0.9))
        bs_surf = f_bs.render(bs_text, True, self.on)
        rig_surf = self._fit(s.get("rig_name", "--"), f_main, w - 2 * pad - bs_surf.get_width() - int(w * 0.02))
        mid_y = top + int(h * 0.01)
        self._blit(bs_surf, (pad, mid_y + (rig_surf.get_height() - bs_surf.get_height()) // 2))
        self._blit(rig_surf, (pad + bs_surf.get_width() + int(w * 0.02), mid_y))

        # ---- Performance 名称：标题下方那行绿色字（如 "Guthrie amps"）----
        # 颜色分两档：本组已确认 = 亮绿；换组后尚未读到新名字 = 暗绿（stale）。
        # 用暗色而不是整行消失：换组瞬间 KPA 在加载 rig，名字要等一两秒才回来，
        # 整行消失会让人以为服务挂了（v1.4.6 的现场反馈）。
        perf_name = str(s.get("perf_name", "") or "").strip()
        block_bottom = mid_y + rig_surf.get_height()
        if perf_name:
            # 字号比通用小字大一档：7 寸屏上 25px 的绿字现场反馈偏小（v1.4.7）。
            # font_perf_px = 0 时按屏高自适应（1360x768 约 32px）；嫌大/嫌小直接改数字。
            perf_px = int(self.cfg.get("font_perf_px", 0) or 0) or max(20, int(h * 0.042))
            f_perf = self._font(perf_px)
            stale = bool(s.get("perf_name_stale", False))
            perf_color = self.on if not stale else tuple(int(c * 0.42) for c in self.on)
            perf_surf = self._fit(perf_name, f_perf, w - 2 * pad, perf_color)
            perf_y = block_bottom + int(h * 0.002)
            self._blit(perf_surf, (pad, perf_y))
            block_bottom = perf_y + perf_surf.get_height()

        # ---- Amp 区：紧凑面板，名称 + 六旋钮 270° LED ----
        # 面板高度按名称字体实高自适应，保证两行永远装得下（v1.0 那个"压线"的成因）。
        f_amp_label = self._font(max(14, int(h * 0.030)))
        amp_px = int(self.cfg.get("font_amp_px", 0) or 0) or max(16, int(h * 0.042))
        f_amp_value = self._font(amp_px)
        base_amp_y = top + int(h * 0.17)
        amp_y = max(base_amp_y, block_bottom + int(h * 0.014))
        amp_h = int(h * 0.145)
        need_h = 2 * (f_amp_label.get_height() + f_amp_value.get_height()
                      + max(2, int(amp_h * 0.04))) + int(h * 0.012)
        amp_h = max(amp_h, need_h)
        self._draw_amp(s, f_amp_label, f_amp_value, w, h, pad, amp_y, amp_h)

        # 分隔线
        sep_y = amp_y + amp_h + int(h * 0.015)
        pygame.draw.line(self.screen, (45, 45, 45), (pad, sep_y), (w - pad, sep_y), 1)

        # ---- 下半区：左侧 MORPH 竖块 + 右侧 STOMPS 两行四列 ----
        panel_y = sep_y + int(h * 0.015)
        morph_w = int(w * 0.13)
        stomps_x = pad + morph_w + int(w * 0.02)
        stomps_w = w - pad - stomps_x
        panel_h = h - panel_y - int(h * 0.06)
        small_h = getattr(f_small, "get_height", None)
        small_h = int(small_h()) if callable(small_h) else max(14, int(h * 0.035))

        # MORPH 标签 + 大方块
        morph_surf = f_small.render("MORPH", True, self.on)
        self._blit(morph_surf, (pad, panel_y))
        morph_on = bool(s.get("morph_on", False))
        m_color = self.on if morph_on else self.off
        m_rect = pygame.Rect(pad, panel_y + small_h + int(h * 0.01),
                             morph_w, panel_h - small_h - int(h * 0.01))
        pygame.draw.rect(self.screen, self.bg, m_rect, border_radius=8)
        pygame.draw.rect(self.screen, m_color, m_rect, width=max(2, int(w * 0.002)),
                         border_radius=8)
        f_m = self._font(int(panel_h * 0.55))
        m_text = f_m.render("M", True, m_color)
        m_text_h = getattr(m_text, "get_height", None)
        m_text_h = int(m_text_h()) if callable(m_text_h) else 20
        self._blit(m_text, (m_rect.x + m_rect.w // 2,
                            m_rect.y + (m_rect.h - m_text_h) // 2), center=True)

        # STOMPS 标签
        st_title = f_small.render("STOMPS", True, self.text)
        self._blit(st_title, (stomps_x + stomps_w // 2, panel_y), center=True)

        # 两行四列方块：A B C D / X Mod Dly Rev
        labels = self.cfg.get("stomp_labels") or {}
        stomps = s.get("stomps") or {}
        row_keys = [["a", "b", "c", "d"], ["x", "mod", "delay", "reverb"]]
        grid_y = panel_y + small_h + int(h * 0.015)
        grid_h = panel_h - small_h - int(h * 0.015)
        gap = int(w * 0.012)
        cell_w = (stomps_w - gap * 3) // 4
        cell_h = (grid_h - gap) // 2

        names = s.get("stomp_names") or {}
        # 链路末端证据：屏幕这一侧到底收到了什么。点亮/熄灭不跟 KPA 时，
        # 这一行能一眼分开"值没送到屏幕"和"送到了但画错"——省掉一轮盲改。
        # 只在真正变化时打，踩一次一行，不影响演出日志可读性。
        if bool(self.cfg.get("stomp_draw_diag", False)):
            prev_drawn = getattr(self, "_last_stomps_drawn", None)
            if prev_drawn is not None and prev_drawn != stomps:
                diff = {k: v for k, v in stomps.items() if prev_drawn.get(k) != v}
                log.warning("屏幕收到 stomps 变化：%s", diff)
            self._last_stomps_drawn = dict(stomps)
        border_w_on = max(3, int(w * 0.0032))
        border_w_off = max(2, int(w * 0.0018))

        for r, row in enumerate(row_keys):
            for c, key in enumerate(row):
                on = bool(stomps.get(key, False))
                color = self.stomp_colors.get(key, self.color_a)
                bx = stomps_x + c * (cell_w + gap)
                by = grid_y + r * (cell_h + gap)
                rect = pygame.Rect(bx, by, cell_w, cell_h)

                if on:
                    # 开启：淡淡的同色辉光底 + 亮色粗描边，和大字形成强对比。
                    pygame.draw.rect(self.screen, _dim(color, 0.18), rect,
                                     border_radius=8)
                    pygame.draw.rect(self.screen, color, rect,
                                     width=border_w_on, border_radius=8)
                    letter_color, name_color = color, self.text
                else:
                    # 关闭：纯黑底 + 暗灰细描边，整块明显压暗。
                    pygame.draw.rect(self.screen, self.bg, rect, border_radius=8)
                    pygame.draw.rect(self.screen, _dim(self.off, 0.5), rect,
                                     width=border_w_off, border_radius=8)
                    letter_color = name_color = _dim(self.off, 0.62)

                # 中间大字母（A/B/C/D/X/Mod/Dly/Rev）
                label = str(labels.get(key, key.upper()))
                f_letter = self._font(int(min(cell_w, cell_h) * 0.42))
                letter_surf = self._fit(label, f_letter, cell_w - 12, letter_color)
                lh = letter_surf.get_height()
                self._blit(letter_surf,
                           (bx + cell_w // 2, by + int(cell_h * 0.30) - lh // 2),
                           center=True)

                # 下方小字：从 KPA 抓取的效果类型名（可用 stomp_name_overrides 简写）
                raw_name = str(names.get(key, "") or "")
                if raw_name:
                    display_name = self.stomp_name_overrides.get(raw_name, raw_name)
                    f_name = self._font(max(12, int(min(cell_w, cell_h) * 0.19)))
                    name_surf = self._fit(display_name, f_name, cell_w - 12, name_color)
                    nh = name_surf.get_height()
                    self._blit(name_surf,
                               (bx + cell_w // 2, by + int(cell_h * 0.72) - nh // 2),
                               center=True)

    # ------------------------------------------------------------------
    def _draw_tuner(self, s, f_huge, f_small, w, h, pad, top) -> None:
        """调音表页：TUNER + 大音名 + 一条带"绿色准音区"的横向指示条。

        刻意不写任何诊断文字（cents 数值、HEAD 无 deviance 之类）：演出时看屏幕
        的人只需要"准 / 不准"，其余都是噪声。准音区是条中间那段绿色，指针落进
        去即视为调准（±tuner_in_tune_cents），绿区提亮、指针由黄转**明黄**。
        """
        self._blit(f_small.render("TUNER", True, self.on), (w // 2, top + int(h * 0.02)),
                   center=True)

        note_str = str(s.get("tuner_note", "--"))
        self._blit(f_huge.render(note_str, True, self.on), (w // 2, top + int(h * 0.08)),
                   center=True)

        bar_w = int(w * 0.72)
        bar_h = max(16, int(h * 0.045))
        bar_x = (w - bar_w) // 2
        bar_y = top + int(h * 0.46)
        pygame.draw.rect(self.screen, self.off,
                         pygame.Rect(bar_x, bar_y, bar_w, bar_h), border_radius=5)

        # 准音区（±tol cents）：调准时提亮，未调准时用半亮绿做"目标窗口"。
        scale = max(1.0, float(self.kpa_cfg.get("tuner_cents_full_scale", 50.0)))
        tol = max(1.0, float(self.kpa_cfg.get("tuner_in_tune_cents", 5.0)))
        valid = bool(s.get("tuner_cents_valid", False))
        cents = max(-scale, min(scale, float(s.get("tuner_cents", 0) or 0)))
        in_tune = valid and abs(cents) <= tol
        half = max(6, int((bar_w // 2 - 4) * tol / scale))
        pygame.draw.rect(self.screen, self.on if in_tune else _dim(self.on, 0.55),
                         pygame.Rect(w // 2 - half, bar_y, half * 2, bar_h),
                         border_radius=4)

        # 中心参考线压在绿区上，方便一眼看出"正中"在哪
        pygame.draw.line(self.screen, self.text, (w // 2, bar_y - 10),
                         (w // 2, bar_y + bar_h + 10), 2)

        if valid:
            marker_x = w // 2 + int(cents / scale * (bar_w // 2 - 4))
        else:
            # Head 不推送 deviance：没有真实音分。用 strobe 相位做位置动画，
            # 颜色压暗，避免被误当成"已经读到音分"。
            phase = int(s.get("tuner_strobe_phase", 0) or 0) % 16384
            marker_x = bar_x + 4 + int(phase / 16383.0 * (bar_w - 8))
        marker_x = max(bar_x + 2, min(bar_x + bar_w - 2, marker_x))

        # 指针压进准音区就换明黄——按"位置"判断而不是按 cents 判断，因为 Head 上
        # cents 永远无效（valid=False），只按 cents 会让这段高亮逻辑永远不触发。
        # 黄在绿底上对比度最高，一眼能看出"扫到中间了"（v1.4.8 现场要求）。
        # 带 6px 迟滞（≈0.6 cent）：调音时 cents 会在边界来回抖，逐帧判断会 20Hz 闪色。
        dist = abs(marker_x - w // 2)
        if dist <= half:
            self._tuner_marker_hot = True
        elif dist > half + 6:
            self._tuner_marker_hot = False
        in_zone = self._tuner_marker_hot
        if in_zone:
            marker_color = self.warn_hot
        else:
            marker_color = self.warn if valid else _dim(self.warn, 0.75)
        # 进区时指针同时"变亮 + 变宽"：10px→14px 的黄芯配 2px 白描边，
        # 缩略一眼就能抓到；只靠换颜色在亮绿区上仍不够跳（v1.4.8 现场要求）。
        marker_half = 7 if in_zone else 5
        marker_rect = pygame.Rect(marker_x - marker_half, bar_y - 14,
                                  marker_half * 2, bar_h + 28)
        pygame.draw.rect(self.screen, marker_color, marker_rect, border_radius=4)
        if in_zone:
            pygame.draw.rect(self.screen, self.text, marker_rect, width=2, border_radius=4)

        text_y = bar_y + bar_h + int(h * 0.05)
        self._blit(f_small.render("FLAT", True, self.off), (bar_x, text_y))
        self._blit(f_small.render("SHARP", True, self.off), (bar_x + bar_w, text_y), right=True)

    # ------------------------------------------------------------------
    def _draw_disconnected(self, s, f_main, f_sub, w, h, pad, top) -> None:
        self._blit(self._fit("KPA OFFLINE", f_main, w - 2 * pad, self.error),
                   (w // 2, top + int(h * 0.10)), center=True)
        # 拔网线时程序刻意不重试（重试会制造 TCP churn 伤 KPA），文案要说清在等网线
        hint = ("CABLE UNPLUGGED - WAITING FOR LINK" if s.get("link_down")
                else "RETRYING - HOLDING LAST KNOWN STATE")
        self._blit(f_sub.render(hint, True, self.off),
                   (w // 2, top + int(h * 0.25)), center=True)
        host = str(self.kpa_cfg.get("host", "--"))
        self._blit(f_sub.render(f"{host}:{self.kpa_cfg.get('port', 5727)}", True, self.off),
                   (w // 2, top + int(h * 0.34)), center=True)
        self._blit(self._fit(s.get("rig_name", "--"), f_sub, w - 2 * pad),
                   (w // 2, top + int(h * 0.44)), center=True)

    # ------------------------------------------------------------------
    def pump(self) -> None:
        if pygame is not None and self._mode == "sdl" and self.screen is not None:
            try:
                pygame.event.pump()
            except Exception:
                pass

    def close(self) -> None:
        if self._fb is not None:
            try:
                self._fb.close()
            except Exception:
                pass
            self._fb = None
        elif pygame is not None and self._mode == "sdl":
            try:
                pygame.quit()
            except Exception:
                pass
        self.screen = None
