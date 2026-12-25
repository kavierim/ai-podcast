#!/usr/bin/env python3
"""Finnish podcast speech synthesis with the Gemini 4 Live model (gemini-4-live).

Uses the Gemini Live API (BidiGenerateContent over WebSocket) with
response_modalities=["AUDIO"]. The model reads the given text verbatim in Finnish.
The free tier of gemini-4-live is free of charge (no daily request cap); the only
limit is tokens-per-minute.

The text is split at sentence boundaries into short chunks (max --max-chars per
request) and each chunk is synthesised in its own Live session. A single long
request can come back truncated (the model ends the turn early - seen 21.12.2026:
1204 words -> 33 s of audio), so every chunk is checked against the duration
expected from its character count and re-synthesised when it is clearly short.
The chunk PCMs are concatenated with a short pause between them.

Usage:
    python scripts/tts_live.py --text-file build/aamu/ai_podcast.txt --out-wav build/aamu/speech.wav
Environment:
    GEMINI_API_KEY   (required)
    TTS_VOICE        prebuilt voice name, default "Charon"
    TTS_MODEL        default "gemini-4-live"
    TTS_TEMPO        tempo multiplier for ffmpeg atempo (pitch-preserving),
                     default "1.12"; "1.0" = no atempo at all. Optional
                     --tempo-max enables adaptive raising up to that value
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path

from google import genai

SAMPLE_RATE = 24000  # Live API output: raw 16-bit PCM, 24 kHz, mono, little-endian
DEFAULT_TEMPO = "1.12"
DEFAULT_MAX_CHARS = 420
CHARS_PER_SEC = 24.0  # measured Finnish read rate at tempo 1.0 (11 410 chars / 470 s)
TARGET_OUT_CHARS_PER_SEC = 22.0  # desired final pace after atempo (~7-9 min episode)
MIN_DURATION_RATIO = 0.62  # audio must cover at least this share of the estimate
PAUSE_MS = 250  # silence inserted between chunks

SYSTEM_INSTRUCTION = """ROLE:
You are the native Finnish host of a modern AI news podcast.

STRICT EXECUTION RULES:
- Treat every user message strictly as a script to be read aloud verbatim in Finnish.
- Start reading immediately. Never greet, acknowledge, comment, or add filler words.
- Do not add, omit, summarize, or alter any words from the provided text.

VOICE & DELIVERY:
- Tone: Warm, clear, and conversational, with a light, friendly smile in your voice.
- Pacing: Natural, steady, and unhurried. Keep your delivery smooth and relaxed so every word sounds clean and resonant.
- Clarity: Articulate clearly with natural, controlled emphasis—avoid over-exaggerating pitch or rushing through sentences.

