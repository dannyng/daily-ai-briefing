#!/usr/bin/env python3
"""Render a two-host podcast script into a mastered MP3 using Google AI Studio Gemini 3.8 Flash TTS.

Features:
- Native two-speaker dialogue (default: Elena = Despina casual London British, Marcus = Fenrir American)
- Groups turns into ~4-minute dialogue chunks (4-5 API calls for a full 17-min episode, Free-Tier friendly)
- Polite RPM pacing + retry backoff + chunk-level resume
- Automatic fallback to local Kokoro-82M (scripts/render_kokoro.py) if GEMINI_TTS_KEY is missing or quota is hit
- Supports both pydub/numpy/requests/ffmpeg CLI and pure-Python + PyAV mastering when optional packages are absent
- Emits mastered 128 kbps MP3 with ID3 tags, Podcasting 2.0 chapters JSON, and WebVTT transcript
"""

import argparse
from array import array
import base64
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

try:
    import numpy as np
except ImportError:
    np = None

try:
    import requests
except ImportError:
    requests = None

try:
    from pydub import AudioSegment as PydubAudioSegment
    from pydub.silence import detect_nonsilent as pydub_detect_nonsilent
except ImportError:
    PydubAudioSegment = None
    pydub_detect_nonsilent = None

SAMPLE_RATE = 24000
TARGET_DBFS = -18.0
DEFAULT_MODEL = "gemini-3.8-flash-tts"
MAX_WORDS_PER_CALL = 550  # ~3.5-4 min of audio per call (well under 10.9 min max, tight voice stability)
RPM_SLEEP_SECS = 4.0      # gentle pacing for AI Studio Free Tier

DEFAULT_GEMINI_HOSTS = {
    "ELENA": {
        "alias": "Elena",
        "voice": "Despina",
        "style": "casual modern London British accent, warm, quick-witted tech podcast co-host like a smart friend — curious, playful, brisk conversational pacing, zero newsreader stiffness",
    },
    "MARCUS": {
        "alias": "Marcus",
        "voice": "Fenrir",
        "style": "energetic, opinionated early-30s American tech podcast co-host, sharp dry humor, playfully skeptical of hype, natural conversational back-and-forth",
    },
}


