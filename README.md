<p align="center"><img src="assets/logo.svg" alt="Blaulicht-Chronist" width="760"></p>

# Blaulicht-Chronist

*Der fleißige Archivar für Bayerns Polizeimeldungen – er liest jeden Tag mit, schneidet die
Sammelberichte in handliche Einzelmeldungen und legt alles ordentlich in PostgreSQL ab
(und auf Wunsch zusätzlich in Paperless-ngx).*

Quelle: die Pressemitteilungen der Bayerischen Polizei unter
<https://www.polizei.bayern.de/aktuelles/pressemitteilungen/>.

## Was er kann

- **Vollständiger Abruf** des Archivs über den Suchindex der Website (ab 10/2021; vor 2025 lückenhaft)
  plus RSS als Absicherung für die neuesten Meldungen
- **Je Artikel**: Datum, Veröffentlichungszeit, Herausgeber (Präsidium), Titel, Teaser, Keywords,
  Bilder, HTML und Volltext
- **Zerlegung von Sammelberichten** in Einzelmeldungen mit Überschrift, Ort(en), Landkreis,
  meldender Dienststelle und Meldungsnummer – u. a. für die Formate
  - Datelines `KEMPTEN.`, `KARLSTADT, OT STETTEN, LKR. MAIN-SPESSART.`, `Hochzoll – …`
  - Münchner Nummern `1724. Titel – Ort`, Mittelfranken `(1007)`
  - Dienststelle am Ende `(PI Kempten)` oder per Zwischenüberschrift „Polizeiinspektion …“
- **Änderungserkennung** per Inhalts-Hash, Protokoll jedes Laufs
- **Deutsche Volltextsuche** (gewichtete `tsvector`-Spalten, GIN-Indizes)
- **Optional: Spiegelung nach Paperless-ngx** – je Meldung ein Textdokument mit Dokumenttyp
  „Polizeimeldung“, Korrespondent = Präsidium, Speicherpfad und benutzerdefinierten Feldern
  (Meldungs-ID, Ort, Landkreis, Dienststelle, Quelle)

Die Ortserkennung ist heuristisch: Rohwert in `meldung.ort`, normalisiert in `meldung.orte`.

## Bestandteile

| Datei | Zweck |
|---|---|
| `pressearchiv.py` | Abruf, Auswertung, Speicherung |
| `paperless_sync.py` | Spiegelung der Meldungen nach Paperless-ngx |
| `schema.sql` | Schema `pm` (Tabellen, Indizes, Sichten) |
| `docker-compose.yml`, `Dockerfile` | Job-Container `pressearchiv-update` (Image `ghcr.io/gpshansl/blaulicht-chronist`) |
| `.github/workflows/docker.yml` | baut das Image bei jedem Push auf `main` (amd64 + arm64) und legt es in der GitHub Container Registry ab |
| `update.sh` | Aufruf für Cron bzw. die Synology-Aufgabenplanung, Log nach `update.log` |
| `.env.example` | Vorlage für Verbindungs- und Zugangsdaten |

## Einrichtung

1. **Datenbank** (PostgreSQL ≥ 15) anlegen, z. B. als Superuser:
   ```sql
   CREATE ROLE pressearchiv LOGIN PASSWORD '…';
   CREATE DATABASE pressearchiv OWNER pressearchiv TEMPLATE template0 ENCODING 'UTF8';
   ```
   danach als `pressearchiv`: `psql -d pressearchiv -f schema.sql`
