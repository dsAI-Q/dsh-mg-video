# -*- coding: utf-8 -*-
"""
mgvideo.asr —— 本地语音转写 → WebVTT 字幕，以及写回 spec

为什么单独一个模块：字幕这一步以前全靠手工写、手工对时间，最容易错也最费时间。
这里把「转写 → 断句 → 出 vtt / 写回 spec.caption」链成一条命令，全本地，不联网。

whisper 用本机已有的那一份（ComfyUI-Breeze-TTS-2 里的 whisper.py + models\\whisper），
不额外装依赖；import 只在真正转写时才发生，平时 `mgvideo` 启动不会被 torch 拖慢。
"""
import os
import re
import wave

DEFAULT_COMFY = r"E:\Comfyui\Comfyui-xiaozhuAI\ComfyUI"
SR = 24000

# 断句用的标点：中文句末 > 分号逗号
STRONG = "。！？!?；;…"
WEAK = "，,、"


def _fmt_ts(sec):
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec - h * 3600 - m * 60
    return f"{h:02d}:{m:02d}:{s:06.3f}" if s < 60 else f"{h:02d}:{m:02d}:{59.999:06.3f}"


def to_vtt(cues):
    """cues: [{"from": 秒, "to": 秒, "text": str}] → WebVTT 文本"""
    lines = ["WEBVTT", ""]
    for i, c in enumerate(cues, 1):
        text = (c.get("text") or "").strip()
        if not text:
            continue
        lines.append(str(i))
        lines.append(f"{_fmt_ts(c['from'])} --> {_fmt_ts(c['to'])}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _split_text(text, max_chars):
    """把一句话切成不超过 max_chars 的片段，优先在标点后断开"""
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    parts, buf = [], ""
    for ch in text:
        buf += ch
        if ch in STRONG and len(buf) >= max_chars * 0.4:
            parts.append(buf)
            buf = ""
        elif ch in WEAK and len(buf) >= max_chars * 0.8:
            parts.append(buf)
            buf = ""
        elif len(buf) >= max_chars:
            parts.append(buf)
            buf = ""
    if buf.strip():
        parts.append(buf)
    return [p.strip() for p in parts if p.strip()]


def split_cues(segments, max_chars=24):
    """whisper 的 segments → 适合当字幕的短句。

    每条段按字数比例分配时间，保证字幕不会整段铺满屏。
    """
    cues = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        start, end = float(seg.get("start", 0.0)), float(seg.get("end", 0.0))
        if end <= start:
            continue
        parts = _split_text(text, max_chars)
        total = sum(len(p) for p in parts) or 1
        t = start
        for p in parts:
            dur = (end - start) * len(p) / total
            cues.append({"from": round(t, 3), "to": round(t + dur, 3), "text": p})
            t += dur
    return cues


def apply_to_spec(spec, cues, keep_text=True):
    """把字幕写回 spec 的 scenes[].caption。

    keep_text=True 时保留原有文案，只按 cue 的起止补时间（改一个字都不用重写文案）；
    场景窗口与 cue 的对应关系：cue 起点落在该段区间内就算这条。
    返回 (新的 spec, 统计信息)，不修改传入对象。
    """
    import copy
    spec = copy.deepcopy(spec)
    fps = int(spec.get("fps", 30))
    acc = 0.0
    used = 0
    for i, sc in enumerate(spec.get("scenes") or []):
        dur = float(sc.get("duration", 3.0))
        a, b = acc, acc + dur
        inside = [c for c in cues if a - 1e-6 <= c["from"] < b]
        old = sc.get("caption")
        old_text = old if isinstance(old, str) else (old or {}).get("text")
        if inside:
            first, last = inside[0], inside[-1]
            text = old_text if (keep_text and old_text) else " ".join(c["text"] for c in inside)
            sc["caption"] = {
                "text": text,
                "from": round(max(0.0, (first["from"] - a) / dur), 3),
                "to": round(min(1.0, (last["to"] - a) / dur), 3),
            }
            used += 1
        elif old is not None:
            sc.pop("caption", None)
        acc = b
    return spec, {"scenes_with_caption": used, "cues": len(cues), "fps": fps}


def _import_whisper(comfy=None):
    """按 Breeze-TTS-2 节点的方式把 whisper 模块拉进来（不启动 ComfyUI）"""
    import importlib
    import sys
    import types

    comfy = comfy or os.environ.get("MG_COMFY", DEFAULT_COMFY)
    node = os.path.join(comfy, "custom_nodes", "ComfyUI-Breeze-TTS-2")
    if not os.path.isdir(node):
        raise RuntimeError(
            f"找不到 whisper 节点：{node}\n"
            f"用 --comfy 指定 ComfyUI 目录，或设环境变量 MG_COMFY")
    if comfy not in sys.path:
        sys.path.insert(0, comfy)
    if "breeze2" not in sys.modules:
        pkg = types.ModuleType("breeze2")
        pkg.__path__ = [node]
        pkg.__package__ = "breeze2"
        sys.modules["breeze2"] = pkg
    return importlib.import_module("breeze2.whisper"), importlib.import_module("breeze2.loader")


def _read_wav(path, sr=SR):
    """读成 whisper 要的 float32 单声道 24k（whisper 内部会再处理）"""
    import numpy as np
    with wave.open(path, "rb") as w:
        ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if width != 2:
        raise ValueError(f"只支持 16-bit PCM wav，收到 {width * 8}-bit：{path}")
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    if rate != sr:
        idx = np.linspace(0, len(a) - 1, int(len(a) * sr / rate))
        a = np.interp(idx, np.arange(len(a)), a).astype(np.float32)
    return a, sr


def find_torch_python(comfy=None):
    """找一个能 import torch 的 Python（转写必须有 torch）。

    默认先看 ComfyUI 自带的那个：本机 whisper 权重就装在那套环境里。
    找到多个就用第一个能 import torch 的。
    """
    cands = []
    env = os.environ.get("MG_ASR_PYTHON")
    if env:
        cands.append(env)
    comfy = comfy or os.environ.get("MG_COMFY", DEFAULT_COMFY)
    if os.name == "nt":
        cands.append(os.path.join(comfy, "python", "python.exe"))
        cands.append(os.path.join(comfy, "python_embeded", "python.exe"))
        # 便携版 ComfyUI 的 python 常是 ComfyUI 目录的同级兄弟
        parent = os.path.dirname(comfy.rstrip("\\/"))
        cands.append(os.path.join(parent, "python", "python.exe"))
        cands.append(os.path.join(parent, "python_embeded", "python.exe"))
    else:
        cands.append(os.path.join(comfy, "python", "bin", "python"))
        parent = os.path.dirname(comfy.rstrip("/"))
        cands.append(os.path.join(parent, "python", "bin", "python"))
    import shutil
    import subprocess
    for c in (shutil.which("python"), shutil.which("python3")):
        if c:
            cands.append(c)
    for c in cands:
        if not c or not os.path.exists(c):
            continue
        try:
            r = subprocess.run([c, "-c", "import torch"], capture_output=True, timeout=60)
        except Exception:
            continue
        if r.returncode == 0:
            return c
    return None


def transcribe_array(arr, sr, language="zh", chunk_length_s=30):
    """对内存里的波形直接转写，返回带时间戳的 chunks（不落盘）。

    配音这块要用：每段配好音，立刻拿"真实停顿"反推字幕时间。
    """
    whisper_mod, loader_mod = _import_whisper()
    pipe = whisper_mod._get_whisper_pipeline("whisper-large-v3-turbo", "auto",
                                             loader_mod.resolve_device("auto"), False)
    out = pipe({"array": arr.astype("float32"), "sampling_rate": int(sr)},
               return_timestamps=True,
               generate_kwargs={"language": language, "task": "transcribe"},
               chunk_length_s=int(chunk_length_s))
    chunks = []
    for s in (out.get("chunks") or []):
        ts = s.get("timestamp") or (0.0, 0.0)
        chunks.append({"start": float(ts[0] or 0.0), "end": float(ts[1] or 0.0),
                       "text": (s.get("text") or "").strip()})
    return chunks


def transcribe(wav_path, model="whisper-large-v3-turbo", language="zh", chunk_length_s=30,
               comfy=None, device="auto"):
    """跑一次本地转写，返回 whisper 的 segments（含 start/end/text）"""
    import torch

    whisper_mod, loader_mod = _import_whisper(comfy)
    arr, sr = _read_wav(wav_path)
    audio = {"waveform": torch.from_numpy(arr).view(1, 1, -1).float(), "sample_rate": sr}
    # 直接调 pipeline，拿带时间戳的 segments（节点只返回整段文本）
    pipe = whisper_mod._get_whisper_pipeline(model, "auto", loader_mod.resolve_device(device), False)
    out = pipe({"array": arr, "sampling_rate": sr},
               return_timestamps=True,
               generate_kwargs={"language": language, "task": "transcribe"},
               chunk_length_s=int(chunk_length_s))
    segs = []
    for s in (out.get("chunks") or []):
        ts = s.get("timestamp") or (0.0, 0.0)
        segs.append({"start": float(ts[0] or 0.0), "end": float(ts[1] or 0.0),
                     "text": (s.get("text") or "").strip()})
    return segs
