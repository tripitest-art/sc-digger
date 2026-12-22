# sc-digger

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="sc_digger/web/static/img/logo-light.png">
    <source media="(prefers-color-scheme: light)" srcset="sc_digger/web/static/img/logo-dark.png">
    <img alt="sc-digger – Schranz & Hard Techno Crate Digger" src="sc_digger/web/static/img/logo-dark.png" width="320">
  </picture>
</p>

[![tests](https://github.com/tripitest-art/sc-digger/actions/workflows/tests.yml/badge.svg)](https://github.com/tripitest-art/sc-digger/actions/workflows/tests.yml)

**Crate-Digging-Assistent für Schranz und Hard Techno.** sc-digger durchsucht SoundCloud täglich nach neuen Tracks, bewertet sie im Verhältnis zum Genre statt nach absoluten Zahlen, gleicht sie mit deiner Sammlung ab, lädt freigegebene Originale, prüft deren echte Audioqualität, gleicht den Pegel an, erkennt BPM und Tonart und taggt und sortiert sie in eine Inbox. Ein Telegram-Bot prüft Playlists und Tracks auf Zuruf, ein Web-Dashboard zeigt Status, Digest und Track-DB. Es läuft als Docker-Container auf einem Heimserver; Genres, Pfade und Schwellwerte stehen in `config.yaml`.

> **In English:** A self-hosted SoundCloud discovery tool for Schranz/Hard Techno DJs. It finds new tracks, ranks them relative to the genre, checks them against your collection, downloads only what artists offer for free, detects fake upscales, levels loudness, analyses BPM/key, tags and sorts files, and reports via Telegram. Docs and code comments are in German.

## Grundsätze

- **Fair zu Artists.** Geladen wird nur, was der Artist selbst freigibt: native SoundCloud-Downloads als Original-Datei, nie Stream-Rips. Download-Gates (Hypeddit, Droploud, …) werden erkannt und verlinkt, aber nie umgangen.
- **Die Sammlung bleibt unangetastet.** Der Sammlungsordner (`/music/Schranz`) wird im Container strikt read-only (`:ro`) eingebunden; Audio und Dateipfade werden nie verändert. DJ-Software wie Rekordbox verknüpft Cues über Dateipfade; Verschieben, Umbenennen oder Audio-Bearbeitung würde sie zerstören. Sortiert, getaggt und im Pegel angeglichen wird nur in der Inbox (`audit --write-tags` ist ein rein optionaler manueller/lokaler Sonderfall außerhalb des Containers).
- **Messen im Archiv, normalisieren nur in der Inbox.** Im Archiv werden Lautheit, BPM und Tonart ausschließlich gemessen und in der Track-DB gespeichert; die Audiodateien bleiben unverändert. In der Inbox werden 32-Bit-Float-/PCM-WAVs und AIFFs nach 24-Bit-PCM gewandelt und neue Downloads auf −8,5 LUFS normalisiert: WAV/AIFF/FLAC linear, samplegenau, ohne Limiter, optional auch MP3 verlustfrei via `loudness.mp3_global_gain` (siehe [Pegel-Angleichung](docs/funktionen.md#pegel-angleichung)).
- **Laut scheitern.** sc-digger nutzt die inoffizielle SoundCloud-API, die irgendwann brechen wird. Ausfälle kommen als Alarm oder Hinweis im Digest an, nicht als stiller leerer Digest.

## Features

`vorhanden` heißt: in diesem Stand umgesetzt und über das verlinkte Dokument im Code auffindbar. `geplant` heißt: steht ausschließlich in [`ROADMAP.md`](ROADMAP.md) und ist in diesem Stand nicht fertig.

| Bereich | Feature | Status | Doku |
|---|---|---|---|
| Suche | Genre-Tags, Explorations-Tags, gefolgte und Referenz-Accounts | vorhanden | [Discovery](docs/funktionen.md#discovery-und-scoring) |
| Suche | Perzentil-Scoring mit Referenz-Bonus, Promo-Abzug und Artist-Reputation | vorhanden | [Discovery](docs/funktionen.md#discovery-und-scoring) |
| Suche | Filter für Dauer, BPM und Set-Titel; Dedupe über SoundCloud-ID | vorhanden | [Discovery](docs/funktionen.md#discovery-und-scoring) |
| Suche | Sammlungsabgleich per Name, Fuzzy-Match und Dauer | vorhanden | [Duplikate](docs/funktionen.md#duplikate-und-fingerprints) |
| Download | Native Original-Downloads (`scdl --only-original`) mit Retry-Queue | vorhanden | [Download-Wege](docs/funktionen.md#download-wege) |
| Download | Cloud-Downloads (Dropbox, Google Drive, ZIP-Archive) | vorhanden | [Download-Wege](docs/funktionen.md#download-wege) |
| Download | Gate- und Store-Erkennung; Gates werden nur verlinkt | vorhanden | [Download-Wege](docs/funktionen.md#download-wege) |
| Download | Eingangsordner für manuell geladene Tracks | vorhanden | [Eingangsordner](docs/funktionen.md#eingangsordner) |
| Download | Store-Tracks, Kaufliste und Scout für Bandcamp/Beatport | vorhanden | [Scout](docs/funktionen.md#multi-platform-scout) |
| Qualität | Fake-Transcode-Erkennung per Spektrum-Cutoff (Multi-Window) | vorhanden | [Qualitätsprüfung](docs/funktionen.md#qualitätsprüfung) |
| Qualität | Brickwall-/LRA-Prüfung und 32-Bit-Float-zu-24-Bit-PCM-Konvertierung (Inbox) | vorhanden | [Qualitätsprüfung](docs/funktionen.md#qualitätsprüfung) |
| Qualität | Pegel-Angleichung in der Inbox auf −8,5 LUFS ohne Limiter (optional MP3-Global-Gain via `loudness.mp3_global_gain`), ReplayGain-Tags | vorhanden | [Pegel-Angleichung](docs/funktionen.md#pegel-angleichung) |
| Qualität | Duplikaterkennung per Chromaprint-Fingerprint | vorhanden | [Duplikate](docs/funktionen.md#duplikate-und-fingerprints) |
| Analyse | BPM- und Camelot-Key-Erkennung mit Oktav-Korrektur | vorhanden | [BPM und Tonart](docs/funktionen.md#bpm-und-tonart) |
| Analyse | Tagging (ID3/FLAC/Vorbis) und Inbox-Sortierung nach BPM/Key | vorhanden | [BPM und Tonart](docs/funktionen.md#bpm-und-tonart) |
| Analyse | Strukturanalyse: erster Kick, Drop, Breakdown-Anteil | vorhanden | [Rekordbox](docs/funktionen.md#rekordbox) |
| Analyse | Schranz-Matrix: Cluster, Subgenres, Achsen, Versionstyp, Energie | vorhanden | [Schranz-Matrix](docs/funktionen.md#schranz-matrix) |
| Analyse | MixesDB-Abgleich (`/mixesdb`): fremde Set-Tracklisten lesen (Position, Label, Katalog) und Sammlungslücken zeigen | vorhanden | [MixesDB](docs/funktionen.md#mixesdb-abgleich) |
| Rekordbox | Wochen-, BPM-, Key- und Stil-Playlists, Beatgrid-Anker, Hot/Memory Cues | vorhanden | [Rekordbox](docs/funktionen.md#rekordbox) |
| Rekordbox | Rückkanal aus Rekordbox-XML (Rating, PlayCount, BPM, Key, Cues) | vorhanden | [Rekordbox](docs/funktionen.md#rekordbox) |
| Rekordbox | Cue-Jobs auf GPU-Workstation inkl. Wake-on-LAN | vorhanden | [GPU-Worker](docs/funktionen.md#gpu-worker-und-job-queue) |
| Rekordbox | My-Tags direkt in Rekordbox synchronisieren | vorhanden | [My-Tags](docs/funktionen.md#my-tags-direkt-in-rekordbox-synchronisieren) |
| Ausgabe | Telegram-Digest mit Feedback-Buttons und Export-Datei | vorhanden | [Telegram-Bot](docs/funktionen.md#telegram-bot) |
| Ausgabe | Telegram-Bot für Links, Audio-Suche, `/heute`, `/stats`, `/kaufliste`, `/curator_mining`, `/preview`, `/similar`, `/rejected`, `/retry`, `/cleanup_inbox`, `/is_duplicate`, `/not_duplicate`, `/mix`, `/set`, `/sync_xml` | vorhanden | [Telegram-Bot](docs/funktionen.md#telegram-bot) |
| Ausgabe | Wochenstatistik, Sonntags-Digest und Trend-Abschnitt im Wochen-Digest | vorhanden | [Statistik](docs/funktionen.md#statistik-und-trend-radar) |
| Ausgabe | Verfügbarkeits-Wächter für gelikte Stream-Tracks | vorhanden | [Wächter](docs/funktionen.md#verfügbarkeits-wächter) |
| Betrieb | Health-Alarm, Container-Healthcheck, API-Kanarienvogel, Speicherplatz-Wächter | vorhanden | [Health](docs/funktionen.md#health-alarm-und-container-healthcheck) |
| Betrieb | Lauf-Sperre gegen parallele schreibende Modi | vorhanden | [Health](docs/funktionen.md#health-alarm-und-container-healthcheck) |
| Betrieb | Tägliche WAL-konsistente Sicherung und Restore | vorhanden | [Sicherung](docs/funktionen.md#sicherung) |
| Betrieb | Übernommen-Erkennung per Fingerprint (`audit --check-adopted`) | vorhanden | [Sammlungs-Audit](docs/funktionen.md#sammlungs-audit) |
| Web | Statusseite mit Tagesablauf, Statistik & Trend-Radar, Digest-Explorer (`/digest`), Kaufliste (`/kaufliste`), Quarantäne & Download-Retry-Warteschlange (`/rejected#download-retries`), Konfigeditor (`/config`) | vorhanden | [Web-Dashboard](docs/funktionen.md#web-dashboard) |
| Web | Durchhör-Modus für den Digest mit Tastatursteuerung (`/digest/durchhoeren`) | vorhanden | [Web-Dashboard](docs/funktionen.md#web-dashboard) |
| Web | Track-Explorer (`/tracks`) mit Triage-Filter-Tabs (`Ungeprüft`, `Freigegeben`, `In Verarbeitung`, `Rekordbox-Ready`, `Fehler`), Vorhören mit Canvas-Waveform, Ähnlichkeitssuche, Next-Track-Recommender (4 DJ-Modi), Taste-Filter und Taste-Modell-Prüfung („Modell prüfen“) | vorhanden | [Web-Dashboard](docs/funktionen.md#web-dashboard) |
| Web | Track-Detailseite mit Lebenslauf, Hörprobe und Aktionen (Bewerten, Matcher, Retry, Gate öffnen, Datei ablegen) auf `/track/sc/<id>` | vorhanden | [Web-Dashboard](docs/funktionen.md#web-dashboard) |
| Web | Schnellsuche über Navigation und direkte Track-Treffer (Taste /) | vorhanden | [Web-Dashboard](docs/funktionen.md#web-dashboard) |
| Web | Freie Tags im Track-Explorer setzen und filtern | vorhanden | [Freie Tags](docs/funktionen.md#freie-tags) |
| Web | Harmonic Mix Finder (`/mix`), Set-Builder (M3U8/Rekordbox-XML), URL-Scanner, MixesDB-Setlisten (`/mixesdb`) | vorhanden | [Web-Dashboard](docs/funktionen.md#web-dashboard) |
| Web | Upload & Intake (`/intake`), Duplikat- und Inbox-Cleanup (`/duplicates`) | vorhanden | [Web-Dashboard](docs/funktionen.md#web-dashboard) |
| Web | Wartung per Knopf auf der Statusseite: Scout, Verfügbarkeits-Wächter, Taste-Training, Backfills (Energie, Artist, Artist aus Dateinamen, alte BPM-Werte neu messen, Embeddings), Requeue und Sicherung | vorhanden | [Web-Dashboard](docs/funktionen.md#web-dashboard) |
| Web | Sammlungs-Audit als Seite `/audit`: Status, Optionen, Wartungs-Knopf und letzter Bericht | vorhanden | [Sammlungs-Audit](docs/funktionen.md#sammlungs-audit) |
| Web | Hilfe-Seite `/hilfe` „So funktioniert sc-digger“: der Weg eines Tracks in sieben Stationen und „Dein Tag in 3 Schritten“ | vorhanden | [Hilfe-Seite](docs/funktionen.md#hilfe-seite) |
| Web | Glossar als Seite `/glossar`: alle Begriffe und Status-Plaketten, gerendert aus `sc_digger/web/glossary.py` | vorhanden | [Glossar](docs/funktionen.md#glossar) |
| Web | Kuratoren-Übersicht (`/kuratoren`): welche Artists die Sammlung tragen, mit Rating-Anteil und Ø BPM; Kandidaten-Block mit Startknopf für das Kuratoren-Mining (Profile, die 👍-Tracks liken) | vorhanden | [Kuratoren](docs/funktionen.md#kuratoren) |
| Web | Aktivitätsverlauf (`/verlauf`) und Konfigurationsverlauf mit Wiederherstellen früherer Override-Stände (`/config/verlauf`) | vorhanden | [Web-Dashboard](docs/funktionen.md#web-dashboard) |
| Daten | Freie Tags je Track (`track_tags`) und Smartlists mit Regel-Engine und Web-Export (`/smartlists`) | vorhanden | [Smartlists](docs/funktionen.md#smartlists) |
| KI | Taste-Score aus Audio-Embeddings und Feedback (CLI `taste --evaluate` und Button „Modell prüfen“ in `/tracks`) | vorhanden | [Taste-Score](docs/funktionen.md#taste-score) |
| KI | GPU-Worker-Job-Queue für Cues und Embeddings | vorhanden | [GPU-Worker](docs/funktionen.md#gpu-worker-und-job-queue) |
| Geplant | Next-Track-Recommender im Set-Builder per Embedding-Ähnlichkeit (Einzeltrack-Ähnlichkeit in `/tracks` und `/similar` bereits vorhanden) | geplant | [ROADMAP Phase 5.5](ROADMAP.md) |
| Geplant | Stem-Export via Demucs für 3-Deck-Tools (Demucs-Stem-Prüfung für Cue-Jobs bereits vorhanden) | geplant | [ROADMAP Phase 5.5](ROADMAP.md) |
| Geplant | Qwen als DJ-Copilot per Tool-Calling | geplant | [ROADMAP 4.3](ROADMAP.md#43-qwen-als-dj-copilot) |
| Geplant | Wöchentlicher automatischer Curator-Mining-Versand | geplant | [ROADMAP 3.5](ROADMAP.md#35-curator-mining--implementiert-64-359-361) |

## Was ein Lauf macht

Der Standardmodus heißt `discover` und läuft im Container täglich um 07:30 per Cron (`30 7 * * *`). Vorher führt der Container `audit --check-adopted` (`45 6 * * *`) aus, damit übernommene Tracks als Feedback ankommen. `sc_digger/main.py` führt dann neun Schritte aus (Details: [Discovery und Scoring](docs/funktionen.md#discovery-und-scoring)):

1. **Retry und Eingang:** gescheiterte Original-Downloads erneut versuchen, dann Dateien aus dem Eingangsordner übernehmen.
2. **Quellen abfragen:** Genre-Tags, Explorations-Tags, gefolgte und Referenz-Accounts; Fehler einer Quelle stoppen den Lauf nicht.
3. **Deduplizieren und filtern:** Treffer über SoundCloud-ID entdoppeln, DJ-Sets, zu lange Tracks und unpassende BPM aussortieren.
4. **Bewerten:** Perzentil-Score aus Engagement und Aktualität, Referenz-Bonus, Promo-Abzug, Artist-Reputation.
5. **State-Check:** bereits gesehene Tracks aus `seen.sqlite` entfernen.
6. **Verarbeiten:** Sammlungsabgleich, Download-Weg klassifizieren, freigegebene Originale laden.
7. **Nachbearbeiten:** Qualität prüfen, Pegel angleichen, BPM/Key analysieren, taggen und nach `<BPM>/<Camelot>` sortieren.
8. **Ausliefern:** Telegram-Digest mit Feedback-Buttons und Export-Datei, Store-Tracks in die Kaufliste eintragen.
9. **Fortschreiben:** Exploration-Statistik und `seen` aktualisieren, Rekordbox-XML neu schreiben, sonntags den Wochen-Digest senden.

## Quickstart

Voraussetzungen: Docker mit Compose, ein Telegram-Bot-Token und die dazugehörige Chat-ID. Optional ein SoundCloud-OAuth-Token des eigenen Accounts (`SOUNDCLOUD_AUTH_TOKEN`); ohne Token werden native Downloads nur verlinkt.

```bash
git clone https://github.com/tripitest-art/sc-digger && cd sc-digger
cp .env.example .env
docker compose build
docker compose run --rm sc-digger python -m sc_digger.main --dry-run -v
docker compose up -d
```

Für den **Erststart** in `.env` eintragen: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, optional `SOUNDCLOUD_AUTH_TOKEN` und `SC_DIGGER_WEB_PASSWORD` für das Dashboard. Danach `http://<host>:8080/` öffnen und das Passwort eingeben. Sammlung und Inbox werden in `docker-compose.yml` als Volumes eingebunden (die Sammlung mit `:ro`), die Pfade stehen zusätzlich in `config.yaml` unter `download.collection_dir` und `download.inbox_dir`. Der Dienst läuft mit `cap_drop: ALL` und `no-new-privileges`; der Healthcheck im `Dockerfile` prüft Cron, letzten Lauf und Datenbank-Integrität.

Minimal ist das schon lauffähig; alle weiteren Schlüssel und die lokale Override-Datei beschreibt die [Konfigurationsreferenz](docs/konfiguration.md). Betrieb, Mounts, Backup, Auto-Deploy und Logs stehen in [`BETRIEB.md`](BETRIEB.md).

## Modi

Alle Modi verstehen `--config <datei>` (Standard `config.yaml`), `--dry-run`, `--no-telegram` und `-v`/`--verbose`. Aufruf im Container: `docker compose exec sc-digger python -m sc_digger.main <modus> [...]`.

| Modus | Was er tut |
|---|---|
| `discover` | Standardmodus: durchsucht die konfigurierten Quellen und führt die Pipeline oben aus. |
| `kaufliste` | Sendet die offene Kaufliste per Telegram (sonntags 20:00 per Cron). Wie `audit`, `taste` und `scout` wird der Lauf ohne `--dry-run` in `runs` protokolliert. |
| `playlist <url>` | Prüft eine Playlist oder mit `--likes` die Likes eines Profils gegen die Sammlung. |
| `similar <url>` | Related Tracks eines Track-Links; `--radio` nutzt die Track-Station, `--filter` BPM-Fenster und Scoring, `--limit` begrenzt die Treffer (Standard 50). |
| `check <url>` | Verhält sich wie der Telegram-Bot: Playlist-Links liefern alle Tracks, Track-Links die Station dazu. |
| `audit` | Prüft die Sammlung im Container read-only (`:ro`); `--report`, `--force`, `--analyze-structure`, `--export-xml`, `--check-adopted` erweitern den Lauf (`--write-tags` nur manuell/lokal außerhalb des Containers). |
| `rekordbox` | Schreibt die Rekordbox-XML der Inbox neu. |
| `auto-cues` | Automatische lokale Cue-Erkennung (148–170 BPM, Sub-Bass vs. Mid/High-Flux, 4-/8-Bar-Quantisierung) + idempotenter Rekordbox-XML-Merge (`--xml`, `--path`, `--mode`, `--quantize-bars`, `--min-confidence`, `--dry-run`, `--no-backup`). |
| `intake` | Verarbeitet Dateien aus `download.intake_dir`. |
| `stats` | Wochenstatistik auf der Konsole; `--days`, `--chart` und `--send`. |
| `scout` | Fragt Bandcamp-Feeds und Beatport-Charts ab und legt Store-Tracks an. |
| `cleanup-inbox` | Listet Inbox-Dubletten derselben SoundCloud-ID; `--move` verschiebt sie nach `_rejected/duplicate/`. |
| `embed-backfill` | Reiht Embedding-Jobs für vorhandene Tracks ein; `--all` und `--limit`. |
| `energy-backfill` | Trägt die Energie-Stufe (1–5) für Tracks ohne Wert in der Track-DB nach (nie in Datei-Tags); `--limit` und `--force`. |
| `taste` | Trainiert den Taste-Score und schreibt ihn in die Track-DB; `--evaluate` prüft die Modellgüte rein lesend (`--test-ratio`, `--json`). |
| `requeue` | Setzt hängende Jobs der Job-Warteschlange (`running`, Worker abgestürzt) auf `pending` zurück; `--timeout-minutes` legt die Zeitgrenze für alle Job-Typen fest (Standard: je Job-Typ). |
| `next <track_id>` | Next-Track-Recommender in 4 DJ-Modi (`keep_vibe`, `push_harder`, `take_breath`, `surprise`) über `--mode`, `--limit` (Standard 10) und `--exclude`. |

**Standalone-CLIs (eigene Module):** Neben `sc_digger.main` existieren eigenständige Einstiegspunkte für den Betrieb und Export:
`python -m sc_digger.worker` (GPU-Worker-Client für Cue- und Embedding-Jobs), `python -m sc_digger.watch` (Verfügbarkeits-Wächter), `python -m sc_digger.backup {run,restore}` (WAL-konsistente SQLite-Sicherung & Wiederherstellung), `python -m sc_digger.gpu_wake` (Workstation per Wake-Proxy wecken) und `python -m sc_digger.dj_export` (harmonischer M3U8-/CSV-Playlist-Export).

Beispiele für alle Modi und die Strukturanalyse einer einzelnen Datei stehen in [docs/funktionen.md](docs/funktionen.md#modi-beispiele).

## Web-Dashboard

Mit gesetztem `SC_DIGGER_WEB_PASSWORD` startet zusätzlich ein FastAPI-Dashboard auf Port `8080` (HTTP-Basic-Auth, ohne Passwort aus). Es zeigt auf der Statusseite Health-Alarme, Läufe, Wochenstatistik und die Betriebskarte, durchsucht Digest (`/digest`, `/digest/durchhoeren`), Kaufliste (`/kaufliste`), Quarantäne samt Download-Retry-Warteschlange (`/rejected`, `/api/download-retries`) und Track-DB (`/tracks` mit Triage-Filter-Tabs, Spaltenwahl, freien Tags und Canvas-Waveform im DJ-Deck), spielt Tracks im Browser vor, berechnet harmonische Mixe und Sets (`/mix`), prüft Set-Tracklisten per MixesDB (`/mixesdb`) und Smartlists (`/smartlists`), nimmt Uploads über `/intake` in den Eingangsordner an, zeigt Kuratoren (`/kuratoren`) und Aktivitätsverlauf (`/verlauf`) und schreibt Einstellungen über den Konfigeditor (`/config`, `/config/verlauf`, mit clientseitiger Suche nach Bezeichnung, Erklärung und Pfad) in die lokale Override-Datei. Auch On-Demand-Checks (ein Link an den Telegram-Bot) erscheinen dort als Lauf `check`; drei Fehlschläge in Folge lösen den Health-Alarm aus. Oben auf der Startseite fasst eine Karte „Heute zu tun“ unbewertete Vorschläge, offene Gates und neu verfügbare Tracks mit Direktlinks zusammen. Darunter zeigt eine Verlaufskarte die letzten 14 Tage (gescannte Tracks und Inbox-Eingänge je Tag) mit Direktlink auf `/statistik`; dort liegen Zeitverlauf (Tag/Woche), BPM-/Key-/Qualitäts- und Format-Verteilungen, das Key×BPM-Raster mit Links in den Track-Explorer (`?since=`), Läufe je Modus, sortierbare Top-Artists sowie der unveränderte Telegram-Wochen-Digest zum Aufklappen. Die Navigation folgt dem Weg eines Tracks in fünf Bereichen: **Start** (Status), **Entdecken** (Digest, Kuratoren, Kaufliste), **Eingang** (Upload `/intake`, Quarantäne `/rejected`), **Bibliothek** (Tracks `/tracks`, Duplikate `/duplicates`) und **Auflegen** (Mix `/mix`, MixesDB `/mixesdb`, Smartlists `/smartlists`); die Seiten des aktuellen Bereichs stehen in einer Unterleiste, die Konfiguration hinter dem Zahnrad. Einzelheiten: [Web-Dashboard](docs/funktionen.md#web-dashboard).

Begriffe wie Sammlung, Inbox, Quarantäne oder Dublette erklärt das [Glossar](docs/glossar.md).

## Architektur

`main.py` trägt CLI und gemeinsame Pipeline, `soundcloud.py` die inoffizielle api-v2, `pipeline.py` Scoring und Download-Klassifizierung, `quality.py`/`loudness.py`/`analysis.py` die Audio-Nachbearbeitung, `organize.py`/`rekordbox.py` Tags und Export, `db.py` die Track-DB und Job-Queue, `output.py`/`bot.py` Telegram, `web/` das Dashboard. Die vollständige Modultabelle, Zuständigkeiten und bekannte Stolperfallen stehen in [`ENTWICKLUNG.md`](ENTWICKLUNG.md).

## Grenzen und bewusste Nicht-Ziele

- **Inoffizielle SoundCloud-API.** `sc_digger/soundcloud.py` nutzt api-v2 mit einer aus dem Web-Frontend ermittelten `client_id`. Bricht das, ist das die einzige Stelle, die angepasst werden muss. Nutzung auf eigene Verantwortung und im Rahmen der SoundCloud-Nutzungsbedingungen.
- **Kein BPM-Feld bei SoundCloud.** Der Vorfilter kennt nur BPM-Angaben aus dem Freitext; Tracks ohne Angabe bleiben bei `bpm_unknown_policy: keep` drin. Echte BPM gibt es erst nach dem Download.
- **Perzentile brauchen Masse.** `score_tracks` warnt, wenn weniger als 10 Kandidaten den `min_plays`-Filter passieren; das Scoring ist dann wenig aussagekräftig. Abhilfe: `search.max_age_days` oder `search.limit_per_tag` erhöhen.
- **Pegel-Angleichung nur in der Inbox.** Im Archiv bleibt Audio unverändert (nur gemessen). In der Inbox werden 32-Bit-Float-/PCM-WAVs und AIFFs vorab nach 24-Bit-PCM gewandelt und WAV (16/24/32 Bit), AIFF (16/24/32 Bit) sowie FLAC samplegenau normalisiert; MP3 wird optional verlustfrei über `loudness.mp3_global_gain` (Standard `false`) skaliert. M4A, AIFC, 8-Bit-WAV/AIFF und kaputte Container bleiben unverändert.
- **Cloud-Downloads nur Dropbox und Google Drive.** WeTransfer (ablaufend) und Mega (clientseitig verschlüsselt) werden nur verlinkt.
- **Gates werden nicht umgangen.** Hypeddit, Droploud, ToneDen und Artist Union werden nur erkannt und verlinkt; Stream-Rips werden nicht geladen.
- **Track-DB nicht auf NFS.** `state.track_db_path` läuft im WAL-Modus und liegt daher unter `/data/`.
- **App-Playlists liefern Stubs.** `soundcloud.playlist_tracks` lädt Tracks ohne Titel separat nach (`_hydrate_stubs`); schlägt das fehl, fehlen sie im Ergebnis.

## Mitentwickeln und Lizenz

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

Die Befehle brauchen `ffmpeg` im `PATH`; `fpcalc`/Chromaprint ist optional. Tests laufen ohne Netzwerk. Neue Logik bekommt Tests, ein behobener Fehler einen Test, der ihn reproduziert. Abhängigkeiten stehen in `requirements.txt` (Untergrenzen, Dependabot) und `requirements.lock` (exakte Versionen mit Hashes); nach Änderungen `scripts/update-lock.sh` ausführen. Ein Pull Request durchläuft die Checks `tests`, `acceptance-guard` und CodeQL.

Ein Thema pro Pull Request, nach `main` nur per Pull Request, die Sammlung nie verändern. Branch-Namen: `feature/<kurz>`, `fix/<kurz>`, `docs/<kurz>`. Die Regeln und der Arbeitsablauf stehen in [`AGENTS.md`](AGENTS.md), Architektur und Stolperfallen in [`ENTWICKLUNG.md`](ENTWICKLUNG.md), der Betrieb in [`BETRIEB.md`](BETRIEB.md). Was seit dem letzten Deploy neu ist, steht in [`CHANGELOG.md`](CHANGELOG.md); Aufgaben mit dem Label `worker-task` sind vollständig spezifiziert, geplante Arbeiten in [`ROADMAP.md`](ROADMAP.md).

sc-digger steht unter der **GNU General Public License v3.0 oder später** (`GPL-3.0-or-later`), siehe [`LICENSE`](LICENSE). Sicherheitslücken bitte vertraulich melden, nicht in einem öffentlichen Issue; den Meldeweg beschreibt [`SECURITY.md`](SECURITY.md).
