import os, shutil, subprocess, sys, tempfile
from dataclasses import dataclass
from typing import cast
import numpy as np, numpy.typing as npt, av
from fractions import Fraction
from .render import evaluate, exact, parse, symbol

# What a video reader gets back for a grey level g, written in the formula language of render.py (one formula per
# profile, typeset in the report and evaluated by check_levels). v is the value of each of R, G, B after the reader's
# conversion to RGB; the luma plane itself always holds g.
IDENTITY = """
input g: grey level of the pixel
output v: value of R, G and B after the decoder's conversion to RGB
v = g
"""
# Limited-range luma: ITU-R BT.601 codes luma as Y = 16 + 219 E (E in [0, 1]), so a reader that converts to full-range
# RGB maps Y = g to 255 (g - 16) / 219, saturating outside 16..235. The decoder (swscale through PyAV) truncates: floor
# matches all 256 levels, rounding only 148 (measured 2026-11-29); check_levels verifies it at every conversion.
LIMITED_RANGE = """
input g: grey level of the pixel, stored raw in luma as if it were limited-range
output v: value of R, G and B after the decoder's conversion to RGB
v = clamp(floor(255 * (g - 16) / 219), 0, 255)
"""

@dataclass(frozen=True)
class Profile:
    args: list[str]   # ffmpeg output options; "{keyint}" is replaced by the clip length
    lossless: bool
    codec: str        # for the report
    channel: str      # where g is stored in the video, for the report
    decoded: str      # formula text: g -> v, what an RGB reader gets back
    reference: tuple[str, str] | None   # (title, URL) of the decoded formula's primary source; None for the identity
    check_args: list[str]   # the same pixel format and range without compression loss, for check_levels

# Measured 2026-10-18 on 22 real frames (DESIGN.md "Encoding facts"):
# lossless: gray -qp 0 decodes bit-exact (max |diff| = 0), smallest file.
# lsv1-compat: kept working, no longer a design driver: yuv420p, crf 23, keyint = clip length, grey values stored raw in
# luma (Y in 0..245) with no range flag; ffmpeg >= 7 would squeeze gray to 16..235 when converting to yuv420p, so the
# scale filter keeps the values and setrange=limited stops any further conversion while x264 omits the range flag.
PROFILES: dict[str, Profile] = {
    "lossless": Profile(["-c:v", "libx264", "-qp", "0", "-pix_fmt", "gray"], True,
                        "H.264 (libx264), qp 0, pixel format gray", "luma (Y)", IDENTITY, None,
                        ["-c:v", "libx264", "-qp", "0", "-pix_fmt", "gray"]),
    "lsv1-compat": Profile(["-vf", "scale=in_range=full:out_range=full,setrange=limited",
                            "-c:v", "libx264", "-crf", "23", "-g", "{keyint}", "-pix_fmt", "yuv420p"], False,
                           "H.264 (libx264), crf 23, pixel format yuv420p, no range flag", "luma (Y)", LIMITED_RANGE,
                           ("ITU-R BT.601, Studio encoding parameters of digital television", "https://www.itu.int/rec/R-REC-BT.601"),
                           ["-vf", "scale=in_range=full:out_range=full,setrange=limited", "-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv420p"]),
}

Grey = npt.NDArray[np.uint8]

def ffmpeg_path() -> str:
    bundled = os.path.join(getattr(sys, "_MEIPASS", ""), "ffmpeg")   # PyInstaller one-file bundle (_bundle/build.sh)
    p = bundled if os.path.isfile(bundled) else shutil.which("ffmpeg")
    if not p: raise FileNotFoundError("ffmpeg not on PATH")
    return p

def encode(frames: Grey, path: str, profile: str, fps: float, args: list[str] | None = None) -> int:
    # frames: uint8 [n, H, W]; writes path atomically; returns file size in bytes
    frames = np.ascontiguousarray(frames, dtype=np.uint8)
    n, h, w = cast(tuple[int, int, int], frames.shape)
    tmp = f"{path}.part.mp4"
    cmd = [ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{w}x{h}",
           "-r", f"{fps:g}", "-i", "-", *[a.format(keyint=n) for a in (PROFILES[profile].args if args is None else args)], "-y", tmp]
    _ = subprocess.run(cmd, input=frames.tobytes(), check=True)
    os.replace(tmp, path)
    return os.path.getsize(path)

def decode(path: str, rgb: bool = False) -> Grey:
    # every frame as uint8: the luma plane [n, H, W] with no range conversion (what the pixels really hold), or, with rgb,
    # PyAV's rgb24 conversion [n, H, W, 3] (what a video reader such as MAE-ST's hands to the model)
    out: list[Grey] = []
    with av.open(path, "r") as container:
        for fr in container.decode(video=0):
            if rgb: out.append(cast(Grey, fr.to_ndarray(format="rgb24"))); continue
            plane = fr.planes[0]
            rows = np.frombuffer(bytes(plane), dtype=np.uint8, count=fr.height * plane.line_size).reshape(fr.height, plane.line_size)
            out.append(rows[:, :fr.width].copy())
    return np.stack(out)

@dataclass(frozen=True)
class LevelCheck:
    rows: list[tuple[str, int, float]]   # (comparison as LaTeX, grey levels as expected out of 256, max |difference|)
    passed: bool

def check_levels(profile: str) -> LevelCheck:
    # every grey level through this machine's encoder and decoder, with the profile's pixel format and range but no
    # compression loss: luma must hold g and R, G, B must hold v of the profile's formula, exactly (both are integers);
    # the formula's float32 evaluation is itself checked against rational arithmetic on the same 256 values
    p = PROFILES[profile]
    g = np.tile(np.arange(256, dtype=np.uint8).reshape(16, 16), (2, 1, 1))
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "levels.mp4"); _ = encode(g, path, profile, 10, p.check_args)
        y, rgb = decode(path).astype(np.float64), decode(path, rgb=True).astype(np.float64)
    f = parse(p.decoded); (name,) = f.inputs
    v = evaluate(f, **{name: np.arange(256, dtype=np.float32)}).astype(np.float64)
    v_exact = np.array([float(exact(f, **{name: Fraction(k)})) for k in range(256)])
    def pixel(a: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]: return np.abs(a).reshape(2, 256, -1).max(axis=(0, 2))   # worst pixel of each level
    sg, sv = symbol(name), symbol(f.output[0])   # labels are LaTeX, symbols from the formula
    errors: dict[str, npt.NDArray[np.float64]] = {f"${sv}$ in float32 $=$ ${sv}$ in exact arithmetic": np.abs(v - v_exact),
              f"decoded luma Y $=$ ${sg}$": pixel(y - g),
              f"decoded R, G, B $=$ ${sv}$": pixel(rgb - np.repeat(np.take(v, g)[..., None], 3, axis=-1))}
    rows = [(label, int(np.count_nonzero(np.equal(e, 0))), float(cast(float, e.max()))) for label, e in errors.items()]
    return LevelCheck(rows, all(n == 256 for _, n, _ in rows))
