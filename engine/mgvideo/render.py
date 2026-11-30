# -*- coding: utf-8 -*-
"""
mgvideo.render —— 按 spec 渲染成片

流程：spec → 段落时间表 → 逐帧画（可多进程）→ ffmpeg 编码 → mp4
"""
import json
import os
import shutil
import subprocess

from PIL import Image, ImageDraw

from . import core as C
from . import fx
from . import templates

BG_FN = {
    "none": None,
    "bokeh": lambda img, t: fx.bg_bokeh(img, t),
    "grid": lambda img, t: fx.bg_grid_wave(img, t, alpha=0.55),
    "star": lambda img, t: fx.bg_starfield(img, t),
    "rays": lambda img, t: fx.bg_rays(img, t, alpha=0.40),
    "aurora": lambda img, t: fx.bg_aurora(img, t, alpha=0.34),
}

_SPEC = None
_TIMELINE = None


def load_spec(path):
    # utf-8-sig：Windows 上 PowerShell 的 Set-Content 会写 BOM，
    # 带 BOM 的 spec 以前直接 JSONDecodeError，报错还看不出是 BOM 导致的
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def timeline(spec):
    """累计每段的起止帧"""
    fps = int(spec.get("fps", 30))
    out = []
    acc = 0.0
    for sc in spec["scenes"]:
        dur = float(sc.get("duration", 3.0))
        a, b = int(round(acc * fps)), int(round((acc + dur) * fps))
        out.append((sc, a, b))
        acc += dur
    return out, int(round(acc * fps))


def _prepare(spec):
    global _SPEC, _TIMELINE
    scenes = spec.get("scenes") or []
    if not scenes:
        raise ValueError("spec 里 scenes 是空的：至少要有一段")
    templates.load_packs()          # 目录里的模板包也要能直接用
    for i, sc in enumerate(scenes):
        if "template" not in sc:
            raise ValueError(f"第 {i + 1} 段缺 template 字段")
    _SPEC = spec
    w, h = spec.get("size", [1920, 1080])
    C.configure(w, h, spec.get("supersample", 1.25))
    _TIMELINE, total = timeline(spec)
    return total


_FRAME_CACHE = {}


def _shot_source(sc):
    d = sc.get("frames_dir")
    if not d:
        return None
    frame = _ctx_frame[0] - sc.get("_start", 0)
    pat = sc.get("frame_pattern", "{:04d}.jpg")
    idx = max(0, frame)
    key = (d, idx)
    if key in _FRAME_CACHE:
        return _FRAME_CACHE[key]
    for pat2 in (pat, "{:04d}.png", "{:05d}.png", "{:04d}.jpg", "{:05d}.jpg"):
        p = os.path.join(d, pat2.format(idx + int(sc.get("frame_offset", 1))))
        if os.path.exists(p):
            im = Image.open(p).convert("RGB")
            if len(_FRAME_CACHE) > 8:
                _FRAME_CACHE.clear()
            _FRAME_CACHE[key] = im
            return im
    return None


_ctx_frame = [0]


def scene_body(idx, frame, p, spec=None):
    """段落本体：背景 + 模板。转场时只有这部分参与混合。"""
    spec = spec or _SPEC
    sc, a, b = _TIMELINE[idx]
    _ctx_frame[0] = frame
    sc = dict(sc)
    sc["_start"] = a
    img = C.base().copy()
    img = Image.alpha_composite(img, C.squares(frame))

    bg = sc.get("background", spec.get("background", "bokeh"))
    fn = BG_FN.get(bg, BG_FN["bokeh"])
    if fn:
        img = fn(img, frame / float(spec.get("fps", 30)))

    # 冲击效果只作用在背景层，绝不能盖到卡片文字上
    imp = sc.get("impact")
    if imp:
        at = float(imp.get("at", 0.4))
        ln = float(imp.get("len", 0.18))
        if at <= p < at + ln:
            q = (p - at) / ln
            if imp.get("speedlines"):
                sl = imp["speedlines"]
                img = fx.speedlines(img, q, alpha=sl if isinstance(sl, float) else 0.8)
            if imp.get("glow"):
                img = fx.glow_pulse(img, 1 - q, strength=float(imp["glow"]))

    tpl = templates.TEMPLATES.get(sc.get("template"))
    if tpl is None:
        raise ValueError(f"unknown template: {sc.get('template')}")
    ctx = {"fps": spec.get("fps", 30), "t": frame / float(spec.get("fps", 30)),
           "size": (C.W, C.H), "shot_source": _shot_source}
    img = tpl(img, sc, p, ctx)

    if imp and sc.get("shake"):
        at = float(imp.get("at", 0.4))
        ln = float(imp.get("len", 0.18))
        if at <= p < at + ln:
            img = fx.shake(img, frame, amp=float(sc["shake"]) * (1 - (p - at) / ln), seed=frame % 211)
    return img