2. **`.env`** aus `.env.example` kopieren und ausfüllen (`.env` ist per `.gitignore` ausgeschlossen).
3. **Image holen**: `docker compose pull` – fertig gebaut unter
   [`ghcr.io/gpshansl/blaulicht-chronist`](https://github.com/GPSHansl/blaulicht-chronist/pkgs/container/blaulicht-chronist)
   (Tags `latest`, `sha-…`, bei Releases `x.y.z`). Selbst bauen geht mit `docker compose build`.
   Synology: Container Manager → Projekt → Erstellen → vorhandene `docker-compose.yml` verwenden.
   `update.sh` holt vor jedem Lauf das aktuelle Image.
4. **Erstbefüllung**: `bash update.sh voll` (ca. 1,5 h für ~12.000 Artikel)
5. **Regelmäßig** (z. B. 2× täglich, als root bzw. Docker-berechtigter Benutzer): `bash update.sh`

`update.sh` holt Neues und Geändertes der letzten 7 Tage und spiegelt danach – falls `PL_TOKEN`
gesetzt ist – neue Meldungen nach Paperless. Eine `flock`-Sperre verhindert überlappende Läufe.

Varianten: `update.sh 14` (14 Tage), `update.sh fehlende` (nur fehlende Artikel), `update.sh voll`.

### Einzelaufrufe

```bash
docker compose run --rm pressearchiv-update update --tage 7
docker compose run --rm pressearchiv-update artikel 112531 --zeigen   # Parser-Test ohne Speichern
docker compose run --rm pressearchiv-update neu-parsen                # Meldungen aus gespeichertem HTML neu ableiten
docker compose run --rm --entrypoint python pressearchiv-update -I /app/paperless_sync.py status
```

Ohne Docker: `pip install requests psycopg2-binary`, Umgebungsvariablen aus `.env` setzen und
`python -I pressearchiv.py update --tage 7` bzw. `python -I paperless_sync.py sync`.

## Paperless-ngx

Für den Abgleich einen eigenen Paperless-Benutzer anlegen (dann sieht er die übrigen Dokumente
nicht, und deren automatische Zuordnungen greifen nicht) mit den Rechten
*Dokument: Anzeigen/Hinzufügen/Ändern*, *Dokumenttyp*, *Korrespondent*, *Benutzerdefiniertes Feld*
und optional *Speicherpfad*: jeweils *Anzeigen/Hinzufügen*. Dessen API-Token kommt nach `PL_TOKEN`.

- Die Zuordnung Meldung → Paperless-Dokument steht in `pm.paperless`; es wird nichts doppelt hochgeladen.
- Paperless verarbeitet grob ein Textdokument je 4–5 s – die Erstübernahme von ~68.000 Meldungen
  dauert also einige Tage. `paperless_sync.py` drosselt selbst (max. 300 offene Uploads).
- Die Textdateien tragen eine UTF-8-Kennung (BOM), damit die Vorschau Umlaute richtig zeigt.
- Nachträglich geänderte Meldungen werden nicht erneut übertragen.

## Datenmodell (Schema `pm`)

- `artikel` – eine Zeile je Webseite (`id` = Node-ID), u. a. `datum`, `veroeffentlicht`, `herausgeber`,
  `titel`, `teaser`, `ist_sammelbericht`, `orte[]`, `landkreise[]`, `dienststellen[]`, `keywords[]`,
  `bilder`, `inhalt_html`, `inhalt_text`, `quelle_index`, `tsv`
- `meldung` – Einzelmeldungen (`artikel_id`, `nr`, `abschnitt`, `ueberschrift`, `ort`, `orte[]`,
  `dienststelle`, `meldungsnr`, `text`, `tsv`)
- `dienststelle` – Dienststellenverzeichnis der Website
- `lauf` – Protokoll der Abrufe
- `paperless` – Zuordnung zu Paperless-Dokumenten (legt `paperless_sync.py` an)
- Sichten `v_meldung` (Meldung + Artikeldaten), `v_monat` (Statistik)

## Beispielabfragen

```sql
-- Volltextsuche (deutsch, mit Wortstamm)
SELECT datum, herausgeber, ueberschrift, ort
FROM pm.v_meldung m JOIN pm.meldung x USING (artikel_id, nr)
WHERE x.tsv @@ websearch_to_tsquery('german', 'Einbruch Zeugen -Pkw')
ORDER BY datum DESC LIMIT 20;

-- Meldungen zu einem Ort
SELECT datum, ueberschrift, dienststelle FROM pm.v_meldung
WHERE orte @> ARRAY['Kempten'] ORDER BY datum DESC;

-- Häufigste Orte
SELECT o, count(*) FROM pm.meldung, unnest(orte) o GROUP BY 1 ORDER BY 2 DESC LIMIT 30;
```

## Hinweise

- Der Abruf ist höflich gedrosselt (Pausen zwischen Anfragen, eigener User-Agent) – bitte so lassen.
- Die Inhalte sind Pressemitteilungen der Bayerischen Polizei; für die Weiterverwendung gelten deren
  Nutzungsbedingungen. Das Projekt ist für ein privates Archiv gedacht.

## Lizenz

[MIT](LICENSE)
