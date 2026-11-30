# -*- coding: utf-8 -*-
"""mgvideo.cli —— 命令行入口：render / check / frames / calib / probe"""
import argparse
import json
import os
import subprocess
import sys

from PIL import Image, ImageDraw

from . import templates


def _ff():
    from .render import ffmpeg_bin
    return ffmpeg_bin()


def cmd_layers(a):
    """输出分层清单（JSON），agent 拿它改内容，不需要看像素"""
    from . import render, lint as L
    spec = render.load_spec(a.spec)
    data = {"size": spec.get("size", [1920, 1080]), "fps": int(spec.get("fps", 30)),
            "scenes": L.layers(spec)}
    data["total_seconds"] = round(sum(s["duration"] for s in data["scenes"]), 3)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(json.dumps({"out": os.path.abspath(a.out),
                          "scenes": len(data["scenes"]),
                          "layers": sum(len(s["layers"]) for s in data["scenes"])},
                         ensure_ascii=False))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_lint(a):
    """渲染前体检：模板/时长/字幕越界/时间窗/转场吃字幕 + 成片空白段/峰值/时长"""
    from . import render, lint as L
    spec = render.load_spec(a.spec)
    probs = L.lint(spec, video=a.video)
    errors = [p for p in probs if p["level"] == "error"]
    warns = [p for p in probs if p["level"] != "error"]
    if a.json:
        print(json.dumps({"ok": not errors, "problems": probs}, ensure_ascii=False, indent=2))
        return 1 if errors else 0
    for p in probs:
        where = f"第{p['scene']:02d}段" if p["scene"] else "全片"
        when = f" @{p['at']:.2f}s" if p["at"] is not None else ""
        tag = "错误" if p["level"] == "error" else "提示"
        print(f"  [{tag}] {p['code']} {where}{when} {p['msg']}")
    if not probs:
        print("体检通过：没发现问题")
    else:
        print(f"\n{len(errors)} 个错误，{len(warns)} 个提示")
    return 1 if errors else 0


def cmd_patch(a):
    """只重渲某一段，与帧目录里已渲好的其余帧拼成整片"""
    from . import render
    spec = render.load_spec(a.spec)
    info = render.patch_scene(spec, a.scene, a.frames_dir, a.out,
                              sets=a.set or [], wav=a.wav)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_still(a):
    """按 spec 导出某一时刻的单帧 png（agent 查画面用）"""
    from . import core as C, render
    spec = render.load_spec(a.spec)
    total = render._prepare(spec)
    fps = int(spec.get("fps", 30))
    frame = int(round(float(a.at) * fps))
    clamped = False
    if frame >= total:
        frame = total - 1
        clamped = True
    img = render.frame_image(frame, spec)
    img.putalpha(Image.new("L", (C.CW, C.CH), 255))
    out_dir = a.out or os.path.dirname(os.path.abspath(a.spec))
    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, f"still-{frame / fps:07.2f}s.png")
    img.convert("RGB").resize((C.W, C.H), Image.LANCZOS).save(dest)
    print(json.dumps({"image": os.path.abspath(dest), "at": round(frame / fps, 3),
                      "frame": frame, "total_frames": total, "clamped": clamped},
                     ensure_ascii=False))
    return 0


def cmd_render(a):
    from . import render
    spec = render.load_spec(a.spec)
    if a.out:
        spec.setdefault("_out", a.out)
    total = render._prepare(spec)

    def prog(k, t):
        print(f"\r  渲染 {k}/{t}", end="", flush=True)

    scene_range = None
    if a.scene_range:
        if ":" not in a.scene_range:
            raise SystemExit("--scene-range 要写成 a:b，例如 3:5（第 3、4 段，右边界不含）")
        lo, hi = [int(x) for x in a.scene_range.split(":")]
        scene_range = (lo, hi)
    time_range = None
    if a.range:
        if ":" not in a.range:
            raise SystemExit("--range 要写成 起:止 秒，例如 12.5:18")
        lo, hi = [float(x) for x in a.range.split(":")]
        time_range = (lo, hi)
    info = render.render(spec, a.out, out_dir=a.frames_dir, workers=a.workers,
                         keep_frames=a.keep_frames, progress=prog,
                         shard=tuple(int(x) for x in a.shard.split("/")) if a.shard else None,
                         scene_range=scene_range, time_range=time_range)
    print()
    print(json.dumps(info, ensure_ascii=False, indent=2))