class PCM16Segment:
    """Lightweight mono 16-bit PCM fallback when pydub is unavailable."""

    def __init__(self, samples: array | None = None, data: bytes | None = None, frame_rate: int = SAMPLE_RATE):
        self.frame_rate = frame_rate
        if samples is not None:
            self.samples = samples
        elif data is not None:
            arr = array("h")
            arr.frombytes(data[: len(data) - (len(data) % 2)])
            if sys.byteorder != "little":
                arr.byteswap()
            self.samples = arr
        else:
            self.samples = array("h")

    def __len__(self) -> int:
        return int(round(len(self.samples) * 1000.0 / self.frame_rate))

    def __add__(self, other: "PCM16Segment") -> "PCM16Segment":
        out = array("h", self.samples)
        out.extend(other.samples)
        return PCM16Segment(samples=out, frame_rate=self.frame_rate)

    def __getitem__(self, item: slice) -> "PCM16Segment":
        start_ms = item.start or 0
        stop_ms = len(self) if item.stop is None else item.stop
        s_idx = max(0, int(round(start_ms * self.frame_rate / 1000.0)))
        e_idx = min(len(self.samples), int(round(stop_ms * self.frame_rate / 1000.0)))
        return PCM16Segment(samples=array("h", self.samples[s_idx:e_idx]), frame_rate=self.frame_rate)

    @property
    def dBFS(self) -> float:
        if not self.samples:
            return float("-inf")
        sq = sum(s * s for s in self.samples)
        rms = math.sqrt(sq / len(self.samples))
        if rms <= 0:
            return float("-inf")
        return 20.0 * math.log10(rms / 32768.0)

    def apply_gain(self, db: float) -> "PCM16Segment":
        factor = 10.0 ** (db / 20.0)
        out = array("h")
        for s in self.samples:
            v = int(round(s * factor))
            if v > 32767:
                v = 32767
            elif v < -32768:
                v = -32768
            out.append(v)
        return PCM16Segment(samples=out, frame_rate=self.frame_rate)

    def set_frame_rate(self, rate: int) -> "PCM16Segment":
        if rate == self.frame_rate:
            return self
        import av
        raw = self.to_bytes()
        frame = av.AudioFrame(format="s16", layout="mono", samples=len(self.samples))
        frame.sample_rate = self.frame_rate
        frame.planes[0].update(raw)
        resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
        out_bytes = bytearray()
        for rf in resampler.resample(frame) + resampler.resample(None):
            out_bytes.extend(bytes(rf.planes[0]))
        return PCM16Segment(data=bytes(out_bytes), frame_rate=rate)

    def set_channels(self, channels: int) -> "PCM16Segment":
        return self

    def to_bytes(self) -> bytes:
        arr = array("h", self.samples)
        if sys.byteorder != "little":
            arr.byteswap()
        return arr.tobytes()

    def export(self, out_path: str, format: str = "wav") -> None:
        with wave.open(out_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self.frame_rate)
            wf.writeframes(self.to_bytes())

    @classmethod
    def silent(cls, duration: int = 1000, frame_rate: int = SAMPLE_RATE) -> "PCM16Segment":
        n = max(0, int(round(frame_rate * duration / 1000.0)))
        return cls(samples=array("h", [0] * n), frame_rate=frame_rate)

    @classmethod
    def from_wav(cls, source) -> "PCM16Segment":
        with wave.open(source, "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if ch == 1 and sw == 2 and sr == SAMPLE_RATE:
            return cls(data=raw, frame_rate=sr)
        import av
        buf = io.BytesIO()
        with wave.open(buf, "wb") as tmp_wf:
            tmp_wf.setnchannels(ch)
            tmp_wf.setsampwidth(sw)
            tmp_wf.setframerate(sr)
            tmp_wf.writeframes(raw)
        buf.seek(0)
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        out_bytes = bytearray()
        with av.open(buf, mode="r") as container:
            for frame in container.decode(audio=0):
                for rf in resampler.resample(frame):
                    out_bytes.extend(bytes(rf.planes[0]))
            for rf in resampler.resample(None):
                out_bytes.extend(bytes(rf.planes[0]))
        return cls(data=bytes(out_bytes), frame_rate=SAMPLE_RATE)


def make_silent(duration_ms: int):
    if PydubAudioSegment is not None:
        return PydubAudioSegment.silent(duration=duration_ms, frame_rate=SAMPLE_RATE)
    return PCM16Segment.silent(duration=duration_ms, frame_rate=SAMPLE_RATE)


def load_wav(path_or_bio):
    if PydubAudioSegment is not None:
        return PydubAudioSegment.from_wav(path_or_bio)
    return PCM16Segment.from_wav(path_or_bio)


def make_pcm_segment(raw: bytes, frame_rate: int = 24000):
    if PydubAudioSegment is not None:
        return PydubAudioSegment(data=raw, sample_width=2, frame_rate=frame_rate, channels=1)
    return PCM16Segment(data=raw, frame_rate=frame_rate)


def load_gemini_config(config_path: Path | None) -> tuple[str, dict]:
    model = DEFAULT_MODEL
    hosts = {k: dict(v) for k, v in DEFAULT_GEMINI_HOSTS.items()}
    if config_path and config_path.exists():
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        tts = cfg.get("tts", {}).get("gemini", {})
        if tts.get("model"):
            model = tts["model"]
        for k, v in tts.get("hosts", {}).items():
            ku = k.upper()
            if ku in hosts:
                hosts[ku].update(v)
            else:
                hosts[ku] = dict(v)
    return model, hosts


def parse_script(script_path: Path, valid_speakers: set[str]) -> list[dict]:
    """Return list of sections, each containing ordered speaker turns."""
    sections: list[dict] = []
    cur_sec = {"title": "Intro", "turns": []}
    for raw in script_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sec_m = re.match(r"^\[SECTION:\s*(.+?)\]$", line, re.IGNORECASE)
        if sec_m:
            if cur_sec["turns"]:
                sections.append(cur_sec)
            cur_sec = {"title": sec_m.group(1).strip(), "turns": []}
            continue
        spk_m = re.match(r"^([A-Z]+):\s*(.+)$", line)
        if spk_m:
            spk = spk_m.group(1).upper()
            text = re.sub(r"\*([^*]+)\*", r"\1", spk_m.group(2).strip())
            if spk in valid_speakers and text:
                cur_sec["turns"].append({"speaker": spk, "text": text})
    if cur_sec["turns"]:
        sections.append(cur_sec)
    return sections


def chunk_section_turns(turns: list[dict], max_words: int = MAX_WORDS_PER_CALL) -> list[list[dict]]:
    chunks: list[list[dict]] = []
    cur: list[dict] = []
    cur_words = 0
    for t in turns:
        w = len(t["text"].split())
        if cur and cur_words + w > max_words:
            chunks.append(cur)
            cur = [t]
            cur_words = w
        else:
            cur.append(t)
            cur_words += w
    if cur:
        chunks.append(cur)
    return chunks


def trim_silence(seg, thresh: int = -45, min_len: int = 40):
    if pydub_detect_nonsilent is not None:
        ranges = pydub_detect_nonsilent(seg, min_silence_len=min_len, silence_thresh=thresh)
        if not ranges:
            return seg
        start = max(0, ranges[0][0] - 30)
        end = min(len(seg), ranges[-1][1] + 50)
        return seg[start:end]

    sr = seg.frame_rate
    step = max(1, int(sr * 0.01))
    amp_thresh = 32768.0 * (10.0 ** (thresh / 20.0))
    samples = seg.samples
    first_idx = None
    last_idx = None
    for i in range(0, len(samples), step):
        win = samples[i : i + step]
        if not win:
            continue
        rms = math.sqrt(sum(s * s for s in win) / len(win))
        if rms >= amp_thresh:
            if first_idx is None:
                first_idx = i
            last_idx = i + len(win)
    if first_idx is None or last_idx is None:
        return seg
    start_ms = max(0, int(first_idx * 1000 / sr) - 30)
    end_ms = min(len(seg), int(last_idx * 1000 / sr) + 50)
    return seg[start_ms:end_ms]


def normalize_dbfs(seg, target_dbfs: float = TARGET_DBFS):
    if seg.dBFS == float("-inf"):
        return seg
    return seg.apply_gain(target_dbfs - seg.dBFS)


def make_chord_cue(freqs: list[float], duration_ms: int, gain_db: float = -20.0):
    sr = SAMPLE_RATE
    n = int(sr * duration_ms / 1000.0)
    fade_n = min(n // 4, int(sr * 0.35))
    if np is not None:
        t = np.linspace(0, duration_ms / 1000.0, n, endpoint=False)
        sig = np.zeros(n, dtype=np.float64)
        for i, f in enumerate(freqs):
            delay = i * 0.055
            t_shift = np.maximum(0.0, t - delay)
            active = (t >= delay).astype(np.float64)
            env = active * (1.0 - np.exp(-t_shift * 18.0)) * np.exp(-t_shift * 1.45)
            sig += env * (0.75 * np.sin(2 * math.pi * f * t_shift) + 0.25 * np.sin(4 * math.pi * f * t_shift))
        sig[-fade_n:] *= np.linspace(1.0, 0.0, fade_n)
        peak = np.max(np.abs(sig)) or 1.0
        sig = (sig / peak) * 0.35
        pcm = (sig * 32767.0).astype(np.int16)
        seg = make_pcm_segment(pcm.tobytes(), frame_rate=sr)
        return normalize_dbfs(seg, gain_db)

    sig = [0.0] * n
    for i, f in enumerate(freqs):
        delay = i * 0.055
        delay_idx = int(delay * sr)
        w1 = 2.0 * math.pi * f
        w2 = 4.0 * math.pi * f
        for k in range(delay_idx, n):
            t_shift = k / sr - delay
            env = (1.0 - math.exp(-t_shift * 18.0)) * math.exp(-t_shift * 1.45)
            sig[k] += env * (0.75 * math.sin(w1 * t_shift) + 0.25 * math.sin(w2 * t_shift))
    for k in range(fade_n):
        idx = n - fade_n + k
        sig[idx] *= 1.0 - (k / max(1, fade_n - 1))
    peak = max((abs(x) for x in sig), default=1.0) or 1.0
    scale = (0.35 / peak) * 32767.0
    pcm = array("h", (max(-32768, min(32767, int(x * scale))) for x in sig))
    seg = PCM16Segment(samples=pcm, frame_rate=sr)
    return normalize_dbfs(seg, gain_db)


def format_vtt_ts(ms: int) -> str:
    hrs, rem = divmod(ms, 3600_000)
    mins, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{millis:03d}"


def _post_json(url: str, headers: dict, payload: dict, timeout: int = 180) -> tuple[int, dict, str]:
    if requests is not None:
        r = requests.post(url, headers=headers, json=payload, timeout=timeout)
        body_text = r.text
        data = r.json() if r.status_code < 400 else {}
        return r.status_code, data, body_text

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_text = resp.read().decode("utf-8")
            return resp.status, json.loads(raw_text), raw_text
    except urllib.error.HTTPError as err:
        err_text = err.read().decode("utf-8", errors="replace")
        return err.code, {}, err_text


def call_gemini_tts(
    api_key: str,
    model: str,
    turns: list[dict],
    hosts: dict,
    max_retries: int = 3,
):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    parts = [
        {
            "text": t["text"],
            "speechMetadata": {
                "speaker": hosts[t["speaker"]]["alias"],
                "style": hosts[t["speaker"]]["style"],
            },
        }
        for t in turns
    ]
    speaker_configs = [
        {
            "speaker": h["alias"],
            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": h["voice"]}},
        }
        for h in hosts.values()
    ]
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "multiSpeakerVoiceConfig": {
                    "speakerVoiceConfigs": speaker_configs
                }
            },
        },
    }

    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            status, data, body_text = _post_json(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                payload=payload,
                timeout=180,
            )
            if status == 429:
                wait = 22 * attempt
                print(f"  Rate limited (429), waiting {wait}s (attempt {attempt}/{max_retries})...", flush=True)
                time.sleep(wait)
                last_err = RuntimeError(f"429 Rate Limit: {body_text[:250]}")
                continue
            if status >= 500:
                wait = 6 * attempt
                print(f"  Server error ({status}), retrying in {wait}s...", flush=True)
                time.sleep(wait)
                last_err = RuntimeError(f"{status}: {body_text[:250]}")
                continue
            if status >= 400:
                raise RuntimeError(f"HTTP {status}: {body_text[:300]}")
            inline = data["candidates"][0]["content"]["parts"][0]["inlineData"]
            raw = base64.b64decode(inline["data"])
            if raw[:4] == b"RIFF" or "wav" in inline.get("mimeType", "").lower():
                seg = load_wav(io.BytesIO(raw))
            else:
                seg = make_pcm_segment(raw, frame_rate=24000)
            return normalize_dbfs(trim_silence(seg.set_frame_rate(SAMPLE_RATE).set_channels(1)), TARGET_DBFS)
        except Exception as exc:
            last_err = exc
            if attempt < max_retries:
                time.sleep(4 * attempt)
    raise RuntimeError(f"Gemini TTS failed after {max_retries} attempts: {last_err}")


