#!/usr/bin/env python3
"""
Spiegelt die Einzelmeldungen aus pm.meldung als Textdokumente nach Paperless-ngx.

Die Datenbank bleibt die Quelle. Je Meldung ein Dokument:
  Titel = Überschrift, Ausstellungsdatum = Meldungsdatum, Korrespondent = Präsidium,
  Dokumenttyp „Polizeimeldung“, benutzerdefinierte Felder Meldungs-ID, Ort, Landkreis,
  Dienststelle, Quelle.
Zuordnung Meldung -> Paperless-Dokument in pm.paperless (kein doppeltes Hochladen).

Aufrufe:
  python -I paperless_sync.py sync [--max N] [--neueste-zuerst]   # hochladen (N=0: alle)
  python -I paperless_sync.py status                              # Stand anzeigen

Umgebung: PL_URL (Standard http://localhost:8000), Token in PL_TOKEN oder PL_TOKEN_FILE (Standard
paperless_token.txt neben dem Skript), dazu die PM_DB_*-Variablen wie pressearchiv.py.
"""
import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import sys
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("pressearchiv", os.path.join(HERE, "pressearchiv.py"))
pa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pa)          # db_connect, Ausgabe-Einstellungen

PL_URL = os.environ.get("PL_URL", "http://localhost:8000").rstrip("/")
DOKTYP = "Polizeimeldung"
SPEICHERPFAD = ("Polizeimeldungen", "polizei/{{ created_year }}/{{ correspondent }}/{{ title }}")
FELDER = {  # Name -> Datentyp
    "Meldungs-ID": "string", "Ort": "string", "Landkreis": "string",
    "Dienststelle": "string", "Quelle": "url",
}
STEUERZEICHEN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
OFFEN_MAX = 300        # höchstens so viele hochgeladene, noch nicht verarbeitete Dokumente
NEU_SENDEN_NACH = dt.timedelta(hours=12)   # danach gilt ein Upload als verloren


def log(*a):
    print(dt.datetime.now().strftime("%H:%M:%S"), *a, flush=True)


class Paperless:
    def __init__(self):
        token = os.environ.get("PL_TOKEN", "").strip()
        if not token:
            f = os.environ.get("PL_TOKEN_FILE", os.path.join(HERE, "paperless_token.txt"))
            with open(f, encoding="utf-8") as fh:
                token = fh.read().strip()
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Token {token}",
                               "Accept": "application/json; version=9"})

    def req(self, methode, pfad, **kw):
        url = pfad if pfad.startswith("http") else f"{PL_URL}/api/{pfad.lstrip('/')}"
        for versuch in range(5):
            try:
                r = self.s.request(methode, url, timeout=60, **kw)
            except requests.RequestException as e:
                log("Netzwerkfehler", e)
                time.sleep(5 * (versuch + 1))
                continue
            if r.status_code in (502, 503, 504):
                time.sleep(5 * (versuch + 1))
                continue
            return r
        raise RuntimeError(f"Paperless nicht erreichbar: {methode} {url}")

    def alle(self, pfad, **params):
        params.setdefault("page_size", 100)
        r = self.req("GET", pfad, params=params)
        r.raise_for_status()
        d = r.json()
        while True:
            yield from d["results"]
            if not d.get("next"):
                break
            r = self.req("GET", d["next"])
            r.raise_for_status()
            d = r.json()

    def objekt(self, pfad, name, extra=None, pflicht=True):
        """Objekt (Dokumenttyp, Korrespondent, Feld …) holen oder anlegen."""
        try:
            for o in self.alle(pfad, name__iexact=name):
                if o["name"].lower() == name.lower():
                    return o["id"]
        except requests.HTTPError as e:
            if pflicht:
                raise
            log(f"übersprungen ({e.response.status_code}): {pfad} {name}")
            return None
        daten = {"name": name, **(extra or {})}
        r = self.req("POST", pfad, json=daten)
        if r.status_code == 201:
            log(f"angelegt: {pfad} {name}")
            return r.json()["id"]
        if not pflicht:
            log(f"übersprungen ({r.status_code}): {pfad} {name}")
            return None
        raise RuntimeError(f"Anlegen {pfad} {name!r} fehlgeschlagen: {r.status_code} {r.text[:200]}")


