# -*- coding: utf-8 -*-
"""
mgvideo.mcp —— stdio MCP 服务器

目的：让不是 DSH 的 agent（Claude Code / Codex / Cursor / Claude Desktop 等）
也能直接调用 mgvideo，而不是只能敲命令行。协议是最小的 MCP 子集：
initialize / tools.list / tools.call / resources.list / resources.read / ping。

设计取舍：
  - 只用一个进程内分发，不包 CLI 子进程：省一次启动、省依赖、报错更直接。
  - stdout 只能有 JSON-RPC 消息。任何工具内部的 print 都会被临时导到 stderr，
    否则客户端会解析失败（这是 MCP server 最常翻的车）。
"""
import io
import json
import sys

from . import __version__

SERVER_NAME = "mgvideo"
PROTOCOL = "2025-06-18"

# 工具定义：name -> (说明, JSON Schema, 处理函数名)
TOOLS = {
    "mg_check": {
        "description": "校验 spec 并打印时间表（段号、模板、起止秒、时长），不渲染。",
        "schema": {
            "type": "object",
            "properties": {"specPath": {"type": "string", "description": "spec 文件绝对路径"}},
            "required": ["specPath"],
        },
    },
    "mg_lint": {
        "description": "渲染前体检 spec（模板/时长/字幕越界/时间窗/帧不对齐），给了 video 再体检成片（空白段、峰值、时长）。有错误时 isError=true。",
        "schema": {
            "type": "object",
            "properties": {
                "specPath": {"type": "string"},
                "video": {"type": "string", "description": "可选：已渲染的 mp4"},
            },
            "required": ["specPath"],
        },
    },
    "mg_layers": {
        "description": "输出分层清单 JSON（每段的背景/内容/冲击/字幕/chrome 层，z 序与绝对起止秒）。",
        "schema": {
            "type": "object",
            "properties": {"specPath": {"type": "string"}, "outPath": {"type": "string"}},
            "required": ["specPath"],
        },
    },
    "mg_patch": {
        "description": "只重渲第 N 段并拼回整片（需要已有的整片帧目录）。改一句文案几秒钟。",
        "schema": {
            "type": "object",
            "properties": {
                "specPath": {"type": "string"},
                "scene": {"type": "integer", "description": "第几段，1 基"},
                "framesDir": {"type": "string", "description": "整片帧目录"},
                "outPath": {"type": "string"},
                "sets": {"type": "array", "items": {"type": "string"},
                         "description": '覆盖字段，如 ["caption.text=新文案"]'},
            },
            "required": ["specPath", "scene", "framesDir", "outPath"],
        },
    },
    "mg_frames": {
        "description": "两种模式：给 video+duration+outDir 就从视频切逐帧；给 specPath+at 就导出该时刻单帧。",
        "schema": {
            "type": "object",
            "properties": {
                "video": {"type": "string"}, "duration": {"type": "number"},
                "outDir": {"type": "string"}, "start": {"type": "number"},
                "fps": {"type": "integer"},
                "specPath": {"type": "string"}, "at": {"type": "number"},
            },
        },
    },
    "mg_render": {
        "description": "按 spec 渲染成片。可选 shard / sceneRange / timeRange。",
        "schema": {
            "type": "object",
            "properties": {
                "specPath": {"type": "string"},
                "outPath": {"type": "string"},
                "framesDir": {"type": "string"},
                "keepFrames": {"type": "boolean"},
                "workers": {"type": "integer"},
                "shard": {"type": "string", "description": "如 0/4"},
                "sceneRange": {"type": "string", "description": "如 3:5（第 3、4 段）"},
                "timeRange": {"type": "string", "description": "如 12.5:18（秒）"},
            },
            "required": ["specPath", "outPath"],
        },
    },
    "mg_captions": {
        "description": "本地 whisper 转写人声音轨 → WebVTT 字幕，可写回 spec 的 caption（默认只补时间、保留原文案）。",
        "schema": {
            "type": "object",
            "properties": {
                "voice": {"type": "string"}, "out": {"type": "string"},
                "specPath": {"type": "string"}, "write": {"type": "boolean"},
                "overwriteText": {"type": "boolean"},
                "language": {"type": "string"}, "maxChars": {"type": "integer"},
            },
            "required": ["voice"],
        },
    },
}

RESOURCES = {
    "mgvideo://spec": ("spec 原文", "application/json"),
    "mgvideo://layers": ("分层清单", "application/json"),
}


# ---------------------------------------------------------------- 工具实现

