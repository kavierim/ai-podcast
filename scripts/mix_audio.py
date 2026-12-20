#!/usr/bin/env python3
"""Normalise the TTS speech, add intro/outro music and export MP3.

Pipeline: speech.wav (24 kHz PCM from gemini-4-live)
  1. loudness normalisation with ffmpeg (dynaudnorm + loudnorm)
  2. intro + outro music mixed via scripts/lisaa_musiikki.sh (ogg/opus)
  3. final MP3 (96 kbps mono) for GitHub Releases / web players

Usage: python scripts/mix_audio.py --speech-wav build/.../speech.wav --out-mp3 build/.../episode.mp3
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    print("+", " ".join(cmd), file=sys.stderr, flush=True)
    return subprocess.run(cmd, check=True, text=True, **kw)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--speech-wav", type=Path, required=True)
    ap.add_argument("--out-mp3", type=Path, required=True)
    args = ap.parse_args()

    if not shutil.which("ffmpeg"):
        print("ffmpeg puuttuu", file=sys.stderr)
        return 2

    work = args.out_mp3.parent
    work.mkdir(parents=True, exist_ok=True)
    norm_wav = work / "speech_norm.wav"
    ogg = work / "episode.ogg"

    # 1) loudness normalisation (same recipe as the local puhu.sh pipeline)
    run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(args.speech_wav),
        "-af", "dynaudnorm=f=500:g=31,loudnorm=I=-16:TP=-1.5:LRA=7",
        "-ar", "48000", "-ac", "1", str(norm_wav),
    ])

    # 2) intro/outro music
    script = ROOT / "scripts" / "lisaa_musiikki.sh"
    run(["bash", str(script), str(norm_wav), str(ogg)])

    # 3) MP3 for playback everywhere
    run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(ogg), "-c:a", "libmp3lame", "-b:a", "96k", "-ac", "1",
        "-metadata", "title=AI-podcast", "-metadata", "artist=Tekoälypodcast",
        str(args.out_mp3),
    ])
    dur = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(args.out_mp3)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    print(f"mix_audio: {args.out_mp3} ({float(dur):.1f} s, {args.out_mp3.stat().st_size} bytes)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
