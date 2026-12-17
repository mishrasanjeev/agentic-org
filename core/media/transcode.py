# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Image EXIF stripping, audio 16 kHz mono WAV normalization, and video keyframe helpers."""

from __future__ import annotations

import array
import asyncio
import io
import math
import shutil
import struct
import tempfile
import wave
from pathlib import Path
from typing import Any

import structlog

logger = structlog.get_logger()

MAX_IMAGE_PIXELS = 36_000_000  # ~6000x6000 decompression-bomb ceiling
TARGET_AUDIO_SAMPLE_RATE = 16_000


def strip_image_exif(data: bytes, mime_type: str) -> tuple[bytes, dict[str, Any]]:
    """Re-encode raster images without EXIF/GPS/XMP metadata while preserving orientation."""
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(data)) as img:
        width, height = img.size
        if width * height > MAX_IMAGE_PIXELS:
            raise ValueError("Image pixel dimensions exceed safety limit")
        transposed = ImageOps.exif_transpose(img)
        width, height = transposed.size
        out = io.BytesIO()
        fmt_map = {
            "image/png": "PNG",
            "image/jpeg": "JPEG",
            "image/webp": "WEBP",
            "image/gif": "GIF",
        }
        target_fmt = fmt_map.get(mime_type, "PNG")
        if target_fmt == "JPEG" and transposed.mode not in ("RGB", "L"):
            clean_img = transposed.convert("RGB")
        elif target_fmt == "GIF":
            # Preserve simple single-frame or first-frame clean palette without comment blocks.
            clean_img = transposed.copy()
        else:
            # Copy raw pixel buffer into a fresh Image so all info/EXIF/XMP chunks are dropped.
            clean_img = Image.frombytes(transposed.mode, transposed.size, transposed.tobytes())

        save_kwargs: dict[str, Any] = {}
        if target_fmt == "JPEG":
            save_kwargs["quality"] = 92
            save_kwargs["optimize"] = True
        elif target_fmt == "WEBP":
            save_kwargs["quality"] = 90
        clean_img.save(out, format=target_fmt, **save_kwargs)
        return out.getvalue(), {
            "width": width,
            "height": height,
            "exif_stripped": True,
        }


def _resample_pcm16_mono(samples: array.array[int], src_rate: int, dst_rate: int) -> array.array[int]:
    """Linear resampler for 16-bit signed mono PCM samples using stdlib only."""
    if src_rate == dst_rate or not samples:
        return samples
    out_len = max(1, int(round(len(samples) * (dst_rate / float(src_rate)))))
    out = array.array("h", [0] * out_len)
    ratio = (len(samples) - 1) / float(max(out_len - 1, 1))
    for idx in range(out_len):
        pos = idx * ratio
        lo = int(math.floor(pos))
        hi = min(lo + 1, len(samples) - 1)
        frac = pos - lo
        interpolated = int(round(samples[lo] * (1.0 - frac) + samples[hi] * frac))
        out[idx] = max(-32768, min(32767, interpolated))
    return out


