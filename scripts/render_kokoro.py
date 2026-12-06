#!/usr/bin/env python3
"""Render a two-host podcast script into a mastered MP3 using local Kokoro-82M ONNX TTS.

Auto-downloads Kokoro v1.0 ONNX model files if missing, supports chunk-level resume,
reads host voice config from config/show.json, and emits MP3 + VTT transcript + chapters JSON.
"""

import argparse
import json
import math
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

import numpy as np
import soundfile as sf
from pydub import AudioSegment
from pydub.silence import detect_nonsilent

MODEL_URLS = {
    "kokoro-v1.0.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx",
    "voices-v1.0.bin": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
}

DEFAULT_VOICE_MAP = {
    "ELENA": ("af_heart", "en-us"),
    "MARCUS": ("am_puck", "en-us"),
}

TARGET_DBFS = -18.0
SAMPLE_RATE = 24000
MAX_CHUNK_CHARS = 380


def ensure_models(model_dir: Path) -> tuple[Path, Path]:
    model_dir.mkdir(parents=True, exist_ok=True)
    for fname, url in MODEL_URLS.items():
        dst = model_dir / fname
        if not (dst.exists() and dst.stat().st_size > 1_000_000):
            print(f"Downloading {fname}...", flush=True)
            urllib.request.urlretrieve(url, str(dst))
    return model_dir / "kokoro-v1.0.onnx", model_dir / "voices-v1.0.bin"


def load_voice_map(config_path: Path | None) -> dict[str, tuple[str, str]]:
    if config_path and config_path.exists():
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        hosts = cfg.get("hosts", {})
        if hosts:
            return {
                k.upper(): (v["voice"], v.get("lang", "en-us"))
                for k, v in hosts.items()
            }
    return dict(DEFAULT_VOICE_MAP)