def cmd_check(a):
    from . import render
    spec = render.load_spec(a.spec)
    tl, total = render.timeline(spec)
    fps = int(spec.get("fps", 30))
    problems = []
    if not tl:
        problems.append("scenes 为空")
    print(f"size      : {spec.get('size', [1920, 1080])} @ {fps}fps")
    print(f"total     : {total} frames = {total / fps:.2f}s")
    print(f"scenes    : {len(tl)}")
    for i, (sc, aa, bb) in enumerate(tl):
        print(f"  {i + 1:02d} {sc.get('template', '?'):9s} {aa / fps:6.2f}-{bb / fps:6.2f}s  "
              f"{(sc.get('duration', 0)):5.2f}s  {sc.get('chapter', '')}")
        tpl_name = sc.get("template")
        if tpl_name not in templates.TEMPLATES:
            problems.append(f"第 {i + 1} 段模板不存在: {tpl_name}")
            print(f"     !! 未知模板: {tpl_name}")
        if tpl_name == "shot":
            d = sc.get("frames_dir")
            if not d:
                problems.append(f"第 {i + 1} 段是 shot 但没给 frames_dir")
                print("     !! shot 段缺少 frames_dir")
            elif not os.path.isdir(d):
                problems.append(f"第 {i + 1} 段的 frames_dir 不存在: {d}")
                print(f"     !! frames_dir 不存在: {d}")
        if float(sc.get("duration", 0)) <= 0:
            problems.append(f"第 {i + 1} 段时长 <= 0")
    if problems:
        print("\n问题：")
        for p in problems:
            print("  -", p)
    if a.json:
        print(json.dumps({"scenes": [{"template": s.get("template"), "start": x / fps, "end": y / fps}
                                     for s, x, y in tl], "total": total,
                          "problems": problems}, ensure_ascii=False, indent=2))
    return 1 if problems else 0


def cmd_encode(a):
    """分片跑完之后统一编码（渲染阶段只出帧）"""
    from . import render, audio as A
    spec = render.load_spec(a.spec)
    tl, total = render.timeline(spec)
    fps = int(spec.get("fps", 30))
    wav = a.wav
    if not wav and (spec.get("audio") or {}).get("voice") or not wav:
        cfg = spec.get("audio") or {}
        if cfg.get("voice") or cfg.get("bgm", True):
            wav = os.path.join(a.frames, "mix.wav")
            A.build(total / fps, wav, voice=cfg.get("voice"),
                    scene_bounds=[aa / fps for _, aa, bb in tl][1:],
                    ticks=[float(x) for x in cfg.get("ticks", [])],
                    hits=[float(x) for x in cfg.get("hits", [])])
    render.encode(spec, a.frames, a.out, wav)
    print(json.dumps({"output": a.out, "frames": total, "wav": wav}, ensure_ascii=False))


def cmd_selftest(a):
    from . import selftest
    ok, results = selftest.run(verbose=True)
    return 0 if ok else 1


def cmd_frames(a):
    """两种模式：
    - frames 视频.mp4 --duration 10 --out dir   ：从视频切逐帧（shot 模板用）
    - frames --spec s.json --at 12.5            ：按 spec 导出该时刻单帧
    """
    if a.spec:
        return cmd_still(a)
    if not a.video or a.duration is None or not a.out:
        raise SystemExit("切帧模式需要：video + --duration + --out（或改用 --spec + --at）")
    os.makedirs(a.out, exist_ok=True)
    cmd = [_ff(), "-hide_banner", "-loglevel", "error", "-y",
           "-ss", str(a.start), "-t", str(a.duration), "-i", a.video,
           "-vf", f"fps={a.fps}", "-q:v", str(a.quality),
           os.path.join(a.out, "%04d.jpg")]
    subprocess.run(cmd, check=True)
    n = len([f for f in os.listdir(a.out) if f.endswith(".jpg")])
    print(json.dumps({"dir": os.path.abspath(a.out), "frames": n, "fps": a.fps}, ensure_ascii=False))


