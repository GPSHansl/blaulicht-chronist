#!/usr/bin/env python3
"""Archiv der Pressemitteilungen der Bayerischen Polizei -> PostgreSQL.

Quellen
  * Suchindex der Website (POST /es/search, type "presse") – liefert alle
    Meldungen seit 10/2021 mit Datum, Herausgeber, Teaser, Keywords.
  * RSS /rss_aktuelle_mitteilungen.xml – die neuesten Meldungen (Absicherung).
  * Die Artikelseite selbst – Volltext, Teilmeldungen, Bilder.

Aufruf
  python pressearchiv.py voll                 # komplettes Archiv (ab 01.10.2021)
  python pressearchiv.py update [--tage 7]    # neue/geänderte der letzten Tage
  python pressearchiv.py artikel 112531 ...   # einzelne IDs (Test)
  python pressearchiv.py neu-parsen           # gespeichertes HTML neu auswerten

Datenbank: Umgebungsvariablen PM_DB_HOST/PORT/NAME/USER, Passwort aus
PM_DB_PASSWORD oder Datei PM_DB_PASSWORD_FILE (Standard: db_password.txt).
"""
import argparse
import base64
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from xml.etree import ElementTree

import psycopg2
import psycopg2.extras
import requests

BASE = "https://www.polizei.bayern.de"
UA = "pressearchiv/1.0 (privates Archiv; Python requests)"
ARCHIV_START = dt.date(2021, 10, 1)
HERE = os.path.dirname(os.path.abspath(__file__))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass


