#!/usr/bin/env python3
"""从 framebuffer 直接抓屏，输出 PNG（零依赖，只用标准库）。

为什么要自己抓：这台 Pi 跑的是 **framebuffer 控制台**（pygame 直写 /dev/fb0），
没有 X、也没有 Wayland，所以 scrot / import / grim / gnome-screenshot 都用不了。
ffmpeg 的 fbdev 输入可以，但系统不一定装了 ffmpeg；本脚本只读 /dev/fb0 +
几十行 PNG 编码，装完即用。

用法（必须 root 或 video 组，读 /dev/fb0 要权限）：
    sudo python3 snapshot.py                        # 默认写 /tmp/screen.png
    sudo python3 snapshot.py -o /tmp/shot.png
    sudo python3 snapshot.py --size 1360x768 --bpp 16 --stride 2720   # 自动识别失败时手填

特性：
    * 只是 read() 一次，不写 framebuffer，服务运行中抓屏不影响显示；
    * 16bpp(RGB565) / 24bpp / 32bpp 均支持，像素格式按 ioctl 拿到的掩码换算，
      不靠猜（BGRX 与 RGBX 都能对）；
    * 用 sudo 运行时会把 PNG 的所有者改回调用者，方便直接 scp 拉回电脑。
"""
from __future__ import annotations

import argparse
import os
import struct
import sys
import zlib

try:
    import fcntl
except ImportError:          # 非 Linux（Windows 上跑单测）没有 fcntl
    fcntl = None             # type: ignore[assignment]

FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602


def _ioctl(fd: int, request: int, size: int) -> bytearray:
    if fcntl is None:
        raise OSError("当前环境没有 fcntl（只支持 Linux framebuffer）")
    buf = bytearray(size)
    fcntl.ioctl(fd, request, buf, True)        # mutate_flag=True -> 原地填充
    return buf


def read_var_info(fd: int) -> dict:
    """读 fb_var_screeninfo：分辨率、位深、颜色通道掩码。"""
    buf = _ioctl(fd, FBIOGET_VSCREENINFO, 160)
    xres, yres, _xv, _yv, xoff, yoff, bpp, _gs = struct.unpack_from("<8I", buf, 0)
    masks = struct.unpack_from("<12I", buf, 32)     # r_off,r_len,r_msb, g_..., b_..., a_...
    return {
        "width": xres, "height": yres, "bpp": bpp,
        "xoffset": xoff, "yoffset": yoff,
        "red": (masks[0], masks[1]),
        "green": (masks[3], masks[4]),
        "blue": (masks[6], masks[7]),
    }


def read_stride(fd: int, info: dict) -> int:
    """行宽（字节）。sysfs 有 stride 就用，没有就从 fix_screeninfo 里挑可信值。"""
    for name in ("stride", "line_length"):
        try:
            with open(f"/sys/class/graphics/fb0/{name}", "r", encoding="utf-8") as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            pass
    minimum = info["width"] * info["bpp"] // 8
    try:
        buf = _ioctl(fd, FBIOGET_FSCREENINFO, 256)
    except OSError:
        return minimum
    words = struct.unpack_from(f"<{len(buf) // 4}I", buf, 0)
    # line_length 是"不小于最小行宽、且通常对齐到 4 字节"的那个字；
    # 取所有候选里最小的一个，避免误命中分辨率之类的数字。
    candidates = [v for v in words if minimum <= v <= minimum * 2 and v % 4 == 0]
    return min(candidates) if candidates else minimum


def _scale(value: int, bits: int) -> int:
    if bits <= 0:
        return 0
    return (value * 255) // ((1 << bits) - 1)