def cmd_calib(a):
    """给视频某一秒出带坐标网格的预览，用来读出截图矩形"""
    out = a.out or os.path.join(os.path.dirname(os.path.abspath(a.video)) or ".", "calib")
    os.makedirs(out, exist_ok=True)
    png = os.path.join(out, f"calib-{int(a.sec)}.png")
    subprocess.run([_ff(), "-hide_banner", "-loglevel", "error", "-y", "-ss", str(a.sec),
                    "-i", a.video, "-frames:v", "1", png], check=True)
    im = Image.open(png).convert("RGB")
    d = ImageDraw.Draw(im)
    W, H = im.size
    for x in range(0, W, 100):
        d.line([(x, 0), (x, H)], fill=(60, 255, 120), width=1)
        d.text((x + 2, 2), str(x), fill=(255, 255, 0))
        d.text((x + 2, H - 14), str(x), fill=(255, 255, 0))
    for y in range(0, H, 100):
        d.line([(0, y), (W, y)], fill=(255, 60, 60), width=1)
        d.text((2, y + 2), str(y), fill=(255, 255, 0))
        d.text((W - 46, y + 2), str(y), fill=(255, 255, 0))
    if a.rect:
        cols = [(255, 60, 60), (60, 255, 120), (80, 180, 255), (255, 220, 0), (255, 120, 220)]
        for i, part in enumerate(a.rect.split(";")):
            try:
                x, y, w, h = [int(v) for v in part.split(",")]
            except ValueError:
                continue
            c = cols[i % len(cols)]
            d.rectangle([x, y, x + w, y + h], outline=c, width=4)
            d.text((x + 6, y + 6), f"{x},{y},{w},{h}", fill=c)
    dest = png.replace(".png", "-grid.png")
    im.save(dest)
    print(json.dumps({"image": dest, "size": [W, H]}, ensure_ascii=False))


def cmd_probe(a):
    """读视频信息。优先用 ffprobe 拿精确时长，退用 ffmpeg 的文本输出。"""
    import shutil
    ff = _ff()
    info = {}
    probe = shutil.which("ffprobe")
    if os.environ.get("MG_FFPROBE"):
        probe = os.environ["MG_FFPROBE"]
    if probe is None:
        cand = os.path.join(os.path.dirname(ff), "ffprobe.exe" if os.name == "nt" else "ffprobe")
        probe = cand if os.path.exists(cand) else None
    if probe:
        r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration",
                            "-show_entries", "stream=codec_type,width,height,r_frame_rate",
                            "-of", "json", a.video], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            data = json.loads(r.stdout)
            info["duration_s"] = round(float(data.get("format", {}).get("duration", 0)), 3)
            streams = data.get("streams", [])
            info["video"] = [s for s in streams if s.get("codec_type") == "video"]
            info["audio"] = [s for s in streams if s.get("codec_type") == "audio"]
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return
    out = subprocess.run([ff, "-hide_banner", "-i", a.video], capture_output=True, text=True, errors="ignore")
    for line in out.stderr.splitlines():
        if "Duration:" in line:
            info["duration"] = line.split("Duration:")[1].split(",")[0].strip()
        if "Video:" in line and "Stream #" in line:
            info["video"] = line.strip()
        if "Audio:" in line and "Stream #" in line:
            info["audio"] = line.strip()
    print(json.dumps(info, ensure_ascii=False, indent=2))


def cmd_templates(a):
    """列出 / 校验模板包（模板 = 文件夹 + manifest.json + render.py）"""
    from . import templates

    if a.action == "validate":
        if not a.path:
            raise SystemExit("validate 需要一个模板包目录")
        try:
            man = templates.validate_pack(a.path)
        except ValueError as e:
            print(f"不合规：{e}")
            return 1
        print(json.dumps({"ok": True, "manifest": man}, ensure_ascii=False, indent=2))
        return 0

    packs = templates.load_packs(paths=a.paths.split(os.pathsep) if a.paths else None, force=True)
    data = {"builtin": list(templates.BUILTIN_NAMES), "packs": packs}
    if a.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"内置模板（{len(templates.BUILTIN_NAMES)}）：{' '.join(templates.BUILTIN_NAMES)}")
    if packs:
        print(f"模板包（{len(packs)}）：")
        for n, m in packs.items():
            print(f"  {n:12s} {m['version']:8s} {m['description']}")
    else:
        print("模板包（0）：把包放在 templates_packs/ 或 examples/packs/，"
              "或用 MG_TEMPLATE_PATH 指定目录")
    return 0