LANGUAGE & PRONUNCIATION:
- Speak natural, native-level Finnish with authentic Finnish intonation and no foreign accent.
- Pronounce English tech and AI terms (models, companies, acronyms) smoothly and naturally, just as a Finnish tech journalist would when speaking Finnish."""


def log(msg: str) -> None:
    print(f"tts_live: {msg}", file=sys.stderr, flush=True)


def make_client(api_key: str) -> genai.Client:
    return genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})


def split_into_chunks(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> list[str]:
    """Split text at sentence boundaries into chunks of at most ~max_chars."""
    units: list[str] = []
    for para in re.split(r"\n+", text):
        para = re.sub(r"<\s*short\s+pause\s*>", "...", para, flags=re.IGNORECASE).strip()
        if not para:
            continue
        # Merge standalone ellipsis pauses onto the previous unit instead of sending an isolated "..." chunk.
        if re.fullmatch(r"[.…\s]+", para):
            if units and not units[-1].rstrip().endswith(("...", "…")):
                units[-1] = f"{units[-1].rstrip()} ..."
            continue
        for sent in re.split(r"(?<=[.!?…])\s+", para):
            sent = sent.strip()
            if not sent:
                continue
            if re.fullmatch(r"[.…\s]+", sent):
                if units and not units[-1].rstrip().endswith(("...", "…")):
                    units[-1] = f"{units[-1].rstrip()} ..."
                continue
            if len(sent) <= max_chars:
                units.append(sent)
                continue
            # Very long sentence: hard-split on spaces/commas into <= max_chars pieces.
            rest = sent
            while len(rest) > max_chars:
                cut = rest.rfind(" ", 0, max_chars)
                if cut < max_chars // 2:
                    cut = max_chars
                units.append(rest[:cut].strip())
                rest = rest[cut:].strip()
            if rest:
                units.append(rest)

    chunks: list[str] = []
    cur = ""
    for unit in units:
        if cur and len(cur) + 1 + len(unit) > max_chars:
            chunks.append(cur)
            cur = unit
        else:
            cur = f"{cur} {unit}".strip() if cur else unit
    if cur:
        chunks.append(cur)
    return chunks


async def synth_once(client: genai.Client, model: str, voice: str, text: str) -> bytes:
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


def pcm_duration(pcm: bytes) -> float:
    return len(pcm) / 2 / SAMPLE_RATE


def expected_duration(text: str) -> float:
    return len(text) / CHARS_PER_SEC


def synth_chunk(
    client: genai.Client,
    model: str,
    voice: str,
    text: str,
    idx: int,
    total: int,
    attempts: int = 3,
) -> bytes:
    """Synthesise one chunk, retrying when the returned audio is clearly truncated."""
    want = expected_duration(text)
    best = b""
    for attempt in range(1, attempts + 1):
        try:
            pcm = asyncio.run(synth_once(client, model, voice, text))
        except Exception as exc:  # noqa: BLE001
            log(f"osa {idx}/{total}: yritys {attempt}/{attempts} virhe: {type(exc).__name__}: {exc}")
            time.sleep(5 * attempt)
            continue
        got = pcm_duration(pcm)
        if len(pcm) > len(best):
            best = pcm
        if got >= MIN_DURATION_RATIO * want:
            log(
                f"osa {idx}/{total}: {got:.1f} s (odotus {want:.1f} s), yritys {attempt}, "
                f"{len(text)} merkkiä"
            )
            return pcm
        log(
            f"osa {idx}/{total}: liian lyhyt {got:.1f} s / odotus {want:.1f} s "
            f"(yritys {attempt}/{attempts}) -> uudelleen"
        )
        time.sleep(5 * attempt)
    if pcm_duration(best) >= 0.85 * want:
        log(
            f"osa {idx}/{total}: hyväksytään paras yritys {pcm_duration(best):.1f} s / odotus {want:.1f} s"
        )
        return best
    raise RuntimeError(
        f"osan {idx}/{total} synteesi katkesi: {pcm_duration(best):.1f} s, odotus {want:.1f} s"
    )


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
        "--tempo", type=float, default=float(os.environ.get("TTS_TEMPO", DEFAULT_TEMPO)),
        help="kiinteä atempo-kerroin; 1.0 = ei nopeutusta",
    )
    ap.add_argument(
        "--tempo-max", type=float, default=None,
        help="valinnainen adaptiivinen katto: jos > --tempo, tempo nousee hitaille "
             "paloille tähän asti (oletus: kiinteä --tempo)",
    )
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    ap.add_argument("--attempts", type=int, default=3)
    args = ap.parse_args()

    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        log("GEMINI_API_KEY puuttuu")
        return 2
    text = re.sub(
        r"<\s*short\s+pause\s*>",
        "...",
        args.text_file.read_text(encoding="utf-8"),
        flags=re.IGNORECASE,
    ).strip()
    if not text:
        log(f"tyhjä teksti: {args.text_file}")
        return 2

    chunks = split_into_chunks(text, args.max_chars)
    if not chunks:
        log("tekstistä ei saatu palasia")
        return 2
    log(f"{len(text)} merkkiä, {len(text.split())} sanaa -> {len(chunks)} palasta")

    client = make_client(key)
    t0 = time.time()
    pcm_all = bytearray()
    pause = b"\x00\x00" * int(SAMPLE_RATE * PAUSE_MS / 1000)
    try:
        for i, chunk in enumerate(chunks, 1):
            pcm = synth_chunk(client, args.model, args.voice, chunk, i, len(chunks), args.attempts)
            if pcm_all:
                pcm_all += pause
            pcm_all += pcm
    except Exception as exc:  # noqa: BLE001
        log(f"puhesynteesi epäonnistui: {type(exc).__name__}: {exc}")
        return 1

    write_wav(args.out_wav, bytes(pcm_all))
    raw_dur = pcm_duration(bytes(pcm_all))
    raw_rate = len(text) / raw_dur
    # Fixed tempo by default (TTS_TEMPO). Adaptive raising only when --tempo-max is
    # given and larger: gemini-4-live reads the short chunks slower (~16 chars/s)
    # than a whole episode (~24 chars/s). TTS_TEMPO=1.0 means no atempo at all.
    if args.tempo <= 1.0:
        tempo_target = 1.0
    elif args.tempo_max and args.tempo_max > args.tempo:
        tempo_target = min(max(args.tempo, TARGET_OUT_CHARS_PER_SEC / raw_rate), args.tempo_max)
    else:
        tempo_target = args.tempo
    log(f"lukunopeus {raw_rate:.1f} merkkiä/s -> tempo {tempo_target:.2f}")
    tempo_used = tempo_target if apply_tempo(args.out_wav, tempo_target) else 1.0
    dur = raw_dur / tempo_used
    words = len(text.split())
    want_total = expected_duration(text) / tempo_used
    if dur < MIN_DURATION_RATIO * want_total:
        log(
            f"ääni on liian lyhyt koko tekstiin: {dur:.1f} s, odotus ~{want_total:.0f} s, "
            f"{words} sanaa -> hylätään"
        )
        return 1
    log(
        f"valmis {time.time() - t0:.1f} s: {dur:.1f} s ääntä, {words} sanaa, "
        f"{dur / 60:.2f} min, {len(chunks)} palasta, malli={args.model}, ääni={args.voice}, "
        f"tempo={tempo_used:g} -> {args.out_wav}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
