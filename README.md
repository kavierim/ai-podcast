# AI-podcast

Suomenkielinen tekoälyuutispodcast, joka syntyy ja julkaistaan kokonaan automaattisesti GitHub Actionsissa.

- **Aamujakso** klo 7 (Helsinki): tuoreimmat tekoäly- ja teknologiauutiset.
- **Iltapäiväjakso** klo 15.45 (Helsinki): pienemmät tekoälyprojektit ja tekoälyn mahdollistamat saavutukset.

Jokainen jakso julkaistaan GitHub **releasena** (`YYYY-MM-DD-aamu` / `YYYY-MM-DD-ilta`), jonka liitteinä on

| Liite | Sisältö |
|---|---|
| `ai_podcast_YYYYMMDD_*.mp3` | valmis äänite (n. 8–10 min, intro/outro-musiikki) |
| `yhteenveto_YYYYMMDD_*.md` | lähdelinkit sisältävä tiivistelmä (myös releasen kuvaus) |
| `kasikirjoitus_YYYYMMDD_*.txt` | puhuttu käsikirjoitus |

Verkkosivu: **https://kavierim.github.io/ai-podcast/** (listaa releaset ja soittaa jaksot).
Releaset: **https://github.com/kavierim/ai-podcast/releases**.

## Miten jakso syntyy

```
scripts/antigravity_teksti.py   Gemini Antigravity -agentti (Interactions API) tutkii ja kirjoittaa
        │                       käsikirjoituksen, yhteenvedon ja uudet aiherivit; tarkistaa lähdelinkit
        ▼
scripts/tts_live.py             gemini-4-live lukee tekstin suomeksi (Gemini Live API, 24 kHz PCM)
        ▼
scripts/mix_audio.py            voimakkuuden tasaus + intro/outro + MP3
        ▼
scripts/make_episode.py         orkestrointi, aiheiden tallennus, metadata
        ▼
.github/workflows/podcast.yml   commit aiheet data/podcast_aiheet.md:hen + `gh release create`
```

Kaikki koodi on `scripts/`-kansiossa ja noudattaa `data/podcast_aiheet.md`-tiedostoa, johon
**käydyt aiheet tallennetaan pysyvästi repoon**: jokaisen onnistuneen jakson jälkeen workflow
committaa uudet aiherivit (otsikko `## YYYY-MM-DD` / `## YYYY-MM-DD (iltapäivä)`) takaisin
`main`-haaraan ja Antigravity saa seuraavalla ajolla täydellisen historiansa, jottei toista
samoja juttuja. Aiheet lisätään vasta kun ääni on syntynyt, joten epäonnistunut ajo ei
merkkaa keskeneräisiä aiheita tehdyiksi.

## Ajastus (Europe/Helsinki, ei kesäajansiirtoa)

GitHub Actionsin cron toimii UTC-ajassa, joten workflow laukeaa neljässä kohdassa:
`0 4`, `0 5`, `45 12`, `45 13` UTC. `make_episode.py` hyväksyy ajon vain jos Helsingin aika
osuu jakson ikkunaan (aamu 7–9, ilta 15–17) ja **ohittaa** sen, jos saman päivän
aamu/ilta-release on jo olemassa. Näin kesäajasta (UTC+2/UTC+3) riippumatta julkaistaan
täsmälleen yksi aamu- ja yksi iltapäiväjakso päivässä, ja GitHubin tyypillinen
5–15 min ajastusviive ei haittaa.

Manuaalinen koeajo: Actions → *AI-podcast* → Run workflow → `mode: aamu`, `force: true`.
Sama paikallisesti: `python scripts/make_episode.py --mode aamu --force` (tarvitsee
`GEMINI_API_KEY`-ympäristömuuttujan ja `gh`-CLI:n).

## Tekniset valinnat

- **Teksti**: Gemini Antigravity -agentti (`antigravity-preview-09-2026`, Interactions API
  `v1beta`, `environment: remote`). Agentti tekee verkkohaun itse ja palauttaa rakenteellisen
  vastauksen merkeillä `===PODCAST===`, `===YHTEENVETO===`, `===AIHEET===`.
  *Huom:* älä välitä `agent_config`-mallikenttää tälle avaimelle — silloin agentti jättää
  vastauksen tyhjäksi. Oletusmalli toimii.
- **Puhe**: `gemini-4-live` **Gemini 4 Live** -mallilla Live API:n (WebSocket
  `BidiGenerateContent`) kautta. Malli lukee tekstin sanatarkasti suomeksi; ääni `Charon`
  (vaihdettavissa: `TTS_VOICE`-ympäristömuuttuja). Ulostulo on 24 kHz 16-bit PCM mono.
  Gemini 4 Liven ilmaistaso on **maksuton eikä siinä ole päiväkohtaista pyyntörajaa** —
  ainoa raja on 65 000 tokenia/minuutti (yksi ~10 min jakso käyttää ~15 000 output-tokenia).
- **Musiikki**: `assets/musiikki/intro.mp3`, `outro.mp3` (Pumpupthemind – Calm Hi Tech,
  Pixabay Content License, ks. `LISENSSI.txt`). Musiikki säädetään automaattisesti
  puhetta 6 dB hiljaisemmaksi.
- **Riippuvuudet**: `google-genai==3.6.1`, `ffmpeg` (runnerilla valmiina). Ei muuta.

## Asennus / haarautaminen

1. Luo repo ja lisää secret **`GEMINI_API_KEY`** (Settings → Secrets and variables → Actions).
2. Settings → Pages → Source: *Deploy from a branch* → `main` / `/`.
3. Aja kerran *Run workflow*. Julkaistun jakson pitäisi näkyä Releases-sivulla ja
   verkkosivulla.

## Kansiot

```
index.html                    GitHub Pages -sivu (hakee releaset GitHub APIsta)
scripts/antigravity_teksti.py käsikirjoitus + yhteenveto + aiherivit (Antigravity-agentti)
scripts/tts_live.py           Gemini 4 Live -puhesynteesi
scripts/mix_audio.py          voimakkuus + musiikki + MP3
scripts/make_episode.py       ajastuslogiikka ja koko putki
scripts/lisaa_musiikki.sh     intro/outro-miksaus (ffmpeg)
scripts/tarkista_linkit.py    lähdelinkkien 404-tarkistus
data/podcast_aiheet.md        käsiteltyjen aiheiden historia (päivittyy automaattisesti)
assets/musiikki/              intro/outro + lisenssi
```