def _needs_torch():
    try:
        import torch  # noqa: F401
        return False
    except ModuleNotFoundError:
        return True


def _delegate_to_torch():
    """转写/配音要 torch，而引擎自带的 venv 没有；自动换到带 torch 的 Python 重跑同一条命令。"""
    from . import asr
    if os.environ.get("MG_ASR_DELEGATED"):
        raise SystemExit("即便换了带 torch 的 Python 仍然失败，检查 torch 与 whisper 权重")
    py = asr.find_torch_python()
    if not py:
        raise SystemExit(
            "这个子命令需要 torch：本机的 torch 在 ComfyUI 的 Python 里。\n"
            "用 --comfy 指定 ComfyUI 目录，或设 MG_ASR_PYTHON 指向带 torch 的 python.exe")
    env = dict(os.environ, MG_ASR_DELEGATED="1",
               PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
               PYTHONIOENCODING="utf-8")
    print(f"[mgvideo] 换用带 torch 的解释器：{py}", file=sys.stderr)
    return subprocess.run([py, "-m", "mgvideo", *sys.argv[1:]], env=env).returncode


def cmd_voice(a):
    """按自然段配音：整段一口气合成，再反推字幕时间。"""
    import json as _json

    from . import voice

    if not os.path.exists(a.ref):
        raise SystemExit(f"参考音色不存在：{a.ref}")
    if not os.path.exists(a.paras):
        raise SystemExit(f"文案不存在：{a.paras}")
    if _needs_torch():
        return _delegate_to_torch()

    paras = _json.load(open(a.paras, encoding="utf-8"))
    for i, p in enumerate(paras):
        if "text" not in p or "start" not in p:
            raise SystemExit(f"第 {i + 1} 段缺 start 或 text")
    total = float(a.total)
    work = a.workdir or (os.path.splitext(a.out)[0] + "-parts")
    track, cues, report = voice.build_voice(paras, a.ref, total, work,
                                            max_tempo=a.max_tempo, cfg_scale=a.cfg_scale)
    voice.save_wav(a.out, track, voice.SR_OUT)
    cues_path = a.cues or (os.path.splitext(a.out)[0] + "-cues.json")
    with open(cues_path, "w", encoding="utf-8") as f:
        _json.dump(cues, f, ensure_ascii=False, indent=2)

    info = {"voice": os.path.abspath(a.out), "cues_file": os.path.abspath(cues_path),
            "cues": len(cues), "paragraphs": report}
    if a.spec:
        from . import render
        spec = render.load_spec(a.spec)
        new, stats = voice.apply_cues(spec, cues)
        info.update(stats)
        if a.write:
            with open(a.spec, "w", encoding="utf-8") as f:
                _json.dump(new, f, ensure_ascii=False, indent=2)
            info["spec_written"] = os.path.abspath(a.spec)
    print(_json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_captions(a):
    """本地转写 → WebVTT 字幕；可选写回 spec 的 scenes[].caption"""
    import json as _json

    from . import asr, render

    if not os.path.exists(a.voice):
        raise SystemExit(f"人声音轨不存在：{a.voice}")
    if a.write and not a.spec:
        raise SystemExit("--write 要配合 --spec 一起用")
    try:
        segs = asr.transcribe(a.voice, model=a.model, language=a.language,
                              chunk_length_s=a.chunk, comfy=a.comfy)
    except ModuleNotFoundError as e:
        if "torch" not in str(e):
            raise
        # 转写要 torch，而 torch 通常在 ComfyUI 那套 Python 里。
        # 自动用那个解释器重跑一次同样的命令，用户不用自己切环境。
        if os.environ.get("MG_ASR_DELEGATED"):
            raise SystemExit("即便换了带 torch 的 Python 仍然失败，检查 whisper 权重是否完整")
        py = asr.find_torch_python(comfy=a.comfy)
        if not py:
            raise SystemExit(
                "转写需要 torch：本机的 torch 在 ComfyUI 的 Python 里。\n"
                "用 --comfy 指定 ComfyUI 目录，或设 MG_ASR_PYTHON 指向带 torch 的 python.exe")
        env = dict(os.environ, MG_ASR_DELEGATED="1",
                   PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   PYTHONIOENCODING="utf-8")
        print(f"[mgvideo] 用带 torch 的解释器转写：{py}", file=sys.stderr)
        r = subprocess.run([py, "-m", "mgvideo", *sys.argv[1:]], env=env)
        return r.returncode
    cues = asr.split_cues(segs, max_chars=a.max_chars)
    if not cues:
        raise SystemExit("没转出任何句子：检查音轨是不是静音、或换 --language")

    vtt = asr.to_vtt(cues)
    out = a.out or os.path.splitext(a.voice)[0] + ".vtt"
    with open(out, "w", encoding="utf-8") as f:
        f.write(vtt)

    info = {"vtt": os.path.abspath(out), "cues": len(cues),
            "seconds": round(cues[-1]["to"], 2), "model": a.model}
    if a.spec:
        spec = render.load_spec(a.spec)
        new, stats = asr.apply_to_spec(spec, cues, keep_text=not a.overwrite_text)
        info.update(stats)
        if a.write:
            with open(a.spec, "w", encoding="utf-8") as f:
                _json.dump(new, f, ensure_ascii=False, indent=2)
            info["spec_written"] = os.path.abspath(a.spec)
    print(_json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_mcp(a):
    """stdio MCP 服务器：把 mgvideo 的能力暴露给任何支持 MCP 的 agent"""
    from . import mcp
    if a.selftest:
        return mcp.selftest()
    return mcp.serve()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="mgvideo", description="MG 动画渲染器：一份 JSON 清单一部片")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("render", help="按 spec 渲染成片")
    r.add_argument("spec")
    r.add_argument("-o", "--out", required=True)
    r.add_argument("--workers", type=int, default=0)
    r.add_argument("--frames-dir", default=None)
    r.add_argument("--keep-frames", action="store_true")
    r.add_argument("--shard", default="", help="只渲染第 i/n 份，例如 0/4；分片跑完再统一 encode")
    r.add_argument("--scene-range", default="", help="只渲染第 a:b 段（1 基，右边界不含，如 3:5）；不开编码")
    r.add_argument("--range", default="", help="只渲染 起:止 秒（如 12.5:18），产出独立短片，音轨同步裁剪")
    r.set_defaults(fn=cmd_render)

    c = sub.add_parser("check", help="校验 spec 并打印时间表")
    c.add_argument("spec")
    c.add_argument("--json", action="store_true")
    c.set_defaults(fn=cmd_check)

    f = sub.add_parser("frames", help="切视频逐帧（shot 用）；给 --spec + --at 则导出该时刻单帧")
    f.add_argument("video", nargs="?", default=None)
    f.add_argument("--spec", default=None, help="按 spec 出单帧时用")
    f.add_argument("--at", type=float, default=None, help="时刻（秒），配合 --spec")
    f.add_argument("--start", type=float, default=0.0)
    f.add_argument("--duration", type=float, default=None)
    f.add_argument("--fps", type=int, default=30)
    f.add_argument("--out", default=None)
    f.add_argument("--quality", type=int, default=2)
    f.set_defaults(fn=cmd_frames)

    ly = sub.add_parser("layers", help="输出分层清单 JSON（agent 改内容用，不渲染）")
    ly.add_argument("spec")
    ly.add_argument("--out", default=None, help="写到文件；不给就打到 stdout")
    ly.set_defaults(fn=cmd_layers)

    ln = sub.add_parser("lint", help="渲染前体检：字幕越界/时间窗/转场吃字 + 成片空白段/峰值/时长")
    ln.add_argument("spec")
    ln.add_argument("--video", default=None, help="给了就顺带体检成片")
    ln.add_argument("--json", action="store_true")
    ln.set_defaults(fn=cmd_lint)

    pt = sub.add_parser("patch", help="只重渲第 N 段并拼回整片（需要已有帧目录）")
    pt.add_argument("spec")
    pt.add_argument("--scene", type=int, required=True, help="第几段（1 基）")
    pt.add_argument("--frames-dir", required=True, help="整片帧目录（先 render --keep-frames）")
    pt.add_argument("-o", "--out", required=True)
    pt.add_argument("--set", action="append", default=[], help="覆盖字段，如 caption.text=新文案 或 duration=3.5")
    pt.add_argument("--wav", default=None, help="现成音轨；不给就重合成")
    pt.set_defaults(fn=cmd_patch)

    cp = sub.add_parser("captions", help="本地转写人声 → WebVTT 字幕；可写回 spec 的 caption")
    cp.add_argument("--voice", required=True, help="人声音轨（16-bit PCM wav）")
    cp.add_argument("--out", default=None, help="vtt 输出路径；默认与音轨同名")
    cp.add_argument("--spec", default=None, help="要写回字幕的 spec")
    cp.add_argument("--write", action="store_true", help="把结果写回 --spec 指定的文件")
    cp.add_argument("--overwrite-text", action="store_true", help="连同文案一起覆盖（默认只补时间）")
    cp.add_argument("--model", default="whisper-large-v3-turbo")
    cp.add_argument("--language", default="zh")
    cp.add_argument("--max-chars", type=int, default=24, help="单条字幕最长字数（超出会按标点拆）")
    cp.add_argument("--chunk", type=int, default=30, help="whisper 分段秒数")
    cp.add_argument("--comfy", default=None, help="ComfyUI 目录（找 whisper 节点用）")
    cp.set_defaults(fn=cmd_captions)

    vo = sub.add_parser("voice", help="按自然段配音：整段一口气合成，再用转写反推字幕时间")
    vo.add_argument("--ref", required=True, help="参考音色（mp3/wav），clone 用")
    vo.add_argument("--paras", required=True, help="JSON：[{start, text}]，一段一口气")
    vo.add_argument("--total", type=float, required=True, help="成片总时长（秒）")
    vo.add_argument("--out", required=True, help="输出人声 wav")
    vo.add_argument("--cues", default=None, help="字幕 JSON 输出路径；默认与 --out 同名")
    vo.add_argument("--workdir", default=None, help="中间文件目录")
    vo.add_argument("--max-tempo", type=float, default=1.08, help="超预算时允许的最大加速")
    vo.add_argument("--cfg-scale", type=float, default=1.0, help="1.0 = 照参考音色克隆")
    vo.add_argument("--spec", default=None, help="可选：把字幕写回这个 spec 的 caption")
    vo.add_argument("--write", action="store_true", help="配合 --spec 写回文件")
    vo.set_defaults(fn=cmd_voice)

    mc = sub.add_parser("mcp", help="stdio MCP 服务器（给 Claude Code / Cursor 等客户端用）")
    mc.add_argument("--selftest", action="store_true", help="不开交互，跑一遍协议往返自检")
    mc.set_defaults(fn=cmd_mcp)

    tp = sub.add_parser("templates", help="列出 / 校验模板包（文件夹 + manifest.json + render.py）")
    tp.add_argument("action", nargs="?", default="list", choices=["list", "validate"],
                    help="list 列出内置与已加载的包；validate 校验一个包目录")
    tp.add_argument("path", nargs="?", default=None, help="validate 用：模板包目录")
    tp.add_argument("--paths", default=None, help="额外扫描目录（多个用系统路径分隔符）")
    tp.add_argument("--json", action="store_true")
    tp.set_defaults(fn=cmd_templates)

    k = sub.add_parser("calib", help="截图坐标标定图")
    k.add_argument("video")
    k.add_argument("sec", type=float)
    k.add_argument("--rect", default="", help="x,y,w,h 可多组，用 ; 分隔")
    k.add_argument("--out", default=None)
    k.set_defaults(fn=cmd_calib)

    p = sub.add_parser("probe", help="读视频基本信息")
    p.add_argument("video")
    p.set_defaults(fn=cmd_probe)

    st = sub.add_parser("selftest", help="跑回归自测（seg 归一化、缓存、漏边、音轨等）")
    st.set_defaults(fn=cmd_selftest)

    en = sub.add_parser("encode", help="把已渲染的帧序列编码成 mp4（分片流程用）")
    en.add_argument("spec")
    en.add_argument("--frames", required=True, help="帧目录")
    en.add_argument("-o", "--out", required=True)
    en.add_argument("--wav", default=None, help="现成音轨；不给就按 spec 现场合成")
    en.set_defaults(fn=cmd_encode)

    a = ap.parse_args(argv)
    return a.fn(a) or 0


if __name__ == "__main__":
    sys.exit(main())
