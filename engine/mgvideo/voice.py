# -*- coding: utf-8 -*-
"""
mgvideo.voice —— 按自然段配音，并反推字幕时间轴

为什么不用「一句一条」：逐句独立合成，每句都重新起调，句间没有连接语气，
听上去像念词条。按整段合成，连读、停顿、语调由模型自己带，才开始像人说话。

字幕时间反过来求：先出声音，再用 whisper 转写这段录音，拿真实停顿把句子
映射到时间轴上——字幕跟着声音走，而不是把声音硬塞进字幕窗口。

对外只有两个函数：
  build_voice(...)   → (人声波形, 字幕 cues)
  apply_cues(...)    → 把 cues 写回 spec 的 scenes[].caption
"""
import copy
import json
import os
import subprocess
import wave

import numpy as np

from . import asr

SR = 24000
SR_OUT = 48000
TAKES = 3
PUNCT = "。！？!?…；;"
MIN_SENT = 4


def load_wav(path, sr_out):
    with wave.open(path, "rb") as w:
        sr = w.getframerate()
        a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    if sr != sr_out:
        idx = np.linspace(0, len(a) - 1, int(len(a) * sr_out / sr))
        a = np.interp(idx, np.arange(len(a)), a).astype(np.float32)
    return a


def save_wav(path, arr, sr):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(arr, -1, 1) * 32767).astype(np.int16).tobytes())


def split_sentences(text):
    """切句：句末标点都切；冒号只在两侧都够长时切（否则会出现「先说三个数字：」这种半句）"""
    out, buf = [], ""
    for i, ch in enumerate(text):
        buf += ch
        rest = len(text) - i - 1
        if ch in PUNCT and len(buf.strip()) >= MIN_SENT:
            out.append(buf.strip())
            buf = ""
        elif ch == "：" and len(buf.strip()) >= 10 and rest >= 10:
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def _frac_to_time(frac, chunks, total_chars, dur):
    """句子字数占比 → 真实时间：借 ASR 的停顿当锚点，chunk 内线性插值"""
    if frac <= 0:
        return 0.0
    if not chunks:
        return dur * frac
    acc, prev = 0, 0.0
    for c in chunks:
        acc += len(c["text"])
        cur = acc / max(total_chars, 1)
        if frac <= cur + 1e-9:
            span = max(cur - prev, 1e-9)
            r = min(max((frac - prev) / span, 0.0), 1.0)
            return c["start"] + (c["end"] - c["start"]) * r
        prev = cur
    return dur


def align_cues(para_start, para_dur, text, chunks):
    """把一段拆成若干条字幕并给绝对时间；必须覆盖每一句"""
    sents = split_sentences(text)
    if not sents:
        return []
    total_asr = sum(len(c["text"]) for c in chunks) or 1
    total_sent = sum(len(s) for s in sents) or 1
    cues, prev_frac, acc = [], 0.0, 0
    for s in sents:
        acc += len(s)
        end_frac = acc / total_sent
        t0 = para_start + _frac_to_time(prev_frac, chunks, total_asr, para_dur)
        t1 = para_start + _frac_to_time(end_frac, chunks, total_asr, para_dur)
        if t1 - t0 > 0.05:
            cues.append({"from": round(t0, 3), "to": round(t1, 3),
                         "text": s.rstrip("：:")})
        prev_frac = end_frac
    return cues


def _f0(a, sr, fmin=70, fmax=400):
    win, hop = int(0.04 * sr), int(0.02 * sr)
    vals = []
    for i in range(0, len(a) - win, hop):
        f = a[i:i + win]
        if np.sqrt(np.mean(f ** 2)) < 0.01:
            continue
        f = f - f.mean()
        ac = np.correlate(f, f, mode="full")[win - 1:]
        if ac[0] <= 0:
            continue
        lo, hi = int(sr / fmax), int(sr / fmin)
        seg = ac[lo:hi]
        if len(seg) < 2:
            continue
        pk = int(np.argmax(seg)) + lo
        if ac[pk] / ac[0] > 0.3:
            vals.append(sr / pk)
    return float(np.median(vals)) if vals else 0.0


def _ff():
    from .render import ffmpeg_bin
    return ffmpeg_bin()


def prepare_ref(ref_path, workdir):
    """参考音色 → 24k 单声道 wav；并缓存精确转写（clone 模式必须要）"""
    os.makedirs(workdir, exist_ok=True)
    wav = os.path.join(workdir, "ref-24k.wav")
    if not os.path.exists(wav):
        raw = subprocess.run([_ff(), "-v", "error", "-i", ref_path, "-ac", "1",
                              "-ar", str(SR), "-f", "f32le", "-"], capture_output=True).stdout
        if not raw:
            raise ValueError(f"读不出参考音色：{ref_path}")
        save_wav(wav, np.frombuffer(raw, dtype=np.float32).copy(), SR)
    txt_path = os.path.join(workdir, "ref-text.txt")
    if os.path.exists(txt_path):
        txt = open(txt_path, encoding="utf-8").read().strip()
    else:
        arr = load_wav(wav, SR)
        chunks = asr.transcribe_array(arr, SR, language="zh")
        txt = "".join(c["text"] for c in chunks).strip()
        open(txt_path, "w", encoding="utf-8").write(txt)
    return wav, txt