def _tool_check(args):
    from . import render
    spec = render.load_spec(args["specPath"])
    tl, total = render.timeline(spec)
    fps = int(spec.get("fps", 30))
    lines = [f"size {spec.get('size', [1920, 1080])} @ {fps}fps",
             f"total {total} frames = {total / fps:.2f}s", f"scenes {len(tl)}"]
    for i, (sc, a, b) in enumerate(tl):
        lines.append(f"{i + 1:02d} {sc.get('template', '?'):9s} {a / fps:6.2f}-{b / fps:6.2f}s "
                     f"{float(sc.get('duration', 0)):5.2f}s {sc.get('chapter', '')}")
    return "\n".join(lines)


def _tool_lint(args):
    from . import lint, render
    spec = render.load_spec(args["specPath"])
    probs = lint.lint(spec, video=args.get("video"))
    if not probs:
        return "体检通过：没发现问题"
    lines = []
    for p in probs:
        where = f"第{p['scene']:02d}段" if p.get("scene") else "全片"
        when = f" @{p['at']:.2f}s" if p.get("at") is not None else ""
        lines.append(f"[{p['level']}] {p['code']} {where}{when} {p['msg']}")
    return "\n".join(lines)


def _tool_layers(args):
    from . import lint, render
    spec = render.load_spec(args["specPath"])
    data = {"scenes": lint.layers(spec)}
    text = json.dumps(data, ensure_ascii=False, indent=2)
    out = args.get("outPath")
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(text)
        return f"已写入 {out}（{len(data['scenes'])} 段）"
    return text


def _tool_patch(args):
    from . import render
    spec = render.load_spec(args["specPath"])
    info = render.patch_scene(spec, int(args["scene"]), args["framesDir"], args["outPath"],
                              sets=args.get("sets") or [])
    return json.dumps(info, ensure_ascii=False)


def _tool_frames(args):
    from . import core as C, render
    if args.get("specPath") and args.get("at") is not None:
        spec = render.load_spec(args["specPath"])
        total = render._prepare(spec)
        fps = int(spec.get("fps", 30))
        frame = min(int(round(float(args["at"]) * fps)), total - 1)
        img = render.frame_image(frame, spec)
        from PIL import Image
        img.putalpha(Image.new("L", (C.CW, C.CH), 255))
        import os
        out_dir = args.get("outDir") or "."
        os.makedirs(out_dir, exist_ok=True)
        dest = os.path.join(out_dir, f"still-{frame / fps:07.2f}s.png")
        img.convert("RGB").resize((C.W, C.H), Image.LANCZOS).save(dest)
        return json.dumps({"image": dest, "at": round(frame / fps, 3), "frame": frame},
                          ensure_ascii=False)
    import os
    import subprocess
    from .render import ffmpeg_bin
    if not (args.get("video") and args.get("duration") and args.get("outDir")):
        raise ValueError("frames 需要 video+duration+outDir，或 specPath+at")
    os.makedirs(args["outDir"], exist_ok=True)
    subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", str(args.get("start", 0)), "-t", str(args["duration"]),
                    "-i", args["video"], "-vf", f"fps={args.get('fps', 30)}",
                    "-q:v", "2", os.path.join(args["outDir"], "%04d.jpg")], check=True)
    n = len([f for f in os.listdir(args["outDir"]) if f.endswith(".jpg")])
    return json.dumps({"dir": args["outDir"], "frames": n}, ensure_ascii=False)


def _tool_render(args):
    from . import render
    spec = render.load_spec(args["specPath"])
    shard = None
    if args.get("shard"):
        i, n = str(args["shard"]).split("/")
        shard = (int(i), int(n))
    sr = tuple(int(x) for x in str(args["sceneRange"]).split(":")) if args.get("sceneRange") else None
    tr = tuple(float(x) for x in str(args["timeRange"]).split(":")) if args.get("timeRange") else None
    info = render.render(spec, args["outPath"], out_dir=args.get("framesDir"),
                         workers=int(args.get("workers") or 0),
                         keep_frames=bool(args.get("keepFrames")),
                         shard=shard, scene_range=sr, time_range=tr)
    return json.dumps(info, ensure_ascii=False)


def _tool_captions(args):
    from . import asr, render
    import os
    segs = asr.transcribe(args["voice"], language=args.get("language") or "zh")
    cues = asr.split_cues(segs, max_chars=int(args.get("maxChars") or 24))
    out = args.get("out") or os.path.splitext(args["voice"])[0] + ".vtt"
    with open(out, "w", encoding="utf-8") as f:
        f.write(asr.to_vtt(cues))
    info = {"vtt": out, "cues": len(cues)}
    if args.get("specPath"):
        spec = render.load_spec(args["specPath"])
        new, stats = asr.apply_to_spec(spec, cues, keep_text=not args.get("overwriteText"))
        info.update(stats)
        if args.get("write"):
            with open(args["specPath"], "w", encoding="utf-8") as f:
                json.dump(new, f, ensure_ascii=False, indent=2)
            info["spec_written"] = args["specPath"]
    return json.dumps(info, ensure_ascii=False)


