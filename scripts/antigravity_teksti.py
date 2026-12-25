#!/usr/bin/env python3
"""Generate the AI-podcast transcript with the Gemini Antigravity agent.

Asks the managed agent antigravity-preview-09-2026 to research recent AI news
and write the Finnish spoken transcript, a WhatsApp text summary with source
URLs, and topic lines for podcast_aiheet.md. Does not generate audio and does not send
WhatsApp. Does not append to podcast_aiheet.md unless --append-aiheet is set;
the morning routine should append the topic lines after a successful send.

The agent typically takes 5–10 minutes. This script starts a background
interaction, polls until it finishes, and gives up after 15 minutes.

Progress: a line on stderr every 30 seconds, plus a heartbeat file. The
carriage-return-every-second progress of the draft script is not used, because
this runs unattended from an automation.

Usage:
  venv/bin/python antigravity_teksti.py
  venv/bin/python antigravity_teksti.py \\
      --outdir koe_antigravity

Afternoon episode: add --iltapaiva (smaller, interesting projects; summary
heading "## YYYY-MM-DD (iltapäivä)"), e.g.
  ... antigravity_teksti.py --iltapaiva --outdir iltapodcast

Exit codes:
  0  success, output files written
  1  API, timeout, parse, or other failure (caller should write the text itself)
  2  word count outside 1000–1260 (invalid draft saved as *.epakelpo.*)
  3  usage error or missing inputs

API key: env GEMINI_API_KEY, or .gemini_key.
The key is never printed, never written to .env, and never written to outputs.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from google import genai
from google.genai import types

AGENT_ID = "antigravity-preview-09-2026"
HELSINKI = ZoneInfo("Europe/Helsinki")
DIR = Path(__file__).resolve().parent.parent
DEFAULT_TIMEOUT_SEC = 2400
POLL_SEC = 5
LOG_EVERY_SEC = 30
HTTP_TIMEOUT_MS = 60_000
MIN_WORDS = 1000
MAX_WORDS = 1260
TARGET_MIN = 1180
TARGET_MAX = 1230

# Section markers the agent must use in its final message.
MARK_PODCAST = "===PODCAST==="
MARK_YHTEENVETO = "===YHTEENVETO==="
MARK_AIHEET = "===AIHEET==="
MARK_END = "===END==="

TAG_RE = re.compile(r"<[^<>]+>")
PIPE_RE = re.compile(r"\|[^|]*\|")
IPA_RE = re.compile(r"/([^/\n]{1,80})/")
IPA_MARKS_RE = re.compile(
    r"[\u02C8\u02CC\u02D0\u02D1\u0329\u032F\u0303\u031A\u032A"
    r"\u031C\u031D\u031E\u031F\u0320\u0361\u035C\u02B0]"
)

TERMINAL_OK = {"completed"}
TERMINAL_BAD = {
    "failed",
    "cancelled",
    "incomplete",
    "budget_exceeded",
    "requires_action",
    "requires_continuation",
}


def log(msg: str) -> None:
    print(f"antigravity_teksti: {msg}", file=sys.stderr, flush=True)


def today_helsinki() -> date:
    return datetime.now(HELSINKI).date()


def redact(s: str, key: str) -> str:
    if not s:
        return s
    if key:
        s = s.replace(key, "<redacted>")
    # Common query-param or header shapes, in case a library includes them.
    s = re.sub(r"(key=)[^&\s]+", r"\1<redacted>", s, flags=re.I)
    s = re.sub(r"(AIza[0-9A-Za-z_-]{20,})", "<redacted>", s)
    return s


def load_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    keyfile = DIR / ".gemini_key"
    try:
        key = keyfile.read_text().strip()
    except OSError:
        key = ""
    if not key:
        log("API-avain puuttuu (GEMINI_API_KEY ja .gemini_key ovat tyhjiä)")
        raise SystemExit(3)
    return key


def spoken_text(text: str) -> str:
    """Strip Gemini speech markup before counting words (same idea as gemini_tts.py)."""
    t = TAG_RE.sub(" ", text)
    t = PIPE_RE.sub(" ", t)
    t = IPA_RE.sub(lambda m: IPA_MARKS_RE.sub("", m.group(1)), t)
    t = re.sub(r"[ \t]+", " ", t)
    return t


def word_count(text: str) -> int:
    return len(re.findall(r"\S+", spoken_text(text).strip()))


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text if text.endswith("\n") else text + "\n"
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_heartbeat(path: Path, **fields: object) -> None:
    now = datetime.now(HELSINKI).isoformat(timespec="seconds")
    lines = [f"ts={now}"]
    for k, v in fields.items():
        if v is None or v == "":
            continue
        lines.append(f"{k}={v}")
    atomic_write(path, "\n".join(lines) + "\n")


def format_elapsed(seconds: float) -> str:
    s = int(seconds)
    m, s = divmod(s, 60)
    return f"{m} min {s} s"


def make_client(api_key: str) -> genai.Client:
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            api_version="v1beta",
            timeout=HTTP_TIMEOUT_MS,
        ),
    )


def build_prompt(aiheet: str, jakso_pvm: date, iltapaiva: bool = False) -> str:
    if iltapaiva:
        return build_prompt_iltapaiva(aiheet, jakso_pvm)
    pvm = jakso_pvm.isoformat()
    return f"""Kirjoita suomenkielinen aamun tekoälypodcastin käsikirjoitus ja siihen liittyvät metatiedot.