def _normalize_wav_stdlib(data: bytes) -> tuple[bytes, dict[str, Any]]:
    """Normalize uncompressed 8/16/32-bit PCM WAV bytes to 16 kHz mono 16-bit WAV."""
    with wave.open(io.BytesIO(data), "rb") as reader:
        channels = reader.getnchannels()
        sampwidth = reader.getsampwidth()
        framerate = reader.getframerate()
        nframes = reader.getnframes()
        comp = reader.getcomptype()
        if comp != "NONE" or channels < 1 or framerate < 1000:
            raise ValueError(f"Unsupported WAV compression or header (comp={comp}, rate={framerate})")
        raw_frames = reader.readframes(nframes)

    # Decode frames to 16-bit signed mono array.
    mono = array.array("h")
    frame_stride = sampwidth * channels
    total_frames = len(raw_frames) // frame_stride if frame_stride > 0 else 0
    for f_idx in range(total_frames):
        offset = f_idx * frame_stride
        acc = 0
        for c_idx in range(channels):
            c_off = offset + c_idx * sampwidth
            if sampwidth == 2:
                val = struct.unpack_from("<h", raw_frames, c_off)[0]
            elif sampwidth == 1:
                val = (raw_frames[c_off] - 128) << 8
            elif sampwidth == 4:
                val = struct.unpack_from("<i", raw_frames, c_off)[0] >> 16
            elif sampwidth == 3:
                b0, b1, b2 = raw_frames[c_off : c_off + 3]
                signed24 = b0 | (b1 << 8) | (b2 << 16)
                if signed24 & 0x800000:
                    signed24 -= 0x1000000
                val = signed24 >> 8
            else:
                raise ValueError(f"Unsupported PCM sample width: {sampwidth}")
            acc += val
        mono.append(max(-32768, min(32767, int(acc // channels))))

    resampled = _resample_pcm16_mono(mono, framerate, TARGET_AUDIO_SAMPLE_RATE)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(TARGET_AUDIO_SAMPLE_RATE)
        writer.writeframes(resampled.tobytes())

    duration_ms = int(round((len(resampled) / float(TARGET_AUDIO_SAMPLE_RATE)) * 1000.0))
    return buf.getvalue(), {
        "duration_ms": duration_ms,
        "sample_rate": TARGET_AUDIO_SAMPLE_RATE,
        "channels": 1,
        "normalized_format": "audio/wav",
    }


async def normalize_audio_to_wav16k(
    data: bytes,
    mime_type: str,
    *,
    timeout_seconds: float = 20.0,
) -> tuple[bytes, dict[str, Any]]:
    """Transcode WAV/WebM/Opus/MP3/M4A/Ogg/FLAC audio to canonical 16 kHz mono 16-bit PCM WAV."""
    if mime_type == "audio/wav":
        try:
            return await asyncio.to_thread(_normalize_wav_stdlib, data)
        except (wave.Error, ValueError, struct.error):
            # Compressed WAV subformat (e.g. mulaw/ADPCM) falls through to ffmpeg if available.
            pass

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise ValueError(
            f"Cannot transcode {mime_type} to 16 kHz PCM WAV without ffmpeg installed in runtime"
        )

    with tempfile.TemporaryDirectory(prefix="ag_audio_") as tmpdir:
        in_path = Path(tmpdir) / "input.media"
        out_path = Path(tmpdir) / "output.wav"
        await asyncio.to_thread(in_path.write_bytes, data)

        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-y",
            "-i",
            str(in_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(TARGET_AUDIO_SAMPLE_RATE),
            "-acodec",
            "pcm_s16le",
            "-f",
            "wav",
            str(out_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise ValueError("Audio transcoding timed out") from exc

        if proc.returncode != 0 or not out_path.exists():
            err_snippet = stderr.decode("utf-8", errors="replace")[:200]
            raise ValueError(f"Audio transcoding failed: {err_snippet}")

        wav_bytes = await asyncio.to_thread(out_path.read_bytes)
        return await asyncio.to_thread(_normalize_wav_stdlib, wav_bytes)


async def extract_video_preview(
    data: bytes,
    *,
    max_frames: int = 4,
    timeout_seconds: float = 25.0,
) -> tuple[list[bytes], bytes | None, dict[str, Any]]:
    """Extract up to ``max_frames`` JPEG keyframes and a 16 kHz mono WAV audio track from a video.

    Degrades gracefully to empty keyframes/audio when ``ffmpeg`` is absent so uploads
    still store safely in MediaVault.
    """
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return [], None, {"keyframes_extracted": 0, "has_audio_track": False}

    frames: list[bytes] = []
    audio_wav: bytes | None = None
    with tempfile.TemporaryDirectory(prefix="ag_video_") as tmpdir:
        tmp = Path(tmpdir)
        in_path = tmp / "input.video"
        await asyncio.to_thread(in_path.write_bytes, data)

        frame_pattern = str(tmp / "frame_%02d.jpg")
        proc_frames = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-y",
            "-i",
            str(in_path),
            "-vf",
            "fps=1,scale='min(1024,iw)':-2",
            "-frames:v",
            str(max(1, min(max_frames, 8))),
            frame_pattern,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(proc_frames.communicate(), timeout=timeout_seconds)
        except TimeoutError:
            proc_frames.kill()
            await proc_frames.wait()

        for frame_file in sorted(tmp.glob("frame_*.jpg"))[:max_frames]:
            frames.append(await asyncio.to_thread(frame_file.read_bytes))

        out_wav = tmp / "track.wav"
        proc_audio = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-y",
            "-i",
            str(in_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(TARGET_AUDIO_SAMPLE_RATE),
            "-acodec",
            "pcm_s16le",
            "-f",
            "wav",
            str(out_wav),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(proc_audio.communicate(), timeout=timeout_seconds)
            if proc_audio.returncode == 0 and out_wav.exists() and out_wav.stat().st_size > 44:
                audio_wav = await asyncio.to_thread(out_wav.read_bytes)
        except TimeoutError:
            proc_audio.kill()
            await proc_audio.wait()

    return frames, audio_wav, {
        "keyframes_extracted": len(frames),
        "has_audio_track": audio_wav is not None,
    }
