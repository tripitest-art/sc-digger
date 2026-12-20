"""Zentrale Track-Datenbank und asynchrone Job-Queue (Phase 2.1).

Verwaltet Metadaten aller Tracks (Sammlung, Inbox, Rejected) inklusive
Qualitätsurteil, Audio-Messwerten (BPM, Key, LUFS, True Peak), Audio-Fingerprints
sowie Hintergrundaufgaben (für spätere KI-Embeddings auf der Workstation).
Enthält ein versioniertes Migrationssystem zur sicheren Schema-Evolution.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import posixpath
import re
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence

from .fingerprint import decode_fingerprint
from .gpu_wake import request_wake_after_enqueue
from .tags import normalize_tag

log = logging.getLogger(__name__)

from . import db_migrations as _db_migrations
from .db_migrations import MIGRATIONS
from .db_models import (
    ACTIVITY_KEEP_DAYS,
    ACTIVITY_SOURCES,
    DEFAULT_PROFILE,
    FEEDBACK_VALUES,
    MATCH_OVERRIDE_TYPES,
    STALE_TIMEOUT_MINUTES,
    ActivityEntry,
    ArtistReputation,
    JobRecord,
    JobStatus,
    JobType,
    QualityStatus,
    TrackRecord,
    TrackStatus,
    _normalize_path,
    log_activity,
)


def check_migrations(
    migrations: Sequence[tuple[int, str, str]] | None = None,
) -> list[str]:
    """Delegiert an :func:`sc_digger.db_migrations.check_migrations`.

    Liest :data:`MIGRATIONS` aus diesem Modul, damit ``monkeypatch.setattr(db_mod, "MIGRATIONS", ...)``
    auch nach der Aufteilung wirkt.
    """
    return _db_migrations.check_migrations(
        MIGRATIONS if migrations is None else migrations
    )


def _apply_migrations(db: sqlite3.Connection) -> None:
    """Delegiert an :func:`sc_digger.db_migrations._apply_migrations` mit lokalem :data:`MIGRATIONS`."""
    _db_migrations._apply_migrations(db, MIGRATIONS)


# ================================================================= TrackDB

class TrackDB:
    """Verwaltet den persistenten Track-Index und Hintergrund-Jobs."""

    def __init__(self, db_path: str | Path, *, profile_id: str = DEFAULT_PROFILE) -> None:
        self.path = Path(db_path)
        # Issue #561/#565: bestimmt das Profil aller Upserts (Tracks, Explorations-Tags, Kauf-
        # und Gate-Einträge, Smartlists) und des Taste-Modells. Danach filtern list_tracks,
        # get_track_by_path, get_store_items, get_gate_items und die Smartlist-Methoden;
        # die übrigen Abfragen sehen weiterhin alle Profile.
        self.profile_id = profile_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Wartezeit wie State/RetryQueue/Health: Bot, Web, Cron und GPU-Worker teilen sich tracks.sqlite.
        self.db = sqlite3.connect(str(self.path), timeout=30.0)
        self.db.row_factory = sqlite3.Row
        # WAL-Modus für sicheren gleichzeitigen Lese-/Schreibzugriff (Achtung: nicht auf NFS!)
        self.db.execute("PRAGMA journal_mode=WAL;")
        self.db.execute("PRAGMA busy_timeout=30000;")
        self.db.execute("PRAGMA foreign_keys=ON;")
        _apply_migrations(self.db)

    def __enter__(self) -> TrackDB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------ Track-Operationen

    def upsert_track(self, record: TrackRecord) -> TrackRecord:
        """Speichert oder aktualisiert einen Track-Eintrag anhand des Pfads.

        Überschreibt bestehende Felder nur, wenn sie im Record explizit gesetzt sind
        (kein Überschreiben mit None). Feedback wird ausschließlich über set_feedback geändert.
        """
        # Nur nicht-leere Felder aktualisieren, Feedback nie überschreiben
        data = {
            k: v for k, v in record.to_db_dict().items()
            if v is not None and k not in ("id", "created_at", "updated_at", "feedback")
        }
        data["path"] = _normalize_path(data["path"])
        # Issue #565: eine neue Zeile gehört zum Profil dieser Instanz. Beim Aktualisieren
        # bleibt das Profil der Zeile stehen (der Pfad ist über alle Profile eindeutig),
        # sonst zöge ein Upsert aus einem anderen Profil den Track still um.
        data["profile_id"] = self.profile_id

        fields = list(data.keys())
        placeholders = ", ".join(f":{f}" for f in fields)
        set_clause = ", ".join(
            f"{f} = excluded.{f}" for f in fields if f not in ("path", "profile_id")
        )

        query = f"""
            INSERT INTO tracks ({", ".join(fields)})
            VALUES ({placeholders})
            ON CONFLICT(path) DO UPDATE SET
                {set_clause},
                updated_at = CURRENT_TIMESTAMP
            RETURNING *;
        """
        cur = self.db.execute(query, data)
        row = cur.fetchone()
        self.db.commit()
        return TrackRecord.from_row(row)

    def fill_sc_ids_from_paths(self, *, dry_run: bool = False) -> int:
        """Trägt tracks.sc_id aus dem Dateinamen-Präfix "[<Ziffern>]" nach.

        Betrachtet nur Zeilen des eigenen Profils mit sc_id IS NULL. Zählt nur der
        Dateiname (Path(path).name, Muster r"^\\[(\\d+)\\]"), keine Ordnernamen. Eine
        vorhandene sc_id wird nie überschrieben. dry_run=True schreibt nichts und liefert die
        Zahl, die nachgetragen würde. Rückgabe: Anzahl nachgetragener (bzw. nachzutragender)
        Zeilen. Setzt updated_at der geänderten Zeilen. Schreibt nur in die DB, nie in Dateien.
        """
        # Issue #749: Vor dem Fix speicherte finish_file keine sc_id. Bewertungen in
        # sc_feedback hängen aber an der SoundCloud-ID, ohne sie erreichten 👍/👎 weder
        # Embedding-Backfill noch Taste-Training. Der Download legt die ID als "[<id>]"
        # vorne in den Dateinamen; nur dort, nicht in Ordnernamen, ist sie verlässlich.
        rows = self.db.execute(
            "SELECT id, path FROM tracks WHERE sc_id IS NULL AND profile_id = ?",
            (self.profile_id,),
        ).fetchall()
        updates: list[tuple[int, int]] = []
        for row in rows:
            m = re.match(r"^\[(\d+)\]", Path(row["path"] or "").name)
            if m:
                updates.append((int(m.group(1)), row["id"]))
        if updates and not dry_run:
            # "sc_id IS NULL" auch im UPDATE, damit eine inzwischen gesetzte ID nie
            # überschrieben wird.
            self.db.executemany(
                "UPDATE tracks SET sc_id = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND sc_id IS NULL",
                updates,
            )
            self.db.commit()
        return len(updates)

    def get_track_by_path(self, path: str | Path) -> TrackRecord | None:
        """Sucht einen Track des eigenen Profils anhand seines normalisierten Dateipfads."""
        p_str = _normalize_path(path)
        row = self.db.execute(
            "SELECT * FROM tracks WHERE path = ? AND profile_id = ?", (p_str, self.profile_id)
        ).fetchone()
        return TrackRecord.from_row(row) if row else None

    def get_track_by_id(self, track_id: int) -> TrackRecord | None:
        row = self.db.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
        return TrackRecord.from_row(row) if row else None

    def get_track_by_filename(self, filename: str) -> TrackRecord | None:
        """Findet einen Track anhand seines Dateinamens (Pfad-Endung).

        Nützlich, wenn die Rekordbox-XML einen anderen Ordner nennt als die eigene DB
        (z. B. nach dem Sortieren): der reine Dateiname bleibt stabil. LIKE-Sonderzeichen
        im Namen werden escaped, damit ein wörtlicher "_" nicht wie ein Platzhalter wirkt.
        Bei mehreren Treffern gewinnt die kleinste id. Wirft nie (DB-Fehler -> None).
        """
        try:
            escaped = (
                str(filename).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            row = self.db.execute(
                "SELECT * FROM tracks WHERE path LIKE ? ESCAPE '\\' ORDER BY id ASC LIMIT 1",
                (f"%/{escaped}",),
            ).fetchone()
            return TrackRecord.from_row(row) if row else None
        except Exception as e:
            log.warning("Track-Suche nach Dateiname fehlgeschlagen für %r: %s", filename, e)
            return None

    def get_track_by_source_url(self, source_url: str) -> TrackRecord | None:
        """Liefert den TrackRecord mit exakt übereinstimmender source_url oder None.

        Bei leerem String, keinem Treffer oder geschlossener DB -> None. Wirft nie.
        """
        if not source_url:
            return None
        try:
            row = self.db.execute(
                "SELECT * FROM tracks WHERE source_url = ? ORDER BY id ASC LIMIT 1",
                (source_url,),
            ).fetchone()
            return TrackRecord.from_row(row) if row else None
        except Exception as e:
            log.warning("Track-Suche nach source_url fehlgeschlagen für %r: %s", source_url, e)
            return None

    def update_rekordbox_metadata(
        self,
        track_id: int,
        rb_rating: int | None = None,
        rb_play_count: int | None = None,
        rb_bpm: float | None = None,
        rb_key: str | None = None,
        rb_cues: str | None = None,
        auto_like: bool = True,
    ) -> bool:
        """Aktualisiert Rekordbox-Metadaten für einen Track.

        Falls auto_like=True und ((rb_rating is not None and rb_rating >= 4) oder
        (rb_play_count is not None and rb_play_count >= 2)):
        falls feedback IS NULL ist, wird feedback auf 'like' gesetzt.
        Bestehendes feedback ('like', 'dislike', 'later') wird nie überschrieben.
        Aktualisiert updated_at = CURRENT_TIMESTAMP.
        Gibt True zurück, wenn der Track existiert und aktualisiert wurde, sonst False.
        """
        row = self.db.execute(
            "SELECT feedback FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        if row is None:
            return False

        set_parts = [
            "rb_rating = ?",
            "rb_play_count = ?",
            "rb_bpm = ?",
            "rb_key = ?",
            "rb_cues = ?",
            "updated_at = CURRENT_TIMESTAMP",
        ]
        params: list[Any] = [rb_rating, rb_play_count, rb_bpm, rb_key, rb_cues]

        # Auto-Like ist ein Positivsignal und darf nur ein noch leeres Feedback füllen.
        if auto_like and row["feedback"] is None and (
            (rb_rating is not None and rb_rating >= 4)
            or (rb_play_count is not None and rb_play_count >= 2)
        ):
            set_parts.append("feedback = 'like'")

        self.db.execute(
            f"UPDATE tracks SET {', '.join(set_parts)} WHERE id = ?",
            (*params, track_id),
        )
        self.db.commit()
        return True

    def set_energy(self, track_id: int, energy: int) -> bool:
        """Setzt die Energie-Stufe (1..5) für einen Track.

        Gibt True zurück, wenn der Track existiert und aktualisiert wurde, sonst False.
        """
        cur = self.db.execute(
            "UPDATE tracks SET energy = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (energy, track_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def set_spectral_centroid(self, track_id: int, hz: float) -> bool:
        """Setzt die Helligkeit (spektraler Schwerpunkt in Hz) für einen Track.

        Gibt True zurück, wenn der Track existiert und aktualisiert wurde, sonst False.
        """
        cur = self.db.execute(
            "UPDATE tracks SET spectral_centroid_hz = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (float(hz), track_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def tracks_without_energy(self, limit: int | None = None) -> list[TrackRecord]:
        """Tracks ohne Energie-Stufe (`energy IS NULL`), nach id sortiert (Backfill, Issue #537)."""
        sql = "SELECT * FROM tracks WHERE energy IS NULL ORDER BY id"
        params: tuple = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (max(0, int(limit)),)
        return [TrackRecord.from_row(r) for r in self.db.execute(sql, params).fetchall()]

    def tracks_with_legacy_bpm(self, limit: int | None = None) -> list[TrackRecord]:
        """Tracks mit Audio-BPM ohne Konfidenz, nach id sortiert (Issue #703).

        Das sind die Werte der alten librosa-Analyse vor #287 (Raster 161,5/152,0);
        neue Messungen speichern immer eine Konfidenz."""
        sql = ("SELECT * FROM tracks WHERE bpm IS NOT NULL AND bpm_source = 'audio' "
               "AND bpm_confidence IS NULL ORDER BY id")
        params: tuple = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (max(0, int(limit)),)
        return [TrackRecord.from_row(r) for r in self.db.execute(sql, params).fetchall()]

    def set_bpm(self, track_id: int, bpm: float, confidence: float) -> bool:
        """Setzt bpm, bpm_confidence und bpm_source = 'audio'. True, wenn die Zeile existiert."""
        cur = self.db.execute(
            "UPDATE tracks SET bpm = ?, bpm_confidence = ?, bpm_source = 'audio', "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (float(bpm), float(confidence), track_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def tracks_without_artist(self, limit: int | None = None) -> list[TrackRecord]:
        """Tracks ohne Artist (`artist IS NULL` oder leer), nach id sortiert (Namens-Backfill, Issue #702)."""
        sql = "SELECT * FROM tracks WHERE artist IS NULL OR TRIM(artist) = '' ORDER BY id"
        params: tuple = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (max(0, int(limit)),)
        return [TrackRecord.from_row(r) for r in self.db.execute(sql, params).fetchall()]

    def set_names(self, track_id: int, artist: str | None, title: str | None) -> bool:
        """Setzt artist/title nur, wenn das Feld leer ist und der neue Wert nicht None;
        Vorhandenes wird nie überschrieben. True, wenn die Zeile existiert."""
        cur = self.db.execute(
            "UPDATE tracks SET "
            "artist = CASE WHEN ?1 IS NOT NULL AND (artist IS NULL OR TRIM(artist) = '') THEN ?1 ELSE artist END, "
            "title = CASE WHEN ?2 IS NOT NULL AND (title IS NULL OR TRIM(title) = '') THEN ?2 ELSE title END "
            "WHERE id = ?3",
            (artist, title, track_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def tracks_without_centroid(self, limit: int | None = None) -> list[TrackRecord]:
        """Tracks ohne Centroid (`spectral_centroid_hz IS NULL`), nach id sortiert (Backfill, Issue #552)."""
        sql = "SELECT * FROM tracks WHERE spectral_centroid_hz IS NULL ORDER BY id"
        params: tuple = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (max(0, int(limit)),)
        return [TrackRecord.from_row(r) for r in self.db.execute(sql, params).fetchall()]

    def count_tracks_with_energy(self) -> int:
        """Anzahl der Tracks, die schon eine Energie-Stufe haben."""
        return self.db.execute("SELECT COUNT(*) FROM tracks WHERE energy IS NOT NULL").fetchone()[0]

    def search_tracks(self, query: str, limit: int = 6) -> list[TrackRecord]:
        """Sucht Tracks zu einem Suchtext. Der Suchtext wird an Leerzeichen in
        Wörter geteilt; ein Track trifft zu, wenn JEDES Wort (ohne
        Groß-/kleinschreibung) in artist ODER title vorkommt – so findet
        "svetec raw" den Track "Svetec – Raw". Die LIKE-Wildcards % und _ werden
        pro Wort mit ESCAPE escaped, damit ein wörtlicher Suchtext ("100%")
        nicht alles matcht; die Abfrage ist parametrisiert.
        Hinweis: SQLite-LIKE ist nur für ASCII groß-/kleinschreibungsunabhängig
        (Umlaute: bewusst nicht Teil dieser Aufgabe).
        Reihenfolge deterministisch: artist, title, id. Maximal limit Treffer.
        Wirft nie (DB-Fehler -> leere Liste mit Log-Warnung)."""
        try:
            words = [w for w in str(query).split() if w]
            if not words:
                return []
            conds: list[str] = []
            params: list[Any] = []
            for word in words:
                escaped = (
                    word.replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                )
                conds.append("(artist LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\')")
                params.extend((f"%{escaped}%", f"%{escaped}%"))
            where = " AND ".join(conds)
            params.append(int(limit))
            rows = self.db.execute(
                f"SELECT * FROM tracks WHERE {where} "
                "ORDER BY artist ASC, title ASC, id ASC LIMIT ?",
                params,
            ).fetchall()
            return [TrackRecord.from_row(r) for r in rows]
        except Exception as e:
            log.warning("Track-Suche fehlgeschlagen für %r: %s", query, e)
            return []

    def needs_audit(self, path: str | Path, mtime: float, size: int) -> bool:
        """Gibt True zurück, wenn die Datei noch nicht erfasst ist oder sich geändert hat.

        Ermöglicht schnelles, inkrementelles Auditieren großer Sammlungen,
        ohne unveränderte Audio-Dateien erneut per Spektrumanalyse zu dekodieren.
        """
        p_str = _normalize_path(path)
        row = self.db.execute(
            "SELECT mtime, size FROM tracks WHERE path = ?", (p_str,)
        ).fetchone()
        if row is None:
            return True
        # Toleranz von 10ms für mtime wegen möglicher Rundungen im Dateisystem
        return abs(row["mtime"] - mtime) > 0.01 or row["size"] != size

    def find_by_fingerprint(self, fingerprint: str) -> list[TrackRecord]:
        """Findet Tracks mit identischem Audio-Fingerprint (Duplikaterkennung)."""
        rows = self.db.execute(
            "SELECT * FROM tracks WHERE fingerprint = ? ORDER BY id ASC",
            (fingerprint,),
        ).fetchall()
        return [TrackRecord.from_row(r) for r in rows]

    def set_fingerprint(self, track_id: int, fingerprint: str, duration: float) -> bool:
        """Setzt nur fingerprint, fingerprint_duration (und updated_at). mtime/size bleiben unverändert,
        damit der Audit-Cache gültig bleibt. True, wenn die ID existiert, sonst False.
        """
        cur = self.db.execute(
            """
            UPDATE tracks
            SET fingerprint = ?,
                fingerprint_duration = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (fingerprint, duration, track_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def tracks_missing_fingerprint(self) -> list[TrackRecord]:
        """Tracks mit fingerprint IS NULL, sortiert nach id."""
        rows = self.db.execute(
            "SELECT * FROM tracks WHERE fingerprint IS NULL ORDER BY id ASC"
        ).fetchall()
        return [TrackRecord.from_row(r) for r in rows]

    def fingerprint_candidates(self, duration: float, tolerance_s: float) -> list[TrackRecord]:
        """Tracks mit Fingerprint (nicht NULL, nicht leer) und
        duration - tolerance_s <= fingerprint_duration <= duration + tolerance_s (Grenzen eingeschlossen),
        sortiert nach id. Filter in SQL, nicht in Python (später gegen die ganze Sammlung).
        """
        min_dur = duration - tolerance_s
        max_dur = duration + tolerance_s
        rows = self.db.execute(
            """
            SELECT * FROM tracks
            WHERE fingerprint IS NOT NULL
              AND fingerprint != ''
              AND fingerprint_duration IS NOT NULL
              AND fingerprint_duration >= ?
              AND fingerprint_duration <= ?
            ORDER BY id ASC
            """,
            (min_dur, max_dur),
        ).fetchall()
        return [TrackRecord.from_row(r) for r in rows]

    def tracks_with_fingerprint(self) -> list[TrackRecord]:
        """Tracks mit Fingerprint (nicht NULL, nicht leer) und fingerprint_duration,
        sortiert nach fingerprint_duration, dann id.
        """
        rows = self.db.execute(
            """
            SELECT * FROM tracks
            WHERE fingerprint IS NOT NULL
              AND fingerprint != ''
              AND fingerprint_duration IS NOT NULL
            ORDER BY fingerprint_duration ASC, id ASC
            """
        ).fetchall()
        return [TrackRecord.from_row(r) for r in rows]

    def fingerprinted_tracks(self) -> list[tuple[TrackRecord, list[int]]]:
        """Alle Tracks mit Fingerprint als (TrackRecord, Rohwerte), sortiert nach path, id.

        Read-only: entschlüsselt den gespeicherten Fingerprint (base64) einmal für die
        Ähnlichkeitssuche. Tracks ohne Fingerprint bleiben draußen; leere DB -> [].
        """
        rows = self.db.execute(
            """
            SELECT * FROM tracks
            WHERE fingerprint IS NOT NULL
              AND fingerprint != ''
            ORDER BY path ASC, id ASC
            """
        ).fetchall()
        return [(TrackRecord.from_row(r), decode_fingerprint(r["fingerprint"])) for r in rows]

    def set_feedback(self, track_id_or_path: int | str | Path, feedback: str) -> bool:
        """Speichert DJ-Feedback (z.B. 'like', 'dislike', 'later') für einen Track."""
        if isinstance(track_id_or_path, int):
            cur = self.db.execute(
                "UPDATE tracks SET feedback = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (feedback, track_id_or_path),
            )
        else:
            p_str = _normalize_path(track_id_or_path)
            cur = self.db.execute(
                "UPDATE tracks SET feedback = ?, updated_at = CURRENT_TIMESTAMP WHERE path = ?",
                (feedback, p_str),
            )
        self.db.commit()
        return cur.rowcount > 0

    def mark_adopted(
        self,
        track_id: int,
        adopted_at: str,
        *,
        archive_track_id: int | None = None,
        feedback: str = "like",
    ) -> bool:
        """Markiert den Track mit ID track_id als übernommen (adopted_at = adopted_at).
        Ein bestehendes feedback='dislike' wird NIEMALS überschrieben.
        Falls feedback != 'dislike', wird feedback auf den übergebenen Wert (Standard 'like') gesetzt.
        Aktualisiert updated_at = CURRENT_TIMESTAMP.
        Ist archive_track_id gesetzt, wandert die SoundCloud-ID (Präfix [<id>] im Dateinamen,
        sonst sc_id von track_id) samt source_url auf die Archivzeile; eine dort bereits
        gesetzte source_url bleibt stehen. Eine unbekannte track_id ändert auch die
        Archivzeile nicht.
        Gibt True zurück, wenn der Track existiert und aktualisiert wurde, sonst False.
        """
        # feedback nur setzen, wenn der Track nicht bereits ein 'dislike' trägt:
        # Übernahme ist ein Positivsignal, darf ein explizites 👎 aber nie überstimmen.
        cur = self.db.execute(
            """
            UPDATE tracks
            SET adopted_at = ?,
                feedback = CASE
                    WHEN feedback = 'dislike' THEN feedback
                    ELSE ?
                END,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (adopted_at, feedback, track_id),
        )
        changed = cur.rowcount > 0
        self.db.commit()
        if not changed:
            return False

        if archive_track_id is not None:
            row = self.db.execute(
                "SELECT path, sc_id, source_url FROM tracks WHERE id = ?", (track_id,)
            ).fetchone()
            if row is not None:
                # Das Präfix im Dateinamen ist die frischere Angabe; erst danach zählt
                # eine bereits gespeicherte sc_id des Records.
                m = re.match(r"^\[(\d+)\]", Path(row["path"] or "").name)
                sc_id = int(m.group(1)) if m else row["sc_id"]
                set_parts: list[str] = []
                params: list[Any] = []
                if sc_id is not None:
                    set_parts.append("sc_id = ?")
                    params.append(int(sc_id))
                if row["source_url"]:
                    # Nur eine leere URL füllen: die Sammlungszeile bleibt die Wahrheit.
                    set_parts.append("source_url = COALESCE(NULLIF(source_url, ''), ?)")
                    params.append(str(row["source_url"]))
                if set_parts:
                    set_parts.append("updated_at = CURRENT_TIMESTAMP")
                    params.append(archive_track_id)
                    self.db.execute(
                        f"UPDATE tracks SET {', '.join(set_parts)} WHERE id = ?",
                        params,
                    )
                    self.db.commit()
        return True

    def set_sc_feedback(self, sc_id: int, value: str, url: str | None = None) -> None:
        """Upsert je SoundCloud-ID, letzte Wahl gewinnt, updated_at = jetzt.
        url=None überschreibt eine vorhandene url nicht. value nicht in FEEDBACK_VALUES -> ValueError."""
        if value not in FEEDBACK_VALUES:
            raise ValueError(f"Ungültiger Feedback-Wert: {value!r}. Erlaubt: {FEEDBACK_VALUES}")
        self.db.execute(
            """
            INSERT INTO sc_feedback (sc_id, url, value, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(sc_id) DO UPDATE SET
                value = excluded.value,
                url = COALESCE(excluded.url, sc_feedback.url),
                updated_at = CURRENT_TIMESTAMP
            """,
            (sc_id, url, value),
        )
        self.db.commit()

    def get_sc_feedback(self, sc_id: int) -> str | None:
        row = self.db.execute("SELECT value FROM sc_feedback WHERE sc_id = ?", (sc_id,)).fetchone()
        return row["value"] if row else None

    def set_match_override(self, sc_id: int, override_type: str, note: str = "") -> None:
        """Speichert eine Handkorrektur des Matchers je SoundCloud-ID, letzte Wahl gewinnt.

        ``already_in_collection`` markiert einen Falsch-Negativ als vorhanden,
        ``not_duplicate`` gibt einen Falsch-Positiv wieder frei. Unbekannter Typ ->
        ``ValueError``, dann wird nichts gespeichert.
        """
        if override_type not in MATCH_OVERRIDE_TYPES:
            raise ValueError(
                f"Ungültiger Override-Typ: {override_type!r}. Erlaubt: {MATCH_OVERRIDE_TYPES}"
            )
        self.db.execute(
            """
            INSERT INTO match_overrides (sc_id, override_type, note, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(sc_id) DO UPDATE SET
                override_type = excluded.override_type,
                note = excluded.note,
                updated_at = CURRENT_TIMESTAMP
            """,
            (int(sc_id), override_type, note or None),
        )
        self.db.commit()

    def get_match_override(self, sc_id: int) -> str | None:
        row = self.db.execute(
            "SELECT override_type FROM match_overrides WHERE sc_id = ?", (int(sc_id),)
        ).fetchone()
        return str(row["override_type"]) if row else None

    def list_match_overrides(self) -> dict[int, str]:
        """Alle Korrekturen als ``{sc_id: override_type}`` (leer, wenn keine gesetzt sind)."""
        rows = self.db.execute("SELECT sc_id, override_type FROM match_overrides").fetchall()
        return {int(r["sc_id"]): str(r["override_type"]) for r in rows if r["sc_id"] is not None}

    def list_activity(self, limit: int = 50, offset: int = 0) -> list[ActivityEntry]:
        """Jüngste Verlaufseinträge zuerst (at DESC, dann id DESC).

        limit wird auf 1..500 begrenzt (wie bisher), offset auf >= 0.
        """
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        rows = self.db.execute(
            "SELECT id, at, source, action, sc_id, detail FROM activity_log "
            "ORDER BY at DESC, id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return [ActivityEntry(int(r["id"]), str(r["at"]), str(r["source"]), str(r["action"]),
                              None if r["sc_id"] is None else int(r["sc_id"]), r["detail"])
                for r in rows]

    def remove_match_override(self, sc_id: int) -> bool:
        """Löscht die Korrektur zu ``sc_id``; ``True``, wenn ein Eintrag vorhanden war."""
        cur = self.db.execute("DELETE FROM match_overrides WHERE sc_id = ?", (int(sc_id),))
        self.db.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------ Freie Tags (Issue #563)

    def add_track_tag(self, track_id: int, tag: str) -> str:
        """Fügt den normalisierten Tag hinzu; idempotent, gibt den normalisierten Tag zurück.

        ``ValueError`` bei ungültigem Tag, ``sqlite3.IntegrityError`` bei unbekanntem Track.
        """
        norm = normalize_tag(tag)
        try:
            # Nur der Primärschlüssel-Konflikt wird geschluckt (Tag schon vorhanden); eine
            # Fremdschlüsselverletzung bleibt ein Fehler.
            self.db.execute(
                "INSERT INTO track_tags (track_id, tag) VALUES (?, ?) "
                "ON CONFLICT(track_id, tag) DO NOTHING",
                (int(track_id), norm),
            )
        except sqlite3.Error:
            self.db.rollback()
            raise
        self.db.commit()
        return norm

    def remove_track_tag(self, track_id: int, tag: str) -> bool:
        """True, wenn ein Tag entfernt wurde."""
        cur = self.db.execute(
            "DELETE FROM track_tags WHERE track_id = ? AND tag = ?",
            (int(track_id), normalize_tag(tag)),
        )
        self.db.commit()
        return cur.rowcount > 0

    def get_track_tags(self, track_id: int) -> list[str]:
        """Tags des Tracks, alphabetisch."""
        rows = self.db.execute(
            "SELECT tag FROM track_tags WHERE track_id = ? ORDER BY tag", (int(track_id),)
        ).fetchall()
        return [str(r["tag"]) for r in rows]

    def list_tags(self) -> list[tuple[str, int]]:
        """(tag, Anzahl Tracks), absteigend nach Anzahl, bei Gleichstand alphabetisch."""
        rows = self.db.execute(
            "SELECT tag, COUNT(*) AS n FROM track_tags GROUP BY tag ORDER BY n DESC, tag ASC"
        ).fetchall()
        return [(str(r["tag"]), int(r["n"])) for r in rows]

    def list_track_ids_by_tag(self, tag: str) -> list[int]:
        """Track-IDs mit diesem Tag, aufsteigend."""
        rows = self.db.execute(
            "SELECT track_id FROM track_tags WHERE tag = ? ORDER BY track_id",
            (normalize_tag(tag),),
        ).fetchall()
        return [int(r["track_id"]) for r in rows]

    # ------------------------------------------------------------ Smartlists (Issue #564)

    def save_smartlist(self, name: str, rules: Mapping[str, Any]) -> None:
        """Speichert die Regeln unter ``name`` im eigenen Profil; ein vorhandener Eintrag
        dieses Profils wird ersetzt.

        Abgelegt wird das geprüfte, normalisierte Regelwerk (nur gesetzte Schlüssel, Tags
        normalisiert), damit ``get_smartlist`` nie etwas liefert, das ``parse_rules`` ablehnt.
        ``RuleError`` bei ungültigen Regeln, ``ValueError`` bei leerem Namen.
        """
        # Lokal importiert: smartlists importiert TrackDB aus diesem Modul.
        from .smartlists import parse_rules

        if not isinstance(name, str) or not name.strip():
            raise ValueError("Smartlist braucht einen Namen.")
        geprueft = parse_rules(rules)
        daten: dict[str, Any] = {}
        for feld in dataclasses.fields(geprueft):
            wert = getattr(geprueft, feld.name)
            if wert is None or wert == ():
                continue
            if isinstance(wert, frozenset):
                # Mengen haben keine Reihenfolge; sortiert bleibt das JSON stabil.
                wert = sorted(wert)
            elif isinstance(wert, tuple):
                wert = list(wert)
            daten[feld.name] = wert
        self.db.execute(
            "INSERT INTO smartlists (profile_id, name, rules_json) VALUES (?, ?, ?) "
            "ON CONFLICT(profile_id, name) DO UPDATE SET "
            "rules_json = excluded.rules_json, updated_at = CURRENT_TIMESTAMP",
            (self.profile_id, name, json.dumps(daten, ensure_ascii=False, sort_keys=True)),
        )
        self.db.commit()

    def get_smartlist(self, name: str) -> dict[str, Any] | None:
        """Gespeicherte Regeln des eigenen Profils als dict (Eingabe für ``parse_rules``)
        oder ``None``."""
        row = self.db.execute(
            "SELECT rules_json FROM smartlists WHERE profile_id = ? AND name = ?",
            (self.profile_id, name),
        ).fetchone()
        return dict(json.loads(row["rules_json"])) if row else None

    def list_smartlists(self) -> list[tuple[str, int]]:
        """(name, Anzahl gesetzter Regeln) des eigenen Profils, alphabetisch ohne Rücksicht
        auf Groß/klein."""
        rows = self.db.execute(
            "SELECT name, rules_json FROM smartlists WHERE profile_id = ? "
            "ORDER BY name COLLATE NOCASE ASC, name ASC",
            (self.profile_id,),
        ).fetchall()
        return [(str(r["name"]), len(json.loads(r["rules_json"]))) for r in rows]

    def record_exploration_use(self, tag: str, success: bool, now: datetime | None = None) -> None:
        ts = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")
        self.db.execute(
            """
            INSERT INTO exploration_tag_stats
                (profile_id, tag, uses, successes, last_used_at, last_success_at)
            VALUES (?, ?, 1, ?, ?, ?)
            ON CONFLICT(profile_id, tag) DO UPDATE SET
                uses = uses + 1,
                successes = successes + excluded.successes,
                last_used_at = excluded.last_used_at,
                last_success_at = COALESCE(excluded.last_success_at, last_success_at)
            """,
            (self.profile_id, tag, int(bool(success)), ts, ts if success else None),
        )
        self.db.commit()

    def top_exploration_tags(self, days: int = 30, min_successes: int = 2,
                             now: datetime | None = None) -> list[dict]:
        cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self.db.execute(
            "SELECT tag, uses, successes, last_success_at FROM exploration_tag_stats "
            "WHERE profile_id = ? AND successes >= ? AND last_success_at >= ? ORDER BY successes DESC, tag",
            (self.profile_id, min_successes, cutoff),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_store_item(
        self,
        sc_id: int,
        title: str,
        artist: str,
        purchase_url: str,
        purchase_title: str | None = None,
    ) -> None:
        """INSERT OR REPLACE mit UPDATE von last_seen."""
        self.db.execute(
            """
            INSERT INTO store_items
                (profile_id, sc_id, title, artist, purchase_url, purchase_title, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(profile_id, sc_id) DO UPDATE SET
                title = excluded.title,
                artist = excluded.artist,
                purchase_url = excluded.purchase_url,
                purchase_title = COALESCE(excluded.purchase_title, store_items.purchase_title),
                last_seen = CURRENT_TIMESTAMP,
                done_at = NULL
            """,
            (self.profile_id, sc_id, title, artist, purchase_url, purchase_title),
        )
        self.db.commit()

    def get_store_items(
        self, only_liked: bool = False, since_days: int | None = None
    ) -> list[dict[str, Any]]:
        """Gibt alle store_items des eigenen Profils zurück.
        only_liked=True: JOIN mit sc_feedback WHERE value='like'.
        since_days: filtert nach last_seen >= NOW - since_days Tage.
        """
        conds: list[str] = ["store_items.profile_id = ?"]
        params: list[Any] = [self.profile_id]
        join_clause = ""
        if only_liked:
            join_clause = "JOIN sc_feedback ON sc_feedback.sc_id = store_items.sc_id"
            conds.append("sc_feedback.value = 'like'")
        if since_days is not None:
            conds.append("datetime(store_items.last_seen) >= datetime('now', '-' || ? || ' days')")
            params.append(int(since_days))

        where_clause = f"WHERE {' AND '.join(conds)}"
        query = f"""
            SELECT store_items.* FROM store_items
            {join_clause}
            {where_clause}
            ORDER BY store_items.last_seen DESC, store_items.id DESC
        """
        rows = self.db.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def upsert_gate_item(
        self,
        sc_id: int,
        title: str,
        artist: str,
        gate_url: str,
        gate_type: str | None = None,
    ) -> None:
        """Fügt ein Gate-Item (Hypeddit, Droploud, etc.) in gate_items ein oder aktualisiert last_seen."""
        self.db.execute(
            """
            INSERT INTO gate_items
                (profile_id, sc_id, title, artist, gate_url, gate_type, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(profile_id, sc_id) DO UPDATE SET
                title = excluded.title,
                artist = excluded.artist,
                gate_url = excluded.gate_url,
                gate_type = COALESCE(excluded.gate_type, gate_items.gate_type),
                last_seen = CURRENT_TIMESTAMP,
                done_at = NULL
            """,
            (self.profile_id, sc_id, title, artist, gate_url, gate_type),
        )
        self.db.commit()

    def _mark_item_done(self, tabelle: str, sc_id: int, done: bool) -> bool:
        # Tabellenname kommt nur von den beiden festen Aufrufern unten, nie von außen.
        wert = "CURRENT_TIMESTAMP" if done else "NULL"
        cur = self.db.execute(
            f"UPDATE {tabelle} SET done_at = {wert} WHERE profile_id = ? AND sc_id = ?",
            (self.profile_id, sc_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def mark_gate_item_done(self, sc_id: int, done: bool = True) -> bool:
        """Setzt gate_items.done_at auf CURRENT_TIMESTAMP bzw. NULL.

        True, wenn eine Zeile des eigenen Profils getroffen wurde, sonst False (nichts geschrieben)."""
        return self._mark_item_done("gate_items", sc_id, done)

    def mark_store_item_done(self, sc_id: int, done: bool = True) -> bool:
        """Dasselbe für store_items."""
        return self._mark_item_done("store_items", sc_id, done)

    def get_gate_items(self) -> list[dict[str, Any]]:
        """Gibt die gate_items des eigenen Profils sortiert nach last_seen DESC zurück."""
        rows = self.db.execute(
            "SELECT * FROM gate_items WHERE profile_id = ? ORDER BY last_seen DESC, id DESC",
            (self.profile_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_liked_sc_ids(self) -> list[int]:
        """Gibt alle sc_ids zurück, die in sc_feedback mit value='like' stehen."""
        rows = self.db.execute(
            "SELECT sc_id FROM sc_feedback WHERE value = 'like' ORDER BY updated_at DESC"
        ).fetchall()
        return [row[0] for row in rows]

    def get_top_collection_artists(self, min_tracks: int = 3, limit: int = 30) -> list[tuple[str, int]]:
        """Ermittelt Künstler mit mindestens min_tracks Tracks in der Sammlung (status = 'archive' oder adopted_at IS NOT NULL).
        Gibt Liste von (artist_name, track_count) sortiert nach track_count DESC, artist_name ASC zurück.
        Ignoriert leere Künstlernamen."""
        # Schreibweisen wie "O.B.I." und "o.b.i." zählen zusammen; angezeigt wird die
        # häufigste Schreibweise (bei Gleichstand die alphabetisch erste).
        rows = self.db.execute(
            """
            SELECT TRIM(artist) AS artist_name, COUNT(*) AS track_count
            FROM tracks
            WHERE artist IS NOT NULL AND TRIM(artist) != ''
              AND (status = 'archive' OR adopted_at IS NOT NULL)
            GROUP BY LOWER(TRIM(artist)), TRIM(artist)
            """
        ).fetchall()

        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            name = row["artist_name"]
            key = name.lower()
            entry = grouped.setdefault(key, {"count": 0, "spellings": Counter()})
            entry["count"] += int(row["track_count"])
            entry["spellings"][name] += int(row["track_count"])

        artists: list[tuple[str, int]] = []
        for key, entry in grouped.items():
            if entry["count"] < min_tracks:
                continue
            spellings = entry["spellings"]
            best = sorted(spellings.items(), key=lambda item: (-item[1], item[0]))[0][0]
            artists.append((best, entry["count"]))

        artists.sort(key=lambda item: (-item[1], item[0].lower()))
        return artists[:limit]

    # ------------------------------------------------------------ Artist-Reputation

    def get_artist_reputations(self) -> dict[str, ArtistReputation]:
        """Aggregiert Reputation pro Künstler über tracks und store_items+sc_feedback.

        Key ist der normalisierte Künstlername (LOWER(TRIM(artist))). Künstler ohne
        Namen werden ignoriert. Als Download zählt ein Track in inbox/archive ohne
        explizites Feedback (like/dislike/later werden separat gezählt). Ein Track mit
        rb_rating >= 1 zählt ausschließlich in stars (Summe der Sterne) und wird nicht
        zusätzlich als like, dislike oder download gewertet.
        """
        acc: dict[str, dict[str, int]] = {}

        track_rows = self.db.execute(
            """
            SELECT LOWER(TRIM(artist)) AS artist,
                   SUM(CASE WHEN rb_rating >= 1 THEN rb_rating ELSE 0 END) AS stars,
                   SUM(CASE WHEN (rb_rating IS NULL OR rb_rating < 1) AND feedback = 'like' THEN 1 ELSE 0 END) AS likes,
                   SUM(CASE WHEN (rb_rating IS NULL OR rb_rating < 1) AND feedback = 'dislike' THEN 1 ELSE 0 END) AS dislikes,
                   SUM(CASE WHEN (rb_rating IS NULL OR rb_rating < 1) AND feedback IS NULL AND status IN ('archive', 'inbox')
                            THEN 1 ELSE 0 END) AS downloads
            FROM tracks
            WHERE artist IS NOT NULL AND TRIM(artist) != ''
            GROUP BY LOWER(TRIM(artist))
            """
        ).fetchall()
        for row in track_rows:
            acc[row["artist"]] = {
                "downloads": row["downloads"] or 0,
                "likes": row["likes"] or 0,
                "dislikes": row["dislikes"] or 0,
                "stars": row["stars"] or 0,
            }

        store_rows = self.db.execute(
            """
            SELECT LOWER(TRIM(store_items.artist)) AS artist, sc_feedback.value AS value
            FROM store_items
            JOIN sc_feedback ON sc_feedback.sc_id = store_items.sc_id
            WHERE store_items.artist IS NOT NULL AND TRIM(store_items.artist) != ''
            """
        ).fetchall()
        for row in store_rows:
            entry = acc.setdefault(row["artist"], {"downloads": 0, "likes": 0, "dislikes": 0, "stars": 0})
            if row["value"] == "like":
                entry["likes"] += 1
            elif row["value"] == "dislike":
                entry["dislikes"] += 1

        return {
            key: ArtistReputation(
                artist=key,
                downloads=vals["downloads"],
                likes=vals["likes"],
                dislikes=vals["dislikes"],
                stars=vals["stars"],
            )
            for key, vals in acc.items()
        }

    # ------------------------------------------------------------ Engagement-Snapshots

    def record_track_snapshot(
        self,
        sc_id: int,
        artist: str,
        title: str | None = None,
        plays: int = 0,
        likes: int = 0,
        reposts: int = 0,
        comments: int = 0,
        recorded_at: str | None = None,
        tags: list[str] | None = None,
    ) -> None:
        """Speichert einen historischen Engagement-Snapshot für einen SoundCloud-Track.

        Tags werden als JSON-Liste (ensure_ascii=False) abgelegt, damit Tags mit
        Komma verlustfrei bleiben; leer oder None ergibt NULL.
        """
        tags_json = json.dumps(tags, ensure_ascii=False) if tags else None
        if recorded_at is None:
            self.db.execute(
                """
                INSERT INTO track_snapshots
                    (sc_id, artist, title, plays, likes, reposts, comments, tags)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sc_id, artist, title, plays, likes, reposts, comments, tags_json),
            )
        else:
            self.db.execute(
                """
                INSERT INTO track_snapshots
                    (sc_id, artist, title, plays, likes, reposts, comments, recorded_at, tags)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sc_id, artist, title, plays, likes, reposts, comments, recorded_at, tags_json),
            )
        self.db.commit()

    def record_track_snapshots_daily(
        self,
        tracks: Sequence[Any],
        recorded_at: str | None = None,
    ) -> int:
        """Speichert Snapshots nur für Tracks ohne Snapshot am selben UTC-Kalendertag.

        Der Vergleich läuft über `date(recorded_at)`. `recorded_at` None bedeutet
        jetzt (UTC). Objekte ohne sc_id / id werden ignoriert. Liefert die Zahl neu
        gespeicherter Snapshots.
        """
        if not tracks:
            return 0
        if recorded_at is None:
            recorded_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        day = recorded_at[:10]
        try:
            next_day = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        except ValueError:
            next_day = None

        if next_day is not None:
            existing_rows = self.db.execute(
                "SELECT DISTINCT sc_id FROM track_snapshots "
                "WHERE recorded_at >= ? AND recorded_at < ?",
                (day, next_day),
            ).fetchall()
        else:
            existing_rows = self.db.execute(
                "SELECT DISTINCT sc_id FROM track_snapshots WHERE date(recorded_at) = ?",
                (day,),
            ).fetchall()
        seen_today: set[int] = {int(r["sc_id"]) for r in existing_rows}

        to_insert: list[tuple[Any, ...]] = []
        for t in tracks:
            sc_id = getattr(t, "sc_id", None)
            if sc_id is None:
                sc_id = getattr(t, "id", None)
            if sc_id is None:
                continue
            sc_id_int = int(sc_id)
            if sc_id_int in seen_today:
                continue
            seen_today.add(sc_id_int)
            artist = getattr(t, "artist", None) or ""
            title = getattr(t, "title", None)
            tags = list(getattr(t, "tags", None) or [])
            tags_json = json.dumps(tags, ensure_ascii=False) if tags else None
            to_insert.append((
                sc_id_int,
                str(artist),
                title,
                int(getattr(t, "plays", 0) or 0),
                int(getattr(t, "likes", 0) or 0),
                int(getattr(t, "reposts", 0) or 0),
                int(getattr(t, "comments", 0) or 0),
                recorded_at,
                tags_json,
            ))

        if to_insert:
            self.db.executemany(
                """
                INSERT INTO track_snapshots
                    (sc_id, artist, title, plays, likes, reposts, comments, recorded_at, tags)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                to_insert,
            )
            self.db.commit()
        return len(to_insert)

    def list_tracks(
        self,
        status: TrackStatus | str | None = None,
        quality_status: QualityStatus | str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[TrackRecord]:
        """Listet die Tracks des eigenen Profils, nach id aufsteigend."""
        conds: list[str] = ["profile_id = ?"]
        params: list[Any] = [self.profile_id]
        if status:
            val = status.value if isinstance(status, Enum) else status
            conds.append("status = ?")
            params.append(val)
        if quality_status:
            val = quality_status.value if isinstance(quality_status, Enum) else quality_status
            conds.append("quality_status = ?")
            params.append(val)

        where = f"WHERE {' AND '.join(conds)}"
        if limit is not None:
            limit_clause = f"LIMIT {int(limit)} OFFSET {int(offset)}"
        elif offset:
            limit_clause = f"LIMIT -1 OFFSET {int(offset)}"
        else:
            limit_clause = ""
        query = f"SELECT * FROM tracks {where} ORDER BY id ASC {limit_clause}"
        rows = self.db.execute(query, params).fetchall()
        return [TrackRecord.from_row(r) for r in rows]

    def list_collection_tracks(self) -> list[TrackRecord]:
        """Alle Tracks mit status in ('archive', 'adopted'), nach id aufsteigend."""
        rows = self.db.execute(
            "SELECT * FROM tracks WHERE status IN ('archive', 'adopted') ORDER BY id ASC"
        ).fetchall()
        return [TrackRecord.from_row(r) for r in rows]

    def _row_to_track(self, row: sqlite3.Row) -> TrackRecord:
        return TrackRecord.from_row(row)

    def set_embedding(self, track_id: int, model: str, vector: Sequence[float]) -> None:
        """Speichert oder aktualisiert ein Audio-Embedding für einen Track."""
        from .embeddings import pack_vector

        dim = len(vector)
        blob = pack_vector(vector)
        self.db.execute(
            """
            INSERT INTO track_embeddings (track_id, model, dim, vector, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(track_id) DO UPDATE SET
                model = excluded.model,
                dim = excluded.dim,
                vector = excluded.vector,
                updated_at = CURRENT_TIMESTAMP;
            """,
            (track_id, model, dim, blob),
        )
        self.db.commit()

    def get_embedding(self, track_id: int) -> tuple[str, list[float]] | None:
        """Liest das gespeicherte Embedding (Modellname, Vektor) eines Tracks."""
        row = self.db.execute(
            "SELECT model, vector FROM track_embeddings WHERE track_id = ?",
            (track_id,),
        ).fetchone()
        if row is None:
            return None
        from .embeddings import unpack_vector

        return (row["model"], unpack_vector(row["vector"]))

    def embedded_tracks(self) -> list[tuple[TrackRecord, list[float]]]:
        """Liest alle Tracks mit gespeichertem Embedding aufsteigend nach Track-ID."""
        from .embeddings import unpack_vector

        rows = self.db.execute(
            """
            SELECT t.*, e.vector
            FROM tracks t
            JOIN track_embeddings e ON t.id = e.track_id
            ORDER BY t.id ASC
            """
        ).fetchall()
        return [(self._row_to_track(r), unpack_vector(r["vector"])) for r in rows]

    # ------------------------------------------------------------ Job-Operationen

    def enqueue_job(
        self,
        track_id: int,
        job_type: JobType | str,
        payload: dict[str, Any] | None = None,
    ) -> JobRecord:
        """Reiht eine asynchrone Hintergrundaufgabe in die Queue ein."""
        j_type = job_type.value if isinstance(job_type, Enum) else str(job_type)
        p_json = json.dumps(payload, ensure_ascii=False) if payload else None
        cur = self.db.execute(
            """
            INSERT INTO jobs (track_id, job_type, payload, status)
            VALUES (?, ?, ?, 'pending')
            RETURNING *;
            """,
            (track_id, j_type, p_json),
        )
        row = cur.fetchone()
        self.db.commit()
        return JobRecord.from_row(row)

    def get_job_by_id(self, job_id: int) -> JobRecord | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return JobRecord.from_row(row) if row else None

    def find_active_job(self, job_type: JobType | str, track_id: int) -> JobRecord | None:
        """Sucht nach einem anstehenden oder laufenden Job für diesen Track."""
        jt = job_type.value if isinstance(job_type, Enum) else str(job_type)
        row = self.db.execute(
            """
            SELECT * FROM jobs
            WHERE track_id = ? AND job_type = ? AND status IN ('pending', 'running')
            ORDER BY id ASC
            LIMIT 1;
            """,
            (track_id, jt),
        ).fetchone()
        return JobRecord.from_row(row) if row else None

    def claim_next_job(self, job_type: JobType | str | None = None) -> JobRecord | None:
        """Übernimmt atomar den nächsten Job und setzt ihn auf 'running'.

        Verhindert Concurrency-Kollisionen bei mehreren Workern (z.B. Server + Workstation).
        """
        jt = job_type.value if isinstance(job_type, Enum) else job_type
        row = self.db.execute(
            """
            UPDATE jobs
            SET status = 'running', updated_at = CURRENT_TIMESTAMP
            WHERE id = (
                SELECT id FROM jobs
                WHERE status = 'pending' AND (?1 IS NULL OR job_type = ?1)
                ORDER BY id LIMIT 1
            ) AND status = 'pending'
            RETURNING *;
            """,
            (jt,),
        ).fetchone()
        self.db.commit()
        return JobRecord.from_row(row) if row else None

    def touch_job(self, job_id: int) -> bool:
        """Lebenszeichen eines Workers: setzt updated_at auf jetzt, aber NUR wenn der Job
        'running' ist. True, wenn genau ein Job aktualisiert wurde, sonst False.
        """
        cur = self.db.execute(
            """
            UPDATE jobs
            SET updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'running';
            """,
            (job_id,),
        )
        self.db.commit()
        return cur.rowcount == 1

    def requeue_stale_jobs(
        self, timeout_minutes: int | None = None, job_type: JobType | str | None = None
    ) -> int:
        """Setzt 'running'-Jobs, deren updated_at älter als das Timeout ist, auf 'pending'.

        timeout_minutes=None: je Job-Typ STALE_TIMEOUT_MINUTES (Fallback 30).
        timeout_minutes=int: dieser Wert für alle Typen (bisheriges Verhalten).
        job_type wie bisher als Filter. Rückgabe: Anzahl zurückgesetzter Jobs.
        """
        jt = job_type.value if isinstance(job_type, Enum) else (str(job_type) if job_type else None)
        if timeout_minutes is not None:
            cur = self.db.execute(
                """
                UPDATE jobs
                SET status = 'pending', updated_at = CURRENT_TIMESTAMP
                WHERE status = 'running'
                  AND (?1 IS NULL OR job_type = ?1)
                  AND datetime(updated_at) < datetime('now', '-' || ?2 || ' minutes');
                """,
                (jt, int(timeout_minutes)),
            )
        else:
            when_clauses = " ".join(
                f"WHEN '{k}' THEN {int(v)}" for k, v in STALE_TIMEOUT_MINUTES.items()
            )
            case_sql = f"CASE job_type {when_clauses} ELSE 30 END"
            cur = self.db.execute(
                f"""
                UPDATE jobs
                SET status = 'pending', updated_at = CURRENT_TIMESTAMP
                WHERE status = 'running'
                  AND (?1 IS NULL OR job_type = ?1)
                  AND datetime(updated_at) < datetime('now', '-' || ({case_sql}) || ' minutes');
                """,
                (jt,),
            )
        self.db.commit()
        return cur.rowcount

    def requeue_failed_jobs(
        self,
        *,
        max_attempts: int = 3,
        job_type: JobType | str | None = None,
        older_than_minutes: int | None = None,
        dry_run: bool = False,
    ) -> int:
        """Setzt 'failed'-Jobs mit attempts < max_attempts auf 'pending', zählt attempts
        um 1 hoch, leert error und result und aktualisiert updated_at.

        Bei dry_run=True wird nur die Anzahl betroffener Jobs gezählt, ohne zu schreiben.
        Jobs mit attempts >= max_attempts bleiben unverändert 'failed'.
        older_than_minutes=None: alle; sonst nur Jobs, deren updated_at älter ist.
        Rückgabe: Anzahl zurückgesetzter (bzw. bei dry_run betroffener) Jobs.
        """
        jt = job_type.value if isinstance(job_type, Enum) else (str(job_type) if job_type else None)
        clauses = [
            "status = 'failed'",
            "COALESCE(attempts, 0) < ?",
            "(? IS NULL OR job_type = ?)",
        ]
        params: list[Any] = [int(max_attempts), jt, jt]
        if older_than_minutes is not None:
            clauses.append("datetime(updated_at) < datetime('now', '-' || ? || ' minutes')")
            params.append(int(older_than_minutes))
        where_sql = " AND ".join(clauses)

        if dry_run:
            row = self.db.execute(
                f"SELECT COUNT(*) FROM jobs WHERE {where_sql};",
                params,
            ).fetchone()
            return int(row[0]) if row is not None else 0

        cur = self.db.execute(
            f"""
            UPDATE jobs
            SET status = 'pending',
                attempts = COALESCE(attempts, 0) + 1,
                error = NULL,
                result = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE {where_sql};
            """,
            params,
        )
        self.db.commit()
        return cur.rowcount

    def update_job(
        self,
        job_id: int,
        status: JobStatus | str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        """Aktualisiert den Status und das Ergebnis eines Hintergrundjobs.

        Vorhandene Ergebnisse oder Fehlermeldungen werden nicht überschrieben,
        wenn die Parameter None sind.
        """
        s_val = status.value if isinstance(status, Enum) else str(status)
        r_json = json.dumps(result, ensure_ascii=False) if result is not None else None
        self.db.execute(
            """
            UPDATE jobs
            SET status = ?,
                result = CASE WHEN ? IS NOT NULL THEN ? ELSE result END,
                error = CASE WHEN ? IS NOT NULL THEN ? ELSE error END,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?;
            """,
            (s_val, r_json, r_json, error, error, job_id),
        )
        self.db.commit()


def enqueue_cue_job(db: TrackDB, track: TrackRecord, *, cfg: Any | None = None) -> JobRecord | None:
    """Reiht einen Cue-Analyse-Job für den Track ein (``JobType.CUES``).

    Payload: ``{"track_id", "path", "format"}``. Ohne ``track.id`` gibt es nichts
    einzureihen (der Track liegt dann noch nicht in der DB) – Rückgabe ``None``.
    Gibt es bereits einen anstehenden oder laufenden Cue-Job für diesen Track, wird
    dieser zurückgegeben (idempotent, kein Duplikat-Job).
    DB-Fehler werden nicht geschluckt: der Aufrufer entscheidet, ob sie den Lauf
    betreffen (Goldene Regel 7).

    Mit ``cfg`` stößt das Einreihen einen Weckruf der Workstation an (nicht blockierend, Fehler
    nur als Warnung im Log): der Timer ist seitdem nur noch das Sicherheitsnetz.
    """
    if track.id is None:
        return None
    active = db.find_active_job(JobType.CUES, track.id)
    if active is not None:
        return active
    payload = {"track_id": track.id, "path": track.path, "format": track.format}
    job = db.enqueue_job(track.id, JobType.CUES, payload=payload)
    request_wake_after_enqueue(cfg)
    return job
