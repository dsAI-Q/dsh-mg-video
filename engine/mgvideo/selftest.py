# -*- coding: utf-8 -*-
"""
mgvideo.selftest —— 回归自测

把审计中发现过的每个真实缺陷都固化成一条断言，防止以后再犯。
跑法：  python -m mgvideo selftest
退出码 0 = 全过；1 = 有失败。

注意：这一组断言刻意都很小、很快（不到 2 秒），目的是「每次改完都能跑」，
而不是覆盖渲染质量。
"""
import copy
import json
import os
import shutil
import subprocess
import tempfile
import wave

import numpy as np
from PIL import Image

from . import asr, audio, core as C, fx, lint, mcp, render, templates, voice


def _tmpdir():
    """不用 tempfile.mkdtemp：受限环境下它建的目录子进程写不进去
    （PermissionError），所以按 MG_TMP 手动建一个普通目录。"""
    base = os.environ.get("MG_TMP") or tempfile.gettempdir()
    for i in range(100):
        d = os.path.join(base, f"mgvideo-selftest-{os.getpid()}-{i}")
        if not os.path.exists(d):
            os.makedirs(d, exist_ok=True)
            return d
    raise RuntimeError("建不出临时目录")


def _wav(path, seconds=0.5, channels=1, sr=48000):
    n = int(sr * seconds)
    t = np.linspace(0, 1, n)
    sig = (np.sin(2 * np.pi * 220 * t) * 8000).astype(np.int16)
    data = np.stack([sig] * channels, axis=1).tobytes()
    with wave.open(path, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(data)


def run(verbose=True):
    tmp = _tmpdir()
    out = []

    def case(name, fn):
        try:
            msg = fn()
            out.append((name, True, msg or ""))
        except AssertionError as e:
            out.append((name, False, str(e) or "断言失败"))
        except Exception as e:
            out.append((name, False, f"{type(e).__name__}: {e}"))

    # 1. seg() 归一化：段内进度必须按区间长度归一
    def c_seg():
        # 旧 bug：max(b-a, 1) 会让 seg(0.5,0.4,0.6) 变成 0.1，动效整体慢 5 倍
        assert abs(C.seg(0.5, 0.4, 0.6) - 0.5) < 1e-9, f"seg 中点应为 0.5，实际 {C.seg(0.5, 0.4, 0.6)}"
        assert C.seg(0.4, 0.4, 0.6) == 0.0
        assert C.seg(0.7, 0.4, 0.6) == 1.0
        # 区间在 0.6 就走满，不能拖到段末
        assert C.seg(0.6, 0.4, 0.6) == 1.0
        assert C.seg(1.0, 1.0, 1.0) in (0.0, 1.0), "零长度区间不该抛错"
        return f"seg(0.5,0.4,0.6)={C.seg(0.5, 0.4, 0.6):.2f}"

    # 2. 缓动函数值域
    def c_ease():
        for f in (C.eo, C.eio, C.clamp):
            for x in (-0.5, 0, 0.5, 1, 1.5):
                v = f(x)
                assert -0.001 <= v <= 1.001, f"{f.__name__}({x})={v} 越界"
        assert abs(C.eo(1) - 1) < 1e-9 and abs(C.eio(0)) < 1e-9
        return "eo/eio/clamp 值域都在 [0,1]"

    # 3. configure 之后缓存必须跟着换（曾经漏清 _SQUARES）
    def c_size_cache():
        C.configure(1920, 1080)
        s1 = C.squares(5).size
        assert s1 == (2400, 1350), f"16:9 方块层尺寸不对：{s1}"
        C.configure(1080, 1920)
        s2 = C.squares(5).size
        assert s2 == (1350, 2400), f"9:16 的方块层尺寸应随画布变，实际 {s2}"
        C.configure(1920, 1080)
        return f"16:9 {s1} → 9:16 {s2}"

    # 4. 墨迹转场跨画布尺寸（曾经 paste 尺寸不匹配直接崩）
    def c_ink_resize():
        C.configure(1280, 720)
        a = Image.new("RGBA", (C.CW, C.CH), (10, 10, 20, 255))
        b = Image.new("RGBA", (C.CW, C.CH), (200, 200, 200, 255))
        fx.xf_ink(a, b, 0.5)
        C.configure(720, 1280)
        a = Image.new("RGBA", (C.CW, C.CH), (10, 10, 20, 255))
        b = Image.new("RGBA", (C.CW, C.CH), (200, 200, 200, 255))
        out = fx.xf_ink(a, b, 0.5)
        assert out.size == (C.CW, C.CH)
        C.configure(1920, 1080)
        return "换尺寸后墨迹转场正常"

    # 5. 镜头震动不能漏透明边（漏了合成后就是黑边）
    def c_shake_edges():
        C.configure(640, 360, 1.0)
        base = Image.new("RGBA", (C.CW, C.CH), (40, 30, 60, 255))
        out = fx.shake(base, 7, amp=14, seed=7)
        for xy in ((0, 0), (C.CW - 1, 0), (0, C.CH - 1), (C.CW - 1, C.CH - 1)):
            assert out.getpixel(xy)[3] == 255, f"{xy} 的 alpha={out.getpixel(xy)[3]}，漏边"
        C.configure(1920, 1080)
        return "四角 alpha=255"

    # 6. 极短音轨不能因为淡入长度越界而崩
    def c_short_audio():
        p = os.path.join(tmp, "short.wav")
        audio.build(0.1, p)
        assert os.path.getsize(p) > 1000
        return "0.1s 音轨可生成"

    # 7. 单声道人声也能混（曾经广播形状不对）
    def c_mono_voice():
        v = os.path.join(tmp, "mono.wav")
        _wav(v, 0.4, channels=1)
        p = os.path.join(tmp, "mix.wav")
        r = audio.build(0.4, p, voice=v)
        assert -25 < r["rms_db"] < -12, f"响度异常 {r['rms_db']}"
        return f"mono 混音 rms={r['rms_db']}dB"

    # 8. 人声文件不存在要给清楚的报错
    def c_missing_voice():
        try:
            audio.build(0.3, os.path.join(tmp, "x.wav"), voice=os.path.join(tmp, "nope.wav"))
        except FileNotFoundError as e:
            assert "不存在" in str(e), f"报错信息不够明确：{e}"
            return "报错点名了人声音轨"
        raise AssertionError("缺失人声没有抛错")

    # 9. shot 模板不能就地改 spec（曾经往 marks 里塞 _src）
    def c_shot_no_mutation():
        d = os.path.join(tmp, "src")
        os.makedirs(d, exist_ok=True)
        Image.new("RGB", (320, 180), (90, 90, 120)).save(os.path.join(d, "0001.jpg"))
        spec = {
            "size": [640, 360], "fps": 10, "background": "none", "transition": "none",
            "scenes": [{
                "template": "shot", "duration": 1.0, "frames_dir": d,
                "crop": [0, 0, 320, 180],
                "marks": [{"type": "magnifier", "rect": [40, 40, 60, 30], "from": 0, "to": 1}],
            }],
        }
        before = json.dumps(spec, sort_keys=True, default=str)
        render._prepare(spec)
        render.frame_image(0, spec)
        after = json.dumps(spec, sort_keys=True, default=str)
        assert before == after, "渲染过程修改了 spec"
        return "spec 未被修改"

    # 10. 空 scenes 要给明确错误，不是 IndexError
    def c_empty():
        try:
            render._prepare({"scenes": []})
        except ValueError as e:
            assert "scenes" in str(e)
            return "空 scenes 报 ValueError"
        raise AssertionError("空 scenes 没报错")

    # 11. 一帧都不能漏：worker 在全新进程状态下也要能出帧
    def c_worker_cold():
        C.configure(1920, 1080)
        render._TIMELINE = None
        spec = {"size": [640, 360], "fps": 10, "background": "none", "transition": "none",
                "scenes": [{"template": "title", "duration": 0.3, "title": "冷启动"}]}
        p = os.path.join(tmp, "0000.png")
        render._render_one((0, p, spec))
        assert os.path.exists(p) and os.path.getsize(p) > 1000
        render._TIMELINE = None
        return "无 _prepare 直接出帧成功"

    # 12. lint：字幕超安全区必须被抓出来（用字体量宽度，不是测被裁后的图）
    def c_lint_overflow():
        spec = {"size": [1920, 1080], "fps": 30, "background": "none", "transition": "none",
                "scenes": [{"template": "title", "duration": 2,
                            "caption": "这句话故意写得很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长"}]}
        codes = [p["code"] for p in lint.check_spec(spec)]
        assert "S022" in codes, f"没报字幕越界，实际 {codes}"
        # 正常长度不能误报
        ok = {"size": [1920, 1080], "fps": 30, "background": "none", "transition": "none",
              "scenes": [{"template": "title", "duration": 2, "caption": "一句话"}]}
        assert "S022" not in [p["code"] for p in lint.check_spec(ok)], "短字幕被误判越界"
        return "超宽字幕被拦，短字幕不误报"

    # 13. lint：字幕时间窗越界
    def c_lint_window():
        spec = {"size": [1280, 720], "fps": 30, "background": "none", "transition": "none",
                "scenes": [{"template": "title", "duration": 2,
                            "caption": {"text": "窗", "from": 0.2, "to": 1.6}}]}
        codes = [p["code"] for p in lint.check_spec(spec)]
        assert "S020" in codes, f"没报时间窗越界，实际 {codes}"
        return "to=1.6 被拦"

    # 14. lint：时长不是整帧倍数时会多/少 1 帧，必须提示
    def c_lint_frame_align():
        spec = {"size": [640, 360], "fps": 30, "background": "none", "transition": "none",
                "scenes": [{"template": "title", "duration": 1.01},
                           {"template": "title", "duration": 1.01}]}
        probs = lint.check_spec(spec)
        assert any(p["code"] == "S040" for p in probs), \
            f"没报帧不对齐，实际 {[p['code'] for p in probs]}"
        return "1.01s 的段落被点出差 1 帧"

    # 15. lint：成片里空白超过 0.5s 要报（这是 agent 交付最常见的问题）
    def c_lint_blank():
        from .render import ffmpeg_bin
        blank = os.path.join(tmp, "blank.mp4")
        r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
                            "-f", "lavfi", "-i", "color=c=0x101018:s=160x90:d=1.2:r=10",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", blank],
                           capture_output=True)
        assert r.returncode == 0, "ffmpeg 造不出空白视频"
        spec = {"size": [160, 90], "fps": 10, "audio": {"bgm": False},
                "scenes": [{"template": "title", "duration": 1.2}]}
        probs = lint.check_video(spec, blank)
        codes = [p["code"] for p in probs]
        assert "V030" in codes, f"空白段没被报出来，实际 {codes}"
        return "1.2s 纯色画面被判为空段"

    # 16. layers：每个场景都要有背景/内容层，时间窗从 0 起、连续
    def c_layers():
        spec = {"size": [1280, 720], "fps": 30, "background": "bokeh",
                "scenes": [{"template": "title", "duration": 2, "caption": "一"},
                           {"template": "number", "duration": 3, "value": "42"}]}
        data = lint.layers(spec)
        assert len(data) == 2, f"段数不对：{len(data)}"
        assert data[0]["start"] == 0.0 and data[0]["end"] == 2.0
        assert data[1]["start"] == 2.0 and data[1]["end"] == 5.0, "第二段起点没接上"
        kinds = [l["kind"] for l in data[0]["layers"]]
        assert "background" in kinds and "content" in kinds and "caption" in kinds, kinds
        zs = [l["z"] for l in data[0]["layers"]]
        assert zs == sorted(zs), f"z 序不是递增：{zs}"
        for l in data[0]["layers"]:
            assert l["from"] <= l["to"], f"层时间窗反了：{l}"
        return f"2 段 / 首段 {len(data[0]['layers'])} 层 / z 递增"

    # 17. patch：只重渲指定段，其余帧不动，成片时长不变
    def c_patch():
        spec = {"size": [320, 180], "fps": 10, "background": "none", "transition": "none",
                "audio": {"bgm": False},
                "scenes": [{"template": "title", "duration": 0.4, "caption": "旧"},
                           {"template": "title", "duration": 0.4}]}
        fdir = os.path.join(tmp, "patch-frames")
        out1 = os.path.join(tmp, "patch-a.mp4")
        render.render(spec, out1, out_dir=fdir, workers=1, keep_frames=True)
        n_before = len([f for f in os.listdir(fdir) if f.endswith(".png")])
        out2 = os.path.join(tmp, "patch-b.mp4")
        info = render.patch_scene(spec, 1, fdir, out2, sets=["caption.text=新文案"])
        n_after = len([f for f in os.listdir(fdir) if f.endswith(".png")])
        assert n_before == n_after == 8, f"帧数变了：{n_before} -> {n_after}"
        assert info["rerendered"] == 4, f"只该重渲 4 帧，实际 {info['rerendered']}"
        assert abs(info["seconds"] - 0.8) < 0.01, f"时长变了：{info['seconds']}"
        assert os.path.getsize(out2) > 1000
        return f"重渲 {info['rerendered']} 帧 / 总 {n_after} 帧 / {info['seconds']}s"

    # 18. scene-range：只写该段的帧，别的帧一个都不碰
    def c_scene_range():
        spec = {"size": [320, 180], "fps": 10, "background": "none", "transition": "none",
                "audio": {"bgm": False},
                "scenes": [{"template": "title", "duration": 0.4},
                           {"template": "title", "duration": 0.4}]}
        d = os.path.join(tmp, "range-frames")
        info = render.render(spec, os.path.join(tmp, "range.mp4"), out_dir=d,
                             workers=1, keep_frames=True, scene_range=(2, 3))
        names = sorted(f for f in os.listdir(d) if f.endswith(".png"))
        assert names == ["0004.png", "0005.png", "0006.png", "0007.png"], names
        assert info["encoded"] is False, "局部渲染不该编码"
        return f"只写 {names[0]}..{names[-1]}"

    # 19. spec 带 BOM 也要能读（Windows 上 PowerShell 写文件默认带 BOM）
    def c_bom():
        p = os.path.join(tmp, "bom.json")
        with open(p, "wb") as f:
            f.write(b"\xef\xbb\xbf" + json.dumps(
                {"size": [320, 180], "fps": 10,
                 "scenes": [{"template": "title", "duration": 0.2}]}).encode("utf-8"))
        spec = render.load_spec(p)
        assert spec["scenes"][0]["template"] == "title"
        return "带 BOM 的 spec 能读"

    # 20. 设计单位必须随画布高度等比（否则非 1080p 尺寸上版式会互相压）
    def c_design_scale():
        C.configure(1920, 1080, 1.25)
        assert abs(C.S - C.SS) < 1e-9, f"1080p 上设计倍率必须等于超采样倍率，实际 {C.S} vs {C.SS}"
        C.configure(1280, 720, 1.25)
        assert abs(C.S / C.SS - 720 / 1080) < 1e-9, f"720p 的设计倍率没按高度缩：{C.S / C.SS:.4f}"
        assert (C.CW, C.CH) == (1600, 900), f"画布尺寸不该跟着设计倍率变：{(C.CW, C.CH)}"
        C.configure(2560, 1440, 1.25)
        assert abs(C.S / C.SS - 1440 / 1080) < 1e-9, f"1440p 的设计倍率没按高度缩：{C.S / C.SS:.4f}"
        C.configure(1920, 1080, 1.25)
        return "1080p S=SS，720p/1440p 按高度等比"

    # 21. --range 按秒区间：帧数、时长、音轨都要对得上
    def c_range_render():
        spec = {"size": [320, 180], "fps": 10, "background": "none", "transition": "none",
                "audio": {"bgm": True},
                "scenes": [{"template": "title", "duration": 1.0},
                           {"template": "title", "duration": 1.0}]}
        out = os.path.join(tmp, "range.mp4")
        info = render.render(spec, out, out_dir=os.path.join(tmp, "range-frames"),
                             workers=1, keep_frames=True, time_range=(0.5, 1.5))
        assert info["frames"] == 10, f"1.0s × 10fps 应为 10 帧，实际 {info['frames']}"
        assert abs(info["seconds"] - 1.0) < 1e-6, f"时长不对：{info['seconds']}"
        assert info["source_frame_range"] == [5, 14], info["source_frame_range"]
        # 音轨非静音
        from .render import ffmpeg_bin
        r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", out, "-af", "volumedetect",
                            "-f", "null", os.devnull], capture_output=True)
        txt = (r.stderr or b"").decode("utf-8", "ignore")
        assert "max_volume" in txt and "-91" not in txt.split("max_volume")[1][:40], "区间片没有声音"
        return f"{info['frames']} 帧 / {info['seconds']}s / 有音轨"

    # 22. --range 写错要立刻报错，别渲出一段怪东西
    def c_range_bad():
        spec = {"size": [320, 180], "fps": 10, "audio": {"bgm": False},
                "scenes": [{"template": "title", "duration": 1.0}]}
        for bad in ((1.0, 1.0), (2.0, 1.5)):
            try:
                render.render(spec, os.path.join(tmp, "x.mp4"),
                              out_dir=os.path.join(tmp, "x"), workers=1, time_range=bad)
            except ValueError:
                continue
            raise AssertionError(f"range={bad} 没报错")
        try:
            render.render(spec, os.path.join(tmp, "x.mp4"), out_dir=os.path.join(tmp, "x"),
                          workers=1, time_range=(0.0, 0.5), scene_range=(1, 2))
        except ValueError as e:
            assert "range" in str(e) or "shard" in str(e)
            return "反区间与混用都被拦"
        raise AssertionError("range 与 scene-range 混用没报错")

    # 23. WebVTT 格式：头、时间轴、cue 编号
    def c_vtt():
        cues = [{"from": 0.0, "to": 1.25, "text": "第一句"},
                {"from": 2.5, "to": 4.0, "text": "第二句"}]
        vtt = asr.to_vtt(cues)
        assert vtt.startswith("WEBVTT\n"), vtt[:20]
        assert "00:00:00.000 --> 00:00:01.250" in vtt, vtt
        assert "00:00:02.500 --> 00:00:04.000" in vtt, vtt
        assert vtt.count("-->") == 2
        return "2 条 cue，时间轴格式正确"

    # 24. 断句：长句按标点拆开且时间连续
    def c_split():
        segs = [{"start": 0.0, "end": 6.0,
                 "text": "这是第一句话，比较长一点。这是第二句话，也不短。这是第三句。"}]
        cues = asr.split_cues(segs, max_chars=10)
        assert len(cues) >= 3, f"没拆开：{cues}"
        assert abs(cues[0]["from"]) < 1e-6
        assert abs(cues[-1]["to"] - 6.0) < 1e-3, f"末条该到 6.0s，实际 {cues[-1]['to']}"
        for i in range(len(cues) - 1):
            assert abs(cues[i]["to"] - cues[i + 1]["from"]) < 1e-3, "时间不连续"
        for c in cues:
            assert c["to"] > c["from"], f"时间窗为空：{c}"
        return f"{len(cues)} 条，首尾对齐 6.0s"

    # 25. 字幕写回 spec：保留原文案，只补时间，且落在 [0,1]
    def c_caption_apply():
        spec = {"size": [320, 180], "fps": 10,
                "scenes": [{"template": "title", "duration": 2.0, "caption": "原文"},
                           {"template": "title", "duration": 2.0}]}
        cues = [{"from": 0.2, "to": 1.6, "text": "识别出来的字"},
                {"from": 2.5, "to": 3.4, "text": "第二段"}]
        new, stats = asr.apply_to_spec(spec, cues, keep_text=True)
        assert new["scenes"][0]["caption"]["text"] == "原文", "把原文案覆盖了"
        cap = new["scenes"][0]["caption"]
        assert 0 <= cap["from"] < cap["to"] <= 1, cap
        assert new["scenes"][1]["caption"]["text"] == "第二段"
        assert stats["scenes_with_caption"] == 2
        return f"两段都补上时间，原文案保留"

    # 26. MCP 协议：initialize / tools.list / tools.call 往返
    def c_mcp():
        r = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert r["result"]["serverInfo"]["name"] == "mgvideo"
        r = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in r["result"]["tools"]]
        assert len(names) >= 7, names
        for t in r["result"]["tools"]:
            assert t.get("inputSchema"), f"{t['name']} 缺 inputSchema"
        p = os.path.join(tmp, "mcp.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"size": [320, 180], "fps": 10,
                       "scenes": [{"template": "title", "duration": 1}]}, f)
        r = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "mg_check", "arguments": {"specPath": p}}})
        assert "scenes" in r["result"]["content"][0]["text"]
        return f"{len(names)} 个工具，call 有返回"

    # 27. MCP 的 stdio 传输：一行进一行出，通知不回包
    def c_mcp_stdio():
        import io
        inp = io.StringIO(
            '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
            '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            '{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
        out = io.StringIO()
        mcp.serve(stdin=inp, stdout=out)
        lines = [l for l in out.getvalue().splitlines() if l.strip()]
        assert len(lines) == 2, f"通知不该回包，实际回了 {len(lines)} 条：{lines}"
        first = json.loads(lines[0])
        assert first["id"] == 1 and first["result"]["serverInfo"]["version"]
        return "2 条响应，通知不回包"

    # 28. 模板包：合格的能加载并出帧
    def c_pack_load():
        pack = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "examples", "packs", "wave")
        if not os.path.isdir(pack):
            raise AssertionError(f"示例模板包不在：{pack}")
        man = templates.validate_pack(pack)
        assert man["name"] == "wave", man
        templates.load_packs(force=True)
        assert "wave" in templates.TEMPLATES, f"没注册：{list(templates.TEMPLATES)[-3:]}"
        spec = {"size": [320, 180], "fps": 10, "background": "none", "transition": "none",
                "scenes": [{"template": "wave", "duration": 0.3, "text": "波浪"}]}
        render._prepare(spec)
        img = render.frame_image(0, spec)
        assert img.size == (C.CW, C.CH)
        return "wave 包已注册并出帧"

    # 29. 模板包：坏 manifest 要被点名拒绝
    def c_pack_bad():
        d = os.path.join(tmp, "badpack")
        os.makedirs(d, exist_ok=True)
        cases = [
            ({"version": "1.0.0", "description": "缺 name"}, "name"),
            ({"name": "BadName", "version": "1.0.0", "description": "名字不合法"}, "name"),
            ({"name": "badpack", "version": "1", "description": "版本不合法"}, "version"),
            ({"name": "badpack", "version": "1.0.0", "description": "x"}, "description"),
        ]
        for man, field in cases:
            with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(man, f, ensure_ascii=False)
            try:
                templates.validate_pack(d)
            except ValueError as e:
                assert field in str(e), f"报错没点名字段 {field}：{e}"
                continue
            raise AssertionError(f"坏 manifest 没被拒：{man}")
        # 缺 render.py
        with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "badpack", "version": "1.0.0",
                       "description": "完整但没有 render.py"}, f, ensure_ascii=False)
        try:
            templates.validate_pack(d)
        except ValueError as e:
            assert "render.py" in str(e)
            return "缺字段/坏名字/坏版本/缺 render.py 都被点名"
        raise AssertionError("缺 render.py 没被拒")

    # 30. 配音字幕：切句规则（冒号不能切出半句）
    def c_split_colon():
        short = "先说三个数字：竖版 3:4，零点六百万像素，本地单卡。"
        assert voice.split_sentences(short) == [short], f"短冒号不该切：{voice.split_sentences(short)}"
        two = "一个工作流，单人和双人都能接：双人同框时，裁剪倍数拉到六。"
        parts = voice.split_sentences(two)
        assert len(parts) == 2, f"长冒号应该切成两句：{parts}"
        assert parts[0].endswith("：") and "双人同框" in parts[1]
        return "短冒号不切、长冒号切"

    # 31. 配音字幕：时间映射必须覆盖每一句、且单调不回退
    def c_align_cues():
        text = "第一句话在这里。第二句话稍微长一点点。第三句收尾。"
        chunks = [{"start": 0.0, "end": 1.2, "text": "第一句话在这里。"},
                  {"start": 1.4, "end": 3.1, "text": "第二句话稍微长一点点。"},
                  {"start": 3.3, "end": 4.0, "text": "第三句收尾。"}]
        cues = voice.align_cues(0.0, 4.0, text, chunks)
        assert len(cues) == 3, f"应覆盖 3 句，实际 {len(cues)}：{cues}"
        assert abs(cues[0]["from"]) < 1e-6, cues[0]
        assert abs(cues[-1]["to"] - 4.0) < 1e-3 or cues[-1]["to"] <= 4.0
        for i in range(len(cues) - 1):
            assert cues[i]["to"] <= cues[i + 1]["from"] + 1e-6, f"时间回退了：{cues}"
        for c in cues:
            assert c["to"] > c["from"]
        return f"{len(cues)} 句全覆盖，首尾对齐"

    # 32. 配音字幕：写回 spec 的 caption 要落在 [0,1]
    def c_apply_cues():
        spec = {"size": [320, 180], "fps": 10,
                "scenes": [{"template": "title", "duration": 2.0},
                           {"template": "title", "duration": 2.0}]}
        cues = [{"from": 0.2, "to": 1.6, "text": "第一段"}, {"from": 2.4, "to": 3.5, "text": "第二段"}]
        new, stats = voice.apply_cues(spec, cues)
        assert stats["scenes_with_caption"] == 2, stats
        for sc in new["scenes"]:
            cap = sc["caption"]
            assert 0 <= cap["from"] < cap["to"] <= 1, cap
        return "两段都写上了，时间在 [0,1]"

    for nm, fn in [
        ("seg 归一化", c_seg),
        ("缓动值域", c_ease),
        ("换画布后缓存跟随", c_size_cache),
        ("墨迹转场跨尺寸", c_ink_resize),
        ("镜头震动不漏边", c_shake_edges),
        ("极短音轨", c_short_audio),
        ("单声道人声混音", c_mono_voice),
        ("缺失人声报错", c_missing_voice),
        ("shot 不改 spec", c_shot_no_mutation),
        ("空 scenes 报错", c_empty),
        ("worker 冷启动出帧", c_worker_cold),
        ("lint 字幕越界", c_lint_overflow),
        ("lint 时间窗越界", c_lint_window),
        ("lint 帧不对齐", c_lint_frame_align),
        ("lint 空白段", c_lint_blank),
        ("layers 分层清单", c_layers),
        ("patch 单段重渲", c_patch),
        ("scene-range 按段渲", c_scene_range),
        ("spec 带 BOM", c_bom),
        ("设计单位随画布缩放", c_design_scale),
        ("range 按秒区间", c_range_render),
        ("range 参数校验", c_range_bad),
        ("WebVTT 格式", c_vtt),
        ("字幕断句", c_split),
        ("字幕写回 spec", c_caption_apply),
        ("MCP 协议往返", c_mcp),
        ("MCP stdio 传输", c_mcp_stdio),
        ("模板包加载出帧", c_pack_load),
        ("模板包校验报错", c_pack_bad),
        ("配音切句规则", c_split_colon),
        ("配音字幕覆盖", c_align_cues),
        ("配音字幕写回", c_apply_cues),
    ]:
        case(nm, fn)

    if verbose:
        w = max(len(n) for n, _, _ in out) + 2
        for name, ok, msg in out:
            print(f"  {'ok  ' if ok else 'FAIL'} {name:<{w}} {msg}")
    shutil.rmtree(tmp, ignore_errors=True)
    failed = [n for n, ok, _ in out if not ok]
    if verbose:
        print(f"\n{len(out) - len(failed)} passed, {len(failed)} failed")
    return len(failed) == 0, out