def build_voice(paras, ref_path, total, workdir, max_tempo=1.08, cfg_scale=1.0, seed_base=8100):
    """按自然段合成整条人声轨，并算出每段字幕。

    paras: [{"start": 秒, "text": "整段口播"}]
    返回 (voice_float_array, cues)
    """
    import importlib
    import types

    import torch

    comfy = os.environ.get("MG_COMFY", asr.DEFAULT_COMFY)
    node_dir = os.path.join(comfy, "custom_nodes", "ComfyUI-Breeze-TTS-2")
    if not os.path.isdir(node_dir):
        raise RuntimeError(f"找不到 Breeze-TTS-2 节点：{node_dir}")
    if "breeze2" not in __import__("sys").modules:
        pkg = types.ModuleType("breeze2")
        pkg.__path__ = [node_dir]
        pkg.__package__ = "breeze2"
        __import__("sys").modules["breeze2"] = pkg
    if comfy not in __import__("sys").path:
        __import__("sys").path.insert(0, comfy)
    loader = importlib.import_module("breeze2.loader")
    nodes = importlib.import_module("breeze2.nodes")

    ref_wav, ref_txt = prepare_ref(ref_path, workdir)
    ref = load_wav(ref_wav, SR)
    target_f0 = _f0(ref, SR) or 110.0

    bundle = loader.load_breeze_bundle("int8 hybrid (recommended)", "auto", "cuda", "auto", False, "eager")
    ref_audio = {"waveform": torch.from_numpy(ref).view(1, 1, -1).float(), "sample_rate": SR}

    n = int(SR_OUT * (total + 2))
    track = np.zeros(n, np.float32)
    cues = []
    report = []

    for pi, p in enumerate(paras):
        text = p["text"]
        start = float(p["start"])
        nxt = float(paras[pi + 1]["start"]) if pi + 1 < len(paras) else total
        budget = max(nxt - start - 0.15, 0.8)

        best = None
        for k in range(TAKES):
            fp = os.path.join(workdir, f"p{pi:02d}_k{k}.wav")
            if not os.path.exists(fp):
                audio = nodes._generate_audio(
                    bundle, text=text, instruction="", ref_audio=ref_audio, ref_text=ref_txt,
                    cfg_scale=cfg_scale, max_new_tokens=4000, temperature=0.9, top_k=50, top_p=1.0,
                    repetition_penalty=1.1, depth_temperature=0.9, depth_top_k=50, depth_top_p=1.0,
                    seed=seed_base + pi * 10 + k)
                wav = audio["waveform"].detach().cpu().numpy()
                if wav.ndim == 3:
                    wav = wav[0]
                if wav.ndim == 2 and wav.shape[0] == 1:
                    wav = wav[0]
                save_wav(fp, np.clip(wav, -1, 1), int(audio["sample_rate"]))
            arr24 = load_wav(fp, SR)
            dur = len(arr24) / SR
            score = (0 if dur <= budget * 1.01 else 1, abs(_f0(arr24, SR) - target_f0), dur)
            if best is None or score < best[0]:
                best = (score, fp, dur)
        _, fp, dur = best

        tempo = 1.0
        if dur > budget * 0.99:
            tempo = min(dur / (budget * 0.96), max_tempo)
            tmp = fp.replace(".wav", "_fit.wav")
            subprocess.run([_ff(), "-hide_banner", "-loglevel", "error", "-y", "-i", fp,
                            "-filter:a", f"atempo={tempo:.4f}", "-ar", str(SR_OUT), tmp], check=True)
            seg = load_wav(tmp, SR_OUT)
        else:
            seg = load_wav(fp, SR_OUT)
        real = len(seg) / SR_OUT
        i0 = int(start * SR_OUT)
        k2 = min(len(seg), n - i0)
        track[i0:i0 + k2] += seg[:k2] * 0.95
        report.append({"paragraph": pi + 1, "start": round(start, 3), "budget": round(budget, 2),
                       "used": round(real, 2), "tempo": round(tempo, 3)})

        # 对这段录音做一次转写，拿真实停顿反推字幕
        tmpw = os.path.join(workdir, f"p{pi:02d}_seg.wav")
        save_wav(tmpw, seg, SR_OUT)
        try:
            chunks = asr.transcribe_array(seg.astype(np.float32), SR_OUT, language="zh")
        except Exception:
            chunks = []
        cues += align_cues(start, real, text, chunks)

    track = track[:int(SR_OUT * total)]
    rms = np.sqrt(np.mean(track ** 2)) + 1e-9
    track = track * (10 ** (-19.0 / 20) / rms)
    pk = np.max(np.abs(track))
    if pk > 0.7:
        track = np.tanh(track / 0.7) * 0.7
    cues.sort(key=lambda c: c["from"])
    return track, cues, report


def apply_cues(spec, cues, max_chars=26):
    """把 cues 写回 spec 的 scenes[].caption（相对段内进度），返回统计。"""
    spec = copy.deepcopy(spec)
    acc = 0.0
    hits = 0
    for sc in spec.get("scenes") or []:
        dur = float(sc.get("duration", 3.0))
        a, b = acc, acc + dur
        inside = [c for c in cues if a <= (c["from"] + c["to"]) / 2 < b]
        if inside:
            first, last = inside[0], inside[-1]
            text = " ".join(c["text"] for c in inside)
            sc["caption"] = {"text": text, "from": round(max(0.0, (first["from"] - a) / dur), 3),
                             "to": round(min(1.0, (last["to"] - a) / dur), 3)}
            hits += 1
        acc = b
    return spec, {"scenes_with_caption": hits, "cues": len(cues)}


def read_cues(path):
    data = json.load(open(path, encoding="utf-8"))
    return [{"from": float(c["from"]), "to": float(c["to"]), "text": c["text"]} for c in data]
