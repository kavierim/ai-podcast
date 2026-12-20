#!/bin/bash
# Käyttö: lisaa_musiikki.sh <in.ogg> <out.ogg>
# Lisää intro- ja outromusiikin valmiiseen, hiljaisuuskorjattuun puheeseen.
# Ei muuta puheen hiljaisuuskorjausputkea; tämä on erillinen vaihe sen jälkeen.
# Ympäristö (valinnainen):
#   INTRO_MUSIC, OUTRO_MUSIC  tiedostopolut
#   INTRO_LEN (oletus 8), INTRO_OVERLAP (2)
#   OUTRO_LEN (oletus 8), OUTRO_OVERLAP (1.5)
#   MUSIC_BELOW_DB (oletus 6)  musiikki näin monta dB puhetta hiljaisempi
set -e
set +x

IN="$1"
OUT="$2"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
INTRO="${INTRO_MUSIC:-$DIR/assets/musiikki/intro.mp3}"
OUTRO="${OUTRO_MUSIC:-$DIR/assets/musiikki/outro.mp3}"

INTRO_LEN="${INTRO_LEN:-8}"
INTRO_OVERLAP="${INTRO_OVERLAP:-2}"
OUTRO_LEN="${OUTRO_LEN:-8}"
OUTRO_OVERLAP="${OUTRO_OVERLAP:-1.5}"
MUSIC_BELOW_DB="${MUSIC_BELOW_DB:-6}"

if [ -z "$IN" ] || [ -z "$OUT" ] || [ ! -f "$IN" ]; then
  echo "lisaa_musiikki.sh: usage: lisaa_musiikki.sh <in.ogg> <out.ogg>" >&2
  exit 1
fi
if [ ! -f "$INTRO" ]; then
  echo "lisaa_musiikki.sh: intro music not found: $INTRO" >&2
  exit 1
fi
if [ ! -f "$OUTRO" ]; then
  echo "lisaa_musiikki.sh: outro music not found: $OUTRO" >&2
  exit 1
fi

measure_lufs() {
  # Tulostaa integroidun LUFS-luvun (esim. -18.5). Epäonnistuessa tyhjä.
  ffmpeg -nostats -i "$1" -af ebur128=framelog=verbose -f null - 2>&1 \
    | awk 'BEGIN{s=0} /Summary/{s=1} s && $1=="I:"{gsub(/LUFS/,"",$2); print $2; exit}'
}

SPEECH_DUR="$(ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 "$IN")"
if [ -z "$SPEECH_DUR" ]; then
  echo "lisaa_musiikki.sh: could not read duration of $IN" >&2
  exit 1
fi

TIMES="$(INTRO_LEN="$INTRO_LEN" INTRO_OVERLAP="$INTRO_OVERLAP" \
  OUTRO_LEN="$OUTRO_LEN" OUTRO_OVERLAP="$OUTRO_OVERLAP" SPEECH_DUR="$SPEECH_DUR" \
  python3 - <<'PY'
import os, sys
intro_len = float(os.environ["INTRO_LEN"])
intro_overlap = float(os.environ["INTRO_OVERLAP"])
outro_len = float(os.environ["OUTRO_LEN"])
outro_overlap = float(os.environ["OUTRO_OVERLAP"])
speech_dur = float(os.environ["SPEECH_DUR"])
if intro_len <= intro_overlap or outro_len <= outro_overlap or speech_dur <= 0:
    sys.exit("lisaa_musiikki.sh: invalid durations")
speech_delay = intro_len - intro_overlap
outro_start = speech_delay + speech_dur - outro_overlap
if outro_start < 0:
    outro_start = 0
# adelay wants milliseconds; keep integer ms for filter syntax.
print(f"{speech_delay:.3f} {int(round(speech_delay*1000))} {outro_start:.3f} {int(round(outro_start*1000))} {intro_len-intro_overlap:.3f} {outro_len-2:.3f}")
PY
)"
# shellcheck disable=SC2086
set -- $TIMES
SPEECH_DELAY_S="$1"
SPEECH_DELAY_MS="$2"
OUTRO_START_S="$3"
OUTRO_START_MS="$4"
INTRO_FADE_ST="$5"
OUTRO_FADEOUT_ST="$6"

SPEECH_LUFS="$(measure_lufs "$IN" || true)"
INTRO_LUFS="$(measure_lufs "$INTRO" || true)"
OUTRO_LUFS="$(measure_lufs "$OUTRO" || true)"

GAINS="$(SPEECH_LUFS="${SPEECH_LUFS:-}" INTRO_LUFS="${INTRO_LUFS:-}" \
  OUTRO_LUFS="${OUTRO_LUFS:-}" MUSIC_BELOW_DB="$MUSIC_BELOW_DB" python3 - <<'PY'
import os
below = float(os.environ["MUSIC_BELOW_DB"])
fallback = -13.0  # typistetty arvio, jos mittaaminen epäonnistuu

def gain(music):
    speech = os.environ.get("SPEECH_LUFS", "").strip()
    if speech and music:
        try:
            return (float(speech) - below) - float(music)
        except ValueError:
            return fallback
    return fallback

intro = os.environ.get("INTRO_LUFS", "").strip()
outro = os.environ.get("OUTRO_LUFS", "").strip()
ig = gain(intro)
og = gain(outro)
print(f"{ig:.2f} {og:.2f}")
PY
)"
set -- $GAINS
INTRO_GAIN="$1"
OUTRO_GAIN="$2"

if [ "$OUT" = "$IN" ]; then
  TMP_OUT="$(mktemp --suffix=.ogg)"
else
  TMP_OUT="$OUT"
  mkdir -p "$(dirname "$OUT")"
fi

echo "lisaa_musiikki.sh: speech=${SPEECH_DUR}s delay=${SPEECH_DELAY_S}s outro_at=${OUTRO_START_S}s speech_lufs=${SPEECH_LUFS:-?} intro_gain=${INTRO_GAIN}dB outro_gain=${OUTRO_GAIN}dB" >&2

# Musiikki tasataan puhetta hiljaisemmaksi, mono 48 kHz.
# dropout_transition=0 estää puheen tason hypähtämisen, kun intro loppuu.
ffmpeg -y -loglevel error \
  -i "$IN" -i "$INTRO" -i "$OUTRO" \
  -filter_complex "\
[1:a]aresample=48000,aformat=channel_layouts=mono,atrim=0:${INTRO_LEN},asetpts=PTS-STARTPTS,afade=t=in:st=0:d=0.05,afade=t=out:st=${INTRO_FADE_ST}:d=${INTRO_OVERLAP},volume=${INTRO_GAIN}dB[intro];\
[2:a]aresample=48000,aformat=channel_layouts=mono,atrim=0:${OUTRO_LEN},asetpts=PTS-STARTPTS,afade=t=in:st=0:d=${OUTRO_OVERLAP},afade=t=out:st=${OUTRO_FADEOUT_ST}:d=2,volume=${OUTRO_GAIN}dB,adelay=${OUTRO_START_MS}:all=1[outro];\
[0:a]aresample=48000,aformat=channel_layouts=mono,adelay=${SPEECH_DELAY_MS}:all=1[speech];\
[intro][speech][outro]amix=inputs=3:duration=longest:dropout_transition=0:normalize=0[a]" \
  -map "[a]" -c:a libopus -b:a 32k -ac 1 -ar 48000 "$TMP_OUT"

if [ "$TMP_OUT" != "$OUT" ]; then
  mv -f "$TMP_OUT" "$OUT"
fi

echo "$OUT"