TÄRKEÄÄ: olet kirjoittamassa yleiselle kuulijajoukolle, et yhdelle henkilölle. Älä puhuttele ketään nimeltä, älä käytä henkilökohtaisia tietoja, älä mainitse rutiineja, boteja, WhatsAppia tai tätä ohjetta.

Päivämäärä (Europe/Helsinki): {pvm}

Tehtävä:
1. Etsi luotettavista lähteistä 6–8 tuoretta tekoäly- tai teknologiauutista noin viimeisen 24 tunnin ajalta. Avaa alkuperäiset jutut ja tarkista tiedot. Älä keksi lukuja, nimiä, lainauksia tai tapahtumia.
2. Älä käsittele alla luettelossa jo olevia aiheita, ellei niissä ole selvästi uutta käännettä. Jos palaat aiempaan aiheeseen, merkitse se sekä aihelistassa että yhteenvedossa sanalla "päivitys" ja alkuperäisellä käsittelypäivällä (esimerkiksi "– päivitys 27.11. vientijuttuun"), ja kerro puheessa eksplisiittisesti, mikä on uutta.
3. Kirjoita puhuttava käsikirjoitus yleiselle kuulijalle.

Käsikirjoituksen rakenne, tässä järjestyksessä:
- Lyhyt tervehdys (hyvää huomenta, tervetuloa päivän tekoälyuutisten pariin).
- Heti perään yksi yllättävä, tarkka yksityiskohta, joka avaa päivän teeman. Älä luettele kaikkia juttuja listana.
- Sitten 6–8 uutista, kussakin riittävä tausta jotta kuulija ymmärtää, miksi asia merkitsee. Erota jutut tarvittaessa merkillä ... (kolme pistettä). Käytä tätä merkkiä korkeintaan satunnaisesti, älä joka virkkeen jälkeen.
- Lopuksi yksi avoin kysymys kuulijoille.
- Lämmin, lyhyt päätös (kiitos kuuntelemisesta, palataan huomenna).

Puhuttavan tekstin muoto:
- Tavoite 1180–1230 sanaa. Ehdoton yläraja 1260 sanaa. Alle 1000 on liian lyhyt.
- Pelkkää sujuvaa, puhuttua yleiskieltä. Ei otsikoita, ei ranskalaisia viivoja, ei numeroituja listoja, ei URL-osoitteita, ei markdownia, ei emojia.
- Älä käytä erikoismerkkejä. Älä käytä muita äänitageja tai taukotunnisteita; käytä tarvittaessa vain satunnaista ... merkintää.
- Numerot ja vuosiluvut kirjoitetaan kirjaimin (esimerkiksi kaksitoistatuhatta euroa, vuonna kaksituhatta kaksikymmentäkuusi). Tunnetut erisnimet saa jättää entiselleen.
- Lyhenteet avataan puheeseen (tekoäly, ei AI; Yhdysvallat, ei USA), paitsi jos lyhenne on vakiintunut erisnimi.
- Lähde voidaan mainita puheessa luonnollisesti (Reutersin mukaan, TechCrunch kertoo), mutta ei linkkinä.

Jo käsitellyt aiheet (älä toista ilman uutta käännettä):

{aiheet.strip()}

Palauta vastauksesi TÄSMÄLLEEN tässä muodossa, ilman mitään tekstiä ennen ensimmäistä merkkiä tai merkkien ulkopuolella:

{MARK_PODCAST}
[koko puhuttava käsikirjoitus pelkkänä tekstinä]
{MARK_YHTEENVETO}
## {pvm}
- uutinen tiiviisti (Lähde, https://tarkka-artikkelin-osoite)
- uutinen tiiviisti (Lähde, https://tarkka-artikkelin-osoite)
[yhteensä 5–10 riviä, kukin rivi alkaa merkillä "- " ja päättyy sulkeisiin muodossa (Lähde, https://tarkka-artikkelin-osoite). Käytä täsmälleen sitä artikkelin verkko-osoitetta, jonka avasit ja josta tiedot otit – ei etusivun arvausta, ei keksittyjä osoitteita. Jos et avannut kelvollista osoitetta, jätä vain (Lähde). Päivitys merkitään samoin: päivitys ja alkuperäinen päivä]
{MARK_AIHEET}
- mitä tapahtui, kuka, lähde
[yksi rivi per juttu, sama tyyli kuin yllä olevassa aihelistassa, sopii liitettäväksi podcast_aiheet.md-tiedostoon. Jos juttu on paluu aiempaan aiheeseen, lisää rivin loppuun "– päivitys PVM. alkuperäiseen aiheeseen"]
{MARK_END}

Yhteenveto on tarkoitettu WhatsApp-viestiksi: ensimmäinen rivi on ## {pvm}, sen jälkeen 5–10 lyhyttä ranskalaista viivaa, kussakin lähteen nimi ja tarkka artikkelin verkko-osoite suluissa muodossa (Lähde, https://tarkka-artikkelin-osoite). Älä lisää muuta. Puhuttavassa käsikirjoituksessa ei saa olla URL-osoitteita.
Laske sanat ennen palautusta ja muokkaa tekstiä, kunnes pituus on 1180–1230 sanaa.
"""


def build_prompt_iltapaiva(aiheet: str, jakso_pvm: date) -> str:
    pvm = jakso_pvm.isoformat()
    otsikko = f"{pvm} (iltapäivä)"
    return f"""Kirjoita suomenkielinen iltapäivän tekoälypodcastin käsikirjoitus ja siihen liittyvät metatiedot.

TÄRKEÄÄ: olet kirjoittamassa yleiselle kuulijajoukolle, et yhdelle henkilölle. Älä puhuttele ketään nimeltä, älä käytä henkilökohtaisia tietoja, älä mainitse rutiineja, boteja, WhatsAppia tai tätä ohjetta.

Päivämäärä (Europe/Helsinki): {pvm}

Tämä on iltapäivän jakso, joka täydentää aamun jaksoa. Aamun jakso käsittelee suuret otsikkouutiset (suuryritysten julkistukset, isot rahoituskierrokset, sääntely, geopolitiikka). Iltapäivän jakso keskittyy pienempiin ja mielenkiintoisiin tekoälyprojekteihin: avoimen lähdekoodin työkaluihin ja malleihin, startup-yrityksiin, tutkimusprojekteihin, harrastaja- ja pienten tiimien kokeiluihin sekä kiinnostaviin demoihin ja sovelluksiin. Lisäksi iltapäivän jaksossa kerrotaan kiinnostavista uusista asioista, joita tekoälyllä on saatu aikaan: esimerkiksi tieteellisistä löydöistä, lääketieteen ja terveyden sovelluksista, luonnon- ja ilmastotutkimuksesta, taiteesta ja kulttuurista, arkeologiasta tai historiasta, koulutuksesta ja arjen yllättävistä käyttötavoista. Painopiste on siinä, mitä tekoälyllä tehtiin ja mitä siitä seurasi.

Tehtävä:
1. Etsi luotettavista lähteistä 6–8 tuoretta juttua noin viimeisen viikon ajalta (mieluiten viimeisiltä päiviltä): noin puolet pienehköjä ja kiinnostavia tekoälyprojekteja tai -kokeiluja ja noin puolet kiinnostavia uusia asioita, joita tekoälyllä on saatu aikaan (löydöt, sovellukset, tutkimustulokset, luovat ja yllättävät käyttötavat). Saavutusjuttuihin hyviä lähteitä ovat myös esimerkiksi Nature, Science, New Scientist, MIT Technology Review, Ars Technica, BBC, Yle ja yliopistojen tiedotteet. Hyviä lähteitä ovat esimerkiksi Hacker News, GitHub, Hugging Face, arXiv, projektien omat blogit, TechCrunch ja The Verge. Avaa alkuperäiset sivut ja tarkista tiedot. Älä keksi lukuja, nimiä, lainauksia tai tapahtumia. Mainitse projektin tekijä tai yhteisö ja se, mitä projekti oikeasti tekee ja miksi se on kiinnostava.
2. Tekoälyllä saavutettu asia saa liittyä isoon yritykseen tai tutkimuslaitokseen, jos juttu kertoo itse saavutuksesta (esimerkiksi mallin avulla tehty löytö), eikä se ole jo käsitelty aamun jaksossa. Muuten vältä suuryritysten otsikkouutisia (OpenAI, Google, Microsoft, Amazon, Nvidia, Meta, Anthropic ja vastaavien isot julkistukset, rahoituskierrokset ja oikeusjutut), koska ne kuuluvat aamun jaksoon. Pieni avoimen lähdekoodin projekti tai tutkimusryhmän työ saa käyttää isojen yritysten malleja tai alustoja, kunhan juttu on projektista, ei yrityksen omasta uutisesta.
3. Älä käsittele alla luettelossa jo olevia aiheita (mukaan lukien tämän päivän aamun jakso), ellei niissä ole selvästi uutta käännettä. Jos palaat aiempaan aiheeseen, merkitse se sekä aihelistassa että yhteenvedossa sanalla "päivitys" ja alkuperäisellä käsittelypäivällä (esimerkiksi "– päivitys 27.11. vientijuttuun"), ja kerro puheessa eksplisiittisesti, mikä on uutta.
4. Kirjoita puhuttava käsikirjoitus yleiselle kuulijalle.

Käsikirjoituksen rakenne, tässä järjestyksessä:
- Lyhyt tervehdys iltapäivän kuulijoille (hyvää iltapäivää, tervetuloa iltapäivän tekoälypodcastiin, jossa katsotaan pienempiä ja mielenkiintoisia projekteja sekä uusia asioita, joita tekoälyllä on saatu aikaan).
- Heti perään yksi yllättävä, tarkka yksityiskohta, joka avaa jakson teeman. Älä luettele kaikkia juttuja listana.
- Sitten 6–8 projektia tai juttua, kussakin riittävä tausta jotta kuulija ymmärtää, mitä projekti tekee ja miksi se on kiinnostava. Erota jutut tarvittaessa merkillä ... (kolme pistettä). Käytä tätä merkkiä korkeintaan satunnaisesti, älä joka virkkeen jälkeen.
- Lopuksi yksi avoin kysymys kuulijoille.
- Lämmin, lyhyt päätös (kiitos kuuntelemisesta, palataan taas huomenna).

Puhuttavan tekstin muoto:
- Tavoite 1180–1230 sanaa. Ehdoton yläraja 1260 sanaa. Alle 1000 on liian lyhyt.
- Pelkkää sujuvaa, puhuttua yleiskieltä. Ei otsikoita, ei ranskalaisia viivoja, ei numeroituja listoja, ei URL-osoitteita, ei markdownia, ei emojia.
- Älä käytä erikoismerkkejä. Älä käytä muita äänitageja tai taukotunnisteita; käytä tarvittaessa vain satunnaista ... merkintää.
- Numerot ja vuosiluvut kirjoitetaan kirjaimin (esimerkiksi kaksitoistatuhatta euroa, vuonna kaksituhatta kaksikymmentäkuusi). Tunnetut erisnimet ja projektien nimet saa jättää entiselleen.
- Lyhenteet avataan puheeseen (tekoäly, ei AI; Yhdysvallat, ei USA), paitsi jos lyhenne on vakiintunut erisnimi.
- Lähde voidaan mainita puheessa luonnollisesti (projektin blogin mukaan, Hacker Newsissa kerrottiin), mutta ei linkkinä.

Jo käsitellyt aiheet (älä toista ilman uutta käännettä):

{aiheet.strip()}

Palauta vastauksesi TÄSMÄLLEEN tässä muodossa, ilman mitään tekstiä ennen ensimmäistä merkkiä tai merkkien ulkopuolella:

{MARK_PODCAST}
[koko puhuttava käsikirjoitus pelkkänä tekstinä]
{MARK_YHTEENVETO}
## {otsikko}
- uutinen tiiviisti (Lähde, https://tarkka-artikkelin-osoite)
- uutinen tiiviisti (Lähde, https://tarkka-artikkelin-osoite)
[yhteensä 5–10 riviä, kukin rivi alkaa merkillä "- " ja päättyy sulkeisiin muodossa (Lähde, https://tarkka-artikkelin-osoite). Käytä täsmälleen sitä artikkelin verkko-osoitetta, jonka avasit ja josta tiedot otit – ei etusivun arvausta, ei keksittyjä osoitteita. Jos et avannut kelvollista osoitetta, jätä vain (Lähde). Päivitys merkitään samoin: päivitys ja alkuperäinen päivä]
{MARK_AIHEET}
- mitä tapahtui, kuka, lähde
[yksi rivi per juttu, sama tyyli kuin yllä olevassa aihelistassa, sopii liitettäväksi podcast_aiheet.md-tiedostoon. Jos juttu on paluu aiempaan aiheeseen, lisää rivin loppuun "– päivitys PVM. alkuperäiseen aiheeseen"]
{MARK_END}

Yhteenveto on tarkoitettu WhatsApp-viestiksi: ensimmäinen rivi on ## {otsikko}, sen jälkeen 5–10 lyhyttä ranskalaista viivaa, kussakin lähteen nimi ja tarkka artikkelin verkko-osoite suluissa muodossa (Lähde, https://tarkka-artikkelin-osoite). Älä lisää muuta. Puhuttavassa käsikirjoituksessa ei saa olla URL-osoitteita.
Laske sanat ennen palautusta ja muokkaa tekstiä, kunnes pituus on 1180–1230 sanaa.
"""


def extract_section(text: str, start: str, end: str) -> str | None:
    pattern = re.compile(
        re.escape(start) + r"\s*(.*?)\s*" + re.escape(end),
        re.DOTALL,
    )
    m = pattern.search(text)
    if not m:
        return None
    body = m.group(1).strip()
    # Drop accidental markdown fences around a section.
    if body.startswith("```"):
        body = re.sub(r"^```[^\n]*\n", "", body)
        body = re.sub(r"\n```$", "", body)
        body = body.strip()
    return body or None


def parse_agent_output(raw: str) -> tuple[str, str, str]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[^\n]*\n", "", text)
        text = re.sub(r"\n```\s*$", "", text)
        text = text.strip()

    podcast = extract_section(text, MARK_PODCAST, MARK_YHTEENVETO)
    yhteenveto = extract_section(text, MARK_YHTEENVETO, MARK_AIHEET)
    aiheet = extract_section(text, MARK_AIHEET, MARK_END)

    if not (podcast and yhteenveto and aiheet):
        raise ValueError(
            "agentin vastausta ei voitu jäsentää (puuttuvat osiot "
            f"{MARK_PODCAST} / {MARK_YHTEENVETO} / {MARK_AIHEET} / {MARK_END})"
        )
    return podcast, yhteenveto, aiheet


def normalize_podcast(text: str) -> str:
    t = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    t = re.sub(r"<\s*short\s+pause\s*>", "...", t, flags=re.IGNORECASE)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t


def normalize_yhteenveto(text: str, jakso_pvm: date, suffix: str = "") -> str:
    """Siivoa yhteenveto mutta säilytä lähteiden verkko-osoitteet ja sulkeet.

    Otsikko on '## YYYY-MM-DD' tai '## YYYY-MM-DD (iltapäivä)'.
    Uutisrivit ovat muotoa '- uutinen tiiviisti (Lähde, https://...)'.
    Osoitteita, sulkeita tai rivin muuta sisältöä ei poisteta.
    """
    t = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    lines = [ln.rstrip() for ln in t.splitlines() if ln.strip()]
    if not lines:
        raise ValueError("yhteenveto on tyhjä")
    # Accept a missing or slightly wrong heading and rewrite it.
    # Otsikon mahdolliset sulkeet kuuluvat vain päivän tarkenteeseen, eivät URL-osoitteeseen.
    if re.match(r"^##\s+\d{4}-\d{2}-\d{2}(\s*\([^)]*\))?\s*$", lines[0]):
        lines[0] = f"## {jakso_pvm.isoformat()}{suffix}"
    else:
        lines.insert(0, f"## {jakso_pvm.isoformat()}{suffix}")
    bullets = [ln for ln in lines[1:] if ln.lstrip().startswith("-")]
    if not (5 <= len(bullets) <= 10):
        raise ValueError(
            f"yhteenvedossa pitää olla 5–10 ranskalaista viivaa, nyt {len(bullets)}"
        )
    return "\n".join([lines[0], *bullets])


def normalize_aiheet(text: str) -> str:
    t = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    bullets = []
    for ln in t.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("##"):
            continue
        if not s.startswith("-"):
            s = "- " + s
        bullets.append(s)
    if len(bullets) < 5:
        raise ValueError(f"aihelistassa on liian vähän rivejä ({len(bullets)})")
    return "\n".join(bullets)


def interaction_error_text(interaction: object, key: str) -> str:
    parts: list[str] = []
    errors = getattr(interaction, "errors", None)
    if errors:
        for err in errors:
            if isinstance(err, dict):
                parts.append(str(err))
            else:
                msg = getattr(err, "message", None) or getattr(err, "msg", None)
                code = getattr(err, "code", None) or getattr(err, "type", None)
                parts.append(f"{code}: {msg}" if code and msg else str(err))
    err = getattr(interaction, "error", None)
    if err:
        parts.append(str(err))
    text = "; ".join(parts) if parts else ""
    return redact(text, key)


def output_text_of(interaction: object) -> str:
    text = getattr(interaction, "output_text", None) or ""
    if isinstance(text, str) and text.strip():
        return text
    # Fallback: walk outputs / steps if output_text is empty.
    chunks: list[str] = []
    outputs = getattr(interaction, "outputs", None) or getattr(interaction, "output", None)
    if outputs:
        if not isinstance(outputs, (list, tuple)):
            outputs = [outputs]
        for item in outputs:
            t = getattr(item, "text", None)
            if t:
                chunks.append(str(t))
            elif isinstance(item, dict) and item.get("text"):
                chunks.append(str(item["text"]))
    return "\n".join(chunks).strip()


def cancel_quietly(client: genai.Client, interaction_id: str | None, key: str) -> None:
    if not interaction_id:
        return
    try:
        client.interactions.cancel(id=interaction_id)
        log(f"taustatehtävä peruttu, id={interaction_id}")
    except Exception as exc:
        log(f"peruminen epäonnistui ({redact(str(exc), key)})")


def run_agent(
    client: genai.Client,
    prompt: str,
    timeout_sec: int,
    heartbeat: Path,
    key: str,
) -> str:
    start = time.monotonic()
    deadline = start + timeout_sec
    interaction = None
    interaction_id: str | None = None

    write_heartbeat(heartbeat, status="starting", elapsed_s=0)
    log(f"käynnistetään {AGENT_ID}, aikaraja {timeout_sec // 60} min")

    try:
        interaction = client.interactions.create(
            agent=AGENT_ID,
            input=prompt,
            environment="remote",
            background=True,
        )
    except Exception as exc:
        write_heartbeat(
            heartbeat,
            status="failed",
            elapsed_s=int(time.monotonic() - start),
            note="create-virhe",
        )
        log(f"interactions.create epäonnistui: {redact(str(exc), key)}")
        raise SystemExit(1) from exc

    interaction_id = getattr(interaction, "id", None)
    status = getattr(interaction, "status", None) or "in_progress"
    model = getattr(interaction, "model", None)
    agent_cfg = getattr(interaction, "agent_config", None)
    agent_model = None
    if agent_cfg is not None:
        agent_model = getattr(agent_cfg, "model", None)
        if agent_model is None and isinstance(agent_cfg, dict):
            agent_model = agent_cfg.get("model")
    write_heartbeat(
        heartbeat,
        status=status,
        elapsed_s=0,
        interaction_id=interaction_id,
        environment_id=getattr(interaction, "environment_id", None),
        model=model or "",
        agent_model=agent_model or "",
        note="käynnistetty",
    )
    log(
        f"taustatehtävä käynnissä, id={interaction_id}, tila={status}, "
        f"model={model or '–'}, agent_config.model={agent_model or '–'}"
    )

    last_log = time.monotonic()
    poll_fail = 0
    try:
        while True:
            status = getattr(interaction, "status", None) or ""
            if status in TERMINAL_OK or status in TERMINAL_BAD:
                break
            now = time.monotonic()
            if now >= deadline:
                cancel_quietly(client, interaction_id, key)
                write_heartbeat(
                    heartbeat,
                    status="timeout",
                    elapsed_s=int(now - start),
                    interaction_id=interaction_id,
                    note=f"aikaraja {timeout_sec} s täyttyi, tila oli {status}",
                )
                log(
                    f"aikakatkaisu {format_elapsed(now - start)} kohdalla "
                    f"(raja {timeout_sec // 60} min), tila oli {status}"
                )
                raise SystemExit(1)
            if now - last_log >= LOG_EVERY_SEC:
                write_heartbeat(
                    heartbeat,
                    status=status or "in_progress",
                    elapsed_s=int(now - start),
                    interaction_id=interaction_id,
                    note="odotetaan",
                )
                log(
                    f"odotetaan vastausta, {format_elapsed(now - start)}, "
                    f"tila={status or 'in_progress'}, id={interaction_id}"
                )
                last_log = now
            sleep_for = min(POLL_SEC, max(0.2, deadline - time.monotonic()))
            time.sleep(sleep_for)
            try:
                interaction = client.interactions.get(id=interaction_id)
                poll_fail = 0
            except Exception as exc:
                poll_fail += 1
                log(
                    f"pollausvirhe {poll_fail}/5: {redact(str(exc), key)}"
                )
                if poll_fail >= 5:
                    cancel_quietly(client, interaction_id, key)
                    write_heartbeat(
                        heartbeat,
                        status="failed",
                        elapsed_s=int(time.monotonic() - start),
                        interaction_id=interaction_id,
                        note="pollaus epäonnistui toistuvasti",
                    )
                    raise SystemExit(1) from exc
    except SystemExit:
        raise
    except KeyboardInterrupt:
        cancel_quietly(client, interaction_id, key)
        write_heartbeat(
            heartbeat,
            status="cancelled",
            elapsed_s=int(time.monotonic() - start),
            interaction_id=interaction_id,
            note="keskeytetty",
        )
        log("keskeytetty")
        raise SystemExit(1)

    elapsed = time.monotonic() - start
    status = getattr(interaction, "status", None) or ""
    err = interaction_error_text(interaction, key)
    if status not in TERMINAL_OK:
        write_heartbeat(
            heartbeat,
            status=status,
            elapsed_s=int(elapsed),
            interaction_id=interaction_id,
            note=err or "päättyi virheeseen",
        )
        extra = f" ({err})" if err else ""
        log(
            f"agentti päättyi tilaan {status} {format_elapsed(elapsed)} jälkeen{extra}"
        )
        raise SystemExit(1)

    raw = output_text_of(interaction)
    if not raw.strip():
        write_heartbeat(
            heartbeat,
            status="completed_empty",
            elapsed_s=int(elapsed),
            interaction_id=interaction_id,
            note="tyhjä output_text",
        )
        log(f"agentti valmis {format_elapsed(elapsed)} jälkeen, mutta vastaus oli tyhjä")
        raise SystemExit(1)

    write_heartbeat(
        heartbeat,
        status="completed",
        elapsed_s=int(elapsed),
        interaction_id=interaction_id,
        chars=len(raw),
        model=getattr(interaction, "model", None) or "",
        note="vastaus vastaanotettu",
    )
    log(
        f"agentti valmis {format_elapsed(elapsed)} jälkeen, {len(raw)} merkkiä, "
        f"model={getattr(interaction, 'model', None) or '–'}"
    )
    return raw


def tarkista_ja_korjaa_yhteenveto_linkit(path: Path, teksti: str) -> str:
    """Tarkista yhteenvedon URL-osoitteet. Varmistettu 404 poistetaan riviltä."""
    try:
        from tarkista_linkit import tarkista_tiedosto
    except ImportError:
        log("tarkista_linkit.py puuttuu, linkkejä ei tarkistettu")
        return teksti
    try:
        tulos = tarkista_tiedosto(path, korjaa_404=True)
    except Exception as exc:  # noqa: BLE001 — ei kaada podcastin kirjoitusta
        log(f"linkkien tarkistus epäonnistui: {exc}")
        return teksti
    for rivi in tulos.raportti.splitlines():
        log(rivi)
    if tulos.muutettu:
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            log(f"korjatun yhteenvedon lukeminen epäonnistui: {exc}")
    return teksti


def append_aiheet(
    aiheet_path: Path, jakso_pvm: date, topic_lines: str, suffix: str = ""
) -> None:
    block = f"\n## {jakso_pvm.isoformat()}{suffix}\n{topic_lines.strip()}\n"
    existing = aiheet_path.read_text(encoding="utf-8") if aiheet_path.exists() else ""
    heading = f"## {jakso_pvm.isoformat()}{suffix}"
    if heading in existing:
        log(
            f"{aiheet_path.name} sisältää jo jakson {jakso_pvm.isoformat()}, "
            "ei lisätä automaattisesti päälle (lisää käsin tarvittaessa)"
        )
        return
    new = existing if existing.endswith("\n") or not existing else existing + "\n"
    atomic_write(aiheet_path, new + block.lstrip("\n") if existing else existing + block)
    log(f"aiheet lisätty tiedostoon {aiheet_path}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Kirjoita AI-podcastin teksti Antigravity-agentilla "
        "(oletuksena aamun jakso, --iltapaiva iltapäivän jakso)."
    )
    p.add_argument(
        "--aiheet",
        type=Path,
        default=DIR / "data" / "podcast_aiheet.md",
        help="Jo käsiteltyjen aiheiden tiedosto (vain luetaan, ellei --append-aiheet)",
    )
    p.add_argument(
        "--outdir",
        type=Path,
        default=DIR,
        help="Hakemisto output-tiedostoille (oletus /workspace/uutisbotti)",
    )
    p.add_argument(
        "--podcast-out",
        type=Path,
        default=None,
        help="Puhuttavan tekstin tiedosto (oletus OUTDIR/ai_podcast.txt)",
    )
    p.add_argument(
        "--yhteenveto-out",
        type=Path,
        default=None,
        help="WhatsApp-yhteenvedon tiedosto (oletus OUTDIR/ai_podcast_yhteenveto.txt)",
    )
    p.add_argument(
        "--aiheet-uudet-out",
        type=Path,
        default=None,
        help="Uusien aiherivien tiedosto (oletus OUTDIR/ai_podcast_aiheet_uudet.txt)",
    )
    p.add_argument(
        "--heartbeat",
        type=Path,
        default=None,
        help="Heartbeat-tiedosto (oletus OUTDIR/antigravity_heartbeat.txt)",
    )
    p.add_argument(
        "--date",
        default=None,
        help="Jakson päivä YYYY-MM-DD (oletus tämä Helsinki-päivä)",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SEC,
        help="Aikaraja sekunteina (oletus 2400)",
    )
    p.add_argument(
        "--append-aiheet",
        action="store_true",
        help="Lisää uudet aiherivit podcast_aiheet.md-tiedostoon (oletus: ei lisätä)",
    )
    p.add_argument(
        "--raw-out",
        type=Path,
        default=None,
        help="Tallenna agentin raakavastaus tähän (virheiden selvitykseen)",
    )
    p.add_argument(
        "--iltapaiva",
        action="store_true",
        help="Iltapäivän jakso: pienempiä ja mielenkiintoisia projekteja "
        "(yhteenvedon otsikko '## PVM (iltapäivä)')",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    outdir: Path = args.outdir
    outdir.mkdir(parents=True, exist_ok=True)

    podcast_out = args.podcast_out or (outdir / "ai_podcast.txt")
    yhteenveto_out = args.yhteenveto_out or (outdir / "ai_podcast_yhteenveto.txt")
    aiheet_uudet_out = args.aiheet_uudet_out or (outdir / "ai_podcast_aiheet_uudet.txt")
    heartbeat = args.heartbeat or (outdir / "antigravity_heartbeat.txt")
    raw_out = args.raw_out or (outdir / "ai_podcast_raaka.txt")

    if args.date:
        try:
            jakso_pvm = date.fromisoformat(args.date)
        except ValueError:
            log(f"virheellinen --date {args.date!r}, odotettiin YYYY-MM-DD")
            return 3
    else:
        jakso_pvm = today_helsinki()

    if args.timeout < 60:
        log("--timeout on liian lyhyt (minimi 60 s)")
        return 3

    if not args.aiheet.is_file():
        log(f"aiheiden tiedostoa ei löydy: {args.aiheet}")
        return 3

    try:
        aiheet_txt = args.aiheet.read_text(encoding="utf-8")
    except OSError as exc:
        log(f"aiheiden lukeminen epäonnistui: {exc}")
        return 3

    key = load_key()
    client = make_client(key)
    suffix = " (iltapäivä)" if args.iltapaiva else ""
    prompt = build_prompt(aiheet_txt, jakso_pvm, args.iltapaiva)

    raw = run_agent(client, prompt, args.timeout, heartbeat, key)
    try:
        atomic_write(raw_out, raw)
    except OSError as exc:
        log(f"raakavastauksen tallennus epäonnistui: {exc}")

    try:
        podcast, yhteenveto, aiheet_uudet = parse_agent_output(raw)
        podcast = normalize_podcast(podcast)
        yhteenveto = normalize_yhteenveto(yhteenveto, jakso_pvm, suffix)
        aiheet_uudet = normalize_aiheet(aiheet_uudet)
    except ValueError as exc:
        log(f"jäsentäminen epäonnistui: {exc}")
        write_heartbeat(
            heartbeat,
            status="parse_error",
            note=str(exc),
            raw=str(raw_out),
        )
        return 1

    words = word_count(podcast)
    log(f"sanamäärä {words} (tavoite {TARGET_MIN}–{TARGET_MAX}, raja {MIN_WORDS}–{MAX_WORDS})")

    if words < MIN_WORDS or words > MAX_WORDS:
        bad_podcast = podcast_out.with_name(podcast_out.stem + ".epakelpo.txt")
        bad_yht = yhteenveto_out.with_name(yhteenveto_out.stem + ".epakelpo.txt")
        bad_aiheet = aiheet_uudet_out.with_name(aiheet_uudet_out.stem + ".epakelpo.txt")
        atomic_write(bad_podcast, podcast)
        atomic_write(bad_yht, yhteenveto)
        atomic_write(bad_aiheet, aiheet_uudet)
        write_heartbeat(
            heartbeat,
            status="wordcount_error",
            words=words,
            note=f"sanoja {words}, hyväksytty väli {MIN_WORDS}–{MAX_WORDS}",
        )
        if words > MAX_WORDS:
            log(
                f"sanamäärä {words} ylittää ehdottoman ylärajan {MAX_WORDS}; "
                f"luonnos tallennettu: {bad_podcast}"
            )
        else:
            log(
                f"sanamäärä {words} alittaa alarajan {MIN_WORDS}; "
                f"luonnos tallennettu: {bad_podcast}"
            )
        return 2

    if words < TARGET_MIN or words > TARGET_MAX:
        log(
            f"huom: sanamäärä {words} on rajojen sisällä mutta tavoitevälin "
            f"{TARGET_MIN}–{TARGET_MAX} ulkopuolella, jatketaan silti"
        )

    atomic_write(podcast_out, podcast)
    atomic_write(yhteenveto_out, yhteenveto)
    atomic_write(aiheet_uudet_out, aiheet_uudet)
    log(f"kirjoitettu {podcast_out}")
    log(f"kirjoitettu {yhteenveto_out}")
    log(f"kirjoitettu {aiheet_uudet_out}")

    yhteenveto = tarkista_ja_korjaa_yhteenveto_linkit(yhteenveto_out, yhteenveto)

    if args.append_aiheet:
        append_aiheet(args.aiheet, jakso_pvm, aiheet_uudet, suffix)
    else:
        log(
            "podcast_aiheet.md jätettiin ennalleen "
            "(lisää --append-aiheet vasta onnistuneen lähetyksen jälkeen)"
        )

    write_heartbeat(
        heartbeat,
        status="ok",
        words=words,
        podcast=str(podcast_out),
        yhteenveto=str(yhteenveto_out),
        aiheet_uudet=str(aiheet_uudet_out),
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        # Last-resort: never let an unexpected traceback print a key.
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        try:
            keyfile = DIR / ".gemini_key"
            if not key and keyfile.is_file():
                key = keyfile.read_text().strip()
        except OSError:
            key = key or ""
        log(f"odottamaton virhe: {redact(f'{type(exc).__name__}: {exc}', key)}")
        raise SystemExit(1) from exc
