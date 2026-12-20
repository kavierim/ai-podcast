#!/usr/bin/env python3
"""Tarkista AI-podcastin yhteenvedon lähdeosoitteet.

Käy yhteenvedon http- ja https-osoitteet läpi yhdellä HEAD-pyynnöllä
(tarvittaessa GET-varmistus). 403 ja aikakatkaisu lasketaan kelvollisiksi.
404- ja 410-osoitteet raportoidaan, ja varmistettu 404 (tai 410) poistetaan
riviltä: "(Lähde, https://...)" muuttuu muotoon "(Lähde)". DNS-virheitä ei
poisteta automaattisesti.

Ei lähetä viestejä eikä koske podcast_aiheet.md-tiedostoon.

Käyttö:
  venv/bin/python tarkista_linkit.py TIEDOSTO
  venv/bin/python tarkista_linkit.py TIEDOSTO --ei-korjaa
"""
from __future__ import annotations

import argparse
import re
import socket
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

TIMEOUT_SEC = 10
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 403 and timeouts are treated as OK (the page may exist but block bots).
OK_HTTP = {403}
DEAD_HTTP = {404, 410}


@dataclass
class UrlTulos:
    url: str
    tila: str  # ok, not_found, dns, virhe
    detalji: str
    korjattu: bool = False
    rivi_jalkeen: str | None = None


@dataclass
class TarkistusTulos:
    tulokset: list[UrlTulos] = field(default_factory=list)
    muutettu: bool = False
    raportti: str = ""

    @property
    def not_found(self) -> list[UrlTulos]:
        return [t for t in self.tulokset if t.tila == "not_found"]

    @property
    def dns(self) -> list[UrlTulos]:
        return [t for t in self.tulokset if t.tila == "dns"]

    @property
    def virheet(self) -> list[UrlTulos]:
        return [t for t in self.tulokset if t.tila == "virhe"]


def pura_osoitteet(rivi: str) -> list[str]:
    loydetyt: list[str] = []
    for m in URL_RE.finditer(rivi):
        url = m.group(0).rstrip(".,;:!?)]}")
        if url and url not in loydetyt:
            loydetyt.append(url)
    return loydetyt


def _syy_on_dns(reason: object) -> bool:
    if isinstance(reason, socket.gaierror):
        return True
    if isinstance(reason, socket.herror):
        return True
    # urllib may wrap the message as a string.
    text = str(reason).lower()
    merkit = (
        "name or service not known",
        "nodename nor servname",
        "getaddrinfo",
        "temporary failure in name resolution",
        "dns",
        "name resolution",
        "no address associated",
        "not known",
    )
    return any(s in text for s in merkit)


def _syy_on_timeout(reason: object) -> bool:
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    text = str(reason).lower()
    return "timed out" in text or "timeout" in text