def scene_overlay(img, idx, frame, p, spec=None):
    """顶部进度 / 章名 / 底部字幕。转场之后再叠，避免重影。"""
    spec = spec or _SPEC
    sc = _TIMELINE[idx][0]
    ch = spec.get("chrome", {})
    lay = C.layer()
    d = ImageDraw.Draw(lay)
    if ch.get("progress", True):
        total = _TIMELINE[-1][2] if _TIMELINE else 1
        y = int(46 * C.S)
        x0 = int(70 * C.S)
        w = int(C.CW * 0.86)
        d.rounded_rectangle([x0, y, x0 + w, y + int(4 * C.S)], radius=int(2 * C.S),
                            outline=(255, 255, 255, 18), width=1)
        d.rounded_rectangle([x0, y, x0 + w * frame / max(total - 1, 1), y + int(4 * C.S)],
                            radius=int(2 * C.S), fill=(*C.GOLD, 205))
    img = Image.alpha_composite(img, lay)
    if ch.get("brand"):
        img = Image.alpha_composite(img, C.txt(ch["brand"], C.font(int(28 * C.S), "Medium"),
                                               (int(70 * C.S), int(88 * C.S)), (150, 140, 190), anchor="lm"))
    if ch.get("chapter", True):
        label = sc.get("chapter") or f"{idx + 1:02d} / {len(_TIMELINE):02d}"
        img = Image.alpha_composite(img, C.txt(label, C.font(int(28 * C.S), "Bold"),
                                               (C.CW - int(70 * C.S), int(88 * C.S)), (*C.GOLD, 220), anchor="rm"))

    cap = sc.get("caption")
    if cap:
        if isinstance(cap, str):
            cap = {"text": cap}
        f = C.seg(p, cap.get("from", 0.0), cap.get("to", 1.0))
        if f > 0:
            lay = C.txt(cap["text"], C.font(int(46 * C.S), "Bold"), (C.CW // 2, int(C.CH * 0.925)), C.WHITE)
            bb = lay.getbbox()
            if bb:
                bg2 = C.layer()
                pad = int(34 * C.S)
                ImageDraw.Draw(bg2).rounded_rectangle(
                    [bb[0] - pad, bb[1] - int(16 * C.S), bb[2] + pad, bb[3] + int(16 * C.S)],
                    radius=int(26 * C.S), fill=(8, 6, 16, 165))
                lay = Image.alpha_composite(bg2, lay)
            a = min(C.eo(C.clamp(f * 4)), C.eo(C.clamp((1 - f) * 4)))
            img = Image.alpha_composite(img, C.fade(lay, a))
    return img


def frame_image(frame, spec=None):
    spec = spec or _SPEC
    fps = int(spec.get("fps", 30))
    for i, (sc, a, b) in enumerate(_TIMELINE):
        if a <= frame < b:
            p = (frame - a) / max(b - a, 1)
            body = scene_body(i, frame, p, spec)
            tr = sc.get("transition", spec.get("transition", "whip"))
            td = float(sc.get("transition_duration", spec.get("transition_duration", 0.34)))
            fn = fx.TRANSITIONS.get(tr)
            if fn and i > 0 and (frame - a) / fps < td:
                prev = scene_body(i - 1, max(a - 1, 0), 1.0, spec)
                body = fn(prev, body, C.clamp(((frame - a) / fps) / td))
            return scene_overlay(body, i, frame, p, spec)
    sc, a, b = _TIMELINE[-1]
    last = len(_TIMELINE) - 1
    return scene_overlay(scene_body(last, b - 1, 1.0, spec), last, b - 1, 1.0, spec)


def _init_worker(spec):
    """多进程 worker 初始化：子进程里没有父进程的模块状态，
    不调 _prepare 的话 _TIMELINE 是 None，第一帧就崩。"""
    _prepare(spec)


def _render_one(args):
    frame, out_path, spec = args
    if _TIMELINE is None:          # 直接调用（或 worker 未初始化）时的兜底
        _prepare(spec)
    img = frame_image(frame, spec)
    img.putalpha(Image.new("L", (C.CW, C.CH), 255))
    out = img.convert("RGB").resize((C.W, C.H), Image.LANCZOS)
    out.save(out_path)
    return frame


def ffmpeg_bin():
    for p in (os.environ.get("MG_FFMPEG"),
              shutil.which("ffmpeg"),
              r"D:\ProgramData\ffmpeg-9.0.1-full_build\bin\ffmpeg.exe"):
        if p and os.path.exists(p):
            return p
    return "ffmpeg"


def render(spec, out_mp4, out_dir=None, workers=None, keep_frames=False, progress=None, shard=None,
           scene_range=None, time_range=None):
    """渲染整片。返回统计信息。

    并行有两种方式：
      1) workers>1：多进程 Pool。某些受限环境（沙箱禁止命名管道）会起不来，
         这时自动退回单进程，不会报错终止。
      2) shard=(i, n)：只渲染帧号 % n == i 的部分。适合在 shell 里开 n 个进程，
         任何环境都能用，也方便放到多台机器上分。
      3) scene_range=(lo, hi)：只渲染第 lo..hi-1 段（1 基，hi 不含）。给「两个进程
         各渲一半」用；两个进程的范围绝不能重叠，否则同一帧会被写两次。
      4) time_range=(lo, hi)：只渲染 lo..hi 秒，产出一段独立可播的短片（会编码）。
         音轨从整片混音里裁，不重新淡入，增益与淡入相位保持原样。
    """
    total = _prepare(spec)
    fps = int(spec.get("fps", 30))
    out_dir = out_dir or os.path.join(os.path.dirname(os.path.abspath(out_mp4)), "frames")
    os.makedirs(out_dir, exist_ok=True)

    if time_range and (shard or scene_range):
        raise ValueError("--range 不能和 --shard / --scene-range 一起用：一个是出整段短片，一个是分片出帧")

    idxs = list(range(total))
    frame_offset = 0
    if time_range:
        lo, hi = float(time_range[0]), float(time_range[1])
        if hi <= lo:
            raise ValueError(f"--range 的结束必须晚于开始，收到 {lo}:{hi}")
        first = max(0, int(round(lo * fps)))
        last = min(total, int(round(hi * fps)))
        if last <= first:
            raise ValueError(
                f"--range {lo}:{hi} 里没有帧（整片只有 {total / fps:.2f}s，共 {total} 帧）")
        if last - first > total:
            raise ValueError("--range 算出来的帧数比整片还多，检查 fps 与秒数")
        idxs = list(range(first, last))
        frame_offset = first
    elif shard:
        i, n = shard
        idxs = [f for f in idxs if f % n == i]
    elif scene_range:
        lo, hi = scene_range
        n_sc = len(_TIMELINE)
        if lo < 1 or hi > n_sc + 1 or lo >= hi:
            raise ValueError(f"scene-range 越界：{lo}:{hi}，本片只有 {n_sc} 段"
                             f"（写法 3:5 表示第 3、4 段，右边界不含）")
        # lo/hi 是 1 基、右边界不含：3:5 = 第 3、4 段
        start = _TIMELINE[lo - 1][1]
        end = _TIMELINE[hi - 2][2]
        idxs = list(range(start, end))
    tasks = [(i, os.path.join(out_dir, f"{i - frame_offset:04d}.png"), spec) for i in idxs]

    workers = workers or min(os.cpu_count() or 4, 8)
    finished = set()
    if workers > 1:
        try:
            import multiprocessing as mp
            with mp.Pool(workers, initializer=_init_worker, initargs=(spec,)) as pool:
                for k, fr in enumerate(pool.imap_unordered(_render_one, tasks, chunksize=4)):
                    finished.add(fr)
                    if progress and k % 30 == 0:
                        progress(k, len(tasks))
        except (PermissionError, OSError) as e:
            print(f"[mgvideo] 多进程不可用（{type(e).__name__}: {e}），退回单进程。"
                  f"需要提速可以用 --shard 分片并行。", flush=True)
            workers = 1
        except Exception as e:
            print(f"[mgvideo] 多进程渲染中断（{type(e).__name__}: {e}），余下帧改用单进程。", flush=True)
            workers = 1
    if workers <= 1:
        rest = [t for t in tasks if t[0] not in finished]
        for k, t in enumerate(rest):
            _render_one(t)
            if progress and (len(finished) + k) % 30 == 0:
                progress(len(finished) + k, len(tasks))

    # 分片/局部模式下不编码（由调用方在所有分片完成后统一编码）
    if shard and shard[1] > 1:
        return {"frames": len(tasks), "shard": list(shard), "encoded": False}
    if scene_range:
        return {"frames": len(tasks), "scene_range": list(scene_range), "encoded": False,
                "frame_ids": [idxs[0], idxs[-1]] if idxs else []}

    audio = spec.get("audio") or {}
    wav = None
    if audio.get("voice") or audio.get("bgm", True):
        from . import audio as A
        bounds = [a / fps for _, a, b in _TIMELINE][1:]
        ticks = [float(x) for x in audio.get("ticks", [])]
        hits = [float(x) for x in audio.get("hits", [])]

        def _build(path, duration):
            return A.build(duration, path, voice=audio.get("voice"), scene_bounds=bounds,
                           ticks=ticks, hits=hits)

        if time_range:
            # 先按整片混，再裁出区间：这样增益和淡入相位跟整片一致，
            # 不会在区间开头重新淡入一遍。
            full = os.path.join(out_dir, "_full_mix.wav")
            _build(full, total / fps)
            lo, hi = float(time_range[0]), float(time_range[1])
            dur = (idxs[-1] + 1 - idxs[0]) / fps
            start = idxs[0] / fps
            wav = os.path.join(out_dir, "mix.wav")
            subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
                            "-i", full, "-ss", f"{start:.6f}", "-t", f"{dur:.6f}",
                            "-c:a", "pcm_s16le", wav], check=True)
            try:
                os.remove(full)
            except OSError:
                pass
        else:
            wav = os.path.join(out_dir, "mix.wav")
            _build(wav, total / fps)

    encode(spec, out_dir, out_mp4, wav)
    if not keep_frames:
        shutil.rmtree(out_dir, ignore_errors=True)
    info = {"output": out_mp4, "frames": len(tasks),
            "seconds": round(len(tasks) / fps, 3),
            "size_mb": round(os.path.getsize(out_mp4) / 1048576, 2)}
    if time_range:
        info["range"] = [round(idxs[0] / fps, 3), round((idxs[-1] + 1) / fps, 3)]
        info["source_frame_range"] = [idxs[0], idxs[-1]]
    return info