def log(*a):
    print(dt.datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- HTTP ----
_local = threading.local()


def session():
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers["User-Agent"] = UA
        _local.s = s
    return s


def http(method, url, pause=0.25, **kw):
    for versuch in range(5):
        try:
            r = session().request(method, url, timeout=45, **kw)
            if r.status_code == 404:
                return None
            if r.status_code >= 500 or r.status_code == 429:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            time.sleep(pause)  # höflich bleiben
            return r
        except (requests.RequestException,) as e:
            if versuch == 4:
                raise
            time.sleep(2 ** versuch * 2)
    return None


# --------------------------------------------------------- Suchindex ----
def es_suche(von: dt.date, bis: dt.date):
    q = {"queryStr": False, "datefr": von.strftime("%d.%m.%Y"),
         "dateto": bis.strftime("%d.%m.%Y"), "author": None}
    body = json.dumps({"type": "presse", "q": json.dumps(q)})
    r = http("POST", BASE + "/es/search", data=body.encode(),
             headers={"Content-Type": "application/json"})
    d = r.json()
    return d["hits"]["total"]["value"], d["hits"]["hits"]


def es_bereich(von: dt.date, bis: dt.date):
    """Alle Treffer im Zeitraum; teilt den Zeitraum, wenn > 1000 Treffer."""
    total, hits = es_suche(von, bis)
    if total > len(hits):
        if von == bis:
            log(f"WARNUNG: {von} hat {total} Treffer, nur {len(hits)} abrufbar")
            return hits
        mitte = von + (bis - von) // 2
        return es_bereich(von, mitte) + es_bereich(mitte + dt.timedelta(days=1), bis)
    return hits


def es_index(von: dt.date, bis: dt.date):
    """{id: _source} für den Zeitraum, monatsweise abgefragt."""
    erg = {}
    start = von
    while start <= bis:
        ende = min((start.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
                   - dt.timedelta(days=1), bis)
        for h in es_bereich(start, ende):
            src = h["_source"]
            m = re.search(r"/pressemitteilungen/(\d+)", src.get("directory", ""))
            if m:
                erg[int(m.group(1))] = src
        log(f"Index {start:%Y-%m}: {len(erg)} Artikel gesamt")
        start = ende + dt.timedelta(days=1)
    return erg


def rss_ids():
    r = http("GET", BASE + "/rss_aktuelle_mitteilungen.xml")
    ids = set()
    if r is None:
        return ids
    root = ElementTree.fromstring(r.content)
    for link in root.iter("link"):
        m = re.search(r"/pressemitteilungen/(\d+)/", link.text or "")
        if m:
            ids.add(int(m.group(1)))
    return ids


# ------------------------------------------------------ HTML → Blöcke ----
BLOCK = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "div", "td", "th",
         "blockquote", "pre", "tr", "ul", "ol", "table"}
BOLD = {"strong", "b"}


class Bloecke(HTMLParser):
    """Zerlegt Inhalts-HTML in Absätze: (art, text, fett_anteil)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.buf, self.fett, self.tag = [], [], 0, "p"
        self.bold_depth = 0
        self.bold_chars = 0

    def flush(self):
        text = "".join(self.buf).replace("­", "")
        text = re.sub(r"[ \t ​]+", " ", text)
        text = re.sub(r" *\n *", "\n", text).strip()
        if text:
            plain = len(re.sub(r"\s", "", text)) or 1
            self.out.append((self.tag, text, min(1.0, self.bold_chars / plain)))
        self.buf, self.bold_chars = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in BLOCK:
            self.flush()
            self.tag = tag
        elif tag == "br":
            self.buf.append("\n")
        elif tag == "hr":
            self.flush()
            self.out.append(("hr", "", 0))
        if tag in BOLD:
            self.bold_depth += 1

    def handle_endtag(self, tag):
        if tag in BOLD and self.bold_depth:
            self.bold_depth -= 1
        if tag in BLOCK:
            self.flush()
            self.tag = "p"

    def handle_data(self, data):
        self.buf.append(data)
        if self.bold_depth:
            self.bold_chars += len(re.sub(r"\s", "", data))

    def close(self):
        super().close()
        self.flush()
        return self.out


def html_bloecke(fragment):
    p = Bloecke()
    p.feed(fragment)
    return p.close()


def html_text(fragment):
    return "\n\n".join(t for k, t, _ in html_bloecke(fragment) if k != "hr")


# ---------------------------------------------- Orte, Dienststellen ----
VERBINDER = {"a.", "d.", "i.", "an", "der", "den", "dem", "am", "im", "in", "bei",
             "ob", "vor", "v.", "b.", "St.", "OT", "Lkr.", "Lkrs.", "LKR.", "Ortsteil",
             "Landkreis", "Lkr", "u.", "und", "OT.", "Gde.", "Gemeinde", "Stadt", "Markt"}
DATELINE_TOKEN = re.compile(r"[^\s]+")
STOPWOERTER = {"Am", "Im", "In", "Der", "Die", "Das", "Ein", "Eine", "Einen", "Bereits",
               "Gestern", "Heute", "Bei", "Nach", "Seit", "Wie", "Zu", "Zum", "Zur", "Auf",
               "Als", "Da", "Ab", "Aus", "Mit", "Gegen", "Während", "Nachdem", "Zeugen",
               "Hinweise", "Update", "Nachtrag", "Ergänzung", "Beschreibung", "Folgemeldung",
               "Erstmeldung", "Achtung", "Hinweis", "Wichtig", "Info", "Foto", "Bild"}
KLEIN = {"an", "der", "den", "dem", "am", "im", "in", "bei", "ob", "vor", "und",
         "a.", "d.", "i.", "v.", "b.", "u.", "OT", "ot"}


def norm_ort(s):
    s = s.strip(" .,:;–-/()")
    s = re.sub(r"\s+", " ", s)
    if not s:
        return None
    kern = " ".join(w for w in s.split(" ") if w not in KLEIN)
    if kern.upper() == kern and any(c.isalpha() for c in kern):
        teile = []
        for w in s.split(" "):
            lw = w.lower()
            if lw in KLEIN:
                teile.append(lw)
            elif re.fullmatch(r"(?:BAB|BAH|[ABS]|ST|AS|AK|AD|TRA|PWC|PP)\d*|\d+[A-Z]?|[A-Z]\d+", w):
                teile.append(w)  # Kürzel wie BAB, A9, B 12, AS
            else:
                teile.append("-".join(x[:1].upper() + x[1:].lower() for x in w.split("-")))
        s = " ".join(teile)
    s = re.sub(r"\.\s+(?=(?:a|i|d|v|b)\.)", " ", s)  # 'Gemünden. a. Main' -> 'Gemünden a. Main'
    return s


def zerlege_dateline(roh):
    """'KARLSTADT, OT STETTEN, LKR. MAIN-SPESSART' -> (orte, landkreise)."""
    orte, lkr = [], []
    roh = re.sub(r"\.\s+(?=(?:Lkr|LKR|Lkrs|LKRS|Landkreis)\b)", ", ", roh)
    for teil in re.split(r"\s*[/,;]\s*|\s+[–-]\s+|\s+u\.\s+|\s+und\s+", roh):
        teil = teil.strip()
        if not teil:
            continue
        m = re.match(r"(?i)^(?:lkr\.?|lkrs\.?|landkreis)\s+(.+)$", teil)
        if m:
            n = norm_ort(m.group(1))
            if n:
                lkr.append(n)
            continue
        teil = re.sub(r"(?i)^(?:ot\.?|ortsteil|gde\.?|gemeinde)\s+", "", teil)
        teil = re.sub(r"(?i)^(?:im\s+)?(?:raum|bereich|gemeindebereich|stadtgebiet)\s+", "", teil)
        n = norm_ort(teil)
        if n and len(n) > 1 and n.lower() not in NICHT_ORT and n not in orte:
            orte.append(n)
    return orte, lkr


NICHT_ORT = {"stadtgebiet", "landkreis", "gemeindebereich", "raum", "bereich", "region",
             "stadt", "gemeinde", "landkreisbereich", "dienstbereich", "inspektionsbereich"}


def finde_dateline(text):
    """Erkennt 'ORT.'/'ORT:' am Anfang eines Absatzes.
    Rückgabe (roh_ort, meldungsnr, rest) oder (None, None, text)."""
    tokens = list(DATELINE_TOKEN.finditer(text[:200]))
    ende = 0
    satzzeichen = False
    for t in tokens:
        w = t.group(0)
        kern = w.strip(".,:;()–-/&")
        if not kern:  # reine Satzzeichen wie '–', '/', '&'
            ende = t.end()
            if re.search(r"[.:–]", w):
                satzzeichen = True
            continue
        if w in VERBINDER or (kern in KLEIN and kern.islower()):
            ende = t.end()
            continue
        if re.fullmatch(r"\(?\d{1,5}\)?[.:]?", w):  # Meldungsnummer (1007) oder 'BAB 8'
            ende = t.end()
            if re.search(r"[.:]$", w):
                satzzeichen = True
            continue
        buchst = re.sub(r"[^A-Za-zÄÖÜäöüß]", "", kern)
        if buchst and buchst.upper() == buchst:
            ende = t.end()
            if re.search(r"[.:]\)?$", w):
                satzzeichen = True
            continue
        break
    praefix = text[:ende]
    if satzzeichen and len(re.sub(r"[^A-ZÄÖÜ]", "", praefix)) >= 3:
        nr = None
        m = re.search(r"\((\d{1,5})\)", praefix)
        if m:
            nr = m.group(1)
            praefix = praefix.replace(m.group(0), " ")
        roh = re.sub(r"\s+", " ", praefix).strip(" .:–-,")
        # Fälle wie 'A9/AS LANGENBRÜCK' ok; einzelne Kürzel wie 'PI.' verwerfen
        if len(roh) >= 3:
            return roh, nr, text[ende:].lstrip()
    # gemischte Schreibweise: 'Lindenberg. In der Nacht ...'
    m = re.match(r"^([A-ZÄÖÜ][a-zäöüß]+(?:[- ](?:[A-ZÄÖÜ][a-zäöüß]+|an der|am|im|a\.|i\.|d\.))*"
                 r"(?:/[A-ZÄÖÜ][a-zäöüß]+(?:[- ][A-ZÄÖÜ][a-zäöüß]+)*)?)\.\s+(?=[A-ZÄÖÜ])", text)
    if (m and m.group(1).split()[0] not in STOPWOERTER and len(m.group(1)) <= 40
            and not re.match(r"(?:Polizei|Kriminal|Verkehrs|Staatsanwalt)", m.group(1))):
        return m.group(1), None, text[m.end():]
    # Augsburger Format: 'Hochzoll – Am Sonntag ...', 'Neusäß/Westheim – In der Nacht ...'
    m = re.match(r"^([A-ZÄÖÜ][\wäöüß.\-]*(?:\s?/\s?[A-ZÄÖÜ][\wäöüß.\-]*| [A-ZÄÖÜ][\wäöüß.\-]*){0,2})"
                 r"\s+[–—]\s+(?=[A-ZÄÖÜ])", text)
    if (m and len(text[m.end():].split()) >= 8 and len(m.group(1)) <= 45 and m.group(1).split()[0] not in STOPWOERTER
            and not re.search(r"\d{2}", m.group(1))):
        return m.group(1), None, text[m.end():]
    return None, None, text


DST_ENDE = re.compile(r"\(\s*([^()]{2,70}?)\s*\)\s*[.\s]*$")
DST_OK = re.compile(r"^(?:[A-ZÄÖÜ]{2,}[A-Za-zÄÖÜäöüß()]*|Polizei\w*|Kripo\w*|Kriminal\w*|"
                    r"Verkehrs\w*|Grenz\w*|Autobahn\w*|Wasserschutz\w*|Pressestelle\w*)\b")
LKR_RE = re.compile(r"\b(?:Lkr\.?|Lkrs\.?|LKR\.?|Landkreis(?:es)?)\s+"
                    r"([A-ZÄÖÜ][\wäöüßÄÖÜ]+(?:-[A-ZÄÖÜ][\wäöüßÄÖÜ]+)*"
                    r"(?:\s(?:a\.|i\.|an der|am)\s?[A-ZÄÖÜ][\wäöüß.]+)?)")


def finde_dienststelle(text):
    m = DST_ENDE.search(text)
    if m:
        s = m.group(1).strip()
        if DST_OK.match(s) and not re.search(r"\d{3,}|Euro|EUR|km/h|Promille", s):
            return s
    return None


def finde_landkreise(text):
    out = []
    for x in LKR_RE.findall(text):
        n = norm_ort(x)
        if n and n not in out:
            out.append(n)
    return out


# ------------------------------------------------------ Segmentierung ----
TRENNER = re.compile(r"^[\s\-–—_*•·=~.]{1,40}$")
SAMMEL_TITEL = re.compile(
    r"(?i)presse(meldung|bericht|mitteilung|information)en|medieninfo|medieninformation|"
    r"pressebericht|tagesbericht|polizeibericht|meldungen (des|der|vom|aus)|"
    r"pp \w+ ?\|? ?pressemeldungen|sicherheitsreport|wochenendbericht")
BOILERPLATE = re.compile(r"(?i)die tagesaktuellen meldungen|whatsapp|abonnieren sie|"
                         r"folgen sie uns|mobile wache|instagram|facebook")


def ist_ueberschrift(tag, text, fett, naechster_text=None):
    if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        return True
    if len(text) > 300 or (len(text) > 220 and fett < 0.9):
        return False
    if "\n" in text.strip() and fett < 0.9:
        return False
    if re.search(r"[.!]\s*$", text) and len(text) > 40:  # fetter Schlusssatz, keine Überschrift
        return False
    if fett >= 0.9 and not finde_dateline(text)[0]:
        return True
    return False


def segmentiere(bloecke):
    """bloecke: [(tag, text, fett)] -> [{ueberschrift, absaetze}]"""
    segs, cur = [], {"kopf": [], "absaetze": [], "dst": None}

    def schliessen():
        nonlocal cur
        if cur["kopf"] or cur["absaetze"]:
            segs.append(cur)
        cur = {"kopf": [], "absaetze": [], "dst": aktuelle_dst}

    aktuelle_dst = None
    cur["dst"] = None
    for i, (tag, text, fett) in enumerate(bloecke):
        if tag == "hr" or TRENNER.match(text):
            schliessen()
            continue
        # Zwischenüberschrift 'Polizeiinspektion Würzburg-Land' gilt bis zur nächsten
        if DST_KOPF.match(text) and len(text) <= 70 and (fett >= 0.9 or tag.startswith("h")):
            if cur["absaetze"]:
                schliessen()
            aktuelle_dst = text.strip()
            cur["dst"] = aktuelle_dst
            continue
        # 'Kennzeichen gestohlen<br><br>IMMENSTADT. Im Zeitraum ...' in einem Absatz
        if "\n" in text and fett < 0.9:
            erste, rest = text.split("\n", 1)
            rest = rest.strip()
            if (len(erste) <= 160 and not re.search(r"[.!?]$", erste.strip())
                    and finde_dateline(rest)[0] and not finde_dateline(erste)[0]):
                if cur["absaetze"]:
                    schliessen()
                cur["kopf"].append(erste.strip())
                cur["absaetze"].append(rest)
                continue
        if ist_ueberschrift(tag, text, fett):
            if cur["absaetze"]:
                schliessen()
            cur["kopf"].append(text)
            continue
        # neue Dateline nach bereits vorhandener Dateline -> neue Meldung
        if cur["absaetze"] and finde_dateline(text)[0] and any(
                finde_dateline(a)[0] for a in cur["absaetze"]):
            schliessen()
        cur["absaetze"].append(text)
    schliessen()

    # Schwaben-Format: nach '-' kurzer Titel ohne Punkt, dann 'ORT. ...'
    for s in segs:
        if not s["kopf"] and len(s["absaetze"]) >= 2:
            erster = s["absaetze"][0]
            if (len(erster) <= 160 and not re.search(r"[.!?:]$", erster)
                    and not finde_dateline(erster)[0]):
                s["kopf"].append(s["absaetze"].pop(0))
    return segs


DST_KOPF = re.compile(r"^(?:Polizeiinspektion|Polizeistation|Kriminalpolizeiinspektion|"
                      r"Verkehrspolizeiinspektion|Grenzpolizeiinspektion|Autobahnpolizeistation|"
                      r"Wasserschutzpolizei\w*|Kriminalpolizei|Verkehrspolizei|Polizeiinspektionen)\b"
                      r"[^.:!?]*$")


def meldung_aus_segment(kopf, absaetze, abschnitt, dst_kopf=None):
    ueberschrift = kopf[-1] if kopf else None
    text = "\n\n".join(absaetze).strip()
    ort_roh, nr, _ = (None, None, None)
    for a in absaetze[:2]:
        ort_roh, nr, _ = finde_dateline(a)
        if ort_roh:
            break
    if ueberschrift:
        m = re.match(r"^(\d{1,5})\.\s+(.+)$", ueberschrift)
        if m:  # München: '1724.   Einbruch in zwei Wohnungen – Gräfelfing'
            nr = nr or m.group(1)
            if not ort_roh:
                m2 = re.search(r"\s[–-]\s([A-ZÄÖÜ][^–]{1,40})$", m.group(2).split("\n")[0])
                if m2:
                    ort_roh = m2.group(1).strip()
    if ort_roh and re.match(r"(?i)(polizei|kriminal|staatsanwalt|pressestelle|landeskriminal)", ort_roh):
        ort_roh = None
    orte, lkr = zerlege_dateline(ort_roh) if ort_roh else ([], [])
    lkr += [x for x in finde_landkreise(text) if x not in lkr]
    return {
        "abschnitt": abschnitt, "ueberschrift": ueberschrift, "ort": ort_roh,
        "orte": orte, "landkreise": lkr, "dienststelle": finde_dienststelle(text) or dst_kopf,
        "meldungsnr": nr, "text": text,
    }


# ------------------------------------------------------ Artikelparser ----
def attr(tag_html, name):
    m = re.search(r'\s%s="(.*?)"' % re.escape(name), tag_html, re.S)
    return html.unescape(m.group(1)).strip() if m else None


def parse_artikel(seite):
    i, j = seite.find("<main"), seite.find("</main>")
    main = seite[i:j] if i >= 0 and j > i else seite
    erg = {}

    m = re.search(r"bp-page-date.*?<span[^>]*>(.*?)</span>", main, re.S)
    kopfzeile = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4}),?\s*(.*)$", kopfzeile)
    erg["datum"] = dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else None
    erg["herausgeber"] = (m.group(4).strip() or None) if m else (kopfzeile or None)

    m = re.search(r'<bp-headline[^>]*size="h1"[^>]*>', main, re.S)
    erg["titel"] = attr(m.group(0), "title") if m else None
    if not erg["titel"]:
        m = re.search(r"<title>(.*?)</title>", seite, re.S)
        erg["titel"] = html.unescape(m.group(1)).replace("Die Bayerische Polizei - ", "").strip() if m else ""

    # Inhaltsteile in Dokumentreihenfolge: Textblöcke und Akkordeon-Einträge
    teile = []
    for m in re.finditer(r'<div class="w-100 hyphens bp-iwe2">(.*?)</div>\s*</div>\s*</div>\s*</section>'
                         r"|<bp-item json='(.*?)'></bp-item>", main, re.S):
        if m.group(1) is not None:
            if m.group(1).strip():
                teile.append((None, m.group(1)))
        else:
            try:
                j = json.loads(html.unescape(m.group(2)))
                d = j.get("data") or {}
                if isinstance(d, dict) and d.get("iwe2"):
                    teile.append((j.get("title") or None,
                                  base64.b64decode(d["iwe2"]).decode("utf-8", "replace")))
            except (ValueError, KeyError):
                pass

    bilder = []
    for m in re.finditer(r"<bp-image\b(.*?)>", main, re.S):
        t = m.group(1)
        try:
            img = json.loads(attr(t, "image") or "{}")
        except ValueError:
            img = {}
        url = img.get("dz") or img.get("xl") or img.get("lg")
        if url:
            bilder.append({"url": BASE + url if url.startswith("/") else url,
                           "alt": attr(t, "alt"), "titel": attr(t, "title"),
                           "beschreibung": attr(t, "description"),
                           "copyright": attr(t, "copyright")})
    erg["bilder"] = bilder

    erg["inhalt_html"] = "\n".join(
        (f'<section data-abschnitt="{html.escape(a)}">\n{h}\n</section>' if a else h)
        for a, h in teile)
    erg["inhalt_text"] = "\n\n".join(
        ((a + "\n\n") if a else "") + html_text(h) for a, h in teile).strip()

    # Meldungen bilden
    segs = []
    for abschnitt, h in teile:
        for s in segmentiere(html_bloecke(h)):
            segs.append((abschnitt, s))
    mit_dateline = sum(1 for _, s in segs if s["absaetze"] and finde_dateline(s["absaetze"][0])[0])
    sammel = bool(any(a for a, _ in teile) or SAMMEL_TITEL.search(erg["titel"] or "")
                  or mit_dateline >= 2)
    meldungen = []
    if sammel:
        for abschnitt, s in segs:
            if not s["absaetze"]:
                continue  # Inhaltsverzeichnis / leere Köpfe
            gesamt = " ".join(s["absaetze"])
            if not s["kopf"] and BOILERPLATE.search(gesamt) and len(gesamt) < 600:
                continue
            meldungen.append(meldung_aus_segment(s["kopf"], s["absaetze"], abschnitt, s.get("dst")))
        if len(meldungen) < 2:
            sammel = False
    if not sammel:
        absaetze = [t for k, t, _ in html_bloecke("\n".join(h for _, h in teile))
                    if k != "hr" and not TRENNER.match(t)]
        meldungen = [meldung_aus_segment([erg["titel"]], absaetze, None)] if absaetze else []
    for n, mm in enumerate(meldungen, 1):
        mm["nr"] = n
    erg["ist_sammelbericht"] = sammel
    erg["meldungen"] = meldungen

    def uniq(xs):
        out = []
        for x in xs:
            if x and x not in out:
                out.append(x)
        return out
    erg["orte"] = uniq(o for mm in meldungen for o in mm["orte"])
    erg["landkreise"] = uniq(o for mm in meldungen for o in mm["landkreise"])
    erg["dienststellen"] = uniq(mm["dienststelle"] for mm in meldungen)
    erg["inhalt_hash"] = hashlib.sha256(
        (str(erg["titel"]) + "\0" + erg["inhalt_html"] + "\0" +
         json.dumps(bilder, sort_keys=True)).encode()).hexdigest()
    return erg


# ---------------------------------------------------------------- DB ----
def db_connect():
    pw = os.environ.get("PM_DB_PASSWORD")
    if not pw:
        f = os.environ.get("PM_DB_PASSWORD_FILE", os.path.join(HERE, "db_password.txt"))
        with open(f, encoding="utf-8") as fh:
            pw = fh.read().strip()
    return psycopg2.connect(host=os.environ.get("PM_DB_HOST", "localhost"),
                            port=int(os.environ.get("PM_DB_PORT", "5432")),
                            dbname=os.environ.get("PM_DB_NAME", "pressearchiv"),
                            user=os.environ.get("PM_DB_USER", "pressearchiv"),
                            password=pw, application_name="pressearchiv")


def ts_aus_index(src):
    ms = (src or {}).get("sort_date_js")
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc) if ms else None


def kw_liste(src):
    kw = (src or {}).get("keywords") or []
    if isinstance(kw, str):
        kw = [kw]
    kw = [str(k).strip() for k in kw if str(k).strip()]
    return kw or None


def datum_aus_index(src, fallback=None):
    """Datum aus dem Suchindex (created_date DD.MM.YYYY) – zuverlässiger als die Seitenangabe."""
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})$", ((src or {}).get("created_date") or "").strip())
    return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else fallback


def speichern(cur, aid, a, src):
    """Upsert; Rückgabe 'neu' | 'geaendert' | 'unveraendert'."""
    cur.execute("SELECT inhalt_hash FROM pm.artikel WHERE id=%s", (aid,))
    alt = cur.fetchone()
    if alt and alt[0] == a["inhalt_hash"]:
        cur.execute("""UPDATE pm.artikel SET geprueft_am=now(),
                         datum=coalesce(%s, datum),
                         veroeffentlicht=coalesce(%s, veroeffentlicht),
                         teaser=coalesce(%s, teaser),
                         keywords=coalesce(%s, keywords),
                         quelle_index=coalesce(%s, quelle_index)
                       WHERE id=%s""",
                    (datum_aus_index(src), ts_aus_index(src), (src or {}).get("teaser_text"),
                     kw_liste(src),
                     psycopg2.extras.Json(src) if src else None, aid))
        return "unveraendert"
    werte = dict(
        id=aid, url=f"{BASE}/aktuelles/pressemitteilungen/{aid:06d}/index.html",
        titel=a["titel"] or (src or {}).get("title") or "", datum=datum_aus_index(src, a["datum"]),
        veroeffentlicht=ts_aus_index(src),
        herausgeber=a["herausgeber"] or (src or {}).get("creating_organization"),
        teaser=(src or {}).get("teaser_text"), ist_sammelbericht=a["ist_sammelbericht"],
        anzahl_meldungen=len(a["meldungen"]), orte=a["orte"], landkreise=a["landkreise"],
        dienststellen=a["dienststellen"], keywords=kw_liste(src),
        bilder=psycopg2.extras.Json(a["bilder"]), inhalt_html=a["inhalt_html"],
        inhalt_text=a["inhalt_text"], quelle_index=psycopg2.extras.Json(src) if src else None,
        inhalt_hash=a["inhalt_hash"])
    cur.execute("""
        INSERT INTO pm.artikel (id,url,titel,datum,veroeffentlicht,herausgeber,teaser,
            ist_sammelbericht,anzahl_meldungen,orte,landkreise,dienststellen,keywords,bilder,
            inhalt_html,inhalt_text,quelle_index,inhalt_hash)
        VALUES (%(id)s,%(url)s,%(titel)s,%(datum)s,%(veroeffentlicht)s,%(herausgeber)s,%(teaser)s,
            %(ist_sammelbericht)s,%(anzahl_meldungen)s,%(orte)s,%(landkreise)s,%(dienststellen)s,
            %(keywords)s,%(bilder)s,%(inhalt_html)s,%(inhalt_text)s,%(quelle_index)s,%(inhalt_hash)s)
        ON CONFLICT (id) DO UPDATE SET
            titel=EXCLUDED.titel, datum=EXCLUDED.datum,
            veroeffentlicht=coalesce(EXCLUDED.veroeffentlicht, pm.artikel.veroeffentlicht),
            herausgeber=EXCLUDED.herausgeber,
            teaser=coalesce(EXCLUDED.teaser, pm.artikel.teaser),
            ist_sammelbericht=EXCLUDED.ist_sammelbericht, anzahl_meldungen=EXCLUDED.anzahl_meldungen,
            orte=EXCLUDED.orte, landkreise=EXCLUDED.landkreise, dienststellen=EXCLUDED.dienststellen,
            keywords=coalesce(EXCLUDED.keywords, pm.artikel.keywords), bilder=EXCLUDED.bilder,
            inhalt_html=EXCLUDED.inhalt_html, inhalt_text=EXCLUDED.inhalt_text,
            quelle_index=coalesce(EXCLUDED.quelle_index, pm.artikel.quelle_index),
            inhalt_hash=EXCLUDED.inhalt_hash, geaendert_am=now(), geprueft_am=now()
        """, werte)
    meldungen_schreiben(cur, aid, a["meldungen"])
    return "geaendert" if alt else "neu"


def meldungen_schreiben(cur, aid, meldungen):
    cur.execute("DELETE FROM pm.meldung WHERE artikel_id=%s", (aid,))
    if meldungen:
        psycopg2.extras.execute_values(cur, """
            INSERT INTO pm.meldung (artikel_id,nr,abschnitt,ueberschrift,ort,orte,dienststelle,meldungsnr,text)
            VALUES %s""", [(aid, m["nr"], m["abschnitt"], m["ueberschrift"], m["ort"], m["orte"],
                            m["dienststelle"], m["meldungsnr"], m["text"]) for m in meldungen])


def dienststellen_laden(conn):
    r = http("GET", BASE + "/sa/dienststellen/dienststellen.json")
    if r is None:
        return
    with conn.cursor() as cur:
        for d in r.json():
            cur.execute("""
                INSERT INTO pm.dienststelle (og_schluessel,bezeichnung,strasse,hausnummer,plz,ort,
                                             telefon,fax,email,rohdaten)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (og_schluessel) DO UPDATE SET bezeichnung=EXCLUDED.bezeichnung,
                  strasse=EXCLUDED.strasse, hausnummer=EXCLUDED.hausnummer, plz=EXCLUDED.plz,
                  ort=EXCLUDED.ort, telefon=EXCLUDED.telefon, fax=EXCLUDED.fax, email=EXCLUDED.email,
                  rohdaten=EXCLUDED.rohdaten, aktualisiert_am=now()""",
                        (d.get("dstog2s"), d.get("dstdesc") or "", d.get("dststr"), d.get("dsthnr"),
                         d.get("dstplz"), d.get("dstgmdkt"), d.get("dsttele"), d.get("dsttelf"),
                         d.get("dstmail"), psycopg2.extras.Json(d)))
    conn.commit()


# ------------------------------------------------------------- Läufe ----
def abrufen(aid):
    r = http("GET", f"{BASE}/aktuelles/pressemitteilungen/{aid:06d}/index.html")
    if r is None:
        return aid, None
    r.encoding = "utf-8"
    return aid, parse_artikel(r.text)


def verarbeite(conn, modus, ids_src, threads=3, nur_fehlende=False):
    cur = conn.cursor()
    cur.execute("INSERT INTO pm.lauf (modus) VALUES (%s) RETURNING id", (modus,))
    lauf_id = cur.fetchone()[0]
    conn.commit()
    ids = sorted(ids_src, reverse=True)
    if nur_fehlende:
        cur.execute("SELECT id FROM pm.artikel")
        vorhanden = {r[0] for r in cur.fetchall()}
        ids = [i for i in ids if i not in vorhanden]
    zaehler = {"neu": 0, "geaendert": 0, "unveraendert": 0, "fehler": 0, "404": 0}
    log(f"Lauf {lauf_id} ({modus}): {len(ids)} Artikel abzurufen")
    with ThreadPoolExecutor(max_workers=threads) as ex:
        futs = {ex.submit(abrufen, i): i for i in ids}
        for k, f in enumerate(as_completed(futs), 1):
            aid = futs[f]
            try:
                _, art = f.result()
                if art is None:
                    zaehler["404"] += 1
                else:
                    zaehler[speichern(cur, aid, art, ids_src.get(aid))] += 1
                conn.commit()
            except Exception as e:  # einzelner Artikel darf den Lauf nicht abbrechen
                conn.rollback()
                zaehler["fehler"] += 1
                log(f"Fehler bei {aid}: {type(e).__name__}: {e}")
            if k % 200 == 0 or k == len(ids):
                log(f"{k}/{len(ids)} {zaehler}")
    cur.execute("""UPDATE pm.lauf SET beendet=now(), neu=%s, geaendert=%s, unveraendert=%s,
                   fehler=%s, bemerkung=%s WHERE id=%s""",
                (zaehler["neu"], zaehler["geaendert"], zaehler["unveraendert"], zaehler["fehler"],
                 f"404: {zaehler['404']}", lauf_id))
    conn.commit()
    log("Fertig:", zaehler)
    return zaehler


def neu_parsen(conn):
    """Meldungen aus gespeichertem HTML neu ableiten (nach Parser-Verbesserungen)."""
    cur = conn.cursor()
    cur.execute("SELECT id, titel, inhalt_html FROM pm.artikel")
    rows = cur.fetchall()
    for n, (aid, titel, h) in enumerate(rows, 1):
        teile_html = (f'<main><bp-headline size="h1" title="{html.escape(titel)}"></bp-headline>')
        body = []
        for m in re.finditer(r'<section data-abschnitt="(.*?)">\n(.*?)\n</section>', h, re.S):
            body.append((html.unescape(m.group(1)), m.group(2)))
        rest = re.sub(r'<section data-abschnitt=".*?">\n.*?\n</section>', "", h, flags=re.S).strip()
        for a, x in body:
            j = json.dumps({"title": a, "data": {"iwe2": base64.b64encode(x.encode()).decode()}})
            teile_html += f"<bp-item json='{html.escape(j, quote=True)}'></bp-item>"
        if rest:
            teile_html += (f'<div class="w-100 hyphens bp-iwe2">{rest}</div>\n</div>\n</div>\n</section>')
        a = parse_artikel(teile_html + "</main>")
        cur.execute("""UPDATE pm.artikel SET ist_sammelbericht=%s, anzahl_meldungen=%s, orte=%s,
                       landkreise=%s, dienststellen=%s WHERE id=%s""",
                    (a["ist_sammelbericht"], len(a["meldungen"]), a["orte"], a["landkreise"],
                     a["dienststellen"], aid))
        meldungen_schreiben(cur, aid, a["meldungen"])
        if n % 500 == 0:
            conn.commit()
            log(f"{n}/{len(rows)} neu ausgewertet")
    conn.commit()
    log(f"{len(rows)} Artikel neu ausgewertet")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("voll")
    v.add_argument("--von", default=ARCHIV_START.isoformat())
    v.add_argument("--nur-fehlende", action="store_true")
    v.add_argument("--threads", type=int, default=3)
    u = sub.add_parser("update")
    u.add_argument("--tage", type=int, default=7)
    a = sub.add_parser("artikel")
    a.add_argument("ids", nargs="+", type=int)
    a.add_argument("--zeigen", action="store_true", help="nur parsen und ausgeben, nicht speichern")
    sub.add_parser("neu-parsen")
    args = ap.parse_args()

    if args.cmd == "artikel" and args.zeigen:
        for i in args.ids:
            _, art = abrufen(i)
            if art is None:
                print(i, "nicht gefunden")
                continue
            kurz = {k: v for k, v in art.items() if k not in ("inhalt_html", "inhalt_text", "meldungen")}
            print(json.dumps(kurz, ensure_ascii=False, default=str, indent=1))
            for m in art["meldungen"]:
                print(f"  #{m['nr']} [{m['abschnitt']}] {m['ueberschrift']!r} | ort={m['ort']!r} "
                      f"orte={m['orte']} lkr={m['landkreise']} dst={m['dienststelle']!r} nr={m['meldungsnr']} "
                      f"| {m['text'][:90]!r}")
        return

    conn = db_connect()
    if args.cmd == "voll":
        dienststellen_laden(conn)
        idx = es_index(dt.date.fromisoformat(args.von), dt.date.today())
        for i in rss_ids():
            idx.setdefault(i, None)
        verarbeite(conn, "voll", idx, threads=args.threads, nur_fehlende=args.nur_fehlende)
    elif args.cmd == "update":
        idx = es_index(dt.date.today() - dt.timedelta(days=args.tage), dt.date.today())
        for i in rss_ids():
            idx.setdefault(i, None)
        verarbeite(conn, "update", idx)
    elif args.cmd == "artikel":
        verarbeite(conn, "artikel", {i: None for i in args.ids}, threads=1)
    elif args.cmd == "neu-parsen":
        neu_parsen(conn)
    conn.close()


if __name__ == "__main__":
    main()