def _pyynto(url: str, method: str, timeout: float) -> tuple[str, str | int]:
    """Palauttaa (luokka, detalji). luokka: http, timeout, dns, virhe."""
    req = urllib.request.Request(
        url,
        method=method,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fi,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return "http", int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        return "http", int(exc.code)
    except urllib.error.URLError as exc:
        reason = exc.reason
        if _syy_on_timeout(reason):
            return "timeout", str(reason)
        if _syy_on_dns(reason):
            return "dns", str(reason)
        return "virhe", str(reason)
    except (TimeoutError, socket.timeout) as exc:
        return "timeout", str(exc)
    except socket.gaierror as exc:
        return "dns", str(exc)
    except Exception as exc:  # noqa: BLE001 — raportoidaan, ei kaaduta
        if _syy_on_timeout(exc):
            return "timeout", str(exc)
        if _syy_on_dns(exc):
            return "dns", str(exc)
        return "virhe", f"{type(exc).__name__}: {exc}"


def tarkista_osoite(url: str, timeout: float = TIMEOUT_SEC) -> tuple[str, str]:
    """Palauta (tila, detalji): ok / not_found / dns / virhe."""
    luokka, detalji = _pyynto(url, "HEAD", timeout)
    if luokka == "timeout":
        return "ok", f"aikakatkaisu (HEAD, {timeout:.0f} s) – lasketaan kelvolliseksi"
    if luokka == "dns":
        return "dns", f"DNS-virhe: {detalji}"
    if luokka == "http":
        koodi = int(detalji)
        if koodi in DEAD_HTTP:
            # Varmista GET-pyynnöllä: osa palvelimista vastaa HEAD-kutsuun virheellisesti.
            gluokka, gdet = _pyynto(url, "GET", timeout)
            if gluokka == "timeout":
                return "ok", (
                    f"HEAD {koodi}, GET aikakatkaistiin – ei poisteta automaattisesti"
                )
            if gluokka == "dns":
                return "dns", f"DNS-virhe (GET): {gdet}"
            if gluokka == "http":
                gk = int(gdet)
                if gk in DEAD_HTTP:
                    return "not_found", f"{gk}"
                if gk in OK_HTTP or 200 <= gk < 400:
                    return "ok", f"HEAD {koodi}, GET {gk}"
                return "ok", f"HEAD {koodi}, GET {gk} – ei poisteta"
            return "virhe", f"HEAD {koodi}, GET-virhe: {gdet}"
        if koodi in OK_HTTP or 200 <= koodi < 400:
            return "ok", str(koodi)
        if koodi in {405, 501}:
            gluokka, gdet = _pyynto(url, "GET", timeout)
            if gluokka == "timeout":
                return "ok", f"aikakatkaisu (GET, {timeout:.0f} s) – lasketaan kelvolliseksi"
            if gluokka == "dns":
                return "dns", f"DNS-virhe (GET): {gdet}"
            if gluokka == "http":
                gk = int(gdet)
                if gk in DEAD_HTTP:
                    return "not_found", f"{gk}"
                if gk in OK_HTTP or 200 <= gk < 400:
                    return "ok", str(gk)
                return "ok", f"GET {gk} – ei poisteta"
            return "virhe", f"GET-virhe: {gdet}"
        # 5xx yms. – raportoidaan, mutta ei poisteta.
        return "ok", f"{koodi} – ei poisteta"
    return "virhe", str(detalji)


def poista_osoite_rivista(rivi: str, url: str) -> str:
    """Muuta '(Lähde, URL)' muotoon '(Lähde)'. Muuten palauta rivi ennallaan."""
    variants = {url}
    if url.endswith("/"):
        variants.add(url.rstrip("/"))
    else:
        variants.add(url + "/")
    uusi = rivi
    for u in variants:
        pat = re.compile(r",\s*" + re.escape(u))
        uusi = pat.sub("", uusi)
    return uusi


def tarkista_tiedosto(
    path: Path,
    korjaa_404: bool = True,
    timeout: float = TIMEOUT_SEC,
) -> TarkistusTulos:
    teksti = path.read_text(encoding="utf-8")
    rivit = teksti.splitlines()
    # Säilytä tiedoston mahdollinen lopun rivinvaihto.
    loppu_nl = teksti.endswith("\n")

    tulos = TarkistusTulos()
    uudet_rivit = list(rivit)

    for i, rivi in enumerate(rivit):
        for url in pura_osoitteet(rivi):
            tila, detalji = tarkista_osoite(url, timeout=timeout)
            kohta = UrlTulos(url=url, tila=tila, detalji=detalji)
            if tila == "not_found" and korjaa_404:
                korjattu = poista_osoite_rivista(uudet_rivit[i], url)
                if korjattu != uudet_rivit[i]:
                    uudet_rivit[i] = korjattu
                    kohta.korjattu = True
                    kohta.rivi_jalkeen = korjattu
                    tulos.muutettu = True
            tulos.tulokset.append(kohta)

    if tulos.muutettu:
        uusi = "\n".join(uudet_rivit)
        if loppu_nl:
            uusi += "\n"
        path.write_text(uusi, encoding="utf-8")

    tulos.raportti = muotoile_raportti(path, tulos, korjaa_404)
    return tulos


def muotoile_raportti(
    path: Path, tulos: TarkistusTulos, korjaa_404: bool
) -> str:
    n = len(tulos.tulokset)
    rivit = [f"Tarkistettu {n} osoitetta tiedostosta {path}"]
    if n == 0:
        rivit.append("  (yhteenvetossa ei ollut http- tai https-osoitteita)")
    for t in tulos.tulokset:
        if t.tila == "ok":
            merkki = "OK  "
        elif t.tila == "not_found":
            merkki = "404 " if "410" not in t.detalji else "410 "
            if t.detalji.strip() == "410":
                merkki = "410 "
        elif t.tila == "dns":
            merkki = "DNS "
        else:
            merkki = "VIRH"
        rivit.append(f"  {merkki}  {t.detalji}  {t.url}")
        if t.korjattu and t.rivi_jalkeen is not None:
            rivit.append(f"         -> poistettu, rivi nyt: {t.rivi_jalkeen}")
        elif t.tila == "not_found" and not t.korjattu:
            if not korjaa_404:
                rivit.append("         -> ei poistettu (--ei-korjaa)")
            else:
                rivit.append("         -> 404, mutta riviä ei osattu muokata automaattisesti")
        elif t.tila == "dns":
            rivit.append("         -> DNS-virhe, osoitetta ei poisteta automaattisesti")

    ok_n = sum(1 for t in tulos.tulokset if t.tila == "ok")
    poisto_n = sum(1 for t in tulos.tulokset if t.korjattu)
    dns_n = len(tulos.dns)
    virhe_n = len(tulos.virheet)
    jaljella_404 = sum(
        1 for t in tulos.tulokset if t.tila == "not_found" and not t.korjattu
    )
    rivit.append(
        f"Yhteenveto: {ok_n} kelvollista, {poisto_n} poistettu (404/410), "
        f"{jaljella_404} korjaamatonta 404/410, {dns_n} DNS-virhettä, "
        f"{virhe_n} muuta virhettä"
    )
    if tulos.muutettu:
        rivit.append(f"Tiedosto päivitetty: {path}")
    return "\n".join(rivit)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Tarkista AI-podcastin yhteenvedon lähdeosoitteet "
            "(HEAD/GET, 10 s aikakatkaisu). Varmistettu 404 tai 410 "
            "poistetaan riviltä: (Lähde, URL) -> (Lähde). "
            "403 ja aikakatkaisu lasketaan kelvollisiksi."
        )
    )
    p.add_argument(
        "tiedosto",
        type=Path,
        help="Yhteenvedon tiedosto (esim. ai_podcast_yhteenveto.txt)",
    )
    p.add_argument(
        "--ei-korjaa",
        action="store_true",
        help="Älä muokkaa tiedostoa, vain raportoi",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=TIMEOUT_SEC,
        help=f"HTTP-aikakatkaisu sekunteina (oletus {TIMEOUT_SEC})",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.tiedosto.is_file():
        print(f"tiedostoa ei löydy: {args.tiedosto}", file=sys.stderr)
        return 2
    try:
        tulos = tarkista_tiedosto(
            args.tiedosto,
            korjaa_404=not args.ei_korjaa,
            timeout=args.timeout,
        )
    except OSError as exc:
        print(f"lukeminen tai kirjoitus epäonnistui: {exc}", file=sys.stderr)
        return 2
    print(tulos.raportti)
    # 0 jos ei jäänyt korjaamattomia 404/410- tai DNS-ongelmia
    if any(t.tila == "not_found" and not t.korjattu for t in tulos.tulokset):
        return 1
    if tulos.dns:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
