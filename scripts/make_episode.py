#!/usr/bin/env python3
"""Build one AI-podcast episode: script -> speech -> mixed MP3 -> metadata.

Steps
  1. scripts/antigravity_teksti.py  (Gemini Antigravity agent writes the transcript,
     summary and new topic lines; checks source links)
  2. scripts/tts_live.py            (gemini-4-live reads the transcript in Finnish)
  3. scripts/mix_audio.py           (loudness normalisation + intro/outro + MP3)
  4. append new topics to data/podcast_aiheet.md
  5. write build/episode.json and print paths for the GitHub Actions workflow

Scheduling logic
  The workflow is triggered at 03:58/04:58/09:15 UTC (morning) and 12:45/13:45/15:15 UTC
  (afternoon). A scheduled run picks the slot from the Helsinki clock (before 14:30 ->
  aamu, later -> ilta) and only skips when that date+slot release already exists, so the
  extra safety crons and the winter/summer UTC offsets never double-publish, and a run
  that GitHub delayed by hours still fills a missing episode. workflow_dispatch always runs.

Usage:
  python scripts/make_episode.py --mode auto          # CI (schedule-aware)
  python scripts/make_episode.py --mode aamu --force   # manual run now
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

AIHEET = ROOT / "data" / "podcast_aiheet.md"


def log(msg: str) -> None:
    print(f"make_episode: {msg}", file=sys.stderr, flush=True)


def run(cmd: list[str], log_path: Path | None = None, timeout: int = 1800) -> int:
    """Run a command, streaming output to log_path (if given) and stderr tail."""
    log("+ " + " ".join(cmd))
    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8") as fh:
            proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, timeout=timeout)
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
        for line in tail:
            print("   " + line, file=sys.stderr)
    else:
        proc = subprocess.run(cmd, timeout=timeout)
    return proc.returncode


def set_output(**kv: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            for k, v in kv.items():
                fh.write(f"{k}={v}\n")
    log("outputs: " + json.dumps(kv, ensure_ascii=False))


def release_exists(tag: str) -> bool:
    """True if a GitHub release with this tag already exists (gh CLI + GH_TOKEN)."""
    try:
        r = subprocess.run(
            ["gh", "release", "view", tag, "--json", "tagName"],
            capture_output=True, text=True, timeout=60,
        )
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def decide_mode(
    requested: str, force: bool, now: dt.datetime | None = None
) -> tuple[str | None, dt.datetime]:
    """Pick the episode type.

    The workflow is scheduled every 30 minutes (cron '*/30 * * * *') because GitHub's
    scheduler can delay a cron by hours or drop it (seen 21.-22.12.2026: the 03:58/04:58
    UTC morning crons fired ~7.5 h late or not at all). The dense grid means some run
    always lands shortly after the slot opens. A scheduled run:
      * Helsinki 06:30-14:29 -> aamu (if that release is missing)
      * Helsinki 14:30-21:00 -> ilta (if that release is missing)
      * otherwise, or when the release already exists -> skip
    so every slot is published exactly once a day, year round, with no outside trigger.
    """
    now = now or dt.datetime.now(ZoneInfo("Europe/Helsinki"))
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if event == "schedule" and not force:
        minutes = now.hour * 60 + now.minute
        if 6 * 60 + 30 <= minutes < 14 * 60 + 30:
            mode = "aamu"
        elif 14 * 60 + 30 <= minutes <= 21 * 60:
            mode = "ilta"
        else:
            log(f"ajastettu ajo klo {now:%H:%M} on aikaikkunan ulkopuolella -> ohitetaan")
            return None, now
        tag = f"{now.date().isoformat()}-{mode}"
        if release_exists(tag):
            log(f"release {tag} on jo olemassa -> ohitetaan (kello {now:%H:%M})")
            return None, now
        log(f"ajastettu ajo klo {now:%H:%M} -> {mode} (release {tag} puuttuu)")
        return mode, now
    if requested in ("aamu", "ilta"):
        return requested, now
    return ("aamu" if now.hour < 12 else "ilta"), now


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=["auto", "aamu", "ilta"], default="auto")
    ap.add_argument("--force", action="store_true", help="aja myös ajastetun aikaikkunan ulkopuolella")
    ap.add_argument("--build-dir", type=Path, default=ROOT / "build")
    ap.add_argument(
        "--check", action="store_true",
        help="vain päätös: kirjoittaa outputs skip/mode ja poistuu (ei riippuvuuksia)",
    )
    args = ap.parse_args()

    mode, now = decide_mode(args.mode, args.force)
    if args.check:
        set_output(
            skip="true" if mode is None else "false",
            mode=mode or "",
            date=now.date().isoformat(),
        )
        return 0
    if mode is None:
        set_output(skip="true")
        return 0

    iso_date = now.date().isoformat()
    ymd = now.strftime("%Y%m%d")
    outdir = args.build_dir / mode
    outdir.mkdir(parents=True, exist_ok=True)
    suffix = " (iltapäivä)" if mode == "ilta" else ""
    label = "Iltapäivän" if mode == "ilta" else "Aamun"
    title = f"{label} AI-podcast {now:%d.%m.%Y}"

    # 1) transcript + summary + topics via the Antigravity managed agent
    text_cmd = [
        sys.executable, str(SCRIPTS / "antigravity_teksti.py"),
        "--outdir", str(outdir),
        "--aiheet", str(AIHEET),
        "--timeout", "2400",
    ]
    if mode == "ilta":
        text_cmd.append("--iltapaiva")
    rc = 1
    for attempt in (1, 2):
        rc = run(text_cmd, log_path=outdir / "text.log", timeout=2700)
        if rc == 0:
            break
        log(f"tekstin luonti epäonnistui (rc={rc}, yritys {attempt}/2)")
        if attempt == 1:
            time.sleep(30)
    if rc != 0:
        log(f"tekstin luonti epäonnistui kahdesti (rc={rc}); katso {outdir / 'text.log'}")
        return 1

    podcast = outdir / "ai_podcast.txt"
    summary = outdir / "ai_podcast_yhteenveto.txt"
    topics_new = outdir / "ai_podcast_aiheet_uudet.txt"
    for f in (podcast, summary, topics_new):
        if not f.is_file():
            log(f"puuttuva tiedosto: {f}")
            return 1

    # 2) speech with gemini-4-live
    wav = outdir / "speech.wav"
    rc = run([
        sys.executable, str(SCRIPTS / "tts_live.py"),
        "--text-file", str(podcast), "--out-wav", str(wav),
    ], log_path=outdir / "tts.log", timeout=3600)
    if rc != 0 or not wav.is_file():
        log(f"puhesynteesi epäonnistui (rc={rc}); katso {outdir / 'tts.log'}")
        return 1

    # 3) normalise + music + mp3
    base = f"ai_podcast_{ymd}_{mode}"
    mp3 = args.build_dir / f"{base}.mp3"
    rc = run([
        sys.executable, str(SCRIPTS / "mix_audio.py"),
        "--speech-wav", str(wav), "--out-mp3", str(mp3),
    ], log_path=outdir / "mix.log")
    if rc != 0 or not mp3.is_file():
        log(f"äänen miksaus epäonnistui (rc={rc}); katso {outdir / 'mix.log'}")
        return 1

    # 4) publishable artefacts
    summary_out = args.build_dir / f"yhteenveto_{ymd}_{mode}.md"
    script_out = args.build_dir / f"kasikirjoitus_{ymd}_{mode}.txt"
    shutil.copy2(summary, summary_out)
    shutil.copy2(podcast, script_out)

    # 5) remember handled topics (only after the episode audio exists)
    try:
        import antigravity_teksti as at  # type: ignore
        at.append_aiheet(AIHEET, now.date(), topics_new.read_text(encoding="utf-8"), suffix)
    except Exception as exc:  # noqa: BLE001
        log(f"varoitus: aiheiden lisäys epäonnistui: {exc}")

    meta = {
        "date": iso_date,
        "mode": mode,
        "tag": f"{iso_date}-{mode}",
        "title": title,
        "audio": mp3.name,
        "summary": summary_out.name,
        "script": script_out.name,
        "words": len(podcast.read_text(encoding="utf-8").split()),
    }
    (args.build_dir / "episode.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    set_output(
        skip="false", mode=mode, date=iso_date, tag=meta["tag"], title=title,
        audio=str(mp3), summary=str(summary_out), script=str(script_out),
        summary_name=summary_out.name, audio_name=mp3.name, script_name=script_out.name,
    )
    log(f"valmis: {mp3} ({mp3.stat().st_size} bytes), {meta['words']} sanaa")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