def split_into_chunks(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_chars:
        return [text]
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks: list[str] = []
    cur = ""
    for s in sentences:
        if not s:
            continue
        if len(s) > max_chars:
            parts = re.split(r"(?<=[,;—–])\s+", s)
            for p in parts:
                if cur and len(cur) + 1 + len(p) > max_chars:
                    chunks.append(cur)
                    cur = p
                else:
                    cur = f"{cur} {p}".strip()
        elif cur and len(cur) + 1 + len(s) > max_chars:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks


def parse_script(script_path: Path, voice_map: dict[str, tuple[str, str]]) -> list[dict]:
    items: list[dict] = []
    current_section = "Intro"
    for raw in script_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sec_m = re.match(r"^\[SECTION:\s*(.+?)\]$", line, re.IGNORECASE)
        if sec_m:
            current_section = sec_m.group(1).strip()
            items.append({"type": "section", "title": current_section})
            continue
        spk_m = re.match(r"^([A-Z]+):\s*(.+)$", line)
        if spk_m:
            speaker = spk_m.group(1).upper()
            text = re.sub(r"\*([^*]+)\*", r"\1", spk_m.group(2).strip())
            if speaker in voice_map and text:
                items.append({
                    "type": "turn",
                    "speaker": speaker,
                    "text": text,
                    "section": current_section,
                })
    return items


def trim_silence(seg: AudioSegment, thresh: int = -45, min_len: int = 40) -> AudioSegment:
    ranges = detect_nonsilent(seg, min_silence_len=min_len, silence_thresh=thresh)
    if not ranges:
        return seg
    start = max(0, ranges[0][0] - 25)
    end = min(len(seg), ranges[-1][1] + 40)
    return seg[start:end]


def normalize_dbfs(seg: AudioSegment, target_dbfs: float = TARGET_DBFS) -> AudioSegment:
    if seg.dBFS == float("-inf"):
        return seg
    return seg.apply_gain(target_dbfs - seg.dBFS)


def make_chord_cue(freqs: list[float], duration_ms: int, gain_db: float = -20.0) -> AudioSegment:
    sr = SAMPLE_RATE
    n = int(sr * duration_ms / 1000.0)
    t = np.linspace(0, duration_ms / 1000.0, n, endpoint=False)
    sig = np.zeros(n, dtype=np.float64)
    for i, f in enumerate(freqs):
        delay = i * 0.055
        t_shift = np.maximum(0.0, t - delay)
        active = (t >= delay).astype(np.float64)
        env = active * (1.0 - np.exp(-t_shift * 18.0)) * np.exp(-t_shift * 1.45)
        sig += env * (0.75 * np.sin(2 * math.pi * f * t_shift) + 0.25 * np.sin(4 * math.pi * f * t_shift))
    fade_n = min(n // 4, int(sr * 0.35))
    sig[-fade_n:] *= np.linspace(1.0, 0.0, fade_n)
    peak = np.max(np.abs(sig)) or 1.0
    sig = (sig / peak) * 0.35
    pcm = (sig * 32767.0).astype(np.int16)
    seg = AudioSegment(pcm.tobytes(), frame_rate=sr, sample_width=2, channels=1)
    return normalize_dbfs(seg, gain_db)


def format_vtt_ts(ms: int) -> str:
    hrs, rem = divmod(ms, 3600_000)
    mins, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{millis:03d}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--script", required=True, type=Path)
    parser.add_argument("--out-mp3", required=True, type=Path)
    parser.add_argument("--config", type=Path, default=Path("config/show.json"))
    parser.add_argument("--model-dir", type=Path, default=Path.home() / ".cache" / "kokoro-onnx")
    parser.add_argument("--title", default="Daily AI Briefing")
    parser.add_argument("--artist", default="Elena & Marcus (AI Hosts)")
    parser.add_argument("--album", default="Daily AI Briefing")
    parser.add_argument("--date", required=True)
    parser.add_argument("--speed", type=float, default=1.0)
    args = parser.parse_args()

    # Reuse existing local models if present in workspace, otherwise cache under ~/.cache/kokoro-onnx
    local_models = Path("/home/antigravity/personal-podcast/models")
    model_dir = local_models if (local_models / "kokoro-v1.0.onnx").exists() else args.model_dir
    model_path, voices_path = ensure_models(model_dir)

    voice_map = load_voice_map(args.config)
    items = parse_script(args.script, voice_map)
    turns = [it for it in items if it["type"] == "turn"]
    word_count = sum(len(t["text"].split()) for t in turns)
    print(f"Parsed {len(turns)} speaker turns ({word_count} words).", flush=True)

    tmp_dir = args.out_mp3.parent / "_chunks"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # Clean any truncated/corrupt cached WAV chunks before resuming
    for p in tmp_dir.glob("*.wav"):
        try:
            if sf.info(str(p)).frames <= 0:
                p.unlink()
        except Exception:
            p.unlink()

    jobs: list[tuple[int, str, str, str, float, Path]] = []
    turn_chunk_map: list[list[int]] = []
    chunk_idx = 0
    for it in items:
        if it["type"] == "turn":
            voice, lang = voice_map[it["speaker"]]
            idxs = []
            for sc in split_into_chunks(it["text"]):
                wav_path = tmp_dir / f"chunk_{chunk_idx:04d}.wav"
                jobs.append((chunk_idx, sc, voice, lang, args.speed, wav_path))
                idxs.append(chunk_idx)
                chunk_idx += 1
            turn_chunk_map.append(idxs)

    from kokoro_onnx import Kokoro
    kokoro = Kokoro(str(model_path), str(voices_path))

    print(f"Rendering {len(jobs)} chunks at {args.speed}x speed...", flush=True)
    t0 = time.time()
    wav_by_idx: dict[int, Path] = {}
    for i, (idx, text, voice, lang, speed, out_p) in enumerate(jobs, 1):
        if not (out_p.exists() and out_p.stat().st_size > 1000):
            samples, sr = kokoro.create(text, voice=voice, speed=speed, lang=lang)
            sf.write(str(out_p), samples, sr, subtype="PCM_16")
        wav_by_idx[idx] = out_p
        if i % 10 == 0 or i == len(jobs):
            print(f"  Rendered {i}/{len(jobs)} chunks ({time.time() - t0:.1f}s elapsed)", flush=True)

    intro_cue = make_chord_cue([261.63, 329.63, 392.00, 493.88], 2600, gain_db=-22.0)
    section_cue = make_chord_cue([293.66, 369.99, 440.00], 1200, gain_db=-26.0)
    outro_cue = make_chord_cue([261.63, 329.63, 392.00, 523.25], 3200, gain_db=-21.0)

    master = AudioSegment.silent(duration=300, frame_rate=SAMPLE_RATE)
    master += intro_cue
    master += AudioSegment.silent(duration=250, frame_rate=SAMPLE_RATE)

    vtt_lines = ["WEBVTT", ""]
    chapters: list[dict] = []
    turn_ptr = 0
    prev_speaker = None
    first_section_seen = False

    for it in items:
        if it["type"] == "section":
            if first_section_seen:
                master += AudioSegment.silent(duration=550, frame_rate=SAMPLE_RATE)
                master += section_cue
                master += AudioSegment.silent(duration=400, frame_rate=SAMPLE_RATE)
            first_section_seen = True
            chapters.append({"startTime": round(len(master) / 1000.0, 2), "title": it["title"]})
            prev_speaker = None
            continue

        sub_idxs = turn_chunk_map[turn_ptr]
        turn_ptr += 1
        turn_audio = AudioSegment.empty()
        for ci, cidx in enumerate(sub_idxs):
            seg = normalize_dbfs(trim_silence(AudioSegment.from_wav(str(wav_by_idx[cidx]))), TARGET_DBFS)
            if ci > 0:
                turn_audio += AudioSegment.silent(duration=130, frame_rate=SAMPLE_RATE)
            turn_audio += seg

        if prev_speaker is not None:
            gap_ms = 260 if it["speaker"] != prev_speaker else 420
            master += AudioSegment.silent(duration=gap_ms, frame_rate=SAMPLE_RATE)

        start_ms = len(master)
        master += turn_audio
        end_ms = len(master)

        vtt_lines.append(f"{format_vtt_ts(start_ms)} --> {format_vtt_ts(end_ms)}")
        vtt_lines.append(f"<v {it['speaker'].title()}>{it['text']}")
        vtt_lines.append("")
        prev_speaker = it["speaker"]

    master += AudioSegment.silent(duration=500, frame_rate=SAMPLE_RATE)
    master += outro_cue
    master += AudioSegment.silent(duration=400, frame_rate=SAMPLE_RATE)

    master_wav = args.out_mp3.with_suffix(".master.wav")
    master.export(str(master_wav), format="wav")
    args.out_mp3.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        "ffmpeg", "-y", "-i", str(master_wav),
        "-af", "highpass=f=65,dynaudnorm=f=150:g=15:p=0.92",
        "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "44100", "-ac", "1",
        "-metadata", f"title={args.title}",
        "-metadata", f"artist={args.artist}",
        "-metadata", f"album={args.album}",
        "-metadata", f"date={args.date}",
        "-metadata", "genre=Podcast",
        str(args.out_mp3),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    master_wav.unlink(missing_ok=True)

    # Clean up temporary chunks once MP3 is verified
    for p in tmp_dir.glob("*.wav"):
        p.unlink(missing_ok=True)
    try:
        tmp_dir.rmdir()
    except OSError:
        pass

    vtt_path = args.out_mp3.with_suffix(".vtt")
    vtt_path.write_text("\n".join(vtt_lines), encoding="utf-8")
    chap_path = args.out_mp3.with_name(args.out_mp3.stem + "_chapters.json")
    chap_path.write_text(json.dumps({"version": "1.2.0", "chapters": chapters}, indent=2), encoding="utf-8")

    dur_sec = len(master) / 1000.0
    size_mb = args.out_mp3.stat().st_size / (1024 * 1024)
    print(f"DONE: {args.out_mp3} | Duration: {int(dur_sec // 60)}m {int(dur_sec % 60):02d}s | Size: {size_mb:.2f} MB | Words: {word_count}")


if __name__ == "__main__":
    main()
