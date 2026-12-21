# Entwicklung: Architektur, Stolperfallen, Standard-Aufträge

Ergänzt `AGENTS.md`. Steht hier, damit `AGENTS.md` unter 12.000 Zeichen bleibt (Antigravity
schneidet Regeldateien dort ab). Agenten lesen diese Datei vor dem Umsetzen. Wer ein neues
Modul anlegt, trägt es in die Tabelle ein.

## Architektur

| Datei | Zuständig für |
|---|---|
| `sc_digger/main.py` | CLI und Modi (`discover`, `playlist`, `similar`, `check`, `next`, …), gemeinsame Pipeline `process()`, Nachbearbeitung `finish_file()` (Qualität, BPM/Key, Tags, Struktur/Cues, Organize, DB-Persistierung), Auslieferung `deliver()` |
| `sc_digger/models.py` | Zentrale Datenmodelle (`Track`, `DownloadKind`, etc.) und Hilfsklassen für Pipeline und DB |
| `sc_digger/bot.py` | Telegram-Listener; ruft `main.run_link()`; beendet sich nie selbst (sonst stirbt der Cron); Curator-Mining (`/curator_mining`) schlägt Liker/Reposter der 👍-Tracks und häufige Sammlungs-Künstler (`min_collection_tracks`) vor und schickt Inline-Buttons, deren `cf:<slug>`-Callbacks den Account über `web.configedit.save_local` in `search.followed_users` der Override-Datei eintragen; Matcher-Korrekturen per `/is_duplicate <sc_id> [Notiz]` (`already_in_collection`) und `/not_duplicate <sc_id> [Notiz]` (`not_duplicate`) in `match_overrides` (Issue #325) |
| `sc_digger/soundcloud.py` | Inoffizielle api-v2 (client_id aus dem Frontend), Playlists inkl. Stub-Nachladen, Station/Related, Referenz-Accounts (soundcloud-v2-Lib) |
| `sc_digger/pipeline.py` | Text-BPM, Genre-Relevanz, Perzentil-Scoring, Download-Klassifizierung |
| `sc_digger/intake.py` | Eingangsordner `_eingang`: manuell geladene Tracks in `download.intake_dir` finden (`find_ready_files`) und als Track-Objekt für die Weiterverarbeitung vorbereiten |
| `sc_digger/collection.py` | Duplikat-Abgleich mit der Sammlung (Fuzzy-Match, Remixer beachten, Unicode-Faltung); `NameKey`/`NameIndex` als gemeinsame Namenslogik für Sammlung und Web-Digest; Dauer-Prüfung bei Namens-Treffern (`probe_duration`, Toleranz `DURATION_TOLERANCE_S`); `open_collection` nutzt den Sammlungs-Index der Track-DB (Rückfall auf `rglob`) und lädt die Handkorrekturen aus `match_overrides`; `find_duplicate` beachtet sie vorrangig (`not_duplicate` -> frei, `already_in_collection` -> `MANUAL_DUPLICATE_LABEL`) |
| `sc_digger/linksource.py` | Zuordnungslogik: Sammlungsdateien mit SoundCloud-Tracks verknüpfen (Teil 1); reine Logik ohne Netzwerk (`propose_links`, `apply_proposals`, `normalize_url`) |
| `sc_digger/output.py` | State-DB, Original-Download (scdl), `find_in_inbox` (schon in der Inbox?), `finalize_quality`, Telegram-Digest, Export-Datei, `telegram_call`, `send_telegram_photo` |
| `sc_digger/retry.py` | Retry-Queue für fehlgeschlagene Original-Downloads |
| `sc_digger/cloud.py` | Cloud-Downloads (Dropbox, Google Drive) |
| `sc_digger/quality.py` | ffprobe, Codec-Prüfung (`is_lossless_codec`), Samplerate-Untergrenze (`min_sample_rate_hz`), VBR-Bitraten-Floor (`min_vbr_avg_bitrate_kbps`), Stream-Integritätsprüfung (`verify_audio_integrity`, Flag `corrupt` -> `_rejected/corrupt/`), Report-Flag `unmeasurable` (`_rejected/unmeasurable/`), `convert_wav_to_flac` (optional, `organize.wav_to_flac`), Spektrum-Cutoff (Fake-Erkennung) mit Multi-Window-Messung (`spectral_cutoff_hz(..., offsets=..., min_consecutive_bins=...)`, `_cutoff_offsets`) und Stille-Erkennung, EBU R128 / LRA (Brickwall) |
| `sc_digger/loudness.py` | Pegel-Normalisierung neuer Inbox-Downloads (-8.5 LUFS, samplegenau, FLAC-Block-Streaming, idempotente Marker-Tags `SCDIGGER_NORM_*`/`LoudnessResult`, optionales verlustfreies MP3-Global-Gain-Scaling `apply_mp3_global_gain`, Metadaten-Erhalt) |
| `sc_digger/analysis.py` | BPM/Key per librosa, BPM-Oktav-Korrektur `resolve_bpm` |
| `sc_digger/structure.py` | Strukturanalyse: Kick-Erkennung, Segmente (`intro`, `main`, `breakdown`, `outro`), erster Kick, Drop-Start (`find_drop_start`) und Breakdown-Anteil (`calculate_breakdown_ratio`) |
| `sc_digger/cue_analyzer.py` | Entkoppelte lokale Cue-Erkennung für 148–170 BPM Schranz/Hard Techno (reines NumPy/SciPy, numba-frei): Beat-/Bar-Grid inkl. Halbzeit-Schutz (~75–85 BPM → ×2), Trennung Sub-Bass (20–120 Hz) vs. Mid/High-Flux (1,5–10+ kHz) für Intro/Build-up/Drop/Outro, 4-/8-Bar-Quantisierung (`quantize_to_bar_grid`), Confidence-Score & Fallback auf zuverlässige Marker bei flachen Tracks; CLI `python -m sc_digger.cue_analyzer` |
| `sc_digger/rekordbox_xml.py` | Idempotenter Rekordbox-XML-Writer (`update_rekordbox_xml`, `merge_track_cues`): schreibt/aktualisiert `<POSITION_MARK>` (`memory`/`hot`/`both` inkl. RGB-Farbcodes und 2-Pass-Slot-Schutz gegen Überschreiben manueller Pads), erhält manuelle Cues/Loops, konsistentes `file://localhost/...`-Matching (NFC + `path_map`), atomares Schreiben mit `.bak`-Backup, XML-Validierung vor `os.replace()`, Regel-4-Schutz und `--dry-run`; CLI `python -m sc_digger.rekordbox_xml` |
| `sc_digger/stems.py` | Stem-basierte Subbass- und Breakdown-Analyse (`bass.wav`/`drums.wav`), Drop-Verifikation (Subbass-Check, Fake-Drop-Korrektur) und Kick-Pausen-Typisierung (`silence`/`groove`); im all-in-one-Cue-Job über `cue_infer.refine_cues_with_stems` angeschlossen (Schalter `worker.py --stems`, Issue #742) |
| `sc_digger/phrase.py` | Phrasen-Quantisierung: 16/32-Beat-Gitter aus `first_kick` und BPM (`calculate_phrase_grid`), Cue-Alignment mit Toleranzfenster und Taktanfang-/Downbeat-Fallback (`quantize_to_phrase`, `align_cues`); in `structure.find_drop_start`, `cues.write_stem_cues` und `rekordbox.build_xml` optional eingebunden (`phrase_align`/`phrase_align_cues`, Config `rekordbox.cues_phrase_align`) |
| `sc_digger/fingerprint.py` | Audio-Fingerprints (Chromaprint/fpcalc), gleiche Aufnahme erkennen; `bit_error_rate` rechnet mit numpy (XOR je Versatz, 256er-Popcount-Tabelle `_POPCOUNT8`, Issue #734) |
| `sc_digger/similarity.py` | Ähnlichkeitssuche über Chromaprint-Fingerprints gegen die Track-DB („Mehr davon“ im Bot per Audio-Datei-Upload) |
| `sc_digger/recommender.py` | Next-Track-Recommender (`RecommendMode`, `NextTrackCandidate`, `NextTrackResult`, `recommend_next_tracks`, `format_next_tracks`): bewertet Anschlusstracks in 4 DJ-Modi (`keep_vibe`, `push_harder`, `take_breath`, `surprise`) über Embedding, BPM, Energie, Camelot-Harmonik und Taste-Score mit Renormierung fehlender Merkmale (Issue #841) |
| `sc_digger/harmonic.py` | Harmonische Kompatibilität (Camelot-Wheel), Suche passender Tracks nach Key und BPM |
| `sc_digger/dj_export.py` | Harmonischer DJ-Export (CLI `python -m sc_digger.dj_export`): M3U8-Playlists, CSV und Prüfbericht nach Camelot-Nachbarschaft und ΔBPM |
| `sc_digger/organize.py` | Inbox-Sortierung `<BPM>/<Camelot>/`, atomares Tagging (MP3/FLAC/AIFF/WAV/M4A inkl. `COMM` mit leerer Description für Rekordbox, `SCDIGGER_SC_ID`, Cover-Art, `TKEY` = Camelot, Klarname in `TXXX:INITIALKEY`, `TXXX:TEXTBPM`, ID3-Reserve `padding_kb`), Dateinamen in NFC-Namen |
| `sc_digger/metadata.py` | Metadaten-Normalisierung (`clean_metadata`, `CleanTrackMeta`), FAT32-/CDJ-sicheres Dateinamen-Sanitizing (`sanitize_filename_stem`) ohne `[<sc_id>]`-Präfix und Cover-Art-Aufbereitung (`download_artwork`, `prepare_artwork`) |
| `sc_digger/rekordbox.py` | Rekordbox-XML: Playlists pro Woche aus der Inbox, Locations in NFC-Namen, Beatgrid-Anker `<TEMPO>` an `first_kick_s` (`build_xml(grid_anchor=…)`, Konfiguration `rekordbox.grid_anchor`); gebündelte `RekordboxExportOptions` + gemeinsamer Track-/Playlist-Builder (`_append_track_node`, `_build_playlists_node`, `build_xml_with_options`, auch von `audit.export_collection_xml` genutzt), optionale stabile `TrackID`s (`stable_track_ids`), DB-Anreicherung (`enrich_tracks_from_db`), Merge-Modus (`merge_rekordbox_xml`) und atomarer XML-Writer (`write_xml_atomic` mit XML-Validierung, `os.fsync`, `.bak`-Sicherung und Empty-Overwrite-Guard); lesender XML-Import (`parse_rekordbox_xml`, `import_rekordbox_xml`, Migration 9) für Ratings, Plays und Cues; `import_configured_xml` liest `rekordbox.import_xml_path`/`path_map` aus der Config und wird vom täglichen Lauf über `main.run_rekordbox_import` (Health-Modus `rekordbox_import`) aufgerufen |
| `sc_digger/cleanup.py` | Inbox-Dubletten per SoundCloud-ID finden, auflisten und optional nach `_rejected/duplicate/` verschieben |
| `sc_digger/cues.py` | Cue-Tags `SCDIGGER_FIRST_KICK`, `SCDIGGER_DROP`, `SCDIGGER_DROP2`, `SCDIGGER_BREAKDOWN`, `SCDIGGER_BREAKDOWN_KIND`, `SCDIGGER_OUTRO` (Sekunden) lesen und schreiben (`write_cue_tags` gebündelt in einem Schreibvorgang); `write_stem_cues` schreibt First Kick, Drop und Breakdown und richtet Drop/Breakdown optional per `phrase_align` am Phrasengitter aus; `apply_cue_result` übernimmt das Ergebnis eines `cues`-Jobs in die Track-DB (`rb_cues`, `breakdown_ratio`) und schreibt die Tags nur für Dateien in der Inbox (Sammlung bleibt unberührt) |
| `sc_digger/embeddings.py` | Audio-Embeddings: Serialisierung kompakter float32-Vektoren (`pack_vector`/`unpack_vector`), Kosinus-Ähnlichkeit (`cosine_similarity`), Jobs einreihen (`enqueue_embedding_job`), Nachreihen bestehender Tracks (`backfill_embedding_jobs`, trägt vorher fehlende `sc_id` aus dem Dateinamen nach: `TrackDB.fill_sc_ids_from_paths`), Ergebnis-Hook (`apply_embedding_result`) und Worker-Handler (`make_embedding_handler`) |
| `sc_digger/taste.py` | Taste-Score: Logistische Regression auf Audio-Embeddings und Feedback (`TasteModel`, `train_taste_model`), Wahrscheinlichkeits-Scoring (0..1) für Tracks |
| `sc_digger/taste_eval.py` | Unabhängige Taste-Score-Validierung (`evaluate_taste`, `format_taste_eval`, CLI `taste --evaluate`): zeitlicher Split mit Duplikat-Schutz und Artist-Split (`unseen_artists`), Precision@K, ROC-AUC, PR-AUC und Abdeckung rein lesend |
| `sc_digger/cue_infer.py` | Cue-Inferenz auf der Workstation: `extract_cues_from_segments` rechnet Segmente/Beats in First Kick, Drop, Drop 2, Breakdown, Breakdown-Art und -Anteil um (rein rechnerisch, ohne Audio-Bibliotheken); `infer_cues_from_audio` nutzt die lokale Strukturanalyse; `handle_cues_job` nimmt den lokalen Pfad oder lädt die Datei per `JobWorkerClient.get_job_audio` in eine temporäre Datei (Löschung im `finally`); `build_handler_map` liefert das Standard-Mapping für `execute_job`/`run_worker_loop`; `make_allin1_infer` rechnet auf der Workstation mit all-in-one (`allin1_infer.analyze`, `harmonix-all`, Segmente auf `intro`/`drop`/`breakdown`/`outro` abgebildet, Beats aus `analysis.beats`, erster Kick = erster Schlag nach dem Intro, zusätzlich `engine` und `bpm`) und wird erst beim Aufruf importiert; `select_cue_engine` wählt `allin1` oder `local` (`CueEngineUnavailable` bei fehlendem Paket, Analysefehler lassen den Job scheitern, Issue #424); mit `stems=True` (`make_allin1_infer`/`select_cue_engine`) behält all-in-one die Demucs-Stems in einem temporären Ordner (`keep_byproducts`, `demix_dir`, `spec_dir`, nach jedem Aufruf gelöscht), `refine_cues_with_stems` verschiebt Fake-Drops auf den Subbass-Einsatz (`drop_offset_s`), übernimmt die Breakdown-Art der nächsten Kick-Pause binnen `BREAKDOWN_MATCH_TOL_S` und setzt `stem_checked`; wirft nie (Issue #742) |
| `sc_digger/db_models.py` | Datenmodelle, Enums und Konstanten für die Track-DB (`TrackStatus`, `QualityStatus`, `JobStatus`, `JobType`, `TrackRecord`, `JobRecord`, `ArtistReputation`, `ActivityEntry`, `log_activity`) |
| `sc_digger/db_migrations.py` | Versionierte SQLite-Schema-Migrationen für die Track-Datenbank (`_apply_migrations`, Prüfung via `check_migrations`) |
| `sc_digger/db.py` | Zentrale Track-DB (Phase 2), Metadaten-Index, Audio-Fingerprints, Jobs-Queue (`JobType.CUES` samt `enqueue_cue_job`, `JobType.EMBEDDING`), versionierte Migrationen (Migration 13 `track_embeddings`, Migration 14 `tracks.sc_id`, Migration 15 `match_overrides`, Migration 16 `tracks_analysis_confidence`, Migration 17 `availability_watch`, Migration 24 `activity_log` für den Verlauf mit `log_activity` und `TrackDB.list_activity`, Issue #619) samt Prüfung der Migrationsliste vor dem Lauf (`check_migrations`, Issue #364); Sammlungs-Index (`list_collection_tracks`), Sammlungs-Favoriten für das Curator-Mining (`get_top_collection_artists`) und Dateidauer (`duration`, Migration 12); `mark_adopted` überträgt mit `archive_track_id` die SoundCloud-ID und `source_url` auf die Sammlungszeile; Handkorrekturen des Matchers in `match_overrides` (`set_match_override`, `get_match_override`, `list_match_overrides`, `remove_match_override`, Issue #325) |
| `sc_digger/curator.py` | Kuratoren-Übersicht aus der Sammlung (`curator_overview`, `CuratorEntry` für `status` archive/adopted) und Mining-Kandidaten (`candidates_from_counts`, `read_candidates`/`write_candidates` in `curator-candidates.json`) |
| `sc_digger/profiles.py` | Genre-Profile aus der Konfiguration (`Profile`, `load_profiles`, `get_profile`), reine Logik für `profile_id`-Sichten auf die Track-DB (Standardprofil `schranz` aus `search`) |
| `sc_digger/smartlists.py` | Smartlist-Regelwerk prüfen (`parse_rules`, `RuleError`), auf Zeilen anwenden (`matches`) und sortiert aus der Track-DB auswählen (`select_tracks`) |
| `sc_digger/tags.py` | Normalisierung freier Track-Tags (`normalize_tag` für `track_tags`: Kleinschreibung, Leerraum-Normierung, erlaubte Zeichen, max. 40 Zeichen) |
| `sc_digger/mixesdb.py` | MixesDB-Abgleich via MediaWiki-API (`search_sets`, `fetch_setlist`, `parse_setlist`, `build_name_index`): liest Set-Tracklisten und gleicht sie über `collection.name_key`/`NameIndex` mit der Sammlung ab |
| `sc_digger/audit.py` | Read-only Library Audit (Phase 2.2), Fake-Erkennung, HTML-Dashboard, Rückmeldung „übernommen“ per Fingerprint (`mark_adopted_tracks`, `audit --check-adopted`, ROADMAP 3.12); der Treffer verknüpft die Sammlungsdatei dauerhaft über `tracks.sc_id` (Issue #324); `export_collection_xml` versteht die `rekordbox`-Optionen für Hot-Cue-Layout, Phrasen-Ausrichtung, Beatgrid-Anker und Kompakt-Kommentar (Issue #381) |
| `sc_digger/diskguard.py` | Speicherplatz-Wächter (Issue #459): `check_disk` misst den freien Speicherplatz unter `download.inbox_dir`, `DiskStatus`; pausiert Downloads bei knappem Speicherplatz vor dem Lauf |
| `sc_digger/health.py` | Laufprotokoll, Alarm bei wiederholt leeren/fehlerhaften Läufen |
| `sc_digger/canary.py` | Täglicher API-Kanarienvogel (07:15 Uhr): prüft Roh-Antworten der inoffiziellen SoundCloud-API (Suche und Track) auf Vollständigkeit der erwarteten Felder (`TRACK_FIELDS`) vor dem `discover`-Lauf; ruft vorher `queue_watch.run_queue_watch` auf (Fehler dort nur loggen, Exit-Code unberührt) |
| `sc_digger/queue_watch.py` | Stillstands-Alarm der KI-Workstation (Issue #709): `check_queue` liest offene Jobs in `jobs` rein lesend (`QueueAge`, ältester `created_at`), `run_queue_watch` protokolliert den Modus `workstation` per `health.record_job` und meldet Alarm/Entwarnung, wenn ein Job seit `gpu_wake.stale_alert_days` (Standard 3) wartet; wirft nie |
| `sc_digger/schedule.py` | Zeitplan der Cron-Jobs im Container als Liste (Issue #608, Teil 1 von #593): `ScheduledJob`, `JOBS` (Schlüssel, Beschriftung, Cron-Ausdruck, Marker), `describe_cron` ("täglich 07:30", "sonntags 19:00"), `jobs_by_time`; beschreibt nur, erzeugt keine Crontab; ein Test gleicht sie mit `Dockerfile` und `entrypoint.sh` ab |
| `sc_digger/healthcheck.py` | Container-Healthcheck: Cron, letzter Lauf, DB-Integrität; Lebenszeichen von Bot und Web-Dashboard (`check_heartbeat`, `run_heartbeat_checks`, Schwelle `health.max_seconds_since_heartbeat`, Issue #764) |
| `sc_digger/heartbeat.py` | Lebenszeichen langlebiger Prozesse (Issue #764): `write_heartbeat`/`read_heartbeat` (`heartbeat-<name>.json` neben der State-DB, atomar, `detail` bereinigt und gekürzt, wirft nie), Status `STATUS_OK`/`STATUS_AUS`/`STATUS_FEHLER`, `HeartbeatThread` (Daemon-Thread, erneuert alle 60 s, `set_status` schreibt sofort); gestartet in `bot.listen` und `web/__main__.main` |
| `sc_digger/autodeploy.py` | Auto-Deploy per systemd-Timer auf dem Host: neuen `main`-Stand von `update.sh` ausrollen, Healthcheck prüfen, bei Fehlschlag automatisch zurückrollen; Einrichtung in `BETRIEB.md` |
| `sc_digger/redact.py` | Zugangsdaten aus Texten und Logs entfernen; `RedactingFilter` maskiert `msg`, die einzelnen `args` und den Traceback (`exc_text`), ohne `record.args` zu verwerfen |
| `sc_digger/runlock.py` | Lauf-Sperre (Issue #455): `run_lock` (`fcntl.flock` auf `<Verzeichnis von state.db_path>/pipeline.lock`, Halter als JSON in der Datei, Wartezeit in Schritten), `read_holder`, `busy_text`, `RunLockBusy`; `main.run_locked` führt alle schreibenden CLI-Modi darüber aus (`LOCK_FREE_MODES` = `stats`), belegt → Exit-Code 75 |
| `sc_digger/scout/bandcamp.py` | Bandcamp-RSS-Scout: liest Label- und Artist-Feeds und erzeugt Kaufempfehlungen (`DownloadKind.STORE`) in `store_items` |
| `sc_digger/scout/beatport.py` | Beatport-Chart-Scout: scraped Top-100-Genre-Charts und erzeugt Kaufempfehlungen (`DownloadKind.STORE`) in `store_items` |
| `sc_digger/web/status.py` | Statusseite (Phase 5): `collect_status` liest Läufe, Health-Alarm, Inbox-Größe und Wochenstatistik nur lesend zusammen; dazu die Job-Queue der KI-Workstation (`jobs`-Tabelle: Zähler je Status, jüngstes `updated_at` als Lebenszeichen, „Workstation aktiv“ bei laufendem Job mit Heartbeat binnen 300 s); dazu die Alarmliste (`_read_active_alerts`, `AlertInfo`, `ALERT_LABELS`: jeder Eintrag `alert:<modus>` = `1` in `health_state` mit Name, Fehlertext und Zeitpunkt des jüngsten schlechten Laufs, rein lesend, Issue #503) |
| `sc_digger/web/today.py` | Heute-Liste der Startseite (Issue #601): `collect_today` zählt offene Aufgaben (unbewertete Vorschläge, offene Gates, neu verfügbare Tracks im Wächter) rein lesend zusammen; `TodayItem`, Konstanten `UNRATED_HREF`, `GATES_HREF`, `WATCH_HREF`; wirft nie |
| `sc_digger/web/workstation.py` | Workstation-Lauf von Hand (Issue #628): Zustandsdatei lesen/schreiben (`WorkstationRun`, `read_state`), Wake-Proxy anfragen (`start_run`, `wake_url_of`, Cooldown-Sperre; `count_pending_jobs` und `wake_workstation` aus `gpu_wake`) |
| `sc_digger/web/ops.py` | Betriebskarte der Statusseite: `collect_ops` liest Speicherplatz-Wächter (`shutil.disk_usage`), tägliche Sicherung (neuester ISO-Ordner in `backup.target_dir`) und API-Kanarienvogel (letzter Lauf `api_schema` in `runs`) rein lesend zusammen; wirft nie |
| `sc_digger/web/db_digest.py` | Digest-, Store-, Watch-, Feedback-, Quarantäne- und Download-Retry-Abfragen (`query_digest`, `query_store_items`, `query_watched_tracks`, `save_track_feedback`, `save_match_override`, `query_rejected_tracks`, `retry_quarantined_track`, `query_download_retries`, `dismiss_download_retry`) |
| `sc_digger/web/db_jobs.py` | Job-Queue-Abfragen und -Updates für die Worker-API (`claim_job_for_worker`, `heartbeat_job`, `release_job`, `finish_job`, `retry_failed_job`, `list_failed_jobs`) |
| `sc_digger/web/database.py` | Multi-DB-Query-Fassade für das Web-Dashboard: bündelt `db_digest` und `db_jobs` und ergänzt `query_mix_candidates`, `query_tracks` (inkl. Triage-Filter-Tabs & `query_triage_counts`), `query_similar_tracks` (Embeddings mit Chromaprint-Fallback), `load_next_track_candidates`/`query_next_tracks` (Next-Track-Recommender), `load_tracks_for_set_builder` und `query_duplicate_groups` |
| `sc_digger/web/tasks.py` | Wartungsgerüst des Dashboards (`start_task`, `finish_task`, `read_task_state`, `run_geschuetzt`, `default_runners`, `action_labels`): Hintergrund-Aufträge je Aktion mit Sperre und persistentem Zustand in `web-tasks.json` |
| `sc_digger/web/audit_page.py` | Lesezugriff auf den zuletzt geschriebenen Sammlungs-Audit-HTML-Bericht (`read_last_report`) |
| `sc_digger/web/glossary.py` | Gemeinsame Begriffe und Status-Plaketten des Dashboards (`GLOSSAR`, `STATUS_BADGES`, `badge_for`, `forbidden_words`, `find_forbidden`; per Test synchron mit `docs/glossar.md`) |
| `sc_digger/web/smartlist_page.py` | Smartlists-Seite und M3U8-Export (`collect_smartlists`, `tracks_for_smartlist`, `smartlist_m3u8`, rein lesend) |
| `sc_digger/web/statistik.py` | Statistik- und Trend-Radar-Aggregation für `/statistik` und `GET /api/statistik` (`collect_statistics`, `collect_verlauf`, `collect_verteilungen`, `collect_laeufe`, rein lesend) |
| `sc_digger/web/stream_preview.py` | Hörproben aus dem SoundCloud-Stream (Befund 8, Teil 1 von #622): `get_or_build_preview` erzeugt bei Bedarf über `preview.extract_preview_from_url` ein 30-s-Schnipsel (`SNIPPET_SECONDS`) unter `<Ordner von state.db_path>/preview_cache/<sc_id>.ogg`, nur bei `web.stream_preview` (Standard aus, getrennt von `preview.stream_enabled`); `prune_cache` löscht die ältesten `*.ogg`, bis `web.preview_cache_mb` (`DEFAULT_CACHE_MB` = 500) eingehalten ist; Netz nur in `resolve_stream_url`, wirft nie |
| `sc_digger/web/audio.py` | Vorhören im Track-Explorer: sichere Pfadprüfung (`resolve_playable_path` nur innerhalb erlaubter Ordner `inbox_dir` und `collection_dir`, Symlinks/Ausbrüche abgewiesen) und HTTP-Range-Requests zum Springen im Track |
| `sc_digger/web/waveform.py` | Leichtgewichtige Waveform-Peaks für den Sticky-Audio-Player: `compute_waveform_peaks` (8 kHz Mono-PCM per `ffmpeg` + `numpy`, rein lesend) und `get_or_build_waveform` mit `mtime`-basiertem JSON-Cache unter `waveform_cache/` |
| `sc_digger/web/intake.py` | Web-Upload & Gate-Assistent: `save_intake_upload` speichert Uploads sicher im Intake-Ordner, `process_intake_file` führt die reguläre Pipeline (Qualitätsprüfung, Normalisierung, BPM/Key, Tags, Rekordbox) aus |
| `sc_digger/web/scan.py` | On-Demand-Check eines SoundCloud-Links für `/api/check-url`: `scan_url` löst Playlist- und Track-Links rein lesend auf, reichert jeden Treffer mit BPM, Download-Art und Status an; `known_sc_statuses` liest Sammlung/Inbox/gesehen aus Track- und State-DB (PR #799). Liegt bewusst neben `app.py`: die Intake-Routen importieren es direkt, statt über das App-Modul zurückzugreifen |
| `sc_digger/web/track_life.py` | Lebenslauf eines Tracks (Issue #615): `collect_track_life` setzt die Stationen `STEP_LABELS` (Entdeckt, Bewertet, Gate, Store, Quarantäne, Inbox, Analysiert, Sammlung, Übernommen) aus `seen`/`rejected` (State-DB) und `sc_feedback`/`gate_items`/`store_items`/`tracks` (Track-DB, Zeile per `sc_id` oder `[<sc_id>]` im Pfad) zusammen; nur lesend (`mode=ro`), legt nichts an, fehlende Tabelle/Spalte = nicht erreicht, wirft nie; `LifeStep`, `TrackLife`, `FEEDBACK_LABELS` |
| `sc_digger/web/inbox_cleanup.py` | Inbox-Dubletten derselben SoundCloud-ID für das Web-Dashboard: `list_inbox_duplicates` (rein lesend, relative Pfade, freeable_mb), `move_inbox_duplicates` (unter `run_lock` nach `_rejected/duplicate` verschieben, geschützt vor Mehrfachläufen) |
| `sc_digger/web/common.py` | Gemeinsame Helfer der Web-App und Bereichs-Router (Issue #510): Jinja2-Rendering (`_env`, `_render`), Mounten der Bereichs-Router ohne Reihenfolgewechsel (`mount_router`, PR #797), Pfad der Wartungsaufgaben-Zustandsdatei (`tasks_path`), Basic-Auth & Login-Sperre (`_check_auth`, `FailureTracker`, `client_key`), CSRF-/Content-Type-Schutz (`_same_origin`, `_require_json_content_type`), Query-Parser, Audio-Streaming (`_audio_response`, `_playable_roots`), `_ReadOnlyTrackDB`, `_ScanLinkError` |
| `sc_digger/web/navigation.py` | Navigation des Web-Dashboards nach Arbeitsbereichen (Issue #600): `NAV_GROUPS` (Start, Entdecken, Eingang, Bibliothek, Auflegen) als einzige Zuordnung Seite → Bereich, `find_active(path)`, `nav_state()` als Template-Funktion für die Bereichsleiste `nav-tabs` und die Unterleiste `nav-sub`; `register(app)` (über `routes.register`) setzt per Middleware den Anfragepfad in eine ContextVar |
| `sc_digger/web/timefmt.py` | Ortszeit im Dashboard (Issue #621): `to_local` rechnet UTC-Zeitstempel in die Zone `web.timezone` um (Standard `DEFAULT_TIMEZONE` = `Europe/Berlin`; `None` → „—“, unlesbar → unverändert, unbekannte Zone → UTC; wirft nie); `register(app)` (über `routes.register`) trägt den Jinja-Filter `localtime` ein und setzt per Middleware je Anfrage die Zone aus der aktuellen Konfiguration; `/api/*` liefert weiter UTC |
| `sc_digger/web/routes/__init__.py` | Router-Registrierung des Web-Dashboards je Bereich (`BEREICHE`, `register(app)`, Issue #510); `create_app` ruft `register(app)` auf, das die Bereichs-Router und die Navigation (`navigation.register`) anhängt |
| `sc_digger/web/routes/tracks.py` | Bereichs-Router für Track-Explorer (`/tracks`, `/api/tracks`, `/api/search`, Triage-Tabs, `/api/tracks/{track_id}/tags`), Audio-Vorhören & Waveform (`/api/audio/{track_id}`, `/api/audio/{track_id}/waveform`), Ähnlichkeitssuche (`/api/tracks/{track_id}/similar`), Next-Track-Recommender (`/api/tracks/{track_id}/next`) und Duplikate (`/duplicates`, `/api/duplicates`, `/api/inbox-duplicates`, `POST /api/inbox-duplicates/move`) samt `match_url`, `FILTER_LABELS`, `active_filter_chips` (`APIRouter`, `register(app)`, Issue #510) |
| `sc_digger/web/routes/digest.py` | Bereichs-Router für Digest (`/digest`, `/api/digest`, `/digest/durchhoeren`), Kaufliste (`/kaufliste`, `/api/kaufliste`), Quarantäne & Download-Retries (`/rejected`, `/api/rejected`, `/api/download-retries`, `POST /api/download-retries/{sc_id}/dismiss`) und Kuratoren (`/kuratoren`, `/api/kuratoren`, `/api/kuratoren/kandidaten`) |
| `sc_digger/web/routes/jobs.py` | Bereichs-Router für die GPU-Worker-Job-Queue (`/api/jobs/claim`, `/api/jobs/{job_id}/heartbeat`, `/api/jobs/{job_id}/release`, `/api/jobs/{job_id}/complete`, `/api/jobs/{job_id}/audio`, `/api/jobs/{job_id}/retry`), Pipeline-Fortschritt (`/api/pipeline/summary`) und manuellen Workstation-Weckruf (`/api/gpu-wake`, `/api/gpu-wake/status`); `/complete` meldet bei Embedding-Jobs immer `embedding_applied` (`true`/`false`) und bei Fehlschlag zusätzlich `warning` (Regel 7, PR #800/#803) |
| `sc_digger/web/routes/mix.py` | Bereichs-Router für Harmonic Mix Finder (`/mix`) und harmonischen Set-Builder (`POST /api/set-builder`, M3U8-Download `GET /api/set-builder/m3u8`, Rekordbox-XML-Export `POST /api/mix/export-xml`) |
| `sc_digger/web/routes/mixesdb.py` | Bereichs-Router für die rein lesende MixesDB-Setlist-Suche (`GET /mixesdb`, Netzabruf per `run_in_threadpool`, Track-DB nur mit `mode=ro`) |
| `sc_digger/web/duplicates_cache.py` | Zwischenspeicher der Duplikat-Gruppen (Issue #734): `cached_duplicate_groups` legt das Ergebnis von `query_duplicate_groups` als `duplicate_groups.json` (`CACHE_NAME`, `cache_path_for`) neben die State-DB, zusammen mit der Signatur der Fingerprint-Zeilen (`fingerprint_signature`, nur lesend); gleiche Signatur = sofortige Antwort, geänderte = letzter Stand mit `stale=True` und Neuberechnung im Hintergrund (ein Job je Datei); `DuplicateResult`; wirft nie wegen des Zwischenspeichers |
| `sc_digger/web/hilfe.py` | Inhalt der Hilfe-Seite (Issue #711): `Station`, `STATIONEN` (sieben Stationen des Track-Wegs mit Seite und Linktext), `TAG_SCHRITTE`; reine Daten, die Texte halten das Glossar ein (Test) |
| `sc_digger/web/routes/hilfe.py` | Hilfe-Seite `GET /hilfe` (Issue #711): `router`, `hilfe_page`, `register(app)` über `routes.register` als letzter Aufruf; kein Navigationsbereich, Link „Hilfe“ im Kopf von `base.html` |
| `sc_digger/web/routes/track_detail.py` | Track-Detailseite `GET /track/sc/{sc_id}` mit Lebenslauf (Issue #615, Teil 1 von #590): `safe_link` verlinkt nur `http(s)://`-Details, unbekannte oder ungültige ID → 404 mit Link zum Digest; kein Navigationsbereich, `register(app)` über `routes.register` |
| `sc_digger/web/routes/preview.py` | Hörprobe aus dem Stream (Befund 8, Teil 1 von #622): `GET /api/preview/sc/{sc_id}` liefert ein OGG-Opus-Schnipsel (`audio/ogg`); Schalter aus oder keine Hörprobe → 404 JSON; `get_or_build_preview` läuft im Threadpool; `register(app)` über `routes.register` |
| `sc_digger/web/routes/intake.py` | Interaktions-Routen des Eingangs (`APIRouter`, `register(app)`, PR #788): `POST /api/check-url` (On-Demand-URL-Scanner im Threadpool), `POST /api/retry` (Quarantäne freigeben, gibt `state.track_db_path` mit), `POST /api/feedback`, `POST /api/match-override`, `GET /intake`, `POST /api/upload-intake`; alle POST-Routen mit Origin-Prüfung, schreibende Pfade wie zuvor in `app.py`. Scanner und Upload werden als Modul eingebunden (`scan.scan_url`, `intake.process_uploaded_audio`, `intake.MAX_UPLOAD_BYTES`) und erst im Aufruf aufgelöst, damit Tests sie ersetzen können; kein Rückgriff mehr auf `sc_digger.web.app` (PR #799) |
| `sc_digger/web/routes/reports.py` | Auswertungs-Routen (`APIRouter`, `register(app)`, PR #788), rein lesend: `/smartlists`, `/api/smartlists`, `/smartlists/{name}.m3u8`, `/statistik`, `/api/statistik`, `/audit`, `/api/audit/report`, `/glossar` |
| `sc_digger/web/app.py` | FastAPI-App des Web-Dashboards (HTTP-Basic, Dark Theme): Status (`/`), Digest-Explorer (`/digest`, `/api/digest`, Sortierung per Klick, Auswahl der Zeilenmenge 25/50/100/200, Matcher-Korrektur über `POST /api/match-override` (Route: `routes/intake.py`), Issue #498), Track-Explorer (`/tracks`, `/api/tracks`, `GET /api/tracks/{track_id}/similar` für klanglich ähnliche Tracks, u. a. Filter „Max. Breakdown %“, Sortierung per Spaltenklick, Zeilenmenge 25/50/100/200, 1-Klick-Match-Button `⚡ Match` zum Mix-Finder), Duplikat-Kandidaten & Inbox-Dubletten (`/duplicates`, `/api/duplicates`, `GET /api/inbox-duplicates`, `POST /api/inbox-duplicates/move`), Kaufliste & Verfügbarkeits-Wächter (`/kaufliste`, `/api/kaufliste`, `GET /api/watch`, Bewertung über `POST /api/feedback` (Route: `routes/intake.py`), Issue #494), Quarantäne-Liste (`/rejected`, `/api/rejected`, Freigabe über `POST /api/retry` mit Origin-Prüfung, Route: `routes/intake.py`), Mix & URL-Scanner (`/mix`, Scanner: `web/scan.py`) inkl. harmonischem Set-Builder (`POST /api/set-builder`, M3U8-Download über `GET /api/set-builder/m3u8`, Rekordbox-XML-Export über `POST /api/mix/export-xml`, Rekordbox-XML der Inbox neu schreiben über `POST /api/rekordbox/sync`), Mehrfach-Upload (`/intake`, `POST /api/upload-intake`, Route: `routes/intake.py`), Konfigeditor (eine Seite je Abschnitt `/config/<abschnitt>` mit zentral gemappten URL-Namen `config_sections()`, `/config` leitet per 302 auf den ersten; das Formular führt den Abschnitt als `_section` mit, ein Abschnitts-Save verwirft Felder fremder Abschnitte; erreichbar über das Zahnrad im Header), Job-Queue-REST-API für externe GPU-Worker (`/api/jobs/claim`, `/api/jobs/{id}/heartbeat`, `/api/jobs/{id}/complete`, `/api/jobs/{id}/audio` zum Herunterladen der Job-Datei; erfordert Content-Type: application/json gegen CSRF, fremde Origins werden abgewiesen; `/complete` trägt bei Embedding-Jobs immer `embedding_applied` (true/false) und nur im Fehlerfall zusätzlich `warning` — Regel 7, PR #800/#803)
| `sc_digger/web/configedit.py` | Reine Logik des Konfigeditors (ohne Webframework): Formularwert parsen/formatieren, minimaler Override, Diff, Schlüssel entfernen, atomares Schreiben der lokalen Datei mit Backup |
| `sc_digger/web/__main__.py` | Startbefehl `python -m sc_digger.web`; startet ohne `SC_DIGGER_WEB_PASSWORD` nicht, schaltet den Editor nur mit `SC_DIGGER_CONFIG_LOCAL` ein; `attach_redaction_to_uvicorn_loggers()` hängt den RedactingFilter vor `uvicorn.run()` an `uvicorn`, `uvicorn.error` und `uvicorn.access` (ein Filter am Root erreicht sie wegen `propagate=False` nie) |
| `sc_digger/worker.py` | GPU-Worker-Client für die Job-Queue auf der Workstation: `JobWorkerClient` (HTTP-Basic, claimen/Heartbeat/Freigabe `release_job`/abschließen, `get_job_audio` für `GET /api/jobs/{id}/audio`), `execute_job` (Handler über `handler_map`, Fehler werden zu `failed`), `run_worker_loop` (Poll-Backoff, `max_jobs`, `idle_exit_s`, `vram_guard`, `stop_event`, Heartbeat-Thread während der Ausführung; ohne `handler_map` automatisch `cue_infer.build_handler_map`); CLI `python -m sc_digger.worker --api-url … [--job-type …] [--once] [--idle-exit SEK]`; `--embedder {maest,mfcc,none}` (Standard `maest`), `--cue-engine {allin1,local}` (Standard `allin1`, bei fehlendem Paket WARNING und lokale Analyse); `--stems` (Standard aus) wertet Demucs-Stems im allin1-Cue-Job aus, Log-Zeile „Stem-Auswertung: an|aus“ (Issue #742); VRAM-Schutz (Issue #810): `--min-vram-gib` (Standard `4.0`, `0` = aus), `--llama-swap-url` (Standard `SC_DIGGER_LLAMA_SWAP_URL`), `--vram-dir` (Standard `/sys/class/drm/card0/device`), `--unload-wait` (Standard `10.0` s) über `read_free_vram_bytes`, `unload_llama_swap` und `ensure_vram_for_job` (stellt bei VRAM-Mangel den Job per `release_job` auf `pending` zurück); schreibt der Server beim Abschluss eine `warning` in die Antwort, landet sie als WARNING im Worker-Log (Regel 7, PR #800) |
| `sc_digger/gpu_wake.py` | Wecken der GPU-Workstation (Issue #409): `count_pending_jobs` (offene Cue-Jobs, DB nur lesend), `wake_workstation` (POST an den Wake-Proxy, URL nie im Log), `run_wake`; CLI `python -m sc_digger.gpu_wake` per Timer (`deploy/sc-digger-gpu-wake.*`), Adresse nur aus `SC_DIGGER_WAKE_URL`; Gegenstück ist `worker.py --idle-exit` (`deploy/workstation/sc-digger-gpu-worker.service`) |
| `sc_digger/backfill_artist.py` | Wartungswerkzeug (CLI `python -m sc_digger.backfill_artist`): füllt fehlende Künstlernamen in `seen.artist` und `rejected.artist` aus `tracks.artist` nach (Zuordnung per `sc_id` vor URL-Gleichheit, Pflicht-Backup bei `--apply`, Probelauf) |
| `sc_digger/backfill.py` | Wartungswerkzeug (CLI `python -m sc_digger.main energy-backfill [--dry-run] [--limit N]`, Issue #537): `backfill_energy` trägt die Energie-Stufe 1..5 für Tracks mit `energy IS NULL` nach (`TrackDB.tracks_without_energy`, Features aus `compute_energy_features`, Stufe aus `calculate_energy`); schreibt nur in die DB, nie Datei-Tags, weil die Sammlung read-only eingebunden ist |
| `scripts/backfill_gates.py` | Wartungsskript: liest historische Digest-Tracks aus `seen.sqlite`, fragt SoundCloud api-v2 in Batches ab und trägt erkannte Gate-/Store-Links in `tracks.sqlite` ein |
| `scripts/sync_rekordbox_mytags.py` | Wartungsskript: liest Tracks der Sammlung, weist My-Tags für BPM (140–170 mit Oktav-Snap) und Version (Originale, Edits, etc.) direkt in Rekordbox `master.db` zu; Prozess-Check, Pflicht-Backup, Dry-Run |
| `scripts/link_sources.py` | Wartungsskript: verknüpft die Sammlung (Status archive) mit SoundCloud (Teil 2); Likes, Playlists und freie Suche, CSV-Report und `--apply` |
| `scripts/cleanup_worktrees.py` | Wartungsskript (Issue #558): entfernt Worktrees, deren Branch zu einem gemergten PR gehört (`merged_branches` über `gh pr list`, `plan`, `remove_worktrees`); wegen Squash-Merge zählt nur der PR-Zustand, nie `git branch --merged`; Branches bleiben, `--dry-run` zeigt nur an |
| `scripts/ablauf.py` | Übersicht des Entwicklungs-Ablaufs aus GitHub-Labels (Issue #630): ordnet Issues nach Status (`idee`, `bereit`, `blockiert`, `in-arbeit`, `fertig`) und erkennt hängende Fälle (`pr-ohne-review`, `blockiert-frei`, `in-arbeit-ohne-pr`, `regel-8`); Ausgabe als Markdown oder JSON |
| `sc_digger/stats.py` | Statistikberechnung für Telegram-Digest und /stats-Bot-Befehl, Vorperioden-Vergleich der Kernkennzahlen, `render_stats_chart`, `send_weekly_digest`, `_trend_section` (Trend-Abschnitt) |
| `sc_digger/trends.py` | Trend-Radar (Phase 4): Wachstumsanalyse historischer Engagement-Snapshots (`track_snapshots`) je Track und Artist |
| `sc_digger/preview.py` | Live-Preview (Phase 3): energiereichstes Segment einer Audiodatei per ffmpeg finden und als OGG-Opus-Snippet extrahieren (`find_loudest_segment`, `extract_preview`); Drop-Preview `find_preview_start` startet `preview.riser_s` vor dem ersten Drop (Fallback `find_loudest_segment`); `extract_preview_from_url` für die Stream-Preview nicht heruntergeladener Tracks (`/preview sc:<id>`, seit #168, Schalter `preview.stream_enabled`) |
| `sc_digger/schema.py` | Config-Schema: `FIELDS`/`SECTION_TITLES`, `validate_config` (Typen, Wertebereiche, Warnungen), `deep_merge` für die lokale Override-Datei, Prüfbefehl `python -m sc_digger.schema` |
| `sc_digger/backup.py` | Tägliche Sicherung der SQLite-Datenbanken (WAL-konsistent über Backup-API, `PRAGMA integrity_check`, Rotation `keep_daily`/`keep_weekly`, Restore-Befehl); CLI `python -m sc_digger.backup {run,restore}` |
| `sc_digger/style.py` | Schranz-Matrix (4 Cluster, 13 Subgenres, 3 Achsen), Versionstyp-Erkennung, Rekordbox-Farb-/Kommentar-Empfehlung, Energie-Stufe, `classify_track` |
| `sc_digger/watch.py` | Verfügbarkeits-Wächter (Issue #454): prüft mit 👍 bewertete Tracks ohne lokalen Download wöchentlich auf SoundCloud api-v2 nach neu verfügbaren Originalen oder Free-Download-Gates, erfasst den Verlauf in Migration 17 (`availability_watch`), alarmiert bei Fehlern (Health-Modus `watch`) und meldet Statuswechsel einmalig via Telegram; CLI `python -m sc_digger.watch` |
| `config.yaml` | Einzige Konfiguration (Tags, Referenz-Accounts, Schwellwerte). Ist die Produktivkonfiguration. |
| `entrypoint.sh` | Schreibt `cron.env` (Cron hat sonst weder PATH noch Secrets), hängt die Kaufliste-/Scout-Jobs an und installiert sie per `install_crontab` (ein Fehler dort bricht den Start mit Exit 1 ab, damit fehlende Jobs nicht unbemerkt bleiben), startet cron und Bot |
| `skills/*/SKILL.md` | Abläufe für lokale Modelle in LibreChat (Review, Worker, Planer), per GitHub Skill Sync gespiegelt; Regeln bleiben in `AGENTS.md` |
| `.github/scripts/acceptance_guard.py` | CI-Check `acceptance-guard`: Akzeptanztests = Issue, keine neuen skips, CI/Test-Konfiguration geschützt, PR-Text ausgefüllt (`Closes #N`, `Worker:`) |
| `.github/scripts/merge_nach_freigabe.py` | Workflow `merge-nach-freigabe`: mergt nach der Freigabe der Reviewer-App (Squash) und löscht den Branch; schließt danach die Issues aus `Closes`/`Fixes`/`Resolves #N` im PR-Text, weil GitHub das bei Squash-Merges über die API nicht selbst tut; mergt nicht, wenn ein verknüpftes Issue Merge-Modus „manuell“ verlangt (`merge_modus_aus_issue_text`) |
| `.github/workflows/codeql.yml` | Statische Sicherheitsanalyse mit CodeQL (Python, Actions); ignoriert `tests/**`, um False-Positives bei Test-Assertions zu verhindern |
| `scripts/changelog.py` / `.github/workflows/changelog.yml` | Changelog als Fragmente (Issue #536): `merge_fragments` führt `changelog.d/<PR-Nummer>.md` unter „Unreleased“ in `CHANGELOG.md` zusammen (feste Abschnittsreihenfolge, fehlende `(#Nr)` aus dem Dateinamen, Fragmente werden gelöscht); `check_pr` lehnt PRs ohne Fragment ab (Label `kein-changelog` als Ausnahme) und PRs, die `CHANGELOG.md` selbst ändern; CLI `merge`/`check`; der Workflow prüft PRs und committet nach Push auf `main` mit `[skip ci]` |
| `sc_digger/issuecheck.py` | Planer-Preflight: prüft einen Issue-Text und seine Akzeptanztests vor dem Einstellen (`python -m sc_digger.issuecheck <issue.md>`), lässt den Block mit pytest gegen ein Repo laufen; kopiert die Block-Regex aus `acceptance_guard.py`, importiert sie nicht; warnt vor CodeQL-Fehlalarmen durch Substring-Domain-Checks |
| `set-secret.sh` / `update.sh` | Zugangsdaten setzen / Update ausrollen (auf dem Server) |

## Testen

- **Matcher-Testliste:** `tests/fixtures/match_cases.yaml` sammelt Problemfälle des Abgleichs
  Entdeckung ↔ Sammlung (Remix-Varianten, Sonderzeichen, feat-Schreibweisen, Original gegen
  Extended, Edit in der Bibliothek, Werbezusätze). `tests/test_matcher_cases.py` lädt die Fälle
  (`load_match_cases`), wertet sie mit denselben Heuristiken wie der echte Abgleich aus
  (`evaluate_match_case` über `name_key`/`names_match`, Dauer-Toleranz 5 s) und prüft jeden Fall
  parametrisiert gegen sein erwartetes Ergebnis. Neue Fälle anhängen, das fachlich richtige
  Ergebnis eintragen – auch wenn die heutige Heuristik noch abweicht; die Liste ist die Messlatte
  für die Optimierung.

## Bekannte Stolperfallen (alle schon einmal passiert)

- **Cron-Umgebung ist leer:** kein `/usr/local/bin`, keine `.env`. Deshalb `cron.env`.
- **scdl meldet Fehler mit Exit-Code 0.** Erfolg nur daran messen, ob eine Datei entstand.
- **Originale nur mit Login.** Ohne `SOUNDCLOUD_AUTH_TOKEN` gibt es sie nicht; ohne
  `--only-original` lädt scdl still den Stream.
- **Playlists liefern die meisten Tracks nur als Stub** (nur `id`). Nachladen, sonst fehlen sie.
- **Telegram-Token steckt in jeder API-URL** und damit in `requests`-Fehlern.
- **`TELEGRAM_CHAT_ID` ist eine Zahl**, nicht der Bot-Name.
- **Windows-Zeilenenden** brechen `entrypoint.sh`; `.gitattributes` erzwingt LF.
- **Zwei Code-Stände** (Server-Kopie und Repo) liefen schon einmal auseinander. Siehe Regel 1.
- **Labels per MCP:** `issue_write` ersetzt die ganze Label-Liste. So gingen bei #62 Labels
  verloren. Siehe `MCP.md`.
- **Neuer Cron-Job → auch in `schedule.JOBS`:** Wer in `entrypoint.sh` oder im `Dockerfile` einen Job hinzufügt oder verschiebt, trägt ihn in `sc_digger/schedule.py` ein; sonst wird `test_issue_608.py` rot.
- **Neues Feld in `_to_track` → auch in `canary.TRACK_FIELDS`:** Liest `SoundCloudClient._to_track` ein neues API-Feld, muss es in `canary.TRACK_FIELDS` aufgenommen werden, damit der tägliche Kanarienvogel es überwacht.
- **Nacharbeit ohne Commit:** Verlangt ein Review nur den PR-Text, gibt es keinen neuen
  Commit (#103). Ob der Text nach dem Review geändert wurde, zeigt `lastEditedAt`:
  `gh api graphql -f query='{repository(owner:"tripitest-art",name:"sc-digger"){pullRequest(number:<PR>){lastEditedAt}}}'`
  Jünger als das letzte Review heißt: Nacharbeit da, der PR ist wieder dran.

## Planer-Ablauf

Für jeden Planer, gleich welches Modell. Die Regeln stehen in `AGENTS.md` (Worker-Aufgaben →
Planer); hier steht, wie man zu einem Issue kommt, das ein anderes Modell ohne Rückfragen
umsetzen kann. Agenten ohne Shell folgen dem Skill `skills/sc-digger-planner/SKILL.md`.

Der Planer schreibt Issues, keinen Code: keine Branches, keine Commits, keine PRs, kein Merge.

0. **Backlog:** Ideen ohne Akzeptanztest stehen als Issue mit Label `idee` (`ROADMAP.md`, „Backlog und Arbeitsweise“). Der Planer macht daraus erst dann ein `worker-task`, wenn die offenen Fragen beantwortet sind.
1. **Auftrag klären.** Aus dem Gespräch mit Stephan oder aus `ROADMAP.md`. Ein Thema pro
   Issue; ist es größer als ein PR, in Teile schneiden („Teil 1 von #58“, wie #77 und #95).
   Offene Fachfragen (Schwellwerte, Verhalten im Fehlerfall) Stephan stellen, nicht raten.
2. **Stand prüfen.** Offene Issues und PRs nach Dubletten und nach denselben Dateien
   durchsuchen (Regel 8). Überschneidung → `blockiert` und `Wartet auf: #X` (siehe `AGENTS.md`).
   Bestehende Akzeptanztests suchen, die die geänderten Funktionen prüfen
   (`git grep <funktion> tests/acceptance`). Worker dürfen sie nicht ändern; die Aufgabe muss
   so geschnitten sein, dass sie grün bleiben (bei #102 hätte `test_issue_76.py` die neue
   Ausgabe von `format_mix_list` abgelehnt).
3. **Code lesen.** Jede Datei, die das Issue nennt, auf dem Stand von `main`. Bestehende
   Helfer und Fakes (`mk`/`FakeSC` in `tests/test_modes.py`, `FakeLinkSC` in
   `tests/test_merge.py`) wiederverwenden, statt dem Worker neue vorzuschreiben.
4. **Issue-Text schreiben** in der Form, die das Formular erzeugt: Überschriften `### Ziel`,
   `### Betroffene Dateien`, `### Schnittstellen`, `### Nicht Teil dieser Aufgabe`,
   `### Akzeptanztests`, `### Fertig, wenn`, `### Berührt sc_digger/main.py`,
   `### Merge-Modus`, `### Kontext`, in dieser Reihenfolge. Dropdowns als Klartext mit dem
   genauen Optionstext. Vorbild: #95.
   - **Betroffene Dateien:** vollständig, mit Funktion und Stelle. Was fehlt, darf der Worker
     nicht anfassen. Immer dabei: `tests/acceptance/test_issue_<N>.py` und eigene Testdatei.
     Bestehende Tests, deren Erwartung sich ändert, mit Datei und Stelle nennen; sonst darf
     der Worker sie nicht anpassen.
   - **Schnittstellen:** exakte Signaturen mit Typen, Rückgabe, Verhalten bei leer/`None`/
     Fehler, Log-Meldungen im Wortlaut, wenn Tests sie prüfen. In einem ```` ```python ````-Block.
   - **Nicht Teil dieser Aufgabe:** das naheliegende „gleich mit aufräumen“ ausschließen.
   - **Merge-Modus** „manuell“ bei Betrieb, Dateien auf dem Server, Zugangsdaten, Downloads.
5. **Akzeptanztests** in **genau einem** ```` ```python ````-Block direkt unter
   `### Akzeptanztests` (so liest ihn `acceptance-guard`). Sie
   - prüfen nur die Schnittstellen aus dem Issue, keine Interna;
   - laufen ohne Netzwerk, ohne Uhrzeit und Zufall, ohne `skip`/`xfail`;
   - importieren nur aus `sc_digger` und vorhandenen Test-Helfern;
   - schreiben nur in `tmp_path`, nie nach `/music` oder in die echte `config.yaml`.
6. **Akzeptanztests prüfen (mit Shell).** Form und Rot-Stand prüft ein Befehl:
   `python -m sc_digger.issuecheck <issue.md>` (`sc_digger/issuecheck.py`). Datei lokal anlegen
   und laufen lassen: auf `main` rot (meist `ImportError`), gegen eine Probe-Umsetzung grün, und
   die restliche Suite **mit** der Probe-Umsetzung grün (so fallen die Fälle aus Schritt 2 und 4
   auf). Die
   Probe-Umsetzung wird weder committet noch gepusht. Ergebnis mit Commit-Hash von `main` in
   den Kontext („ohne Umsetzung rot, mit Umsetzung 12 grün“).
   **Ohne Shell** geht das nicht: Label `entwurf` statt `bereit`, im Kontext „Akzeptanztests
   noch nicht ausgeführt (Planer ohne Shell)“. Stephan oder ein Agent mit Shell prüft sie und
   ersetzt `entwurf` durch `bereit`.
7. **Entwurf zeigen.** Titel, Text und Labels Stephan im Chat vorlegen; erst nach seinem OK
   anlegen (außer er hat ausdrücklich „direkt anlegen“ gesagt).
8. **Anlegen** mit Labels `worker-task`, `phase-N`, `bereit` (ohne Shell `entwurf`), genau
   einem `agent-<familie>` (Abschnitt „Agenten-Labels“), bei Bedarf `blockiert` und
   `berührt-main.py`. Danach Nummer und Link melden. Im Issue-Text `test_issue_<N>` stehen
   lassen; die Nummer kennt der Worker.

Nachträglich ändern darf der Planer ein Issue nur, solange es nicht `in-arbeit` ist. Danach
nur noch kommentieren (Korrektur des Akzeptanztests: `AGENTS.md`, Planer).

## Standard-Aufträge

Für Stephan: Mit diesen Sätzen startet man einen Agenten.

| Rolle | Auftrag |
|---|---|
| Planer | „Erstelle aus unserem Gespräch ein Issue in tripitest-art/sc-digger nach dem Formular `worker-task` (AGENTS.md, Worker-Aufgaben → Planer; ENTWICKLUNG.md, Planer-Ablauf).“ |
| Worker | „Bearbeite Issue #N nach AGENTS.md, Abschnitt Worker-Aufgaben → Worker.“ |
| Worker (autonom) | „/goal Bearbeite die nächste Aufgabe nach AGENTS.md, Worker-Aufgaben → Nächste Aufgabe selbst wählen.“ |
| Reviewer | „Prüfe PR #M nach AGENTS.md, Abschnitt Worker-Aufgaben → Reviewer.“ |
| Reviewer (autonom) | „/goal Prüfe den nächsten PR nach AGENTS.md, Worker-Aufgaben → Nächsten Review selbst wählen.“ |
| Worker (Nacharbeit) | „Arbeite das Review in PR #M ab (AGENTS.md, Worker → Schritt 8).“ |
| Qwen Reviewer (LibreChat) | „Repo tripitest-art/sc-digger. Prüfe PR #M nach dem Skill sc-digger-review.“ |
| Qwen Worker (LibreChat) | „Repo tripitest-art/sc-digger. Bearbeite Issue #N nach dem Skill sc-digger-worker.“ |
| Qwen Worker (Nacharbeit) | „Repo tripitest-art/sc-digger. Arbeite das Review in PR #M ab, Skill sc-digger-worker, Teil B.“ |
| Planer (LibreChat) | „Repo tripitest-art/sc-digger. Plane nach dem Skill sc-digger-planner: <Aufgabe in ein paar Sätzen>.“ Legt das Issue mit `entwurf` an; freigeben erst nach Prüfung der Akzeptanztests. |

Die Qwen-Aufträge nennen Repo und Skill ausdrücklich: Mit der Kurzform suchte Qwen nach einem
anderen Repo und hielt AGENTS.md für den Prüfgegenstand. Die Skills liegen unter `skills/`
(siehe `MCP.md`, Abschnitt Skills). Jeden Auftrag in einem neuen Chat starten.

## Agenten-Labels

Der Planer gibt jedem Worker-Issue genau ein Label, welche Modellfamilie es umsetzt. Worker
nehmen nur Issues mit ihrem Label (`AGENTS.md`, Nächste Aufgabe selbst wählen). Der Reviewer
stammt aus einer anderen Familie.

| Label | Worker | Passende Issues |
|---|---|---|
| `agent-antigravity` | Orca-Worker auf CT 106: Worktree pro Issue, `agy` mit `gemini-4-hydrogen-medium` (Abschnitt „Wo der Worker läuft“) | alle Worker-Issues, auch `sc_digger/main.py` — der Standard |
| `agent-claude` | entfällt — das Claude-Abo lief am 30.11.2026 aus | nicht mehr vergeben; offene Issues auf `agent-antigravity` umstellen |
| `agent-qwen` | entfällt — die Sandbox CT 112 wurde am 30.11.2026 stillgelegt | nicht mehr vergeben; offene Issues auf `agent-antigravity` umstellen |

Im Zweifel die größere Stufe. Ein Issue, das an einem Agenten scheitert, wird explizit an die nächsthöhere Stufe eskaliert (`agent-antigravity` → `braucht-stephan`); dies ist keine Änderung am Vertrag und erlaubt, solange es nicht mehr `in-arbeit` ist.

### Wo der Worker läuft

Die Worker-Rolle läuft über Orca auf CT 106, nicht auf einem eigenen Worker-Container. Pro Issue
ein Worktree, Basis immer `origin/main`:

```
orca108 worktree create --repo name:sc-digger --name <kurz> \
  --branch feature/issue-<N>-<kurz> --base-branch origin/main --issue <N>
```

Danach `orca108 agent launch` mit `agy`; der Worktree liegt unter
`/home/dev/orca/workspaces/sc-digger/<kurz>`. CT 106 hat keine Git-Zugangsdaten: pushen per
`git bundle` im Worktree, Bundle nach 117 kopieren, dort `git fetch` und `git push` (Beleg:
#775/PR #789). Orca führt nur aus — Review, Gate und Merge bleiben in GitHub Actions und beim
Takt auf 117 (`references/merge-gate-and-review-takt.md` im Skill `sc-digger-entwicklung`).

### Modelle: Google ist der Standard

Antigravity rechnet sein Kontingent proportional zu den Token-Kosten ab, und die Gemini-4-Gruppe
ist um ein Vielfaches größer als die Gruppe der Fremdmodelle (Claude, GPT). Ein Gemini-Lauf
verbraucht also einen Bruchteil dessen, was dasselbe Ergebnis mit einem Claude-Modell kostet.

| Modell | Einsatz | Warum |
|---|---|---|
| `gemini-4-hydrogen-medium` | Standard für jeden Worker-Auftrag | günstigstes Gemini 4; reicht, sobald ein Akzeptanztest das Ergebnis absichert |
| `gemini-4-hydrogen-high` | wenn der Auftrag ohne Test auskommen muss | mehr Denkschritte, spürbar teurer und langsamer als `medium` |
| `gemini-4-carbon-medium` | lange, verzahnte Umbauten, bei denen niemand wartet | stärkstes Gemini 4, deutlich langsamer |
| `gemini-4-neon-high` | wenn der Mensch davor sitzt und wartet | schneller als Carbon bei ähnlicher Qualität, teurer Tokensatz |
| `gemini-4-argon`, `gemini-3.8-flash` | nicht mehr verwenden | Argon ist seit 1.12.2026 teurer als Neon; 3.8 Flash ist der Vorgänger |

Claude- und GPT-Modelle über Antigravity (`claude-sonnet-5-5-high`) bleiben der Notnagel für
Fälle, die Gemini nicht löst: eigenes Kontingent, aber die teuersten Tokens. Ohne Akzeptanztest
und ohne Aussicht auf einen Test ist das die bessere Wahl als `hydrogen-high`.