def encode(spec, frames_dir, out_mp4, wav=None):
    """把帧序列（可选音轨）编码成 mp4"""
    fps = int(spec.get("fps", 30))
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
           "-framerate", str(fps), "-i", os.path.join(frames_dir, "%04d.png")]
    if wav:
        cmd += ["-i", wav]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", str(spec.get("crf", 18)),
            "-pix_fmt", "yuv420p"]
    if wav:
        cmd += ["-c:a", "aac", "-b:a", "192k", "-shortest"]
    cmd += ["-movflags", "+faststart", out_mp4]
    subprocess.run(cmd, check=True)
    return out_mp4


# ---------------------------------------------------------------- 单段补丁

def apply_overrides(scene, assignments):
    """把 ["caption.text=新文案", "duration=3.5"] 应用到一段上（不改原 dict）。

    值先尝试按 JSON 解析（数字/布尔/数组/对象都能写），解析不了就当字符串。
    键支持点号下钻，例如 caption.text。
    """
    import copy as _copy
    sc = _copy.deepcopy(scene)
    for item in assignments or []:
        if "=" not in item:
            raise ValueError(f"--set 要写成 key=value，收到：{item}")
        key, raw = item.split("=", 1)
        key = key.strip()
        raw = raw.strip()
        try:
            val = json.loads(raw)
        except Exception:
            val = raw
        parts = key.split(".")
        node = sc
        for k, p in enumerate(parts[:-1]):
            if not isinstance(node, dict):
                raise ValueError(f"--set 的路径穿不过去了：{key}")
            cur = node.get(p)
            if not isinstance(cur, dict):
                # caption 可以写成字符串，这时 --set caption.text=... 要能升成对象
                if isinstance(cur, str) and parts[k + 1] == "text":
                    node[p] = {"text": cur}
                elif cur is None:
                    node[p] = {}
                else:
                    raise ValueError(
                        f"--set 的路径穿不过去了：{key}（{p} 现在是 {type(cur).__name__}，不是对象）")
            node = node[p]
        if not isinstance(node, dict):
            raise ValueError(f"--set 的路径穿不过去了：{key}")
        node[parts[-1]] = val
    return sc