def convert_frame(raw: bytes, width: int, height: int, stride: int,
                  bpp: int, info: dict) -> list[bytes]:
    """把 framebuffer 原始字节转成逐行 RGB 字节串（每行 3*width 字节）。"""
    step = bpp // 8
    if step not in (2, 3, 4):
        raise ValueError(f"不支持的位深: {bpp}bpp")
    r_off, r_len = info["red"]
    g_off, g_len = info["green"]
    b_off, b_len = info["blue"]
    rows: list[bytes] = []
    for y in range(height):
        base = y * stride
        line = bytearray(width * 3)
        out = 0
        for x in range(width):
            i = base + x * step
            if step == 2:
                px = raw[i] | (raw[i + 1] << 8)
            elif step == 4:
                px = int.from_bytes(raw[i:i + 4], "little")
            else:
                px = int.from_bytes(raw[i:i + 3], "little")
            line[out] = _scale((px >> r_off) & ((1 << r_len) - 1), r_len)
            line[out + 1] = _scale((px >> g_off) & ((1 << g_len) - 1), g_len)
            line[out + 2] = _scale((px >> b_off) & ((1 << b_len) - 1), b_len)
            out += 3
        rows.append(bytes(line))
    return rows


def _chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def encode_png(width: int, height: int, rows: list[bytes]) -> bytes:
    raw = bytearray()
    for row in rows:
        raw.append(0)               # 每行过滤器类型 0 = None
        raw += row
    return (b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + _chunk(b"IEND", b""))


def _hand_back(path: str) -> None:
    """sudo 下把文件交还给调用者，省得 scp 时还要 sudo。"""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if not uid or not gid:
        return
    try:
        os.chown(path, int(uid), int(gid))
    except OSError:
        pass


def grab(fb_path: str = "/dev/fb0", out: str = "/tmp/screen.png",
         width: int | None = None, height: int | None = None,
         bpp: int | None = None, stride: int | None = None) -> str:
    fd = os.open(fb_path, os.O_RDONLY)
    try:
        info = read_var_info(fd)
        if width:
            info["width"] = width
        if height:
            info["height"] = height
        if bpp:
            info["bpp"] = bpp
            # 手填位深时掩码按常见布局兜底：16bpp=RGB565，32bpp=BGRX
            if width and bpp == 16:
                info.update(red=(11, 5), green=(5, 6), blue=(0, 5))
            elif width and bpp == 32:
                info.update(red=(16, 8), green=(8, 8), blue=(0, 8))
        line = stride or read_stride(fd, info)
        need = line * info["height"]
        raw = os.pread(fd, need, 0)
    finally:
        os.close(fd)

    if len(raw) < need:
        raise RuntimeError(
            f"只读到 {len(raw)} 字节，少于 {need}（{line}×{info['height']}）；"
            f"很可能 stride 或分辨率不对，用 --size/--stride 手填")

    rows = convert_frame(raw, info["width"], info["height"], line, info["bpp"], info)
    data = encode_png(info["width"], info["height"], rows)
    folder = os.path.dirname(os.path.abspath(out))
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(out, "wb") as fh:
        fh.write(data)
    _hand_back(out)
    print(f"已抓屏 {info['width']}x{info['height']} {info['bpp']}bpp "
          f"stride={line} -> {out}（{len(data) / 1024:.0f} KB）")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="从 /dev/fb0 抓屏为 PNG")
    ap.add_argument("-o", "--out", default="/tmp/screen.png", help="输出路径（默认 /tmp/screen.png）")
    ap.add_argument("--fb", default="/dev/fb0", help="framebuffer 设备（默认 /dev/fb0）")
    ap.add_argument("--size", help="手动指定分辨率，如 1360x768")
    ap.add_argument("--bpp", type=int, help="手动指定位深，如 16")
    ap.add_argument("--stride", type=int, help="手动指定行宽（字节）")
    args = ap.parse_args(argv)

    width = height = None
    if args.size:
        try:
            width, height = (int(v) for v in args.size.lower().split("x"))
        except ValueError:
            ap.error("--size 格式应为 宽x高，如 1360x768")
    try:
        grab(args.fb, args.out, width, height, args.bpp, args.stride)
    except PermissionError:
        print("读不了 framebuffer：请用 sudo，或把当前用户加入 video 组", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"抓屏失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