HANDLERS = {
    "mg_check": _tool_check,
    "mg_lint": _tool_lint,
    "mg_layers": _tool_layers,
    "mg_patch": _tool_patch,
    "mg_frames": _tool_frames,
    "mg_render": _tool_render,
    "mg_captions": _tool_captions,
}


# ---------------------------------------------------------------- 协议

def _result(mid, payload):
    return {"jsonrpc": "2.0", "id": mid, "result": payload}


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle(msg):
    """处理一条 JSON-RPC 消息，返回响应 dict（通知类返回 None）"""
    if not isinstance(msg, dict):
        return _error(None, -32600, "不是合法的 JSON-RPC 消息")
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}

    if mid is None and method and method.startswith("notifications/"):
        return None

    if method == "initialize":
        return _result(mid, {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
        })
    if method == "ping":
        return _result(mid, {})
    if method == "tools/list":
        return _result(mid, {"tools": [
            {"name": n, "description": d["description"], "inputSchema": d["schema"]}
            for n, d in TOOLS.items()]})
    if method == "resources/list":
        return _result(mid, {"resources": [
            {"uri": u, "name": n, "mimeType": m} for u, (n, m) in RESOURCES.items()]})
    if method == "resources/read":
        uri = params.get("uri")
        if uri == "mgvideo://spec":
            p = params.get("specPath")
            if not p:
                return _error(mid, -32602, "读 mgvideo://spec 需要 specPath 参数")
            with open(p, encoding="utf-8-sig") as f:
                return _result(mid, {"contents": [{"uri": uri, "mimeType": "application/json",
                                                  "text": f.read()}]})
        if uri == "mgvideo://layers":
            from . import lint, render
            p = params.get("specPath")
            if not p:
                return _error(mid, -32602, "读 mgvideo://layers 需要 specPath 参数")
            spec = render.load_spec(p)
            text = json.dumps({"scenes": lint.layers(spec)}, ensure_ascii=False, indent=2)
            return _result(mid, {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]})
        return _error(mid, -32602, f"没有这个资源：{uri}")

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        fn = HANDLERS.get(name)
        if not fn:
            return _error(mid, -32602, f"没有这个工具：{name}")
        # 工具内部的 print 绝不能落到 stdout（会污染 JSON-RPC 流）
        real = sys.stdout
        sys.stdout = sys.stderr
        try:
            text = fn(args)
            is_error = name == "mg_lint" and text and not text.startswith("体检通过")
        except Exception as e:
            return _result(mid, {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}],
                                 "isError": True})
        finally:
            sys.stdout = real
        return _result(mid, {"content": [{"type": "text", "text": str(text)}],
                             "isError": bool(is_error)})

    return _error(mid, -32601, f"不支持的方法：{method}")


def serve(stdin=None, stdout=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            stdout.write(json.dumps(_error(None, -32700, f"JSON 解析失败：{e}")) + "\n")
            stdout.flush()
            continue
        resp = handle(msg)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0


def selftest():
    """不开交互，走一遍 initialize → tools/list → tools/call 的往返"""
    ok = True

    def check(label, cond, detail=""):
        nonlocal ok
        print(f"  {'ok  ' if cond else 'FAIL'} {label} {detail}")
        if not cond:
            ok = False

    r = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    check("initialize", r and r["result"]["serverInfo"]["name"] == SERVER_NAME,
          r["result"]["serverInfo"]["version"] if r and "result" in r else "")
    r = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = [t["name"] for t in r["result"]["tools"]]
    check("tools/list", len(tools) >= 7, f"{len(tools)} 个：{','.join(tools)}")
    check("每个工具都有 inputSchema", all(t.get("inputSchema") for t in r["result"]["tools"]))
    r = handle({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
    check("resources/list", len(r["result"]["resources"]) >= 2)
    # 用一个临时 spec 调 check
    import os
    import tempfile
    d = os.environ.get("MG_TMP") or tempfile.gettempdir()
    p = os.path.join(d, f"mcp-selftest-{os.getpid()}.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"size": [320, 180], "fps": 10,
                   "scenes": [{"template": "title", "duration": 1, "title": "MCP"}]}, f)
    r = handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "mg_check", "arguments": {"specPath": p}}})
    text = r["result"]["content"][0]["text"]
    check("tools/call mg_check", "scenes" in text and "1" in text, text.split("\n")[0])
    r = handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "nope", "arguments": {}}})
    check("未知工具报错", "error" in r)
    try:
        os.remove(p)
    except OSError:
        pass
    print(f"\n{'通过' if ok else '失败'}")
    return 0 if ok else 1