def _syncsafe_encode(val: int) -> bytes:
    return bytes([
        (val >> 21) & 0x7F,
        (val >> 14) & 0x7F,
        (val >> 7) & 0x7F,
        val & 0x7F,
    ])


def _syncsafe_decode(b: bytes) -> int:
    return ((b[0] & 0x7F) << 21) | ((b[1] & 0x7F) << 14) | ((b[2] & 0x7F) << 7) | (b[3] & 0x7F)


def embed_id3_cover_jpg(mp3_path: Path, cover_path: Path) -> None:
    """Embed a JPEG cover as an ID3v2.3/2.4 APIC frame without requiring external tools."""
    img_bytes = cover_path.read_bytes()
    # APIC payload: encoding=0 (latin1), mime="image/jpeg\0", pic_type=3 (front cover), desc="\0", data
    apic_payload = b"\x00image/jpeg\x00\x03\x00" + img_bytes
    mp3_bytes = mp3_path.read_bytes()

    if mp3_bytes[:3] == b"ID3" and len(mp3_bytes) >= 10:
        ver_major = mp3_bytes[3]
        ver_minor = mp3_bytes[4]
        flags = mp3_bytes[5]
        old_size = _syncsafe_decode(mp3_bytes[6:10])
        old_body = mp3_bytes[10 : 10 + old_size]
        audio_rest = mp3_bytes[10 + old_size :]
        if ver_major == 4:
            frame_size = _syncsafe_encode(len(apic_payload))
        else:
            frame_size = len(apic_payload).to_bytes(4, "big")
        apic_frame = b"APIC" + frame_size + b"\x00\x00" + apic_payload
        new_body = old_body + apic_frame
        header = b"ID3" + bytes([ver_major, ver_minor, flags]) + _syncsafe_encode(len(new_body))
        mp3_path.write_bytes(header + new_body + audio_rest)
    else:
        frame_size = len(apic_payload).to_bytes(4, "big")
        apic_frame = b"APIC" + frame_size + b"\x00\x00" + apic_payload
        header = b"ID3\x03\x00\x00" + _syncsafe_encode(len(apic_frame))
        mp3_path.write_bytes(header + apic_frame + mp3_bytes)


