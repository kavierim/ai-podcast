#!/usr/bin/env python3
"""Finnish podcast speech synthesis with the Gemini 4 Live model (gemini-4-live).

Uses the Gemini Live API (BidiGenerateContent over WebSocket) with
response_modalities=["AUDIO"]. The model reads the given text verbatim in Finnish.
The free tier of gemini-4-live is free of charge (no daily request cap); the only
limit is tokens-per-minute.

Usage:
    python scripts/tts_live.py --text-file build/aamu/ai_podcast.txt --out-wav build/aamu/speech.wav
Environment:
    GEMINI_API_KEY   (required)
    TTS_VOICE        prebuilt voice name, default "Charon"
    TTS_MODEL        default "gemini-4-live"
    TTS_TEMPO        tempo multiplier for ffmpeg atempo (pitch-preserving),
                     default "1.12"; 1.0 disables
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path

from google import genai

SAMPLE_RATE = 24000  # Live API output: raw 16-bit PCM, 24 kHz, mono, little-endian
DEFAULT_TEMPO = "1.12"

SYSTEM_INSTRUCTION = (
    "You are the voice of a Finnish AI news podcast. Read the user's text aloud "
    "verbatim in Finnish. Speak in a lively, brisk, up-tempo style: clearly faster "
    "than a slow news reader, with the energy and conversational spark of a popular "
    "morning-show host. Keep the delivery bright, friendly and upbeat, never solemn, "
    "heavy or drawn out. Keep every word clear and articulate. "
    "Do not add, omit, summarise or change any words. Do not read markup or tags. "
    "Start speaking right away and read to the very end of the text."
)


def log(msg: str) -> None:
    print(f"tts_live: {msg}", file=sys.stderr, flush=True)


def make_client(api_key: str) -> genai.Client:
    return genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})


async def synth(client: genai.Client, model: str, voice: str, text: str) -> bytes:
    config = {
        "response_modalities": ["AUDIO"],
        "system_instruction": SYSTEM_INSTRUCTION,
        "speech_config": {
            "voice_config": {"prebuilt_voice_config": {"voice_name": voice}},
            "language_code": "fi",
        },
    }
    pcm = bytearray()
    async with client.aio.live.connect(model=model, config=config) as session:
        await session.send_client_content(
            turns={"role": "user", "parts": [{"text": text}]},
            turn_complete=True,
        )
        async for msg in session.receive():
            sc = getattr(msg, "server_content", None)
            if sc and getattr(sc, "model_turn", None):
                for part in sc.model_turn.parts or []:
                    data = getattr(getattr(part, "inline_data", None), "data", None)
                    if data:
                        pcm += data
            if sc and getattr(sc, "turn_complete", False):
                break
    return bytes(pcm)


def write_wav(path: Path, pcm: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)


def apply_tempo(path: Path, tempo: float) -> bool:
    """Speed the speech up with ffmpeg atempo (pitch preserved), in place."""
    if abs(tempo - 1.0) <= 0.001 or not (0.5 <= tempo <= 2.0):
        return False
    if not shutil.which("ffmpeg"):
        log("ffmpeg puuttuu, atempo ohitetaan")
        return False
    tmp = path.with_suffix(".tempo.wav")
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(path), "-filter:a", f"atempo={tempo:.3f}",
            "-ar", str(SAMPLE_RATE), "-ac", "1", str(tmp),
        ],
        check=True,
    )
    tmp.replace(path)
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--text-file", type=Path, required=True)
    ap.add_argument("--out-wav", type=Path, required=True)
    ap.add_argument("--voice", default=os.environ.get("TTS_VOICE", "Charon"))
    ap.add_argument("--model", default=os.environ.get("TTS_MODEL", "gemini-4-live"))
    ap.add_argument(
        "--tempo", type=float, default=float(os.environ.get("TTS_TEMPO", DEFAULT_TEMPO))
    )
    ap.add_argument("--attempts", type=int, default=3)
    args = ap.parse_args()

    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        log("GEMINI_API_KEY puuttuu")
        return 2
    text = args.text_file.read_text(encoding="utf-8").strip()
    if not text:
        log(f"tyhjä teksti: {args.text_file}")
        return 2

    client = make_client(key)
    last_err: Exception | None = None
    for attempt in range(1, args.attempts + 1):
        t0 = time.time()
        try:
            pcm = asyncio.run(synth(client, args.model, args.voice, text))
            if len(pcm) < SAMPLE_RATE:  # < 0.5 s of audio -> treat as failure
                raise RuntimeError(f"liian lyhyt ääni: {len(pcm)} tavua")
            write_wav(args.out_wav, pcm)
            raw_dur = len(pcm) / 2 / SAMPLE_RATE
            tempo_used = args.tempo if apply_tempo(args.out_wav, args.tempo) else 1.0
            dur = raw_dur / tempo_used
            log(
                f"valmis {time.time() - t0:.1f} s: {dur:.1f} s ääntä, {len(text.split())} sanaa, "
                f"{dur / 60:.2f} min, malli={args.model}, ääni={args.voice}, "
                f"tempo={tempo_used:g} -> {args.out_wav}"
            )
            return 0
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            log(f"yritys {attempt}/{args.attempts} epäonnistui: {type(exc).__name__}: {exc}")
            if attempt < args.attempts:
                time.sleep(15 * attempt)
    log(f"puhesynteesi epäonnistui: {last_err}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
