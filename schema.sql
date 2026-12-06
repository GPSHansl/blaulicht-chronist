-- Archiv der Pressemitteilungen der Bayerischen Polizei
-- Quelle: https://www.polizei.bayern.de/aktuelles/pressemitteilungen/
-- Wird beim ersten Start des Containers automatisch ausgeführt; idempotent.

CREATE SCHEMA IF NOT EXISTS pm;
SET search_path = pm, public;

-- Präsidien / Dienststellen laut /sa/dienststellen/dienststellen.json
CREATE TABLE IF NOT EXISTS pm.dienststelle (
    og_schluessel  text PRIMARY KEY,         -- dstog2s
    bezeichnung    text NOT NULL,            -- dstdesc
    strasse        text,
    hausnummer     text,
    plz            text,
    ort            text,                     -- dstgmdkt
    telefon        text,
    fax            text,
    email          text,
    rohdaten       jsonb,
    aktualisiert_am timestamptz NOT NULL DEFAULT now()
);

-- Ein Datensatz je veröffentlichter Pressemitteilung (Webseite)
CREATE TABLE IF NOT EXISTS pm.artikel (
    id               integer PRIMARY KEY,    -- Node-ID aus der URL
    url              text NOT NULL,
    titel            text NOT NULL,
    datum            date,                   -- Datum laut Seite
    veroeffentlicht  timestamptz,            -- Zeitstempel laut Suchindex (sort_date)
    herausgeber      text,                   -- z. B. „Polizeipräsidium Schwaben Süd/West“
    teaser           text,
    ist_sammelbericht boolean NOT NULL DEFAULT false,
    anzahl_meldungen integer,
    orte             text[],                 -- alle erkannten Orte (Datelines)
    landkreise       text[],
    dienststellen    text[],                 -- z. B. {"PI Kempten","KPI Memmingen"}
    keywords         text[],
    bilder           jsonb,                  -- [{url, alt, title, copyright}]
    inhalt_html      text,                   -- bereinigtes Inhalts-HTML
    inhalt_text      text,                   -- Klartext
    quelle_index     jsonb,                  -- Rohdatensatz aus dem Suchindex
    inhalt_hash      text,                   -- SHA-256 des Inhalts (Änderungserkennung)
    erfasst_am       timestamptz NOT NULL DEFAULT now(),
    geaendert_am     timestamptz NOT NULL DEFAULT now(),
    geprueft_am      timestamptz NOT NULL DEFAULT now(),
    tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('german', coalesce(titel, '')), 'A') ||
        setweight(to_tsvector('german', coalesce(teaser, '')), 'B') ||
        setweight(to_tsvector('german', coalesce(inhalt_text, '')), 'C')
    ) STORED
);
CREATE INDEX IF NOT EXISTS artikel_datum_idx       ON pm.artikel (datum DESC);
CREATE INDEX IF NOT EXISTS artikel_herausgeber_idx ON pm.artikel (herausgeber);
CREATE INDEX IF NOT EXISTS artikel_orte_idx        ON pm.artikel USING gin (orte);
CREATE INDEX IF NOT EXISTS artikel_dst_idx         ON pm.artikel USING gin (dienststellen);
CREATE INDEX IF NOT EXISTS artikel_tsv_idx         ON pm.artikel USING gin (tsv);

-- Einzelmeldungen: bei Sammelberichten je Teilmeldung ein Datensatz,
-- bei Einzelmeldungen genau ein Datensatz (nr = 1)
CREATE TABLE IF NOT EXISTS pm.meldung (
    artikel_id    integer NOT NULL REFERENCES pm.artikel (id) ON DELETE CASCADE,
    nr            integer NOT NULL,          -- laufende Nummer im Artikel
    abschnitt     text,                      -- Akkordeon-Abschnitt (Region/Inspektion)
    ueberschrift  text,
    ort           text,                      -- Dateline, z. B. „GÜNZBURG/LEINHEIM“
    orte          text[],                    -- Dateline aufgeteilt
    dienststelle  text,                      -- Kürzel am Ende, z. B. „PI Kempten“
    meldungsnr    text,                      -- z. B. „(1007)“ bei PP Mittelfranken
    text          text NOT NULL,
    tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('german', coalesce(ueberschrift, '')), 'A') ||
        setweight(to_tsvector('german', coalesce(text, '')), 'B')
    ) STORED,
    PRIMARY KEY (artikel_id, nr)
);
CREATE INDEX IF NOT EXISTS meldung_ort_idx  ON pm.meldung (ort);
CREATE INDEX IF NOT EXISTS meldung_orte_idx ON pm.meldung USING gin (orte);
CREATE INDEX IF NOT EXISTS meldung_dst_idx  ON pm.meldung (dienststelle);
CREATE INDEX IF NOT EXISTS meldung_tsv_idx  ON pm.meldung USING gin (tsv);

-- Protokoll der Abrufläufe
CREATE TABLE IF NOT EXISTS pm.lauf (
    id          bigserial PRIMARY KEY,
    modus       text NOT NULL,
    gestartet   timestamptz NOT NULL DEFAULT now(),
    beendet     timestamptz,
    neu         integer DEFAULT 0,
    geaendert   integer DEFAULT 0,
    unveraendert integer DEFAULT 0,
    fehler      integer DEFAULT 0,
    bemerkung   text
);

-- Bequeme Sicht: Meldungen mit Artikel-Metadaten
CREATE OR REPLACE VIEW pm.v_meldung AS
SELECT a.id AS artikel_id, m.nr, a.datum, a.veroeffentlicht, a.herausgeber,
       a.titel AS artikel_titel, m.abschnitt, m.ueberschrift, m.ort, m.orte,
       m.dienststelle, m.meldungsnr, m.text, a.url
FROM pm.meldung m JOIN pm.artikel a ON a.id = m.artikel_id;

-- Statistik je Monat und Herausgeber
CREATE OR REPLACE VIEW pm.v_monat AS
SELECT date_trunc('month', a.datum)::date AS monat, a.herausgeber,
       count(DISTINCT a.id) AS artikel, count(m.*) AS meldungen
FROM pm.artikel a LEFT JOIN pm.meldung m ON m.artikel_id = a.id
GROUP BY 1, 2;