def resolve_cover_path(args: argparse.Namespace) -> Path | None:
    if getattr(args, "cover", None) and args.cover.exists():
        return args.cover
    for cand in (Path("docs/cover-v2.jpg"), Path("docs/cover.jpg")):
        if cand.exists():
            return cand
    return None


def master_wav_to_mp3(master_wav: Path, out_mp3: Path, args: argparse.Namespace) -> None:
    cover_path = resolve_cover_path(args)
    if shutil.which("ffmpeg"):
        cmd = ["ffmpeg", "-y", "-i", str(master_wav)]
        if cover_path:
            cmd += [
                "-i", str(cover_path),
                "-map", "0:a:0", "-map", "1:v:0",
                "-af", "highpass=f=65,dynaudnorm=f=150:g=15:p=0.92",
                "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "44100", "-ac", "1",
                "-c:v", "copy", "-id3v2_version", "3",
                "-metadata:s:v", "title=Album cover",
                "-metadata:s:v", "comment=Cover (front)",
            ]
        else:
            cmd += [
                "-af", "highpass=f=65,dynaudnorm=f=150:g=15:p=0.92",
                "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "44100", "-ac", "1",
                "-id3v2_version", "3",
            ]
        cmd += [
            "-metadata", f"title={args.title}",
            "-metadata", f"artist={args.artist}",
            "-metadata", f"album={args.album}",
            "-metadata", f"date={args.date}",
            "-metadata", "genre=Podcast",
            str(out_mp3),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return

    import av
    with av.open(str(master_wav), mode="r") as in_c, av.open(str(out_mp3), mode="w") as out_c:
        in_s = in_c.streams.audio[0]
        out_c.metadata["title"] = args.title
        out_c.metadata["artist"] = args.artist
        out_c.metadata["album"] = args.album
        out_c.metadata["date"] = args.date
        out_c.metadata["genre"] = "Podcast"

        out_s = out_c.add_stream("libmp3lame", rate=44100)
        out_s.layout = "mono"
        out_s.bit_rate = 128000

        graph = av.filter.Graph()
        abuf = graph.add_abuffer(template=in_s)
        hp = graph.add("highpass", "f=65")
        dyn = graph.add("dynaudnorm", "f=150:g=15:p=0.92")
        aformat = graph.add("aformat", "sample_fmts=fltp:sample_rates=44100:channel_layouts=mono")
        asink = graph.add("abuffersink")
        abuf.link_to(hp)
        hp.link_to(dyn)
        dyn.link_to(aformat)
        aformat.link_to(asink)
        graph.configure()

        for frame in in_c.decode(in_s):
            graph.push(frame)
            while True:
                try:
                    f = asink.pull()
                    for pkt in out_s.encode(f):
                        out_c.mux(pkt)
                except (av.error.BlockingIOError, av.error.EOFError):
                    break

        graph.push(None)
        while True:
            try:
                f = asink.pull()
                for pkt in out_s.encode(f):
                    out_c.mux(pkt)
            except (av.error.BlockingIOError, av.error.EOFError):
                break

        for pkt in out_s.encode(None):
            out_c.mux(pkt)

    if cover_path:
        embed_id3_cover_jpg(out_mp3, cover_path)


def fallback_to_kokoro(args: argparse.Namespace, reason: str) -> None:
    print(f"WARNING: {reason} — falling back automatically to local Kokoro-82M.", flush=True)
    kokoro_script = Path(__file__).with_name("render_kokoro.py")
    cmd = [
        sys.executable, str(kokoro_script),
        "--config", str(args.config),
        "--script", str(args.script),
        "--out-mp3", str(args.out_mp3),
        "--title", args.title,
        "--artist", args.artist,
        "--album", args.album,
        "--date", args.date,
        "--speed", str(args.speed),
    ]
    subprocess.run(cmd, check=True)
    cover_path = resolve_cover_path(args)
    if cover_path and args.out_mp3.exists():
        embed_id3_cover_jpg(args.out_mp3, cover_path)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--script", required=True, type=Path)
    parser.add_argument("--out-mp3", required=True, type=Path)
    parser.add_argument("--config", type=Path, default=Path("config/show.json"))
    parser.add_argument("--cover", type=Path, default=None, help="JPEG show cover to embed into MP3 ID3 APIC tag")
    parser.add_argument("--title", default="Daily AI Briefing")
    parser.add_argument("--artist", default="Elena & Marcus (AI Hosts)")
    parser.add_argument("--album", default="Daily AI Briefing")
    parser.add_argument("--date", required=True)
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("--no-fallback", action="store_true")
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_TTS_KEY", "").strip()
    if not api_key:
        if args.no_fallback:
            raise SystemExit("ERROR: GEMINI_TTS_KEY is not set.")
        fallback_to_kokoro(args, "GEMINI_TTS_KEY not set")
        return

    model, hosts = load_gemini_config(args.config)
    sections = parse_script(args.script, set(hosts.keys()))
    total_turns = sum(len(s["turns"]) for s in sections)
    total_words = sum(len(t["text"].split()) for s in sections for t in s["turns"])

    # Build call plan: list of (section_idx, section_title, chunk_turns)
    plan: list[tuple[int, str, list[dict]]] = []
    for si, sec in enumerate(sections):
        for ch in chunk_section_turns(sec["turns"], MAX_WORDS_PER_CALL):
            plan.append((si, sec["title"], ch))

    print(
        f"Parsed {total_turns} turns ({total_words} words) across {len(sections)} sections "
        f"-> {len(plan)} Gemini TTS call(s) ({model}).",
        flush=True,
    )

    tmp_dir = args.out_mp3.parent / "_chunks_gemini"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    rendered_wavs: list[Path] = []
    t0 = time.time()
    try:
        for idx, (_si, sec_title, ch_turns) in enumerate(plan):
            wav_p = tmp_dir / f"seg_{idx:03d}.wav"
            if wav_p.exists() and wav_p.stat().st_size > 2000:
                print(f"  [{idx + 1}/{len(plan)}] Reusing cached {wav_p.name} ({sec_title})", flush=True)
            else:
                t_call = time.time()
                seg = call_gemini_tts(api_key, model, ch_turns, hosts)
                seg.export(str(wav_p), format="wav")
                print(
                    f"  [{idx + 1}/{len(plan)}] Rendered {len(seg)/1000:.1f}s ({sec_title}) in {time.time()-t_call:.1f}s",
                    flush=True,
                )
                if idx < len(plan) - 1:
                    time.sleep(RPM_SLEEP_SECS)
            rendered_wavs.append(wav_p)
    except Exception as exc:
        if args.no_fallback:
            raise
        fallback_to_kokoro(args, str(exc))
        return

    print(f"All Gemini TTS segments ready in {time.time()-t0:.1f}s. Mastering...", flush=True)

    intro_cue = make_chord_cue([261.63, 329.63, 392.00, 493.88], 2600, gain_db=-22.0)
    section_cue = make_chord_cue([293.66, 369.99, 440.00], 1200, gain_db=-26.0)
    outro_cue = make_chord_cue([261.63, 329.63, 392.00, 523.25], 3200, gain_db=-21.0)

    master = make_silent(300)
    master += intro_cue
    master += make_silent(250)

    chapters: list[dict] = []
    vtt_lines = ["WEBVTT", ""]
    last_sec = -1

    for idx, ((si, sec_title, ch_turns), wav_p) in enumerate(zip(plan, rendered_wavs)):
        if si != last_sec:
            if last_sec != -1:
                master += make_silent(550)
                master += section_cue
                master += make_silent(400)
            chapters.append({"startTime": round(len(master) / 1000.0, 2), "title": sec_title})
            last_sec = si
        else:
            master += make_silent(320)

        seg = load_wav(str(wav_p))
        seg_start = len(master)
        master += seg
        seg_dur = len(seg)

        # Estimate per-turn WebVTT cue timing proportionally by word count within the chunk
        ch_words = sum(max(1, len(t["text"].split())) for t in ch_turns)
        cursor_ms = seg_start
        for ti, t in enumerate(ch_turns):
            w = max(1, len(t["text"].split()))
            dur_ms = (seg_start + seg_dur - cursor_ms) if ti == len(ch_turns) - 1 else int(round(seg_dur * (w / ch_words)))
            end_ms = cursor_ms + max(200, dur_ms)
            vtt_lines.append(f"{format_vtt_ts(cursor_ms)} --> {format_vtt_ts(end_ms)}")
            vtt_lines.append(f"<v {hosts[t['speaker']]['alias']}>{t['text']}")
            vtt_lines.append("")
            cursor_ms = end_ms

    master += make_silent(500)
    master += outro_cue
    master += make_silent(400)

    master_wav = args.out_mp3.with_suffix(".master.wav")
    master.export(str(master_wav), format="wav")
    args.out_mp3.parent.mkdir(parents=True, exist_ok=True)
    master_wav_to_mp3(master_wav, args.out_mp3, args)
    master_wav.unlink(missing_ok=True)

    # Clean up temporary chunks
    for p in tmp_dir.glob("*.wav"):
        p.unlink(missing_ok=True)
    try:
        tmp_dir.rmdir()
    except OSError:
        pass

    args.out_mp3.with_suffix(".vtt").write_text("\n".join(vtt_lines), encoding="utf-8")
    args.out_mp3.with_name(args.out_mp3.stem + "_chapters.json").write_text(
        json.dumps({"version": "1.2.0", "chapters": chapters}, indent=2),
        encoding="utf-8",
    )

    dur_sec = len(master) / 1000.0
    size_mb = args.out_mp3.stat().st_size / (1024 * 1024)
    print(f"DONE (Gemini TTS): {args.out_mp3} | Duration: {int(dur_sec // 60)}m {int(dur_sec % 60):02d}s | Size: {size_mb:.2f} MB | Words: {total_words}")


if __name__ == "__main__":
    main()