def patch_scene(spec, scene_no, frames_dir, out_mp4, sets=None, wav=None):
    """只重渲第 scene_no 段，跟帧目录里已渲好的其余帧拼成整片。

    前提：frames_dir 里已经有整片所有帧（先用 render --keep-frames 渲一次）。
    好处：改一句文案/一个数字，不用重渲整片。
    """
    scenes = spec.get("scenes") or []
    if not scenes:
        raise ValueError("spec 里 scenes 是空的")
    if not (1 <= scene_no <= len(scenes)):
        raise ValueError(f"--scene 越界：本片有 {len(scenes)} 段，收到 {scene_no}")

    if sets:
        spec = apply_overrides(spec, [])  # 深拷贝整份，避免改到调用方的 spec
        spec["scenes"][scene_no - 1] = apply_overrides(scenes[scene_no - 1], sets)

    total = _prepare(spec)
    fps = int(spec.get("fps", 30))
    sc, a, b = _TIMELINE[scene_no - 1]

    missing = [f for f in range(total)
               if not os.path.exists(os.path.join(frames_dir, f"{f:04d}.png"))]
    if missing:
        raise ValueError(
            f"帧目录里缺 {len(missing)} 帧（第一个 {missing[0]:04d}.png）："
            f"先用 render --keep-frames 渲整片，再打补丁")

    for f in range(a, b):
        _render_one((f, os.path.join(frames_dir, f"{f:04d}.png"), spec))

    audio = spec.get("audio") or {}
    if wav is None and (audio.get("voice") or audio.get("bgm", True)):
        from . import audio as A
        wav = os.path.join(frames_dir, "mix.wav")
        A.build(total / fps, wav, voice=audio.get("voice"),
                scene_bounds=[x / fps for _, x, _ in _TIMELINE][1:],
                ticks=[float(x) for x in audio.get("ticks", [])],
                hits=[float(x) for x in audio.get("hits", [])])

    encode(spec, frames_dir, out_mp4, wav)
    return {"output": out_mp4, "scene": scene_no,
            "scene_frames": [a, b - 1], "rerendered": b - a,
            "total_frames": total, "seconds": round(total / fps, 2),
            "size_mb": round(os.path.getsize(out_mp4) / 1048576, 2)}