def tabelle_anlegen(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pm.paperless (
            artikel_id  integer NOT NULL,
            nr          integer NOT NULL,
            meldungs_id text    NOT NULL UNIQUE,
            doc_id      integer,
            status      text    NOT NULL,          -- eingereicht | ok | fehler
            hochgeladen timestamptz NOT NULL DEFAULT now(),
            bemerkung   text,
            PRIMARY KEY (artikel_id, nr),
            FOREIGN KEY (artikel_id, nr) REFERENCES pm.meldung(artikel_id, nr) ON DELETE CASCADE
        )""")


def text_fuer(m):
    kopf = [
        f"Überschrift: {m['ueberschrift'] or m['titel']}",
        f"Datum: {m['datum']:%d.%m.%Y}" if m["datum"] else None,
        f"Herausgeber: {m['herausgeber']}" if m["herausgeber"] else None,
        f"Ort: {', '.join(m['orte'])}" if m["orte"] else (f"Ort: {m['ort']}" if m["ort"] else None),
        f"Landkreis: {', '.join(m['landkreise'])}" if m["landkreise"] else None,
        f"Dienststelle: {m['dienststelle']}" if m["dienststelle"] else None,
        f"Abschnitt: {m['abschnitt']}" if m["abschnitt"] else None,
        f"Sammelbericht: {m['titel']}" if m["ist_sammelbericht"] else None,
        f"Quelle: {m['url']}",
        f"Meldungs-ID: {m['meldungs_id']}",
    ]
    text = "\n".join(k for k in kopf if k) + "\n\n" + (m["text"] or "") + "\n"
    # Steuerzeichen (z. B. 0x1f aus der Quelle) lassen Paperless die Datei als binär ablehnen
    return STEUERZEICHEN.sub("", text)


def titel_fuer(m):
    t = (m["ueberschrift"] or m["titel"] or "Polizeimeldung").strip()
    ort = m["orte"][0] if m["orte"] else m["ort"]
    if ort and ort.lower() not in t.lower():
        t = f"{ort}: {t}"
    return t[:127]


def landkreise_je_meldung(m):
    """Landkreis aus dem Text der Meldung; Artikelwert nur bei Einzelmeldungen."""
    lkr = pa.finde_landkreise(f"{m['ort'] or ''} {m['text'] or ''}")
    m["landkreise"] = lkr or ([] if m["ist_sammelbericht"] else (m["landkreise"] or []))
    return m


def offene_aufloesen(pl, cur, doktyp):
    """Eingereichte Uploads den fertigen Paperless-Dokumenten zuordnen."""
    cur.execute("SELECT meldungs_id, hochgeladen FROM pm.paperless WHERE status='eingereicht'")
    offen = dict(cur.fetchall())
    if not offen:
        return 0
    seit = min(offen.values()) - dt.timedelta(minutes=10)
    gefunden = 0
    for d in pl.alle("documents/", document_type__id=doktyp, added__gt=seit.isoformat(),
                     ordering="-added", fields="id,original_file_name"):
        t = re.search(r"_(\d+-\d+)\.txt$", d.get("original_file_name") or "")
        mid = t.group(1) if t else None
        if mid in offen:
            cur.execute("UPDATE pm.paperless SET doc_id=%s, status='ok' WHERE meldungs_id=%s",
                        (d["id"], mid))
            gefunden += 1
    # verlorene Uploads (z. B. Fehler im Consumer) zum erneuten Senden freigeben
    cur.execute("""DELETE FROM pm.paperless WHERE status='eingereicht'
                   AND hochgeladen < now() - %s RETURNING meldungs_id""", (NEU_SENDEN_NACH,))
    verloren = cur.rowcount
    if verloren:
        log(f"{verloren} Uploads ohne Ergebnis – werden erneut gesendet")
    return gefunden


def anzahl_offen(cur):
    cur.execute("SELECT count(*) FROM pm.paperless WHERE status='eingereicht'")
    return cur.fetchone()[0]


def sync(args):
    pl = Paperless()
    conn = pa.db_connect()
    conn.autocommit = True
    cur = conn.cursor()
    tabelle_anlegen(cur)

    doktyp = pl.objekt("document_types/", DOKTYP, {"matching_algorithm": 0})
    felder = {n: pl.objekt("custom_fields/", n, {"data_type": t}, pflicht=False)
              for n, t in FELDER.items()}
    if None in felder.values():
        log("Hinweis: benutzerdefinierte Felder nicht verfügbar – Werte stehen nur im Text")
    pfad = pl.objekt("storage_paths/", SPEICHERPFAD[0],
                     {"path": SPEICHERPFAD[1], "matching_algorithm": 0}, pflicht=False)
    korr = {}

    offene_aufloesen(pl, cur, doktyp)

    cur.execute(f"""
        SELECT m.artikel_id, m.nr, m.artikel_id || '-' || m.nr AS meldungs_id,
               m.ueberschrift, m.ort, m.orte, m.dienststelle, m.abschnitt, m.text,
               a.titel, a.datum, a.herausgeber, a.url, a.ist_sammelbericht,
               (SELECT array_agg(DISTINCT l) FROM unnest(a.landkreise) l) AS landkreise
        FROM pm.meldung m JOIN pm.artikel a ON a.id = m.artikel_id
        LEFT JOIN pm.paperless p USING (artikel_id, nr)
        WHERE p.artikel_id IS NULL AND coalesce(m.text, '') <> ''
        ORDER BY a.datum {'DESC' if args.neueste_zuerst else 'ASC'}, m.artikel_id, m.nr
        {'LIMIT %d' % args.max if args.max else ''}""")
    spalten = [c.name for c in cur.description]
    liste = [landkreise_je_meldung(dict(zip(spalten, r))) for r in cur.fetchall()]
    log(f"{len(liste)} Meldungen hochzuladen")

    ok = fehler = 0
    for i, m in enumerate(liste, 1):
        while anzahl_offen(cur) >= OFFEN_MAX:
            time.sleep(20)
            offene_aufloesen(pl, cur, doktyp)
        h = m["herausgeber"] or "Polizei Bayern"
        if h not in korr:
            korr[h] = pl.objekt("correspondents/", h, {"matching_algorithm": 0})
        lkr = ", ".join(m["landkreise"] or [])
        werte = {
            felder["Meldungs-ID"]: m["meldungs_id"],
            felder["Ort"]: ", ".join(m["orte"] or []) or m["ort"] or None,
            felder["Landkreis"]: lkr or None,
            felder["Dienststelle"]: m["dienststelle"],
            felder["Quelle"]: m["url"],
        }
        daten = {
            "title": titel_fuer(m),
            "correspondent": korr[h],
            "document_type": doktyp,
        }
        werte = {str(k): v for k, v in werte.items() if k and v}
        if werte:
            daten["custom_fields"] = json.dumps(werte)
        if m["datum"]:
            daten["created"] = m["datum"].isoformat()
        if pfad:
            daten["storage_path"] = pfad
        name = f"{m['datum'] or 'ohne-datum'}_{m['meldungs_id']}.txt"
        r = pl.req("POST", "documents/post_document/", data=daten,
                   files={"document": (name, text_fuer(m).encode("utf-8-sig"), "text/plain")})
        if r.status_code == 200:
            cur.execute("""INSERT INTO pm.paperless (artikel_id, nr, meldungs_id, status, bemerkung)
                           VALUES (%s,%s,%s,'eingereicht',%s)""",
                        (m["artikel_id"], m["nr"], m["meldungs_id"], r.text.strip('"')))
            ok += 1
        else:
            fehler += 1
            log(f"Fehler {m['meldungs_id']}: {r.status_code} {r.text[:200]}")
            if fehler >= 20 and ok == 0:
                raise SystemExit("Abbruch: Uploads schlagen durchgehend fehl")
        if i % 200 == 0:
            log(f"{i}/{len(liste)} gesendet, offen {anzahl_offen(cur)}")
            offene_aufloesen(pl, cur, doktyp)

    # auf Verarbeitung der letzten Uploads warten (max. 10 Minuten)
    for _ in range(30):
        offene_aufloesen(pl, cur, doktyp)
        if not anzahl_offen(cur):
            break
        time.sleep(20)
    log(f"Fertig: {ok} gesendet, {fehler} Fehler, noch in Verarbeitung {anzahl_offen(cur)}")


def status(_args):
    conn = pa.db_connect()
    cur = conn.cursor()
    cur.execute("SELECT to_regclass('pm.paperless')")
    if not cur.fetchone()[0]:
        print("noch nichts übertragen")
        return
    cur.execute("SELECT status, count(*) FROM pm.paperless GROUP BY 1 ORDER BY 1")
    for s, n in cur.fetchall():
        print(f"{s:12} {n}")
    cur.execute("""SELECT count(*) FROM pm.meldung m LEFT JOIN pm.paperless p USING (artikel_id, nr)
                   WHERE p.artikel_id IS NULL AND coalesce(m.text,'') <> ''""")
    print(f"{'ausstehend':12} {cur.fetchone()[0]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--max", type=int, default=0, help="höchstens N Meldungen (0 = alle)")
    s.add_argument("--neueste-zuerst", action="store_true")
    s.set_defaults(func=sync)
    sub.add_parser("status").set_defaults(func=status)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
