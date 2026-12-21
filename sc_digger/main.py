"""Einstiegspunkt.

  python -m sc_digger.main                                   # discover (Standard)
  python -m sc_digger.main playlist <url> [--likes]          # Playlist prüfen
  python -m sc_digger.main similar <track-url> [--filter]    # Algorithmus-Empfehlungen zu einem Track
  python -m sc_digger.main check <url>                       # wie der Telegram-Bot: Playlist oder Station
  python -m sc_digger.main intake [--dry-run]                # Manuell abgelegte Tracks verarbeiten
  python -m sc_digger.main audit [--path ...] [--report ...] # Library-Audit (read-only)
  python -m sc_digger.main scout [--dry-run]                 # Bandcamp-Feeds + Beatport-Charts in store_items
  python -m sc_digger.main embed-backfill [--all] [--limit N] # Embedding-Jobs für vorhandene Tracks einreihen
  python -m sc_digger.main energy-backfill [--dry-run] [--limit N] [--force] # Energie-Stufe für Tracks nachtragen (nur DB)
  python -m sc_digger.main taste [--dry-run]                 # Taste-Score trainieren und speichern

Alle Modi: --dry-run (nichts laden/senden), -v, --config, --no-telegram
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import random
import re
import shutil
import sys
import time
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from zoneinfo import ZoneInfo

from .analysis import analyze_track, resolve_bpm
from .audit import run_audit
from .cleanup import audit_inbox_duplicates, format_duplicate_report, move_duplicates
from .cloud import download_cloud
from .collection import Collection, open_collection
from .cues import (
    write_breakdown_tag,
    write_cue_tags,
    write_drop2_tag,
    write_drop_tag,
    write_first_kick_tag,
    write_outro_tag,
)
from .db import TrackDB
from .diskguard import check_disk
from .embeddings import backfill_embedding_jobs, enqueue_embedding_job
from .gpu_wake import request_wake_after_enqueue
from .health import Health, record_job, record_link_check
from .intake import AUDIO_EXTS, find_ready_files, track_from_file
from .models import Config, DownloadKind, Track
from .metadata import clean_metadata, download_artwork, load_fallback_artwork, prepare_artwork
from .organize import organize, write_tags
from .style import calculate_energy
from .phrase import quantize_to_phrase
from .quality import convert_wav_to_flac
from .redact import install_redacting_logging, redact
from .output import (DigestMessage, State, TelegramError, build_digest, build_digest_messages, build_export_txt, download_native,
                     finalize_quality, find_in_inbox, inbox_track_ids, send_digest, send_scout_digest, send_scout_error, send_telegram,
                     send_telegram_document)
from .pipeline import (classify_download, dedupe, estimate_bpm, filter_bpm, filter_sets,
                       genre_relevant, mark_sets, score_tracks)
from .rekordbox import import_configured_xml, write_rekordbox_xml
from .retry import RetryQueue
from .runlock import RunLockBusy, run_lock
from .scout.bandcamp import fetch_bandcamp_feeds
from .scout.beatport import fetch_beatport_charts
from .soundcloud import (
    ClientIdError,
    RateLimitError,
    SoundCloudClient,
    SoundCloudError,
    TokenStatus,
    check_auth_token,
)
from .stats import calculate_stats, format_stats, render_stats_chart, send_weekly_digest
from .taste import run_taste
from .taste_eval import evaluate_taste, format_taste_eval
from .structure import (
    analyze_structure,
    analyze_track_structure,
    calculate_breakdown_ratio,
    find_drop_start,
    find_first_kick,
)

# Originalreferenzen für Fast-Paths (Single-Decode, Batch-Cue-Write, 1×-Inbox-Scan),
# ohne Test-Monkeypatches auf den einzelnen Funktionen zu umgehen.
_ORIG_FIND_IN_INBOX = find_in_inbox
_ORIG_FIND_FIRST_KICK = find_first_kick
_ORIG_ANALYZE_STRUCTURE = analyze_structure
_ORIG_WRITE_FIRST_KICK_TAG = write_first_kick_tag
_ORIG_WRITE_DROP_TAG = write_drop_tag
_ORIG_WRITE_BREAKDOWN_TAG = write_breakdown_tag
_ORIG_SEND_DIGEST = send_digest

log = logging.getLogger("sc_digger")


# ------------------------------------------------------------------ gemeinsame Nachbearbeitung
_DOWNLOAD_FAILED_NOTE = "Original-Download fehlgeschlagen"


def _rejection_reason(t: Track) -> str | None:
    """Grund, warum ein Track in die Quarantäne gehört; None heißt: nicht abgelehnt.

    Erfasst fehlgeschlagene Downloads, abgelehnte Qualitätsprüfungen und unmessbares
    Signal. Solche Tracks dürfen nicht in `seen` landen, sonst wären sie nach einem
    Falsch-Positiv dauerhaft verloren.
    """
    report = t.quality_report or {}
    if t.quality_report and not report.get("ok", True):
        return report.get("reason") or "Qualitätsprüfung nicht bestanden"
    if t.download_error:
        return t.download_error
    for note in reversed(t.notes):
        if note.startswith(_DOWNLOAD_FAILED_NOTE) or "Qualitätsprüfung fehlgeschlagen" in note:
            return note
    return None


def record_outcomes(state: State, tracks: list[Track]) -> None:
    """Schreibt das Ergebnis des Laufs in die State-DB: abgelehnte Tracks in die Quarantäne
    (`rejected`, mit Grund), alle anderen in `seen`. Abgelehnte kommen bewusst nicht nach `seen`,
    damit der nächste Lauf sie erneut prüft und `/retry` sie freigeben kann."""
    seen_tracks: list[Track] = []
    rejected_items: list[tuple[Track, str]] = []
    for t in tracks:
        reason = _rejection_reason(t)
        if reason:
            rejected_items.append((t, reason))
        else:
            seen_tracks.append(t)
    if hasattr(state, "record_batch"):
        state.record_batch(seen_tracks, rejected_items)
        return
    for t, reason in rejected_items:
        state.mark_rejected(t, reason=reason)
    for t in seen_tracks:
        state.mark_one(t)


def process(tracks: list[Track], cfg: Config, *, dry_run: bool,
            skip_duplicates: bool = True) -> tuple[list[Track], list[Track]]:
    """Duplikat-Check -> Klassifizierung -> native Downloads + Qualität + Analyse + Tagging + Organize.

    Gibt (neue Tracks, Duplikate) zurück.
    """
    mark_sets(tracks, cfg)
    coll = open_collection(cfg)
    coll.mark_duplicates(tracks)
    dupes = [t for t in tracks if t.duplicate_of]
    fresh = [t for t in tracks if not t.duplicate_of] if skip_duplicates else tracks

    for t in fresh:
        classify_download(t)

    if dry_run:
        return fresh, dupes

    if cfg.downloads_paused:
        log.warning("Downloads pausiert (Speicher knapp): %d Tracks nur verlinkt", len(fresh))
        return fresh, dupes

    inbox = Path(cfg["download"]["inbox_dir"])
    org = cfg.raw.get("organize", {})
    token = cfg.soundcloud_auth_token
    retry_max = (cfg.raw.get("retry") or {}).get("max_attempts", 3)
    if not token and any(t.download_kind == DownloadKind.NATIVE for t in fresh):
        log.info("SOUNDCLOUD_AUTH_TOKEN fehlt: native Downloads werden nur verlinkt, nicht geladen")
    retry_q: RetryQueue | None = None
    track_db_path = (cfg.raw.get("state") or {}).get("track_db_path")
    existing_inbox_ids = (
        inbox_track_ids(inbox, track_db_path=track_db_path)
        if find_in_inbox is _ORIG_FIND_IN_INBOX
        else None
    )
    try:
        for t in fresh:
            if t.download_kind in (DownloadKind.NATIVE, DownloadKind.CLOUD):
                already_present = (
                    (t.id in existing_inbox_ids)
                    if existing_inbox_ids is not None
                    else bool(find_in_inbox(inbox, t.id))
                )
                if already_present:
                    log.info("Schon in der Inbox, nicht erneut geladen: %s", t.title)
                    continue
            if t.download_kind == DownloadKind.NATIVE:
                path = download_native(t, inbox, token)
                if token:
                    if retry_q is None:
                        retry_q = RetryQueue(cfg["state"]["db_path"], max_attempts=retry_max)
                    if path:
                        retry_q.record_success(t.id)
                    else:
                        reason = t.notes[-1] if t.notes else "Original-Download fehlgeschlagen"
                        retry_q.record_failure(t, reason)
            elif t.download_kind == DownloadKind.CLOUD and not cfg["download"].get("auto_download_native_only", True):
                path = download_cloud(t, inbox, max_mb=cfg["download"].get("cloud_max_mb", 500))
            else:
                continue
            if not path:
                continue
            final_path = finish_file(t, path, inbox, cfg)
            if final_path is not None and existing_inbox_ids is not None:
                existing_inbox_ids.add(t.id)
    finally:
        if retry_q:
            retry_q.close()

    return fresh, dupes


NACHBEARBEITUNG_MODE = "nachbearbeitung"


def _problem(t: Track, schritt: str) -> None:
    """Merkt einen fehlgeschlagenen Schritt einmal, in Reihenfolge des Auftretens."""
    if schritt not in t.problems:
        t.problems.append(schritt)


def _nachbearbeitung_fehler(t: Track, schritt: str, exc: BaseException) -> None:
    """Hängt `schritt` an t.problems (wenn noch nicht enthalten) und schreibt eine Warnung ins Log.

    Vorher landeten diese Fehler nur in t.notes, die außer _rejection_reason niemand liest:
    der Track lag halb verarbeitet in der Inbox, ohne dass Log oder Digest es zeigten (Regel 7).
    t.notes bleibt Sache der Aufrufer (bestehende Notiz-Texte unverändert).
    """
    _problem(t, schritt)
    log.warning("Nachbearbeitung %s fehlgeschlagen für %s – %s: %s",
                schritt, t.title, type(exc).__name__, exc)


def record_nachbearbeitung(cfg: Config, tracks: list[Track], *, no_telegram: bool) -> None:
    """Protokolliert die Nachbearbeitung eines Laufs als Lauf mode="nachbearbeitung".

    Nur geladene und geprüfte Tracks (quality_report gesetzt) zählen; ohne sie wird nichts
    geschrieben, damit ein Lauf ohne Downloads weder alarmiert noch entwarnt. Schlecht ist ein
    Lauf, sobald ein geladener Track ein Problem hat. Wirft nie.
    """
    raw = cfg.raw if isinstance(cfg.raw, dict) else {}
    db_path = (raw.get("state") or {}).get("db_path")
    if not db_path:
        return
    verarbeitet = [t for t in tracks if t.quality_report is not None or t.problems]
    if not verarbeitet:
        return
    betroffen = [t for t in verarbeitet if t.problems]
    error: str | None = None
    if betroffen:
        zaehler = Counter(s for t in betroffen for s in t.problems)
        schritte = ", ".join(f"{s} {zaehler[s]}" for s in sorted(zaehler))
        error = f"{len(betroffen)} von {len(verarbeitet)} Tracks: {schritte}"
    threshold = (raw.get("health") or {}).get("alert_after_bad_runs", 2)
    text = record_job(db_path, NACHBEARBEITUNG_MODE, ok=not betroffen, found=len(betroffen),
                      error=error, threshold=threshold)
    _notify_health(cfg, text, no_telegram)


def finish_file(t: Track, path: Path, inbox: Path, cfg: Config) -> Path | None:
    """Der bisherige Teil von process() NACH dem Download, unverändert herausgelöst:
    finalize_quality -> analyze_track/resolve_bpm -> write_tags -> organize.
    Rückgabe: neuer Pfad der Datei oder None, wenn finalize_quality sie aussortiert hat.
    process() ruft finish_file für jeden geladenen Track auf; sein Verhalten ändert sich nicht.
    """
    org = cfg.raw.get("organize", {})

    # Fakes -> _rejected/, Brickwall -> _rejected/clipped/; nur Echtes läuft weiter
    path = finalize_quality(t, path, inbox, cfg)
    if not path:
        return None

    # WAV nach FLAC (optional): WAV trägt keine brauchbaren Tags; FLAC ist verlustfrei, rund
    # halb so groß und taggbar. Vor Analyse und Tagging, damit die Tags in der FLAC-Datei landen.
    if org.get("wav_to_flac", False) and path.suffix.lower() == ".wav":
        flac = convert_wav_to_flac(path)
        if flac:
            path = flac
            if t.quality_report:
                t.quality_report.update(file=flac.name, ext="flac", codec="flac")
            t.notes.append("WAV verlustfrei nach FLAC konvertiert")
        else:
            t.notes.append("WAV→FLAC fehlgeschlagen, WAV bleibt")
            _problem(t, "WAV→FLAC")
            log.warning("Nachbearbeitung WAV→FLAC fehlgeschlagen für %s", t.title)

    # Audio-Analyse: BPM + Key aus dem Audiomaterial erkennen
    audio_bpm: float | None = None
    bpm_confidence: float | None = None
    key_confidence: float | None = None
    key_margin: float | None = None
    energy: int | None = None
    centroid_hz: float | None = None
    if org.get("detect_bpm", True) or org.get("detect_key", True):
        try:
            analysis = analyze_track(path)
            if org.get("detect_bpm", True):
                # Text-BPM als Anker: in playlist/similar lief filter_bpm nicht
                text_bpm = t.bpm or estimate_bpm(t)
                s = cfg["search"]
                # Oktav-Snapping ins Suchfenster erledigt resolve_bpm (x/2, x, 2x); eine sichere
                # Audio-BPM (Konfidenz) schlägt dabei eine abweichende Uploader-Angabe.
                t.bpm, reason = resolve_bpm(
                    analysis["bpm"], text_bpm,
                    window=(s["bpm_min"], s["bpm_max"]),
                    plausible=(org.get("bpm_plausible_min", 120), org.get("bpm_plausible_max", 200)),
                    audio_confidence=analysis.get("bpm_confidence"),
                    min_confidence=float(org.get("bpm_audio_min_confidence", 0.6)),
                )
                log.debug("BPM %s für %s: %s", t.bpm, t.title, reason)
                audio_bpm = analysis["bpm"]
                if audio_bpm and t.bpm and abs(t.bpm - audio_bpm) > 1.0:
                    t.notes.append(f"BPM korrigiert: {reason}")
                # Uploader-Angabe um mehr als 2 BPM überstimmt: behalten und im Digest markieren
                if text_bpm and t.bpm and abs(t.bpm - text_bpm) > 2.0:
                    t.text_bpm = float(text_bpm)
                bpm_confidence = analysis.get("bpm_confidence")
            if org.get("detect_key", True):
                t.key_camelot = analysis["key_camelot"]
                t.key_name = analysis["key_name"]
                key_confidence = analysis.get("key_confidence")
                key_margin = analysis.get("key_margin")
            # Energie mit der aufgelösten BPM neu bewerten (analysis["energy"] kennt nur die Roh-BPM)
            if analysis.get("spectral_centroid_hz") is not None:
                centroid_hz = float(analysis["spectral_centroid_hz"])
                energy = calculate_energy(
                    t.bpm, spectral_centroid_hz=analysis["spectral_centroid_hz"],
                    rms=analysis.get("rms"), subgenre=None,
                )
        except Exception as e:
            t.notes.append(f"Audio-Analyse fehlgeschlagen: {e}")
            _nachbearbeitung_fehler(t, "Audio-Analyse", e)

    # Metadaten normalisieren (optional, Default True) + Cover-Art laden
    tag_artist = t.artist
    tag_title = t.title
    target_stem: str | None = None
    if org.get("normalize_metadata", True):
        meta = clean_metadata(
            t.artist,
            t.title,
            max_stem_bytes=int(org.get("filename_max_bytes", 180)),
        )
        tag_artist = meta.artist
        tag_title = meta.title
        if org.get("standardize_filename", False):
            target_stem = meta.filename_stem

    artwork: tuple[bytes, str] | None = None
    if org.get("embed_artwork", False):
        if t.artwork_url:
            raw_art = download_artwork(t.artwork_url)
            if raw_art:
                artwork = prepare_artwork(
                    raw_art,
                    max_px=int(org.get("artwork_max_px", 800)),
                    max_kb=int(org.get("artwork_max_kb", 500)),
                )
        if artwork is None and org.get("artwork_fallback", True):
            artwork = load_fallback_artwork()

    # ID3-Tags schreiben
    if org.get("write_tags", True):
        comment = f"Score: {t.percentile:.0f}p" if t.percentile else ""
        if t.key_camelot:
            comment += f" | Key: {t.key_camelot}"
        # Oktave korrigiert: beide Notierungen ins Kommentarfeld, damit sich im Zweifel
        # selbst entscheiden lässt, ob 79 oder 158 gemeint ist.
        if audio_bpm and t.bpm and abs(t.bpm - audio_bpm) > 1.0:
            comment += f" | BPM: {t.bpm:.0f} (Audio roh {audio_bpm:.1f})"
        try:
            tag_ok = write_tags(
                path, artist=tag_artist, title=tag_title, bpm=t.bpm, key_name=t.key_name,
                genre=t.genre or org.get("default_genre", "Schranz"),
                comment=comment.strip(" |"), url=t.url,
                loudness=t.quality_report,
                key_camelot=t.key_camelot, text_bpm=t.text_bpm, energy=energy,
                padding_kb=float(org.get("write_tags_padding_kb", 4)),
                sc_id=t.id if t.id and t.id > 0 else None,
                artwork=artwork,
                comment_desc=str(org.get("id3_comment_desc", "")),
            )
            if tag_ok is False:
                t.notes.append("Tagging fehlgeschlagen")
                _problem(t, "Tagging")
                log.warning("Nachbearbeitung Tagging fehlgeschlagen für %s", t.title)
        except Exception as e:
            t.notes.append(f"Tagging fehlgeschlagen: {e}")
            _nachbearbeitung_fehler(t, "Tagging", e)

    # Strukturanalyse & Cue-Tags
    if org.get("write_tags", True):
        try:
            if (
                find_first_kick is _ORIG_FIND_FIRST_KICK
                and analyze_structure is _ORIG_ANALYZE_STRUCTURE
            ):
                first_kick, segments = analyze_track_structure(path)
            else:
                first_kick = find_first_kick(path)
                segments = analyze_structure(path)
            t.breakdown_ratio = calculate_breakdown_ratio(segments) if segments else None
            phrase_align = bool((cfg.raw.get("rekordbox") or {}).get("cues_phrase_align", True))
            drop_s = find_drop_start(segments, bpm=t.bpm, first_kick_s=first_kick, phrase_align=phrase_align)

            breakdowns = [s for s in segments if s.kind == "breakdown"]
            breakdown_s: float | None = None
            drop2_s: float | None = None
            outro_s: float | None = None
            if breakdowns:
                breakdown_s = round(float(breakdowns[0].start_s), 3)
            if len(breakdowns) >= 2:
                drop2_s = round(float(breakdowns[1].end_s), 3)
            outros = [s for s in segments if s.kind == "outro"]
            if outros:
                outro_s = round(float(outros[-1].start_s), 3)

            if phrase_align and t.bpm is not None and t.bpm > 0 and first_kick is not None:
                if breakdown_s is not None:
                    breakdown_s = quantize_to_phrase(breakdown_s, first_kick, t.bpm)
                if drop2_s is not None:
                    drop2_s = quantize_to_phrase(drop2_s, first_kick, t.bpm)
                if outro_s is not None:
                    outro_s = quantize_to_phrase(outro_s, first_kick, t.bpm)

            if (
                write_first_kick_tag is _ORIG_WRITE_FIRST_KICK_TAG
                and write_drop_tag is _ORIG_WRITE_DROP_TAG
                and write_breakdown_tag is _ORIG_WRITE_BREAKDOWN_TAG
            ):
                if any(v is not None for v in (first_kick, drop_s, drop2_s, breakdown_s, outro_s)):
                    if not write_cue_tags(
                        path,
                        first_kick_s=first_kick,
                        drop_s=drop_s,
                        drop2_s=drop2_s,
                        breakdown_s=breakdown_s,
                        outro_s=outro_s,
                    ):
                        t.notes.append("Cue-Tagging fehlgeschlagen")
                        _problem(t, "Strukturanalyse")
                        log.warning("Nachbearbeitung Cue-Tagging fehlgeschlagen für %s", t.title)
            else:
                if first_kick is not None:
                    write_first_kick_tag(path, first_kick)
                if drop_s is not None:
                    write_drop_tag(path, drop_s)
                if drop2_s is not None:
                    write_drop2_tag(path, drop2_s)
                if breakdown_s is not None:
                    write_breakdown_tag(path, breakdown_s)
                if outro_s is not None:
                    write_outro_tag(path, outro_s)
        except Exception as e:
            t.notes.append(f"Strukturanalyse fehlgeschlagen: {e}")
            _nachbearbeitung_fehler(t, "Strukturanalyse", e)

    # Auto-Organize: nach BPM/Key-Ordner verschieben
    if org.get("enabled", True):
        try:
            org_kwargs: dict[str, Any] = {
                "bpm": t.bpm,
                "key_camelot": t.key_camelot,
                "bucket_size": org.get("bpm_bucket_size", 5),
            }
            if target_stem:
                org_kwargs["filename_stem"] = target_stem
            path = organize(path, inbox, **org_kwargs)
        except Exception as e:
            t.notes.append(f"Organize fehlgeschlagen: {e}")
            _nachbearbeitung_fehler(t, "Organize", e)

    # Track in TrackDB mit status=inbox persistieren (Issue #259)
    track_db_path = (cfg.raw.get("state") or {}).get("track_db_path")
    if track_db_path:
        try:
            from .db import (
                QualityStatus,
                TrackDB,
                TrackRecord,
                TrackStatus,
                enqueue_cue_job,
            )
            stat = path.stat()
            q_rep = t.quality_report or {}
            q_status = QualityStatus.OK if q_rep.get("ok") else QualityStatus.UNKNOWN
            rec = TrackRecord(
                path=str(path),
                mtime=stat.st_mtime,
                size=stat.st_size,
                artist=t.artist,
                title=t.title,
                bpm=t.bpm,
                key_camelot=t.key_camelot,
                key_name=t.key_name,
                bpm_confidence=bpm_confidence,
                key_confidence=key_confidence,
                key_margin=key_margin,
                lufs=q_rep.get("integrated_lufs"),
                true_peak_dbfs=q_rep.get("true_peak_dbfs"),
                loudness_range_lu=q_rep.get("loudness_range_lu"),
                source_url=t.url,
                sc_id=t.id if t.id and t.id > 0 else None,
                status=TrackStatus.INBOX,
                format=q_rep.get("ext") or (path.suffix[1:].lower() if path.suffix else None),
                bitrate_kbps=q_rep.get("bitrate_kbps"),
                cutoff_hz=q_rep.get("cutoff_hz"),
                quality_status=q_status,
                breakdown_ratio=t.breakdown_ratio,
                energy=energy,
                fingerprint=t.fingerprint,
                fingerprint_duration=t.fingerprint_duration,
            )
            with TrackDB(track_db_path) as db:
                stored = db.upsert_track(rec)
                if energy is not None and stored.id is not None:
                    db.set_energy(stored.id, energy)
                if centroid_hz is not None and stored.id is not None:
                    db.set_spectral_centroid(stored.id, centroid_hz)
                # Der GPU-Worker holt den Job per API und schreibt Cues zurück (Issue #349).
                # Beide Einreih-Wege wecken die Workstation sofort; der Timer bleibt Sicherheitsnetz.
                if (cfg.raw.get("cues") or {}).get("auto_queue", True):
                    enqueue_cue_job(db, stored, cfg=cfg)
                if (cfg.raw.get("embeddings") or {}).get("auto_queue", False):
                    enqueue_embedding_job(db, stored, cfg=cfg)
        except Exception as e:
            log.warning("Persistieren in TrackDB fehlgeschlagen: %s", e)
            _problem(t, "Track-DB")

    return path


# ------------------------------------------------------------------ Eingangsordner (manuell geladene Tracks)
def run_intake(cfg: Config, *, dry_run: bool = False) -> list[str]:
    """Verarbeitet find_ready_files(download.intake_dir, download.intake_min_age_s).
    intake_dir fehlt/leer -> [] (abgeschaltet). Legt den Ordner an (nicht im Dry-Run), damit
    Stephan ihn auf dem Laptop sieht. Dry-Run: nichts verschieben, nichts schreiben.
    Pro Datei:
      - Endung nicht in AUDIO_EXTS -> nach <intake>/_unbekannt/ verschieben
      - sonst t = track_from_file(p); res = finish_file(t, p, inbox, cfg)
          res gesetzt          -> "✅ <Artist> – <Titel> · <BPM> BPM · <Camelot>"
                                  (mit t.problems: " · ⚠️ Nachbearbeitung: <Schritte>" angehängt)
          Datei liegt noch da  -> (Prüfung selbst scheiterte) nach <intake>/_fehler/ verschieben
          t.duplicate_of       -> Zeile "♻️ <Dateiname>: schon in der Sammlung"
          sonst                -> Zeile "❌ <Dateiname>: <quality_report["reason"]>"
    Damit liegt nach einem Aufruf keine verarbeitete Datei mehr im Eingang, und jede Datei
    wird genau einmal gemeldet.
    Rückgabe: Digest-Zeilen (Klartext), leer wenn keine Datei bereit war; erste Zeile
    "📥 Eingang: <n> Dateien verarbeitet", danach eine Zeile je Datei.
    """
    import shutil

    intake_dir_str = (cfg.raw.get("download") or {}).get("intake_dir", "")
    if not intake_dir_str:
        return []

    intake_dir = Path(intake_dir_str)
    if not dry_run:
        try:
            intake_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.debug("Eingangsordner konnte nicht angelegt werden: %s", e)
            return []
    elif not intake_dir.exists():
        return []

    min_age = float((cfg.raw.get("download") or {}).get("intake_min_age_s", 120))
    files = find_ready_files(intake_dir, min_age)
    if not files:
        return []

    if dry_run:
        lines: list[str] = []
        for p in files:
            ext = p.suffix.lower()
            if ext not in AUDIO_EXTS:
                lines.append(f"⚠️ {p.name}: kein Audio-Format")
            else:
                t = track_from_file(p)
                display_name = f"{t.artist} – {t.title}" if t.artist else t.title
                lines.append(f"📁 {display_name} ({p.name})")
        header = f"📥 Eingang: {len(files)} Datei{'en' if len(files) != 1 else ''} bereit (Dry-Run)"
        return [header] + lines

    inbox = Path(cfg["download"]["inbox_dir"])
    lines = []

    for p in files:
        ext = p.suffix.lower()
        if ext not in AUDIO_EXTS:
            dest = intake_dir / "_unbekannt"
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest / p.name))
            lines.append(f"⚠️ {p.name}: kein Audio-Format (nach _unbekannt verschoben)")
            continue

        t = track_from_file(p)
        try:
            res = finish_file(t, p, inbox, cfg)
        except Exception as e:
            log.warning("finish_file fehlgeschlagen für %s: %s", p.name, e)
            t.notes.append(f"Verarbeitung fehlgeschlagen: {e}")
            res = None

        if res is not None:
            bpm_str = f"{t.bpm:.0f}" if t.bpm else "?"
            key_str = t.key_camelot or "?"
            display_name = f"{t.artist} – {t.title}" if t.artist else t.title
            line = f"✅ {display_name} · {bpm_str} BPM · {key_str}"
            if t.problems:
                line += f" · ⚠️ Nachbearbeitung: {', '.join(t.problems)}"
            lines.append(line)
        elif p.exists():
            err_dir = intake_dir / "_fehler"
            err_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(err_dir / p.name))
            reason = t.notes[-1] if t.notes else "Prüfung fehlgeschlagen"
            lines.append(f"❌ {p.name}: {reason}")
        elif t.duplicate_of:
            lines.append(f"♻️ {p.name}: schon in der Sammlung")
        else:
            if t.quality_report and t.quality_report.get("clipped"):
                reason = "Brickwall-Master (Clipping)"
            elif t.quality_report and t.quality_report.get("reason"):
                reason = t.quality_report["reason"]
            else:
                reason = "abgelehnt"
            lines.append(f"❌ {p.name}: {reason}")

    header = f"📥 Eingang: {len(files)} Datei{'en' if len(files) != 1 else ''} verarbeitet"
    return [header] + lines


def deliver(header: str, fresh: list[Track], dupes: list[Track], cfg: Config,
            *, dry_run: bool, no_telegram: bool, show_all: bool = False,
            export_name: str = "sc-digger", chat_id: str | None = None,
            footer: str | None = None,
            on_sent: Callable[[list[int]], None] | None = None) -> None:
    """Digest als Chat-Nachrichten + Export-Datei (Anhang) für das Download-Tool."""
    max_items = None if show_all else cfg["telegram"]["max_items_per_digest"]
    buttons = bool(cfg["telegram"].get("feedback_buttons", True))
    messages = build_digest_messages(
        fresh, max_items, header=header, numbered=buttons,
        cfg=cfg, persist_items=not dry_run,
    )
    if dupes and messages:
        messages[-1].text += f"\n<i>{len(dupes)} bereits in deiner Sammlung (übersprungen)</i>"
    if footer:
        esc_footer = html.escape(footer)
        if messages and len(messages[-1].text) + len(esc_footer) + 2 <= 3900:
            sep = "\n" if messages[-1].text.endswith("\n") else "\n\n"
            messages[-1].text = f"{messages[-1].text}{sep}{esc_footer}"
        else:
            while len(esc_footer) > 3900:
                messages.append(DigestMessage(text=esc_footer[:3900], items=[]))
                esc_footer = esc_footer[3900:]
            if esc_footer:
                messages.append(DigestMessage(text=esc_footer, items=[]))
    if dry_run or no_telegram:
        for m in messages:
            print(re.sub(r"<[^>]+>", "", m.text))
        if fresh:
            print(f"(Export-Datei mit {len(fresh)} Tracks würde als Anhang gesendet)")
        return
    if on_sent is not None and send_digest is _ORIG_SEND_DIGEST:
        send_digest(cfg, messages, chat_id=chat_id, buttons=buttons, on_sent=on_sent)
    else:
        send_digest(cfg, messages, chat_id=chat_id, buttons=buttons)
    if fresh:
        ts = datetime.now(ZoneInfo("Europe/Berlin"))
        slug = re.sub(r"[^a-z0-9]+", "-", export_name.lower()).strip("-")[:40] or "export"
        send_telegram_document(cfg, f"sc-digger-{slug}-{ts:%Y-%m-%d_%H%M}.txt",
                               build_export_txt(fresh, folder_name=export_name), chat_id=chat_id)


# ------------------------------------------------------------------ Modus: discover
def guard_auth_token(cfg: Config, sc: SoundCloudClient, *, no_telegram: bool = False,
                     check: Callable[..., TokenStatus] = check_auth_token) -> Config:
    """Prüft vor dem Lauf den SoundCloud-Login.

    Kein Token -> cfg; weder sc noch check werden aufgerufen, kein Health-Eintrag.
    Sonst status = check(token, client_id=sc.get_client_id()).
      Exception (auch aus get_client_id) oder UNKNOWN/MISSING -> cfg, log.warning, kein Health-Eintrag.
      VALID   -> Health(cfg["state"]["db_path"]).record("sc_login", ok=True, found=1); Rückgabe cfg
      INVALID -> Health(...).record("sc_login", ok=False, found=0,
                                    error="SOUNDCLOUD_AUTH_TOKEN abgelehnt (401/403)");
                 log.error("SoundCloud-Login abgelehnt: Originale werden in diesem Lauf nur verlinkt");
                 Rückgabe cfg.without_auth_token()
      Nach VALID/INVALID: _notify_health(cfg, health.evaluate("sc_login", 1), no_telegram)
    """
    token = cfg.soundcloud_auth_token
    if not token:
        return cfg

    try:
        cid = sc.get_client_id()
        status = check(token, client_id=cid)
    except Exception as exc:
        log.warning("SoundCloud-Login-Prüfung fehlgeschlagen: %s", type(exc).__name__)
        return cfg

    if status in (TokenStatus.UNKNOWN, TokenStatus.MISSING):
        log.warning("SoundCloud-Token-Status unklar (%s), fahre unverändert fort.", status.value)
        return cfg

    with Health(cfg["state"]["db_path"]) as health:
        if status == TokenStatus.VALID:
            health.record("sc_login", ok=True, found=1)
            msg = health.evaluate("sc_login", 1)
            _notify_health(cfg, msg, no_telegram)
            return cfg

        # status == TokenStatus.INVALID
        health.record("sc_login", ok=False, found=0,
                      error="SOUNDCLOUD_AUTH_TOKEN abgelehnt (401/403)")
        log.error("SoundCloud-Login abgelehnt: Originale werden in diesem Lauf nur verlinkt")
        msg = health.evaluate("sc_login", 1)
        _notify_health(cfg, msg, no_telegram)
        return cfg.without_auth_token()


def guard_disk(
    cfg: Config,
    *,
    no_telegram: bool = False,
    usage: Callable = shutil.disk_usage,
) -> Config:
    """Speicherplatz-Wächter vor dem discover-Lauf.

    min = cfg.raw["health"]["min_free_gb"]; fehlt oder <= 0 -> cfg unverändert,
    usage wird nicht aufgerufen, kein Health-Eintrag.
    Sonst st = check_disk(cfg["download"]["inbox_dir"], min, usage=usage)
      st.ok    -> Health(cfg["state"]["db_path"]).record("disk", ok=True, found=1); Rückgabe cfg
      nicht ok -> record("disk", ok=False, found=0,
                         error=f"Speicher knapp: {st.free_gb:.1f} GB frei, Minimum {st.min_free_gb:.1f} GB")
      OSError  -> record("disk", ok=False, found=0, error=f"Inbox nicht prüfbar ({type(e).__name__})")
      Bei nicht ok/OSError: log.error(...) und Rückgabe cfg.without_downloads()
      Danach immer _notify_health(cfg, health.evaluate("disk", 1), no_telegram).
    """
    health_cfg = cfg.raw.get("health")
    if not isinstance(health_cfg, dict):
        return cfg
    min_val = health_cfg.get("min_free_gb")
    if min_val is None:
        return cfg
    try:
        min_free_gb = float(min_val)
    except (TypeError, ValueError):
        return cfg
    if min_free_gb <= 0:
        return cfg

    inbox_dir = cfg["download"]["inbox_dir"]
    try:
        st = check_disk(inbox_dir, min_free_gb, usage=usage)
        is_ok = st.ok
        error = None if is_ok else f"Speicher knapp: {st.free_gb:.1f} GB frei, Minimum {st.min_free_gb:.1f} GB"
    except OSError as e:
        is_ok = False
        error = f"Inbox nicht prüfbar ({type(e).__name__})"

    with Health(cfg["state"]["db_path"]) as health:
        if is_ok:
            health.record("disk", ok=True, found=1)
            msg = health.evaluate("disk", 1)
            _notify_health(cfg, msg, no_telegram)
            return cfg
        else:
            health.record("disk", ok=False, found=0, error=error)
            log.error("%s: Downloads werden in diesem Lauf pausiert", error)
            msg = health.evaluate("disk", 1)
            _notify_health(cfg, msg, no_telegram)
            return cfg.without_downloads()


def run_discover(cfg: Config, dry_run: bool, no_telegram: bool) -> None:
    """Discovery mit Health-Protokoll. Dry-Runs werden nicht protokolliert."""
    if dry_run:
        _discover(cfg, dry_run, no_telegram)
        return

    cfg = guard_auth_token(cfg, SoundCloudClient(), no_telegram=no_telegram, check=check_auth_token)
    cfg = guard_disk(cfg, no_telegram=no_telegram, usage=shutil.disk_usage)

    threshold = cfg.raw.get("health", {}).get("alert_after_bad_runs", 2)
    with Health(cfg["state"]["db_path"]) as health:
        try:
            found = _discover(cfg, dry_run, no_telegram)
        except Exception as e:
            health.record("discover", ok=False, found=0, error=f"{type(e).__name__}: {e}")
            _notify_health(cfg, health.evaluate("discover", threshold), no_telegram)
            raise
        health.record("discover", ok=True, found=found)
        _notify_health(cfg, health.evaluate("discover", threshold), no_telegram)


def _notify_health(cfg: Config, message: str | None, no_telegram: bool) -> None:
    if not message:
        return
    log.warning("Health: %s", message.replace("\n", " | "))
    if no_telegram:
        return
    try:
        send_telegram(cfg, [message])
    except Exception as e:  # Alarm darf den ursprünglichen Fehler nicht überdecken
        log.error("Health-Alarm konnte nicht gesendet werden: %s", e)


# Cron-Jobs ohne eigenen Health-Lauf: ohne Protokoll in runs blieb unsichtbar, ob sie laufen oder scheitern
LOGGED_MODES = ("audit", "taste", "scout", "kaufliste")


def run_logged(cfg: Config, mode: str, fn: Callable[[], object], *,
               no_telegram: bool = False) -> object:
    """Führt fn() aus und protokolliert den Lauf mit health.record_job (Goldene Regel 7).

    Ohne state.db_path (z. B. leere Testkonfiguration) läuft nur fn(), ohne Protokoll.
    """
    raw = cfg.raw if isinstance(cfg.raw, dict) else {}
    db_path = (raw.get("state") or {}).get("db_path")
    if not db_path:
        return fn()
    threshold = (raw.get("health") or {}).get("alert_after_bad_runs", 2)
    try:
        result = fn()
    except Exception as e:
        _notify_health(cfg, record_job(db_path, mode, ok=False, found=0,
                                       error=f"{type(e).__name__}: {e}", threshold=threshold),
                       no_telegram)
        raise
    found = result if isinstance(result, int) and not isinstance(result, bool) else 1
    _notify_health(cfg, record_job(db_path, mode, ok=True, found=found, threshold=threshold), no_telegram)
    return result


REKORDBOX_XML_MODE = "rekordbox_xml"
REKORDBOX_XML_FEHLER = "Rekordbox-XML konnte nicht geschrieben werden (Details im Log)"


def write_rekordbox_xml_logged(cfg: Config, *, no_telegram: bool) -> Path | None:
    """Schreibt die Rekordbox-XML und protokolliert den Versuch als Lauf rekordbox_xml.

    write_rekordbox_xml liefert bei jedem Fehler nur None und ein log.warning; ohne Lauf in
    runs veraltete die XML still (Goldene Regel 7, Issue #763). Ausgeschaltete XML ist kein
    Lauf, sonst stünde dort dauerhaft ein Fehlschlag. Ohne state.db_path kein Protokoll.
    Gibt die Rückgabe von write_rekordbox_xml unverändert zurück. Wirft nie.
    """
    # Über den Modulnamen aufrufen, damit Tests write_rekordbox_xml ersetzen können
    path = write_rekordbox_xml(cfg)
    try:
        raw = cfg.raw if isinstance(cfg.raw, dict) else {}
        if not bool((raw.get("rekordbox") or {}).get("xml_enabled")):
            return path
        db_path = (raw.get("state") or {}).get("db_path")
        if not db_path:
            return path
        threshold = (raw.get("health") or {}).get("alert_after_bad_runs", 2)
        ok = path is not None
        text = record_job(db_path, REKORDBOX_XML_MODE, ok=ok, found=1 if ok else 0,
                          error=None if ok else REKORDBOX_XML_FEHLER, threshold=threshold)
        _notify_health(cfg, text, no_telegram)
    except Exception:  # Protokoll darf den Lauf nicht zu Fall bringen
        log.exception("Rekordbox-XML: Lauf konnte nicht protokolliert werden")
    return path


REKORDBOX_NUR_NAMENSTREFFER = (
    "Nur Dateinamen-Treffer, kein Pfad-Treffer – rekordbox.path_map prüfen"
)


def run_rekordbox_import(cfg: Config, no_telegram: bool = False) -> None:
    """Rückkanal-Import im täglichen Lauf. Wirft nie.

    Eigener Health-Modus "rekordbox_import": ein kaputter Import soll `discover` nicht als
    gescheitert werten, aber über den Telegram-Alarm sichtbar sein (Regel 7). Eine XML ohne
    einen Treffer (falsche path_map) zählt über found == 0 als schlechter Lauf.
    """
    try:
        threshold = cfg.raw.get("health", {}).get("alert_after_bad_runs", 2)
        with TrackDB(cfg["state"]["track_db_path"]) as db:
            try:
                summary = import_configured_xml(db, cfg)
                error = None
            except Exception as e:
                log.exception("Rekordbox-Rückkanal-Import fehlgeschlagen")
                summary = None
                error = f"{type(e).__name__}: {e}"
        if summary is None and error is None:
            return  # Feature aus oder Datei fehlt: kein Health-Eintrag
        with Health(cfg["state"]["db_path"]) as health:
            if error is not None:
                health.record("rekordbox_import", ok=False, found=0, error=error)
            elif summary.matched > 0 and summary.matched_by_path == 0:
                health.record(
                    "rekordbox_import",
                    ok=False,
                    found=summary.matched,
                    error=REKORDBOX_NUR_NAMENSTREFFER,
                )
            else:
                health.record("rekordbox_import", ok=True, found=summary.matched)
            _notify_health(cfg, health.evaluate("rekordbox_import", threshold), no_telegram)
    except Exception:
        log.exception("Rekordbox-Rückkanal: Import oder Health-Eintrag fehlgeschlagen")


@dataclass
class Discovery:
    tracks: list[Track]                 # alle Treffer aller erfolgreichen Quellen (noch nicht dedupliziert)
    reference_ids: set[int]             # IDs aus Referenz-Accounts (nach genre_relevant, wie bisher)
    total_sources: int                  # Anzahl Tags + followed_users + reference_accounts
    succeeded: int                      # Quellen ohne Exception
    failed: list[str]                   # je gescheiterter Quelle: "<Quelle>: <Fehlertyp>: <Meldung>",
                                        #   durch redact(), höchstens 200 Zeichen; <Quelle> enthält den Tag
                                        #   bzw. die Profil-URL
    aborted: str | None                 # gesetzt, wenn nach ClientIdError/RateLimitError abgebrochen wurde
    first_error: Exception | None       # erste aufgetretene Exception
    exploration_used: list[str] = field(default_factory=list)  # Exploration-Tags, deren Suche gelang


def select_exploration_tags(
    exploration_tags: list[str],
    existing_tags: list[str],
    probability: float = 0.0,
    rng: random.Random | None = None,
) -> list[str]:
    """Wählt höchstens EINEN Explorations-Tag.
    - probability <= 0 -> [] (rng wird dann nicht benutzt)
    - Kandidaten = exploration_tags ohne die, die schon in existing_tags stehen; leer -> []
    - rng is None -> random.Random()
    - rng.random() < probability -> [rng.choice(kandidaten)], sonst []"""
    if probability <= 0:
        return []
    candidates = [t for t in exploration_tags if t not in existing_tags]
    if not candidates:
        return []
    if rng is None:
        rng = random.Random()
    if rng.random() < probability:
        return [rng.choice(candidates)]
    return []


def collect_sources(sc: SoundCloudClient, s: dict, rng: random.Random | None = None) -> Discovery:
    """Fragt die Quellen in dieser Reihenfolge ab: alle Tags, dann die gewählten
    Explorations-Tags, dann followed_users, dann reference_accounts. Jede Quelle einzeln in
    try/except Exception; ein Fehler wird in `failed` eingetragen und die nächste Quelle
    abgefragt. Nach ClientIdError oder RateLimitError wird KEINE weitere Quelle mehr abgefragt
    (aborted gesetzt). Wirft nie."""
    tags = list(s.get("tags", []))
    followed = list(s.get("followed_users", []))
    reference = list(s.get("reference_accounts", []))
    exploration = select_exploration_tags(
        s.get("exploration_tags", []),
        tags,
        s.get("exploration_probability", 0.0),
        rng,
    )
    total_sources = len(tags) + len(exploration) + len(followed) + len(reference)

    tracks: list[Track] = []
    reference_ids: set[int] = set()
    exploration_used: list[str] = []
    succeeded = 0
    failed: list[str] = []
    aborted: str | None = None
    first_error: Exception | None = None

    # Tags
    for tag in tags:
        try:
            tracks.extend(sc.search_tag(tag, s["max_age_days"], s["limit_per_tag"]))
            succeeded += 1
        except Exception as e:
            if first_error is None:
                first_error = e
            failed.append(redact(f"{tag}: {type(e).__name__}: {e}")[:200])
            log.warning("Tag %s fehlgeschlagen: %s", tag, e)
            if isinstance(e, (ClientIdError, RateLimitError)):
                aborted = type(e).__name__
                break

    # Explorations-Tags (wie ein Tag, nach den regulären Tags und vor followed_users)
    if not aborted:
        for tag in exploration:
            try:
                found = sc.search_tag(tag, s["max_age_days"], s["limit_per_tag"])
                for t in found:
                    t.exploration_tag = tag
                tracks.extend(found)
                exploration_used.append(tag)
                succeeded += 1
            except Exception as e:
                if first_error is None:
                    first_error = e
                failed.append(redact(f"{tag}: {type(e).__name__}: {e}")[:200])
                log.warning("Explorations-Tag %s fehlgeschlagen: %s", tag, e)
                if isinstance(e, (ClientIdError, RateLimitError)):
                    aborted = type(e).__name__
                    break

    # Followed users
    if not aborted:
        for profile in followed:
            try:
                tracks.extend(sc.user_uploads(profile, s["max_age_days"]))
                succeeded += 1
            except Exception as e:
                if first_error is None:
                    first_error = e
                failed.append(redact(f"{profile}: {type(e).__name__}: {e}")[:200])
                log.warning("Profil %s fehlgeschlagen: %s", profile, e)
                if isinstance(e, (ClientIdError, RateLimitError)):
                    aborted = type(e).__name__
                    break

    # Reference accounts
    if not aborted:
        for profile in reference:
            try:
                ref = sc.reference_activity(profile, s["max_age_days"], s.get("reference_limit", 50))
                ref = [t for t in ref if genre_relevant(t, tags)]
                reference_ids.update(t.id for t in ref)
                tracks.extend(ref)
                succeeded += 1
            except Exception as e:
                if first_error is None:
                    first_error = e
                failed.append(redact(f"{profile}: {type(e).__name__}: {e}")[:200])
                log.warning("Referenz-Account %s fehlgeschlagen: %s", profile, e)
                if isinstance(e, (ClientIdError, RateLimitError)):
                    aborted = type(e).__name__
                    break

    return Discovery(
        tracks=tracks,
        reference_ids=reference_ids,
        total_sources=total_sources,
        succeeded=succeeded,
        failed=failed,
        aborted=aborted,
        first_error=first_error,
        exploration_used=exploration_used,
    )


def source_footer(d: Discovery) -> str | None:
    """None, wenn nichts fehlschlug. Sonst Klartext (kein HTML):
    Zeile 1: "⚠️ <len(failed)> von <total_sources> Quellen fehlgeschlagen: <failed[0]>"
    Zeile 2 (nur wenn aborted): "Restliche Quellen übersprungen (<aborted>)"."""
    if not d.failed:
        return None
    lines = [f"⚠️ {len(d.failed)} von {d.total_sources} Quellen fehlgeschlagen: {d.failed[0]}"]
    if d.aborted:
        lines.append(f"Restliche Quellen übersprungen ({d.aborted})")
    return "\n".join(lines)


def retry_downloads(sc: SoundCloudClient, cfg: Config) -> list[str]:
    """Arbeitet RetryQueue.due() ab. Pro Eintrag: t = sc.resolve_track(item.url), dann
    process([t], cfg, dry_run=False). Damit landen Erfolg und Fehlschlag über process() in der Queue.
    - resolve_track wirft -> record_failure mit dem Fehlertext
    - Track inzwischen in der Sammlung (t.duplicate_of) oder nicht mehr NATIVE -> record_success
      (nichts mehr zu tun, keine Digest-Zeile)
    Rückgabe: Digest-Zeilen (Klartext), leer wenn nichts zu melden:
      "🔄 <N> nachgeholt: <Artist> – <Title>, ..."               (Eintrag danach weg)
      "❌ <N> endgültig fehlgeschlagen (<max> Versuche): <Artist> – <Title>, ..."
                                                    (Status wechselte in diesem Aufruf auf "failed")
    Ein endgültig gescheiterter Track wird genau einmal gemeldet (due() liefert ihn danach nicht mehr).
    Wirft nicht wegen einzelner Einträge."""
    retry_cfg = cfg.raw.get("retry") or {}
    max_attempts = retry_cfg.get("max_attempts", 3)
    recovered: list[str] = []
    failed_final: list[str] = []

    with RetryQueue(cfg["state"]["db_path"], max_attempts=max_attempts) as q:
        items = q.due()
        for item in items:
            try:
                try:
                    t = sc.resolve_track(item.url)
                except Exception as e:
                    new_status = q.record_failure(item, f"{type(e).__name__}: {e}")
                    if new_status == "failed":
                        failed_final.append(f"{item.artist} – {item.title}")
                    continue

                process([t], cfg, dry_run=False)
                if t.duplicate_of or t.download_kind != DownloadKind.NATIVE:
                    q.record_success(item.sc_id)
                    continue

                status = q.status(item.sc_id)
                rejected = (
                    isinstance(t.quality_report, dict)
                    and t.quality_report.get("status") in ("fake_transcode", "clipped", "corrupt")
                )
                if status is None and not rejected:
                    recovered.append(f"{t.artist} – {t.title}")
                elif status == "failed":
                    failed_final.append(f"{t.artist} – {t.title}")
            except Exception as e:
                log.warning("Fehler beim Retry von %s: %s", item.url, e)
                try:
                    new_status = q.record_failure(item, f"{type(e).__name__}: {e}")
                    if new_status == "failed":
                        failed_final.append(f"{item.artist} – {item.title}")
                except Exception:
                    pass

    lines: list[str] = []
    if recovered:
        lines.append(f"🔄 {len(recovered)} nachgeholt: {', '.join(recovered)}")
    if failed_final:
        lines.append(f"❌ {len(failed_final)} endgültig fehlgeschlagen ({max_attempts} Versuche): {', '.join(failed_final)}")
    return lines


def record_exploration_stats(cfg: Config, used_tags: list[str], fresh: list[Track],
                             now: datetime | None = None) -> None:
    """Zählt je verwendetem Exploration-Tag eine Verwendung; Erfolg = mindestens ein neuer,
    ausgelieferter Track (fresh) mit diesem exploration_tag. Ohne Tags: keine DB-Zugriffe."""
    if not used_tags:
        return
    hits = {t.exploration_tag for t in fresh if t.exploration_tag}
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        for tag in used_tags:
            db.record_exploration_use(tag, tag in hits, now=now)


def is_sunday(now: datetime | None = None) -> bool:
    """True, wenn *now* (Standard: jetzt in Europe/Berlin) ein Sonntag ist."""
    if now is None:
        now = datetime.now(ZoneInfo("Europe/Berlin"))
    return now.weekday() == 6


def snapshot_tracks(cfg: Config, tracks: list[Track], *, dry_run: bool = False,
                    recorded_at: str | None = None) -> int:
    """Speichert Engagement-Snapshots für den gescorten Pool (höchstens einer je Track/Tag).

    Bewusst vor dem `is_seen`-Filter aufgerufen: sonst gäbe es pro Track nur am Tag der
    ersten Meldung einen Snapshot und nie ein Wachstum zu messen. `dry_run` schreibt
    nichts; jeder Fehler wird geloggt, aber nie weitergeworfen (Regel 7), Rückgabe dann 0.
    """
    if dry_run:
        return 0
    try:
        with TrackDB(cfg["state"]["track_db_path"]) as db:
            return db.record_track_snapshots_daily(tracks, recorded_at=recorded_at)
    except Exception:
        log.exception("Engagement-Snapshots fehlgeschlagen")
        return 0


def _discover(cfg: Config, dry_run: bool, no_telegram: bool) -> int:
    """Führt die Discovery aus und gibt die Zahl der Rohtreffer (vor Filtern) zurück."""
    t_start = time.monotonic()
    sc, s = SoundCloudClient(), cfg["search"]
    retry_lines: list[str] = []
    intake_lines: list[str] = []
    if not dry_run:
        retry_lines = retry_downloads(sc, cfg)
        intake_lines = run_intake(cfg)
    d = collect_sources(sc, s)
    if d.succeeded == 0 and d.first_error:
        raise d.first_error

    tracks = dedupe(d.tracks)
    for t in tracks:
        t.reference_hit = t.id in d.reference_ids
    raw_found = len(tracks)
    log.info("Discovery: %d einzigartige Tracks (davon %d von Referenz-Accounts)",
             raw_found, len(d.reference_ids))

    tracks = score_tracks(filter_bpm(filter_sets(tracks, cfg), cfg), cfg)
    log.info("Nach Filter/Scoring: %d Tracks", len(tracks))
    # Vor dem is_seen-Filter und außerhalb des State-Blocks: so bekommt auch bereits
    # gemeldeter Pool jeden Tag genau einen Snapshot (Grundlage für den Trend-Radar).
    if not dry_run:
        snapshot_tracks(cfg, tracks)
    with State(cfg["state"]["db_path"]) as state:
        tracks = [t for t in tracks if not state.is_seen(t.id)]
        fresh, dupes = process(tracks, cfg, dry_run=dry_run)
        if not dry_run:
            record_nachbearbeitung(cfg, fresh, no_telegram=no_telegram)
        log.info("Neu: %d (Duplikate in Sammlung: %d)", len(fresh), len(dupes))

        footer_parts = list(retry_lines) + list(intake_lines)
        sf = source_footer(d)
        if sf:
            footer_parts.append(sf)
        footer = "\n".join(footer_parts) if footer_parts else None

        # Bereits erfolgreich zugestellte Digest-Chunks sofort im State sichern, damit ein Abbruch
        # bei Nachricht 3/4 oder beim Export-Anhang keine doppelten Digest-Nachrichten erzeugt.
        by_id = {t.id: t for t in fresh}
        on_sent = (
            (lambda ids: record_outcomes(state, [by_id[i] for i in ids if i in by_id]))
            if not dry_run
            else None
        )
        deliver(f"sc-digger – {len(fresh)} neue Treffer", fresh, dupes, cfg,
                dry_run=dry_run, no_telegram=no_telegram, export_name="Täglicher Digest",
                footer=footer, on_sent=on_sent)
        if not dry_run:
            try:
                record_exploration_stats(cfg, d.exploration_used, fresh)
            except Exception:
                log.exception("Exploration-Statistik fehlgeschlagen")
            # Restliche (z. B. über max_items hinausgehende oder unnummerierte) Tracks sichern.
            record_outcomes(state, fresh)
    if not dry_run:
        write_rekordbox_xml_logged(cfg, no_telegram=no_telegram)
        run_rekordbox_import(cfg, no_telegram)
    # Sonntags-Digest hängt nur am täglichen Lauf, Standard aus. Ein Fehler hier darf
    # die Discovery nicht als gescheitert erscheinen lassen.
    if is_sunday() and cfg["digest"].get("sunday_summary", False):
        try:
            send_weekly_digest(cfg, dry_run=dry_run, no_telegram=no_telegram)
        except Exception:
            log.exception("Sonntags-Digest fehlgeschlagen")
    log.info(
        "Discovery abgeschlossen in %.1fs (roh=%d, neu=%d, dupes=%d, probleme=%d)",
        time.monotonic() - t_start,
        raw_found,
        len(fresh),
        len(dupes),
        sum(1 for t in fresh if t.problems),
    )
    return raw_found


# ------------------------------------------------------------------ Lauf-Sperre
# Nur lesende Modi brauchen keine Sperre; sie dürfen neben einem laufenden discover starten.
LOCK_FREE_MODES = frozenset({"stats", "next"})


def run_locked(cfg: Config, mode: str, fn: Callable[[], None], *, no_telegram: bool = False,
               sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic) -> bool:
    """Führt fn unter der Lauf-Sperre aus (Issue #455). True: fn lief. False: Sperre blieb belegt.

    Die Sperre liegt neben der State-DB (Verzeichnis von state.db_path); gewartet wird höchstens
    state.lock_wait_s Sekunden (Standard 1800) in 5-s-Schritten. Ein discover, der nicht laufen
    durfte, zählt im Health-Protokoll als gescheiterter Lauf, damit der Ausfall sichtbar wird
    (Regel 7). Für alle anderen Modi landet der übersprungene Lauf per record_job in runs
    (Issue #758): sonst zeigte die Statusseite weiter den alten Erfolg. Lässt sich die Sperre gar nicht anlegen (kein state.db_path, /data nicht
    beschreibbar, z. B. bei Tests mit der echten config.yaml), läuft fn mit Warnung ohne Sperre.
    """
    if mode in LOCK_FREE_MODES:
        fn()
        return True
    state_cfg = cfg.raw.get("state")
    db_path = state_cfg.get("db_path") if isinstance(state_cfg, dict) else None
    # Nur echte Pfade: Ein gemocktes Config-Objekt (tests/test_audit.py) lieferte sonst einen
    # Mock als Pfad, und die Sperre landete relativ im Arbeitsverzeichnis.
    if not isinstance(db_path, (str, os.PathLike)) or not str(db_path):
        log.warning("Lauf-Sperre nicht verfügbar (state.db_path fehlt), Lauf ohne Sperre")
        fn()
        return True
    lock_dir = Path(db_path).parent
    wait_s = float(state_cfg.get("lock_wait_s", 1800))
    try:
        with ExitStack() as stack:
            try:
                stack.enter_context(run_lock(lock_dir, mode, wait_s=wait_s, poll_s=5.0,
                                             sleep=sleep, clock=clock))
            except OSError as e:
                # Nur Fehler beim Anlegen der Sperre landen hier, nicht Fehler aus fn.
                log.warning("Lauf-Sperre nicht verfügbar (%s), Lauf ohne Sperre", type(e).__name__)
            fn()
    except RunLockBusy as e:
        log.error("Lauf übersprungen (%s): %s", mode, e)
        threshold = cfg.raw.get("health", {}).get("alert_after_bad_runs", 2)
        if mode == "discover":
            with Health(cfg["state"]["db_path"]) as health:
                health.record("discover", ok=False, found=0, error=str(e))
                _notify_health(cfg, health.evaluate("discover", threshold), no_telegram)
        else:
            text = record_job(cfg["state"]["db_path"], mode, ok=False, found=0, error=str(e),
                              threshold=threshold)
            _notify_health(cfg, text, no_telegram)
        return False
    return True


# ------------------------------------------------------------------ Modus: playlist
def run_playlist(cfg: Config, url: str, likes: bool, dry_run: bool, no_telegram: bool) -> int:
    """Playlist prüfen: KEIN Genre-/Score-Filter, nur Sammlungsabgleich + Download-Weg.

    Die Playlist wurde bewusst gewählt, deshalb wird nichts aussortiert.
    Kein State-Check: eine Playlist darf man beliebig oft prüfen.
    Rückgabe: len(fresh), die Zahl der Tracks, die in der Sammlung fehlen (für runs.found).
    """
    sc = SoundCloudClient()
    title, tracks = sc.likes_of_user(url) if likes else sc.playlist_tracks(url)
    log.info("%s: %d Tracks", title, len(tracks))
    tracks = dedupe(tracks)
    snapshot_tracks(cfg, tracks, dry_run=dry_run)
    fresh, dupes = process(tracks, cfg, dry_run=dry_run)
    deliver(f"Playlist „{title}“: {len(fresh)} fehlen, {len(dupes)} vorhanden",
            fresh, dupes, cfg, dry_run=dry_run, no_telegram=no_telegram, show_all=True,
            export_name=f"Playlist: {title}")
    return len(fresh)


# ------------------------------------------------------------------ Modus: check (Link, auch vom Bot)
def run_link(cfg: Config, url: str, *, dry_run: bool = False, no_telegram: bool = False,
             chat_id: str | None = None, sc: SoundCloudClient | None = None) -> tuple[str, int, int]:
    """On-Demand-Check eines beliebigen Links: Playlist -> alle Tracks, Track -> Station.

    Kein Perzentil-Filter (selbst gewählte Quelle: volle Liste), aber Score-Sortierung.
    Saubere Tracks werden als gesehen markiert, damit sie nicht nochmal im täglichen Digest
    landen; abgelehnte Downloads gehen wie im täglichen Lauf mit Grund in die Quarantäne
    (`record_outcomes`), damit `/rejected` sie zeigt und ein Falsch-Positiv nicht verloren ist.
    Gibt (Quellenbeschreibung, neu, vorhanden) zurück.

    Jeder echte Check (kein Probelauf) wird als Lauf "check" in runs protokolliert, damit er im
    Dashboard erscheint und wiederholte Fehlschläge den Health-Alarm auslösen (Issue #755).
    """
    db_path = cfg["state"]["db_path"]
    source = url  # Rückfallwert, falls der Link schon beim Auflösen scheitert
    try:
        sc = sc or SoundCloudClient()
        kind = sc.resolve_kind(url)
        if kind == "playlist":
            label, tracks = sc.playlist_tracks(url, limit=200)
            source = f"Playlist: {label}"
        elif kind == "track":
            label, tracks = sc.track_station(url, limit=50)
            source = f"Station zu: {label}"
        else:
            raise SoundCloudError("Das ist weder ein Track- noch ein Playlist-Link.")

        tracks = dedupe(tracks)
        for t in tracks:
            t.bpm = estimate_bpm(t)
        tracks = score_tracks(tracks, cfg, apply_filter=False)
        snapshot_tracks(cfg, tracks, dry_run=dry_run)
        fresh, dupes = process(tracks, cfg, dry_run=dry_run)
        deliver(f"{source}\n{len(fresh)} Tracks ({len(dupes)} schon in deiner Sammlung)",
                fresh, dupes, cfg, dry_run=dry_run, no_telegram=no_telegram, show_all=True,
                export_name=source, chat_id=chat_id)
        if not dry_run:
            with State(db_path) as state:
                record_outcomes(state, tracks)
    except Exception as exc:
        if not dry_run:
            text = record_link_check(db_path, source=source, fresh=0, dupes=0,
                                     error=f"{type(exc).__name__}: {exc}")
            _notify_health(cfg, text, no_telegram)
        raise
    if not dry_run:
        text = record_link_check(db_path, source=source, fresh=len(fresh), dupes=len(dupes))
        _notify_health(cfg, text, no_telegram)
    return source, len(fresh), len(dupes)


# ------------------------------------------------------------------ Modus: similar
def run_similar(cfg: Config, url: str, use_station: bool, apply_filter: bool,
                limit: int, dry_run: bool, no_telegram: bool) -> int:
    """Empfehlungen des SoundCloud-Algorithmus zu einem Track.

    Standard: ungefiltert (du willst sehen, was der Algorithmus vorschlägt).
    Mit --filter laufen die Treffer zusätzlich durch BPM-Fenster + Scoring.
    Rückgabe: len(fresh) (für runs.found).
    """
    sc = SoundCloudClient()
    seed = sc.resolve_track(url)
    log.info("Seed: %s – %s", seed.artist, seed.title)
    tracks = sc.station(seed.id, limit) if use_station else sc.related(seed.id, limit)
    tracks = [t for t in dedupe(tracks) if t.id != seed.id]

    if apply_filter:
        tracks = score_tracks(filter_bpm(tracks, cfg), cfg)
    else:
        tracks.sort(key=lambda t: t.like_ratio, reverse=True)

    snapshot_tracks(cfg, tracks, dry_run=dry_run)
    fresh, dupes = process(tracks, cfg, dry_run=dry_run)
    kind = "Track-Radio" if use_station else "Related"
    deliver(f"{kind} zu „{seed.artist} – {seed.title}“: {len(fresh)} neu",
            fresh, dupes, cfg, dry_run=dry_run, no_telegram=no_telegram,
            export_name=f"{kind}: {seed.artist} - {seed.title}")
    return len(fresh)


# ------------------------------------------------------------------ Modus: intake (CLI)
def run_intake_cli(cfg: Config, *, dry_run: bool, no_telegram: bool) -> int:
    """Eingangsordner verarbeiten wie der CLI-Modus intake und die Zahl der Meldezeilen liefern.

    Eigene Funktion, damit cli() den Lauf über run_logged in runs protokollieren kann
    (Issue #758). Meldet die Zeilen per Telegram (bei dry_run/no_telegram per print) und
    schreibt danach das Rekordbox-XML, wenn kein Probelauf. Rückgabe: len(lines); 0, wenn
    der Eingangsordner leer oder abgeschaltet ist.
    """
    lines = run_intake(cfg, dry_run=dry_run)
    if lines:
        text = "\n".join(lines)
        if dry_run or no_telegram:
            print(text)
        else:
            send_telegram(cfg, [text])
    if not dry_run:
        write_rekordbox_xml_logged(cfg, no_telegram=no_telegram)
    return len(lines)


# ------------------------------------------------------------------ Modus: stats
def run_stats(cfg: Config, *, days: int = 7, chart_path: str | None = None,
              send: bool = False, dry_run: bool = False, no_telegram: bool = False) -> None:
    """Wochenstatistik manuell: Text auf der Konsole, optional Diagramm und Telegram.

    Ohne --send wird nichts verschickt, nur formatiert ausgegeben. Mit --send läuft die
    Ausgabe über send_weekly_digest (bei --dry-run/--no-telegram nur Konsole). --chart
    speichert das Balkendiagramm als PNG; gibt es keine Daten oder kein matplotlib, kommt
    nur ein Hinweis statt der Datei.
    """
    if send:
        stats = send_weekly_digest(cfg, days=days, chart=bool(chart_path),
                                   dry_run=dry_run, no_telegram=no_telegram)
    else:
        stats = calculate_stats(cfg["state"]["track_db_path"], cfg["state"]["db_path"], days=days)
        print(format_stats(stats))
    if chart_path:
        png = render_stats_chart(stats)
        if png is None:
            print("Kein Diagramm: keine Daten oder matplotlib nicht verfügbar.")
        else:
            Path(chart_path).write_bytes(png)
            print(f"Diagramm gespeichert: {chart_path}")


def run_cleanup_inbox(
    cfg: Config,
    *,
    move: bool = False,
    inbox_path: str | Path | None = None,
    dry_run: bool = False,
    no_telegram: bool = True,
) -> int:
    """Führt das Inbox-Cleanup aus.
    inbox = Path(inbox_path) if inbox_path else Path(cfg["download"]["inbox_dir"])
    Ermittelt groups = audit_inbox_duplicates(inbox).
    Gibt format_duplicate_report(groups, inbox=inbox) via print aus.
    Falls move=True und nicht dry_run: verschiebt Dateien via move_duplicates(groups, inbox).
    Rückgabe: Anzahl gefundener überzähliger Dateien.
    """
    inbox = Path(inbox_path) if inbox_path else Path(cfg["download"]["inbox_dir"])
    groups = audit_inbox_duplicates(inbox)
    print(format_duplicate_report(groups, inbox=inbox))
    if move and not dry_run:
        move_duplicates(groups, inbox)
    return sum(len(g.duplicates) for g in groups)


def run_embed_backfill(
    cfg: Config,
    *,
    labeled_only: bool = True,
    limit: int | None = None,
    dry_run: bool = False,
) -> str:
    """Reiht Embedding-Jobs für vorhandene Tracks ohne Embedding nach, druckt und liefert die Zeile."""
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        s = backfill_embedding_jobs(db, labeled_only=labeled_only, limit=limit, dry_run=dry_run)
    if not dry_run:
        # Ein Weckruf für den ganzen Schwung; ohne offene Jobs bleibt die Workstation aus.
        request_wake_after_enqueue(cfg)
    verb = "würden eingereiht" if dry_run else "eingereiht"
    text = (f"Embedding-Backfill: {s.queued} {verb}, {s.already_queued} schon in der Queue, "
            f"{s.missing_file} ohne Datei ({s.candidates} Kandidaten)")
    print(text)
    return text


def run_energy_backfill(
    cfg: Config,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    force: bool = False,
) -> str:
    """Trägt die Energie-Stufe für Tracks nach (nur Track-DB, keine Tags); druckt und liefert die Zeile."""
    from .backfill import backfill_energy

    def fortschritt(erledigt: int, gesamt: int) -> None:
        print(f"Energie-Backfill: {erledigt}/{gesamt} …", flush=True)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        r = backfill_energy(db, dry_run=dry_run, limit=limit, force=force, progress=fortschritt)
    text = (f"Energie-Backfill: {r['seen']} Tracks betrachtet, {r['set']} gesetzt, "
            f"{r['would_set']} würden gesetzt, {r['skipped']} übersprungen (schon vorhanden), "
            f"{r['failed']} fehlgeschlagen")
    print(text)
    return text


def run_taste_cmd(cfg: Config, *, dry_run: bool = False, now: str | None = None) -> str:
    """Trainiert den Taste-Score und schreibt ihn in die Track-DB; druckt und liefert die Zeile."""
    if now is None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        result = run_taste(db, now=now, dry_run=dry_run)
    if result.trained:
        verb = "würden bewertet" if dry_run else "bewertet"
        text = (f"Taste-Score: Modell {result.embedding_model} aus {result.n_pos} gefällt / "
                f"{result.n_neg} gefällt nicht trainiert, {result.scored} Tracks {verb}")
    else:
        text = f"Taste-Score: nicht trainiert, {result.reason}"
    print(text)
    return text


def run_taste_eval_cmd(
    cfg: Config,
    *,
    test_ratio: float = 0.2,
    as_json: bool = False,
) -> str:
    """Öffnet die Track-DB, ruft `evaluate_taste` auf, druckt Text oder JSON und gibt den
    String zurück. Verändert weder DB noch gespeichertes Taste-Modell."""
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        report = evaluate_taste(db, test_ratio=test_ratio)
    out = (
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
        if as_json
        else format_taste_eval(report)
    )
    print(out)
    return out


def run_requeue_cmd(
    cfg: Config,
    *,
    timeout_minutes: int | None = None,
    failed: bool = False,
    max_attempts: int = 3,
    job_type: str | None = None,
    dry_run: bool = False,
) -> str:
    """Ohne failed=True bleibt das bestehende Verhalten (requeue_stale_jobs) exakt erhalten.
    Mit failed=True ruft die Funktion db.requeue_failed_jobs(...) auf.
    Wurden bei dry_run=False mindestens 1 Job zurückgesetzt, wird
    request_wake_after_enqueue(cfg) aufgerufen.
    Gibt eine deutschsprachige Statuszeile zurück und druckt sie aus.
    """
    if not failed:
        with TrackDB(cfg["state"]["track_db_path"]) as db:
            n = db.requeue_stale_jobs(timeout_minutes=timeout_minutes)
        if n > 0:
            text = f"Job-Warteschlange: {n} hängende Jobs zurückgesetzt"
        else:
            text = "Job-Warteschlange: keine hängenden Jobs"
        print(text)
        return text

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        n = db.requeue_failed_jobs(
            max_attempts=max_attempts,
            job_type=job_type,
            dry_run=dry_run,
        )
    if dry_run:
        if n > 0:
            text = f"Job-Warteschlange (Probelauf): {n} fehlgeschlagene Jobs würden neu eingereiht"
        else:
            text = "Job-Warteschlange (Probelauf): keine fehlgeschlagenen Jobs wiederholbar"
    else:
        if n > 0:
            request_wake_after_enqueue(cfg)
            text = f"Job-Warteschlange: {n} fehlgeschlagene Jobs neu eingereiht"
        else:
            text = "Job-Warteschlange: keine fehlgeschlagenen Jobs wiederholbar"
    print(text)
    return text


class ScoutQuellenFehler(RuntimeError):
    """Mindestens eine Scout-Quelle ist ausgefallen."""


class ScoutErgebnis(int):
    """Rückgabe von run_scout: verhält sich wie die bisherige Anzahl geschriebener Store-Items
    (int), trägt zusätzlich die Namen der Quellen, die scheiterten, in `fehler`.

    Ein int-Untertyp, weil Aufrufer (Web-Knopf, ersetzte run_scout in Tests) weiter mit der
    Zahl rechnen; den Ausfall wertet nur pruefe_scout_ergebnis beim CLI-Lauf aus.
    """
    fehler: list[str]

    def __new__(cls, geschrieben: int, fehler: Iterable[str] = ()) -> "ScoutErgebnis":
        obj = super().__new__(cls, geschrieben)
        obj.fehler = list(fehler)
        return obj


def pruefe_scout_ergebnis(ergebnis: int) -> int:
    """Gibt int(ergebnis) zurück; wirft ScoutQuellenFehler, wenn Quellen ausgefallen sind.

    run_scout selbst kehrt bei einem Quellenausfall normal zurück (der Rest wird geschrieben).
    Damit run_logged den Lauf trotzdem als Fehlschlag protokolliert und der Health-Alarm
    greift (Goldene Regel 7), prüft der Aufrufer das Ergebnis hier. Ein einfaches int hat
    kein Attribut `fehler` und gilt als sauber.
    """
    fehler = list(getattr(ergebnis, "fehler", None) or [])
    if fehler:
        raise ScoutQuellenFehler("Scout-Quellen fehlgeschlagen: " + ", ".join(fehler))
    return int(ergebnis)


def run_scout(cfg: Config, *, dry_run: bool = False) -> ScoutErgebnis:
    """Führt Bandcamp- und Beatport-Scout aus.

    Liest Tracks über fetch_bandcamp_feeds und fetch_beatport_charts, markiert
    Duplikate über Collection.mark_duplicates, schreibt Nicht-Duplikate in
    store_items (außer bei dry_run=True) und gibt die Anzahl der geschriebenen
    Store-Items zurück.

    Bei einem Fehler in einem Scout wird eine kurze Telegram-Meldung über
    output.telegram_call gesendet (nicht bei dry_run=True). Ein Fehler in einem
    Scout verhindert den anderen nicht.

    Nach dem Lauf (nur bei dry_run=False) wird ein Telegram-Block
    „🛒 Neu bei Bandcamp/Beatport" mit den in diesem Lauf neu in store_items
    geschriebenen Tracks gesendet (höchstens 5 Einträge).

    Args:
        cfg: Config mit scout- und download-Abschnitt
        dry_run: Wenn True, nur Anzeigen was geschrieben würde, keine DB-Änderung

    Returns:
        ScoutErgebnis: Anzahl der geschriebenen Store-Items (bei dry_run: 0), in `fehler`
        die Namen der ausgefallenen Quellen in Reihenfolge des Scheiterns (bei dry_run leer).
    """
    scout_cfg = cfg.raw.get("scout", {}) or {}
    feed_urls = list((scout_cfg.get("bandcamp", {}) or {}).get("feeds", []) or [])
    chart_urls = list((scout_cfg.get("beatport", {}) or {}).get("charts", []) or [])

    # Jeder Scout läuft getrennt: ein Fehler darf den anderen nicht verhindern.
    # Eine Fehlermeldung wird – außer bei dry_run – an Telegram gemeldet; ein
    # Sendefehler (TelegramError) bricht run_scout nicht ab, wird aber geloggt.
    tracks: list[Track] = []
    fehler: list[str] = []
    for name, fn, urls in (
        ("Bandcamp", fetch_bandcamp_feeds, feed_urls),
        ("Beatport", fetch_beatport_charts, chart_urls),
    ):
        try:
            tracks.extend(fn(urls))
        except Exception as exc:  # noqa: BLE001 – ein Scout darf den anderen nicht stoppen
            log.warning("%s-Scout fehlgeschlagen: %s", name, exc)
            fehler.append(name)
            if not dry_run:
                try:
                    send_scout_error(cfg, name, str(exc))
                except TelegramError as terr:
                    log.warning("Telegram-Meldung zum %s-Scout fehlgeschlagen: %s", name, terr)

    # Duplikat-Abgleich gegen die lokale Sammlung. Fehlt der Ordner, warnt Collection
    # und findet nichts. Duplikate werden nur gezählt/geloggt, nicht gespeichert.
    coll = open_collection(cfg)
    coll.mark_duplicates(tracks)
    duplicates = [t for t in tracks if t.duplicate_of]
    fresh = [t for t in tracks if not t.duplicate_of]
    for t in duplicates:
        log.info("Scout: Duplikat übersprungen: %s – %s (vorhanden als %s)",
                 t.artist, t.title, t.duplicate_of)

    if dry_run:
        for t in fresh:
            log.info("[dry-run] Store-Item: %s – %s (%s)", t.artist, t.title, t.purchase_url)
        log.info("Scout: %d Duplikate übersprungen, %d Store-Items (dry-run, nicht geschrieben)",
                 len(duplicates), len(fresh))
        # Der Probelauf meldet keine Ausfälle: er schreibt keinen Lauf und darf nicht scheitern.
        return ScoutErgebnis(0)

    written = 0
    new_items: list[dict[str, Any]] = []
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        # Vor dem Schreiben merken, welche sc_ids schon in store_items stehen, um
        # nur die in diesem Lauf neuen Einträge in den Digest-Block zu nehmen.
        existing_ids = {it["sc_id"] for it in db.get_store_items()}
        for t in fresh:
            db.upsert_store_item(
                sc_id=t.id,
                title=t.title,
                artist=t.artist,
                purchase_url=t.purchase_url or t.url,
                purchase_title=t.purchase_title,
            )
            written += 1
            if t.id not in existing_ids:
                new_items.append({
                    "sc_id": t.id,
                    "artist": t.artist,
                    "title": t.title,
                    "purchase_url": t.purchase_url or t.url,
                    "purchase_title": t.purchase_title,
                })
    log.info("Scout: %d Store-Items geschrieben, %d Duplikate übersprungen", written, len(duplicates))
    if new_items:
        try:
            send_scout_digest(cfg, new_items, max_items=5)
        except TelegramError as terr:
            log.warning("Telegram-Digest nach dem Scout fehlgeschlagen: %s", terr)
    return ScoutErgebnis(written, fehler)


def run_auto_cues(
    cfg: Config,
    *,
    xml_path: str | Path | None = None,
    audio_path: str | Path | None = None,
    mode: str | None = None,
    quantize_bars: int | None = None,
    min_confidence: float | None = None,
    no_backup: bool = False,
    dry_run: bool = False,
) -> Any:
    """Analysiert Audiodateien automatisch auf Cues und schreibt sie idempotent in eine Rekordbox-XML."""
    from .cue_analyzer import CueAnalyzerConfig
    from .rekordbox_xml import RekordboxXmlConfig, analyze_and_update_xml

    rb_cfg = cfg.raw.get("rekordbox") or {}
    dl_cfg = cfg.raw.get("download") or {}

    target_xml = xml_path or rb_cfg.get("xml_path")
    if not target_xml:
        raise ValueError("Kein Rekordbox-XML-Pfad angegeben (--xml oder rekordbox.xml_path)")

    target_audio = audio_path or dl_cfg.get("inbox_dir")
    if not target_audio:
        raise ValueError("Kein Audio-Pfad angegeben (--path oder download.inbox_dir)")

    base_an = CueAnalyzerConfig.from_config(cfg)
    an_cfg = CueAnalyzerConfig(
        bpm_min=base_an.bpm_min,
        bpm_max=base_an.bpm_max,
        quantize_bars=quantize_bars if quantize_bars is not None else base_an.quantize_bars,
        min_confidence=min_confidence if min_confidence is not None else base_an.min_confidence,
    )

    base_xml = RekordboxXmlConfig.from_config(cfg)
    xml_cfg = RekordboxXmlConfig(
        cue_mode=mode if mode is not None else base_xml.cue_mode,
        auto_prefix=base_xml.auto_prefix,
        backup_existing=False if no_backup else base_xml.backup_existing,
        colors=base_xml.colors,
        path_map=base_xml.path_map,
    )

    collection_dir = dl_cfg.get("collection_dir") or None
    report = analyze_and_update_xml(
        Path(target_xml),
        [Path(target_audio)],
        analyzer_config=an_cfg,
        xml_config=xml_cfg,
        dry_run=dry_run,
        collection_dir=collection_dir,
    )
    prefix = "[DRY-RUN] " if report.dry_run else ""
    print(
        f"{prefix}Auto-Cues -> {report.xml_path}: "
        f"{report.tracks_matched} Tracks gematcht, {len(report.tracks_unmatched)} nicht gefunden | "
        f"Auto-Cues: {report.auto_cues_written} geschrieben ({report.auto_cues_removed} ersetzt), "
        f"manuelle erhalten: {report.manual_cues_preserved}"
    )
    return report


def run_next_cmd(
    cfg: Config,
    *,
    track_id: int,
    mode: str = "keep_vibe",
    limit: int = 10,
    exclude_ids: Sequence[int] = (),
) -> str:
    """Lädt Seed und Kandidaten rein lesend aus der Track-DB, ruft `recommend_next_tracks`
    auf, druckt `format_next_tracks(...)` und gibt den Text zurück."""
    from .recommender import format_next_tracks, recommend_next_tracks
    from .web.database import load_next_track_candidates

    track_db_path = cfg["state"]["track_db_path"]
    loaded = load_next_track_candidates(track_db_path, track_id)
    if loaded is None:
        raise ValueError(f"Track #{track_id} nicht in der Track-DB gefunden: {track_db_path}")
    seed, candidates = loaded
    results = recommend_next_tracks(
        seed,
        candidates,
        mode=mode,
        limit=limit,
        exclude_ids=exclude_ids,
    )
    text = format_next_tracks(seed, results, mode=mode)
    print(text)
    return text


# ------------------------------------------------------------------ CLI
def cli() -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default="config.yaml")
    common.add_argument("--dry-run", action="store_true",
                        help="Nichts laden, nichts senden, State nicht schreiben")
    common.add_argument("--no-telegram", action="store_true",
                        help="Ergebnis in der Konsole ausgeben statt an Telegram")
    common.add_argument("-v", "--verbose", action="store_true")

    ap = argparse.ArgumentParser(description="sc-digger", parents=[common])
    sub = ap.add_subparsers(dest="mode")
    sub.add_parser("discover", parents=[common], help="Tag-/Künstler-Suche (Standard)")

    p = sub.add_parser("playlist", parents=[common], help="Playlist gegen Sammlung prüfen")
    p.add_argument("url")
    p.add_argument("--likes", action="store_true", help="URL ist ein Profil: dessen Likes prüfen")

    s = sub.add_parser("similar", parents=[common], help="Algorithmus-Empfehlungen zu einem Track")
    s.add_argument("url")
    s.add_argument("--radio", action="store_true", help="Track-Radio statt Related Tracks")
    s.add_argument("--filter", action="store_true", help="BPM-Fenster + Scoring anwenden")
    s.add_argument("--limit", type=int, default=50)

    c = sub.add_parser("check", parents=[common],
                       help="Beliebigen Link prüfen wie der Telegram-Bot (Playlist oder Track-Station)")
    c.add_argument("url")

    aud = sub.add_parser("audit", parents=[common],
                         help="Bestehende Sammlung auf Fakes/BPM/Key prüfen (read-only)")
    aud.add_argument("--path", help="Pfad zur Sammlung (Standard: aus config.yaml)")
    aud.add_argument("--report", help="Dateipfad für den HTML-Report (z.B. report.html)")
    aud.add_argument("--force", action="store_true",
                     help="Alle Dateien neu analysieren (inkrementellen Cache ignorieren)")
    aud.add_argument("--analyze-structure", action="store_true",
                     help="Kick/Drop/Breakdown rein lesend analysieren und breakdown_ratio speichern")
    aud.add_argument("--export-xml",
                     help="Archivierte Tracks der TrackDB als Rekordbox-XML in diese Datei exportieren")
    aud.add_argument("--check-adopted", action="store_true",
                     help="Inbox-Tracks per Fingerprint gegen die Sammlung abgleichen und als übernommen markieren")
    aud.add_argument("--write-tags", action="store_true",
                     help="Ermittelte Metadaten (BPM, Key, Artist, Title) als ID3/FLAC-Tags in die Dateien schreiben")

    sub.add_parser("rekordbox", parents=[common], help="Rekordbox-XML der Inbox neu schreiben")

    sub.add_parser("intake", parents=[common],
                   help="Manuell abgelegte Tracks prüfen, analysieren und einsortieren")

    st = sub.add_parser("stats", parents=[common],
                        help="Wochenstatistik auf der Konsole, optional Diagramm und Telegram")
    st.add_argument("--days", type=int, default=7, help="Zeitfenster in Tagen (Standard 7)")
    st.add_argument("--chart", help="Diagramm als PNG in diese Datei schreiben")
    st.add_argument("--send", action="store_true", help="Statistik zusätzlich per Telegram senden")

    sub.add_parser("scout", parents=[common],
                   help="Bandcamp-Feeds und Beatport-Charts in store_items schreiben")

    ci = sub.add_parser("cleanup-inbox", parents=[common],
                        help="Dubletten derselben SoundCloud-ID in der Inbox auflisten (optional verschieben)")
    ci.add_argument("--move", action="store_true",
                    help="Überzählige Dateien nach <inbox>/_rejected/duplicate/ verschieben")
    ci.add_argument("--inbox", help="Inbox-Pfad (Standard: aus config.yaml)")

    eb = sub.add_parser("embed-backfill", parents=[common],
                        help="Embedding-Jobs für vorhandene Tracks ohne Embedding einreihen (Standard: nur bewertete)")
    eb.add_argument("--all", action="store_true", help="Auch unbewertete Tracks einreihen (bewertete zuerst)")
    eb.add_argument("--limit", type=int, help="Höchstens N neue Jobs einreihen")

    en = sub.add_parser("energy-backfill", parents=[common],
                        help="Energie-Stufe (1..5) für Tracks ohne Wert nachtragen (nur Datenbank, keine Tags)")
    en.add_argument("--limit", type=int, help="Höchstens N Tracks bearbeiten")
    en.add_argument("--force", action="store_true",
                    help="Alle Tracks neu messen (auch mit vorhandener Energie), um fehlende Einzelwerte wie spectral_centroid_hz nachzuziehen")

    ts = sub.add_parser("taste", parents=[common],
                        help="Taste-Score trainieren und für Tracks mit Embedding speichern")
    ts.add_argument("--evaluate", action="store_true",
                    help="Modellgüte rein lesend per zeitlichem Split und Artist-Split prüfen")
    ts.add_argument("--test-ratio", type=float, default=0.2,
                    help="Anteil des Test-Splits bei --evaluate (0 < Wert < 1, Standard: 0.2)")
    ts.add_argument("--json", action="store_true",
                    help="Ergebnis von --evaluate als JSON ausgeben")

    sub.add_parser("kaufliste", parents=[common],
                   help="Kaufliste per Telegram senden (wöchentlicher Cron-Job)")

    rq = sub.add_parser("requeue", parents=[common],
                        help="Hängende oder fehlgeschlagene Jobs der Job-Warteschlange auf pending zurücksetzen")
    rq.add_argument("--timeout-minutes", type=int,
                    help="Zeitgrenze in Minuten für alle Job-Typen (Standard: je Job-Typ)")
    rq.add_argument("--failed", action="store_true",
                    help="Fehlgeschlagene Jobs (status='failed') mit attempts < max_attempts wieder einreihen")
    rq.add_argument("--max-attempts", type=int, default=3,
                    help="Maximale Anzahl automatischer Wiederholungen bei --failed (Standard: 3)")
    rq.add_argument("--job-type",
                    help="Nur Jobs dieses Typs berücksichtigen (z. B. cues, embedding)")

    ac = sub.add_parser("auto-cues", parents=[common],
                        help="Automatische Cue-Erkennung (148–170 BPM) + idempotenter Rekordbox-XML-Merge")
    ac.add_argument("--xml", help="Pfad zur bestehenden Rekordbox-XML (Standard: rekordbox.xml_path)")
    ac.add_argument("--path", help="Audiodatei oder Ordner (Standard: download.inbox_dir)")
    ac.add_argument("--mode", dest="cue_mode", choices=("memory", "hot", "both"),
                    help="Cue-Modus: memory, hot oder both (Standard: cues.xml_mode)")
    ac.add_argument("--quantize-bars", type=int, choices=(4, 8),
                    help="Quantisierungsraster in Takten: 4 oder 8 (Standard: cues.quantize_bars)")
    ac.add_argument("--min-confidence", type=float,
                    help="Mindest-Konfidenz für Build-up/Drop (0.0–1.0)")
    ac.add_argument("--no-backup", action="store_true",
                    help="Kein .bak-Backup vor dem atomaren Überschreiben anlegen")

    nx = sub.add_parser("next", parents=[common],
                        help="Passende Anschlusstracks in 4 DJ-Modi vorschlagen")
    nx.add_argument("track_id", type=int, help="Track-ID aus der Track-DB")
    # dest != "mode", weil subparsers(dest="mode") bereits den Subcommand-Namen trägt.
    nx.add_argument("--mode", dest="recommend_mode", default="keep_vibe",
                    choices=("keep_vibe", "push_harder", "take_breath", "surprise"),
                    help="DJ-Modus (Standard: keep_vibe)")
    nx.add_argument("--limit", type=int, default=10,
                    help="Maximale Anzahl Vorschläge (Standard: 10)")
    nx.add_argument("--exclude", nargs="*", action="extend", default=[],
                    help="Auszuschließende Track-IDs (einzeln oder kommasepariert)")

    a = ap.parse_args()
    install_redacting_logging(logging.DEBUG if a.verbose else logging.INFO)
    cfg = Config.load(a.config)
    def logged(mode: str, fn: Callable[[], object]) -> None:
        # Probelauf wie bisher ohne Protokoll; echte Läufe landen in runs (Issue #707)
        if a.dry_run:
            fn()
        else:
            run_logged(cfg, mode, fn, no_telegram=a.no_telegram)

    def dispatch() -> None:
        if a.mode == "playlist":
            logged("playlist", lambda: run_playlist(cfg, a.url, a.likes, a.dry_run, a.no_telegram))
        elif a.mode == "similar":
            logged("similar", lambda: run_similar(cfg, a.url, a.radio, a.filter, a.limit,
                                                  a.dry_run, a.no_telegram))
        elif a.mode == "check":
            run_link(cfg, a.url, dry_run=a.dry_run, no_telegram=a.no_telegram)
        elif a.mode == "audit":
            logged("audit", lambda: run_audit(
                cfg,
                path=a.path,
                report_path=a.report,
                force=a.force,
                dry_run=a.dry_run,
                no_telegram=a.no_telegram,
                export_xml_path=a.export_xml,
                check_adopted=a.check_adopted,
                analyze_structure=a.analyze_structure,
                write_tags=a.write_tags,
            ))
        elif a.mode == "rekordbox":
            write_rekordbox_xml_logged(cfg, no_telegram=a.no_telegram)
        elif a.mode == "intake":
            logged("intake", lambda: run_intake_cli(cfg, dry_run=a.dry_run,
                                                    no_telegram=a.no_telegram))
        elif a.mode == "stats":
            run_stats(cfg, days=a.days, chart_path=a.chart, send=a.send,
                      dry_run=a.dry_run, no_telegram=a.no_telegram)
        elif a.mode == "scout":
            logged("scout", lambda: pruefe_scout_ergebnis(run_scout(cfg, dry_run=a.dry_run)))
        elif a.mode == "cleanup-inbox":
            run_cleanup_inbox(cfg, move=a.move, inbox_path=a.inbox,
                              dry_run=a.dry_run, no_telegram=a.no_telegram)
        elif a.mode == "embed-backfill":
            run_embed_backfill(cfg, labeled_only=not a.all, limit=a.limit, dry_run=a.dry_run)
        elif a.mode == "energy-backfill":
            run_energy_backfill(cfg, dry_run=a.dry_run, limit=a.limit, force=a.force)
        elif a.mode == "taste":
            if a.evaluate:
                run_taste_eval_cmd(cfg, test_ratio=a.test_ratio, as_json=a.json)
            else:
                logged("taste", lambda: run_taste_cmd(cfg, dry_run=a.dry_run))
        elif a.mode == "kaufliste":
            from . import output as _output
            logged("kaufliste", lambda: _output.send_kaufliste(cfg, dry_run=a.dry_run))
        elif a.mode == "requeue":
            if a.failed:
                run_requeue_cmd(
                    cfg,
                    failed=True,
                    max_attempts=a.max_attempts,
                    job_type=a.job_type,
                    dry_run=a.dry_run,
                )
            else:
                run_requeue_cmd(cfg, timeout_minutes=a.timeout_minutes)
        elif a.mode == "auto-cues":
            run_auto_cues(
                cfg,
                xml_path=a.xml,
                audio_path=a.path,
                mode=a.cue_mode,
                quantize_bars=a.quantize_bars,
                min_confidence=a.min_confidence,
                no_backup=a.no_backup,
                dry_run=a.dry_run,
            )
        elif a.mode == "next":
            exclude_ids: list[int] = []
            for token in a.exclude:
                for part in str(token).split(","):
                    part = part.strip()
                    if part:
                        exclude_ids.append(int(part))
            run_next_cmd(
                cfg,
                track_id=a.track_id,
                mode=a.recommend_mode,
                limit=a.limit,
                exclude_ids=exclude_ids,
            )
        else:
            run_discover(cfg, a.dry_run, a.no_telegram)

    try:
        # Schreibende Modi laufen nie parallel (Issue #455); 75 = EX_TEMPFAIL, „später nochmal“.
        if not run_locked(cfg, a.mode or "discover", dispatch, no_telegram=a.no_telegram):
            sys.exit(75)
    except Exception:
        # Über logging statt Python-Standard-Traceback: nur so greift die Token-Bereinigung
        log.exception("Lauf fehlgeschlagen")
        sys.exit(1)


if __name__ == "__main__":
    cli()
