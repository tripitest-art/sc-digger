"""Downloader (nur Original-Dateien), Qualitäts-Abschluss, State-DB, Telegram-Digest und Export-Datei."""
from __future__ import annotations

import html
import logging
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

from .db import TrackDB
from .fingerprint import compute_fingerprint, encode_fingerprint, find_same_recording
from .loudness import normalize_inbox_file
from .models import Config, DownloadKind, Track
from .quality import check_file, convert_to_pcm24, is_32bit_or_float
from .redact import redact

log = logging.getLogger(__name__)


@dataclass
class DigestMessage:
    text: str
    items: list[tuple[int, int]] = field(default_factory=list)


class TelegramError(RuntimeError):
    """Telegram-Fehler ohne Token in der Meldung (anders als requests.HTTPError)."""


_TELEGRAM_RETRY_STATUSES = (429, 500, 502, 503, 504)
_TELEGRAM_BACKOFF_S: tuple[float, ...] = (0.5, 1.5)
_TELEGRAM_MAX_RETRY_AFTER_S = 30.0


def _rewind_files(kwargs: dict[str, Any]) -> None:
    """Setzt geöffnete Datei-Handles in requests-files vor einem Retry zurück auf Position 0."""
    files = kwargs.get("files")
    if not isinstance(files, dict):
        return
    for name, spec in files.items():
        candidate = spec[1] if isinstance(spec, tuple) and len(spec) >= 2 else spec
        seek = getattr(candidate, "seek", None)
        if callable(seek):
            try:
                seek(0)
            except Exception as e:
                log.warning("Datei-Handle %r konnte vor Retry nicht zurückgesetzt werden: %s",
                            name, type(e).__name__)


def telegram_call(token: str, method: str, *, http: str = "post", timeout: int = 20, **kwargs) -> dict:
    """Ruft die Telegram-API auf. Fehler kommen als TelegramError mit Telegrams Beschreibung,
    nie mit der URL, weil die den Bot-Token enthält.

    Wiederholt transiente Fehler (HTTP 429 mit retry_after, HTTP 5xx, ConnectionError/Timeout)
    mit kurzem Backoff; 4xx-Fehler (außer 429) scheitern sofort.
    """
    url = f"https://api.telegram.org/bot{token}/{method}"
    max_attempts = len(_TELEGRAM_BACKOFF_S) + 1
    for attempt in range(max_attempts):
        if attempt > 0:
            _rewind_files(kwargs)
        try:
            r = getattr(requests, http)(url, timeout=timeout, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt < len(_TELEGRAM_BACKOFF_S):
                wait = _TELEGRAM_BACKOFF_S[attempt]
                log.warning("Telegram %s Netzwerkfehler (%s), neuer Versuch in %.1fs",
                            method, type(e).__name__, wait)
                time.sleep(wait)
                continue
            raise TelegramError(redact(f"{method}: {type(e).__name__}: {e}")) from None
        except requests.RequestException as e:
            raise TelegramError(redact(f"{method}: {type(e).__name__}: {e}")) from None

        try:
            body = r.json()
        except ValueError:
            body = {}

        if r.status_code in _TELEGRAM_RETRY_STATUSES and attempt < len(_TELEGRAM_BACKOFF_S):
            wait = _TELEGRAM_BACKOFF_S[attempt]
            if r.status_code == 429:
                retry_after = (body.get("parameters") or {}).get("retry_after")
                try:
                    if retry_after is not None:
                        wait = max(wait, min(float(retry_after), _TELEGRAM_MAX_RETRY_AFTER_S))
                except (TypeError, ValueError):
                    pass
            log.warning("Telegram %s HTTP %d, neuer Versuch in %.1fs", method, r.status_code, wait)
            time.sleep(wait)
            continue

        if r.status_code >= 400 or not body.get("ok", False):
            raise TelegramError(f"{method}: Telegram {r.status_code}: {body.get('description', 'unbekannter Fehler')}")
        return body
    raise AssertionError("unerreichbar")


def telegram_download(token: str, file_path: str, dest: str | Path, *, timeout: int = 60) -> Path:
    """Lädt eine Datei der Telegram-File-API nach dest (Rohbytes, kein JSON).

    Der File-Endpunkt ist keine Bot-Methode und damit nicht über `telegram_call` erreichbar;
    deshalb steht der einzige direkte Zugriff auf die File-URL hier. Wie dort enthält die URL
    den Bot-Token: Fehler werden als TelegramError mit redact() geworfen, die URL erscheint
    nie in Log oder Antwort.
    """
    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    try:
        r = requests.get(url, timeout=timeout)
    except requests.RequestException as e:
        raise TelegramError(redact(f"Datei-Download: {type(e).__name__}: {e}")) from None
    if r.status_code >= 400:
        raise TelegramError(f"Datei-Download: Telegram {r.status_code}")
    path = Path(dest)
    path.write_bytes(r.content)
    return path


# ---------------------------------------------------------------- State
class State:
    """Merkt sich gemeldete Tracks, damit der Digest nie zweimal dasselbe zeigt."""

    def __init__(self, db_path: str | Path):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        # Wartezeit und WAL wie die Track-DB: Bot, Web und Cron greifen gleichzeitig zu, und der
        # Python-Standard (5 s, Rollback-Journal) führte zu „database is locked“ (Issue #455).
        self.db = sqlite3.connect(str(db_path), timeout=30.0)
        self.db.execute("PRAGMA journal_mode=WAL;")
        self.db.execute("PRAGMA busy_timeout=30000;")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS seen ("
            "id INTEGER PRIMARY KEY, url TEXT, title TEXT, "
            "reported_at TEXT DEFAULT CURRENT_TIMESTAMP, artist TEXT)"
        )
        # Quarantäne: abgelehnte Downloads dürfen nicht in seen landen, sonst wären sie
        # nach einer falschen Qualitätsprüfung dauerhaft verloren.
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS rejected ("
            "id INTEGER PRIMARY KEY, url TEXT, title TEXT, reason TEXT, "
            "cutoff_hz REAL, rejected_at TEXT DEFAULT CURRENT_TIMESTAMP, artist TEXT)"
        )
        self._ensure_column("seen", "artist", "TEXT")
        self._ensure_column("rejected", "artist", "TEXT")
        self.db.commit()

    def _ensure_column(self, table: str, column: str, col_type: str) -> None:
        cols = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")

    def __enter__(self) -> "State":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    def is_seen(self, track_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM seen WHERE id=?", (track_id,)).fetchone() is not None

    def mark_one(self, t: Track) -> None:
        """Markiert einen einzelnen Track als gesendet."""
        artist = t.artist.strip() if t.artist and t.artist.strip() else None
        self.db.execute(
            "INSERT OR IGNORE INTO seen (id, url, title, artist) VALUES (?,?,?,?)",
            (t.id, t.url, t.title, artist),
        )
        self.db.commit()

    def mark(self, tracks: list[Track]) -> None:
        rows = [
            (t.id, t.url, t.title, t.artist.strip() if t.artist and t.artist.strip() else None)
            for t in tracks
        ]
        self.db.executemany(
            "INSERT OR IGNORE INTO seen (id, url, title, artist) VALUES (?,?,?,?)",
            rows,
        )
        self.db.commit()

    def mark_rejected(self, t: Track, reason: str = "", cutoff_hz: float | None = None) -> None:
        """Erfasst einen abgelehnten Track in der Quarantäne-Tabelle rejected (INSERT OR REPLACE)."""
        if cutoff_hz is None and t.quality_report:
            cutoff_hz = t.quality_report.get("cutoff_hz")
        artist = t.artist.strip() if t.artist and t.artist.strip() else None
        self.db.execute(
            "INSERT OR REPLACE INTO rejected (id, url, title, reason, cutoff_hz, rejected_at, artist) "
            "VALUES (?,?,?,?,?, CURRENT_TIMESTAMP, ?)",
            (t.id, t.url, t.title, reason, cutoff_hz, artist),
        )
        self.db.commit()

    def record_batch(
        self,
        seen_tracks: list[Track],
        rejected_items: list[tuple[Track, str]],
    ) -> None:
        """Schreibt gesehene und abgelehnte Tracks gebündelt in einer einzigen Transaktion."""
        if not seen_tracks and not rejected_items:
            return
        with self.db:
            if seen_tracks:
                self.db.executemany(
                    "INSERT OR IGNORE INTO seen (id, url, title, artist) VALUES (?,?,?,?)",
                    [
                        (t.id, t.url, t.title, t.artist.strip() if t.artist and t.artist.strip() else None)
                        for t in seen_tracks
                    ],
                )
            if rejected_items:
                self.db.executemany(
                    "INSERT OR REPLACE INTO rejected (id, url, title, reason, cutoff_hz, rejected_at, artist) "
                    "VALUES (?,?,?,?,?, CURRENT_TIMESTAMP, ?)",
                    [
                        (
                            t.id,
                            t.url,
                            t.title,
                            reason,
                            t.quality_report.get("cutoff_hz") if t.quality_report else None,
                            t.artist.strip() if t.artist and t.artist.strip() else None,
                        )
                        for t, reason in rejected_items
                    ],
                )

    def unmark_rejected(self, track_id: int) -> bool:
        """Entfernt einen Track aus rejected (und vorsorglich aus seen). Gibt True zurück,
        wenn ein Quarantäne-Eintrag gelöscht wurde."""
        cur = self.db.execute("DELETE FROM rejected WHERE id=?", (track_id,))
        self.db.execute("DELETE FROM seen WHERE id=?", (track_id,))
        self.db.commit()
        return cur.rowcount > 0

    def list_rejected(self, limit: int = 10) -> list[dict]:
        """Liefert die zuletzt abgelehnten Tracks, neueste zuerst."""
        rows = self.db.execute(
            "SELECT id, url, title, reason, cutoff_hz, rejected_at FROM rejected "
            "ORDER BY rejected_at DESC, id DESC LIMIT ?",
            (max(int(limit), 0),),
        ).fetchall()
        return [
            {"id": r[0], "url": r[1], "title": r[2], "reason": r[3],
             "cutoff_hz": r[4], "rejected_at": r[5]}
            for r in rows
        ]


# ---------------------------------------------------------------- Download
_AUDIO_EXTS = {".wav", ".aiff", ".aif", ".flac", ".mp3", ".m4a"}


def _audio_files(root: Path) -> set[Path]:
    """Alle Audio-Dateien unterhalb von *root* (rekursiv, Inbox hat BPM/Key-Unterordner)."""
    return {p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in _AUDIO_EXTS}


_INBOX_SKIP_PREFIXES = ("_rejected", ".", "_dl_", ".cloud-tmp", "_eingang")
_INBOX_SCID_RE = re.compile(r"^\[(\d+)\]")


def _is_valid_inbox_audio(p: Path, inbox: Path) -> bool:
    if not p.is_file() or p.suffix.lower() not in _AUDIO_EXTS:
        return False
    try:
        parts = p.resolve().relative_to(inbox.resolve()).parts[:-1]
    except ValueError:
        return False
    return not any(part.startswith(_INBOX_SKIP_PREFIXES) for part in parts)


def inbox_track_ids(inbox: Path, *, track_db_path: Path | str | None = None) -> set[int]:
    """Alle SoundCloud-IDs aus Dateinamen-Präfixen ``[<id>]`` und optional aus der TrackDB
    (status = inbox) in einem einzigen Durchlauf.

    Nutzt dieselben Ausschlussregeln wie ``find_in_inbox``. Inbox fehlt oder Fehler -> leeres Set.
    Wirft nie.
    """
    ids: set[int] = set()
    try:
        inbox = Path(inbox)
        if not inbox.is_dir():
            return ids
        for p in inbox.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in _AUDIO_EXTS:
                continue
            m = _INBOX_SCID_RE.match(p.name)
            if not m:
                continue
            try:
                parts = p.relative_to(inbox).parts[:-1]
            except ValueError:
                continue
            if any(part.startswith(_INBOX_SKIP_PREFIXES) for part in parts):
                continue
            ids.add(int(m.group(1)))

        if track_db_path:
            db_file = Path(track_db_path)
            if db_file.is_file():
                from .db import TrackDB, TrackStatus
                tdb = TrackDB(db_file)
                try:
                    rows = tdb.db.execute(
                        "SELECT sc_id, path FROM tracks WHERE sc_id IS NOT NULL AND status = ?",
                        (TrackStatus.INBOX.value,),
                    ).fetchall()
                    for row in rows:
                        if _is_valid_inbox_audio(Path(row["path"]), inbox):
                            ids.add(int(row["sc_id"]))
                finally:
                    tdb.close()
    except Exception as e:
        log.warning("Inbox-ID-Scan fehlgeschlagen für %s: %s", inbox, e)
        return ids
    return ids


def find_in_inbox(
    inbox: Path, track_id: int, *, track_db_path: Path | str | None = None
) -> Path | None:
    """Erste Audio-Datei (Endungen wie _AUDIO_EXTS) unterhalb von inbox, deren Dateiname mit
    f"[{track_id}]" beginnt oder (falls ``track_db_path`` angegeben) in der TrackDB mit
    ``sc_id = track_id`` und ``status = inbox`` existiert.
    Ausgenommen sind Pfade unterhalb von ``_rejected``, ``.``, ``_dl_``, ``.cloud-tmp`` oder
    ``_eingang``. Inbox fehlt oder kein Treffer -> None. Wirft nie."""
    try:
        inbox = Path(inbox)
        if not inbox.is_dir():
            return None
        prefix = f"[{track_id}]"
        hits = []
        for p in sorted(inbox.rglob("*")):
            if not p.is_file():
                continue
            if p.suffix.lower() not in _AUDIO_EXTS:
                continue
            if not p.name.startswith(prefix):
                continue
            try:
                parts = p.relative_to(inbox).parts[:-1]
            except ValueError:
                continue
            if any(part.startswith(_INBOX_SKIP_PREFIXES) for part in parts):
                continue
            hits.append(p)
        if hits:
            return hits[0]

        if track_db_path:
            db_file = Path(track_db_path)
            if db_file.is_file():
                from .db import TrackDB, TrackStatus
                tdb = TrackDB(db_file)
                try:
                    rows = tdb.db.execute(
                        "SELECT path FROM tracks WHERE sc_id = ? AND status = ? ORDER BY path",
                        (int(track_id), TrackStatus.INBOX.value),
                    ).fetchall()
                    for row in rows:
                        cand = Path(row["path"])
                        if _is_valid_inbox_audio(cand, inbox):
                            return cand
                finally:
                    tdb.close()
        return None
    except Exception:
        return None


def _free_inbox_target(inbox: Path, name: str) -> Path:
    """Freien Zielpfad in inbox finden (nie eine bestehende Datei überschreiben)."""
    target = inbox / name
    if not target.exists():
        return target
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 1
    while target.exists():
        target = inbox / f"{stem}_{n}{suffix}"
        n += 1
    return target


def _move_to_quarantine(path: Path, target_dir: Path) -> Path:
    """Verschiebt ``path`` kollisionsfrei in einen Quarantäne-Ordner (nie überschreiben)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = _free_inbox_target(target_dir, path.name)
    shutil.move(str(path), str(dest))
    return dest


def download_native(t: Track, inbox: Path, auth_token: str | None = None) -> Path | None:
    """Lädt die vom Uploader freigegebene Original-Datei über scdl.

    --only-original verhindert, dass scdl still auf den Stream (AAC/MP3, 128-160 kbps)
    ausweicht. Originale liefert SoundCloud nur mit Login, deshalb der auth_token
    (OAuth-Token des eigenen Accounts, SOUNDCLOUD_AUTH_TOKEN in der .env).
    Ohne Token wird gar nicht erst versucht; der Digest verlinkt dann zum manuellen Laden.

    Lädt in einen isolierten Temp-Ordner unterhalb der Inbox (``_dl_scdl_*``) und verschiebt
    erst das fertige Original in die Inbox, damit Abbrüche keine halben Dateien hinterlassen
    und parallele Läufe sich keine Dateien stehlen.

    Achtung: scdl beendet sich auch bei "format not available" mit Exit-Code 0.
    Erfolg wird deshalb daran gemessen, ob eine neue Datei entstanden ist.
    """
    if not auth_token:
        t.notes.append("Original nur mit SoundCloud-Login (SOUNDCLOUD_AUTH_TOKEN fehlt)")
        return None
    inbox = Path(inbox)
    inbox.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="_dl_scdl_", dir=inbox))
    before = _audio_files(inbox)
    try:
        try:
            r = subprocess.run(
                ["scdl", "-l", t.url, "--path", str(temp_dir), "--only-original", "--original-art",
                 "--auth-token", auth_token],
                capture_output=True, text=True, timeout=300,
            )
        except subprocess.TimeoutExpired:
            # Die Exception-Meldung enthält die Kommandozeile samt Token -> nicht weiterreichen
            log.warning("scdl-Timeout für %s", t.url)
            t.notes.append("Original-Download fehlgeschlagen (Timeout)")
            return None
        except OSError as e:
            log.warning("scdl konnte nicht gestartet werden für %s: %s", t.url, redact(e))
            t.notes.append(f"Original-Download fehlgeschlagen ({type(e).__name__})")
            return None

        in_tmp = sorted(_audio_files(temp_dir), key=lambda p: p.stat().st_mtime, reverse=True)
        if in_tmp:
            dest = _free_inbox_target(inbox, in_tmp[0].name)
            shutil.move(str(in_tmp[0]), str(dest))
            return dest

        # Rückfall für Tests/Wrapper, die --path ignorieren und direkt in inbox schreiben.
        new = sorted(
            (p for p in (_audio_files(inbox) - before) if not p.is_relative_to(temp_dir)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if new:
            return new[0]

        tail = redact((r.stderr or r.stdout or "")[-300:].replace(auth_token, "***"))
        log.warning("Kein Original geladen für %s: %s", t.url, tail)
        t.notes.append("Original-Download fehlgeschlagen")
        return None
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def reject_if_duplicate(t: Track, path: Path, inbox: Path, cfg: Config) -> Path | None:
    """cfg.raw.get("fingerprint", {}).get("check_downloads", True) falsch -> path (ohne fpcalc).
    fp = compute_fingerprint(path); None -> path.
    with TrackDB(cfg["state"]["track_db_path"]) as db: rec = find_same_recording(fp, db)
    Kein Treffer -> path.
    Treffer -> Datei nach inbox/"_rejected"/"duplicate"/<gleicher Dateiname> verschieben
    (Ordner anlegen), t.duplicate_of = rec.path, Rückgabe None.
    Jede Exception: log.warning mit "Duplikat" im Text, Rückgabe path (im Zweifel behalten, nie werfen)."""
    if not (cfg.raw.get("fingerprint") or {}).get("check_downloads", True):
        return path
    try:
        fp = compute_fingerprint(path)
        if fp is None:
            return path
        with TrackDB(cfg["state"]["track_db_path"]) as db:
            rec = find_same_recording(fp, db)
        if rec is None:
            # Berechneten Fingerprint am Track behalten, damit finish_file ihn in TrackDB persistiert.
            t.fingerprint = encode_fingerprint(fp.values)
            t.fingerprint_duration = fp.duration
            return path
        _move_to_quarantine(path, inbox / "_rejected" / "duplicate")
        t.duplicate_of = rec.path
        return None
    except Exception as e:
        log.warning("Duplikat-Prüfung fehlgeschlagen: %s", e)
        return path


def _is_in_intake_dir(path: Path, cfg: Config) -> bool:
    intake_raw = (cfg.raw.get("download") or {}).get("intake_dir")
    if not intake_raw:
        return False
    try:
        return path.resolve().is_relative_to(Path(intake_raw).resolve())
    except OSError:
        return False


def finalize_quality(t: Track, path: Path, inbox: Path, cfg: Config) -> Path | None:
    """Prüft eine geladene Datei und räumt sie ggf. weg. Von main.py und bot.py geteilt.

    Vier getrennte Ablehnungsgründe, vier Ordner: _rejected/ für Fake-Bitrate (Codec/Spektrum
    stimmt nicht), _rejected/unmeasurable/ für Dateien, deren Spektrum sich nicht messen ließ
    (Stille, zu kurz: kein Urteil möglich, also weder echt noch Fake), _rejected/corrupt/
    für beschädigte Audiodateien und _rejected/clipped/ für Brickwall-Mastering (Datei ist
    technisch echt, aber vom Pegel her unbrauchbar).

    Gibt den Pfad zurück, wenn die Datei in der Inbox bleibt, sonst None.
    """
    try:
        t.quality_report = check_file(path, cfg)
    except Exception as e:
        log.warning("Qualitätsprüfung fehlgeschlagen für %s: %s", path.name, e, exc_info=True)
        t.notes.append(f"Qualitätsprüfung fehlgeschlagen: {e}")
        if "Qualitätsprüfung" not in t.problems:
            t.problems.append("Qualitätsprüfung")
        if not _is_in_intake_dir(path, cfg) and path.exists():
            try:
                _move_to_quarantine(path, inbox / "_rejected" / "corrupt")
            except OSError as move_err:
                log.warning("Defekte Datei %s konnte nicht nach _rejected/corrupt verschoben werden: %s",
                            path.name, move_err)
        return None
    if not t.quality_report["ok"]:
        target = inbox / "_rejected"
        if t.quality_report.get("corrupt"):
            target = target / "corrupt"
        elif t.quality_report.get("unmeasurable"):
            target = target / "unmeasurable"
    elif t.quality_report.get("clipped"):
        target = inbox / "_rejected" / "clipped"
    else:
        res = reject_if_duplicate(t, path, inbox, cfg)
        if res is not None:
            # Rekordbox/CDJs weisen 32-Bit-Float-WAVs als "ungültiges Dateiformat" ab.
            # Vor der Normalisierung, weil apply_gain Float-WAVs nicht schreiben kann.
            can_normalize = True
            if res.suffix.lower() in (".wav", ".aif", ".aiff"):
                flag_32 = t.quality_report.get("is_32bit_or_float")
                needs_pcm24 = bool(flag_32) if flag_32 is not None else is_32bit_or_float(res)
                if needs_pcm24:
                    if convert_to_pcm24(res):
                        t.quality_report["codec"] = (
                            "pcm_s24be" if res.suffix.lower() in (".aif", ".aiff") else "pcm_s24le"
                        )
                        t.quality_report["is_32bit_or_float"] = False
                        t.notes.append("32-Bit-Audio für Rekordbox nach 24-Bit PCM konvertiert")
                    else:
                        can_normalize = False
                        t.notes.append("32-Bit→24-Bit Konvertierung fehlgeschlagen")
                        if "24-Bit-Konvertierung" not in t.problems:
                            t.problems.append("24-Bit-Konvertierung")
            if can_normalize:
                normalize_inbox_file(res, t.quality_report, cfg)
        return res
    _move_to_quarantine(path, target)
    return None


# ---------------------------------------------------------------- Telegram-Chat (HTML, kompakt)
_BUCKET_LABEL = {
    DownloadKind.NATIVE: "✅ Direkt",
    DownloadKind.HYPEDDIT: "🚪 Gate",
    DownloadKind.DROPLOUD: "🚪 Gate",
    DownloadKind.TONEDEN: "🚪 Gate",
    DownloadKind.ARTIST_UNION: "🚪 Gate",
    DownloadKind.STORE: "🛒 Store",
    DownloadKind.CLOUD: "🛒 Store",
    DownloadKind.WETRANSFER: "🛒 Store",
    DownloadKind.MEGA: "🛒 Store",
    DownloadKind.NONE: "🎧 Stream",
}
_ORDER = ["✅ Direkt", "🚪 Gate", "🛒 Store", "🎧 Stream"]

# Gate-Anbieter, deren Link nur gemeldet (nie automatisch durchlaufen) wird (Regel 6).
_GATE_KINDS = (
    DownloadKind.HYPEDDIT,
    DownloadKind.DROPLOUD,
    DownloadKind.TONEDEN,
    DownloadKind.ARTIST_UNION,
)


def _esc(s: str) -> str:
    return html.escape(s, quote=False)


def dashboard_url(cfg: Config | None, path: str) -> str | None:
    """Volle Dashboard-Adresse für einen Pfad aus `web.public_url`; None, wenn sie fehlt oder ungültig ist."""
    try:
        if cfg is None:
            return None
        basis = str((cfg.raw.get("web") or {}).get("public_url") or "").strip().rstrip("/")
        if not basis.startswith(("http://", "https://")):
            return None
        return basis + (path if path.startswith("/") else "/" + path)
    except Exception:
        return None


def track_detail_url(cfg: Config | None, sc_id: int | None) -> str | None:
    """Adresse der Track-Detailseite im Dashboard; ohne sc_id oder Adresse None."""
    if not sc_id:
        return None
    return dashboard_url(cfg, f"/track/sc/{sc_id}")


def _de_plays(n: int) -> str:
    """Reichweite kurz: ab 10.000 als "48,2k" (eine Nachkommastelle, Komma), darunter die
    nackte Zahl (8210). 0 -> "0". Wirft nicht."""
    if n >= 10000:
        return f"{n / 1000:.1f}".replace(".", ",") + "k"
    return str(n)


def _de_percent(anteil: float) -> str:
    """Anteil in Prozent, eine Nachkommastelle, Komma: 0.0392 -> "3,9 %", 0.0 -> "0,0 %"."""
    return f"{anteil * 100:.1f}".replace(".", ",") + " %"


def digest_head(tracks: list[Track], header: str | None = None) -> str:
    """Digest-Kopf, zwei Zeilen, kein Umbruch am Ende.
    Zeile 1: "<b>{header}</b>"; ohne header "<b>sc-digger – {len(tracks)} neue Treffer</b>".
    Zeile 2: je Gruppe aus _BUCKET_LABEL mit mindestens einem Track "{n} {Symbol}", in der
    Reihenfolge von _ORDER, getrennt durch " · "; das Symbol ist das erste Wort des
    Gruppenlabels ("1 ✅ · 1 🚪 · 1 🛒").
    Ohne Tracks nur Zeile 1 (kein abschließender Umbruch)."""
    titel = _esc(header) if header else f"sc-digger – {len(tracks)} neue Treffer"
    zeilen = [f"<b>{titel}</b>"]
    zaehler = Counter(_BUCKET_LABEL[t.download_kind] for t in tracks)
    verteilung = [f"{zaehler[label]} {label.split()[0]}" for label in _ORDER if zaehler[label]]
    if verteilung:
        zeilen.append(" · ".join(verteilung))
    return "\n".join(zeilen)


def _fmt_track(t: Track, *, detail_url: str | None = None) -> str:
    """Ein Track als Block, ohne Umbruch am Ende.
    Zeile 1: Titellink. Zeile 2: eine eingerückte Datenzeile (Musikdaten, Set, Stern,
    Reichweite). Ab Zeile 3: Hinweise, je eingerückt."""
    line = f'<a href="{html.escape(detail_url or t.url)}">{_esc(t.artist)} – {_esc(t.title)}</a>'

    felder: list[str] = []
    if t.bpm:
        bpm = f"{t.bpm:.0f} BPM"
        if t.text_bpm:
            bpm += f" ⚠️ Uploader: {t.text_bpm:.0f}"
        felder.append(bpm)
    if t.key_camelot:
        felder.append(t.key_camelot)
    if t.quality_report:
        q = t.quality_report
        ext = q.get("ext")
        bitrate = q.get("bitrate_kbps")
        if ext or bitrate is not None:
            mark = "✅" if q.get("ok") else "⚠️"
            ext_s = str(ext).upper() if ext else "?"
            br_s = str(bitrate) if bitrate is not None else "?"
            felder.append(f"{mark} {ext_s} {br_s}")
    if t.set_minutes:
        felder.append(f"🎛️ Set, {t.set_minutes} min")
    if t.reference_hit:
        felder.append("⭐")
    felder.append(f"▶ {_de_plays(t.plays)}")
    felder.append(f"♥ {_de_percent(t.like_ratio)}")
    line += "\n    " + " · ".join(felder)

    hinweise: list[str] = []
    if t.exploration_tag:
        hinweise.append(f"🔍 via #{_esc(t.exploration_tag)}")
    if t.quality_report and t.quality_report.get("clipped"):
        q = t.quality_report
        lra_val = q.get("loudness_range_lu")
        tp_val = q.get("true_peak_dbfs")
        lra_s = f"{lra_val} LU" if lra_val is not None else "–"
        tp_s = f"{tp_val} dBFS" if tp_val is not None else "–"
        hinweise.append(f"🧱 Brickwall/Clipping (LRA: {lra_s}, Peak: {tp_s})")
    elif t.download_kind == DownloadKind.NATIVE:
        hinweise.append(f'⬇️ <a href="{html.escape(t.url)}">Original manuell laden</a>')
    if t.download_link and t.download_kind not in (DownloadKind.NATIVE, DownloadKind.NONE):
        if t.download_kind == DownloadKind.WETRANSFER:
            hinweise.append(f'⏳ <a href="{html.escape(t.download_link)}">WeTransfer (läuft ab)</a>')
        elif t.download_kind == DownloadKind.MEGA:
            hinweise.append(f'🔒 <a href="{html.escape(t.download_link)}">Mega (manuell)</a>')
        else:
            hinweise.append(f'🔗 <a href="{html.escape(t.download_link)}">{t.download_kind.value}</a>')
    if t.download_error:
        hinweise.append(f"⚠️ {_esc(t.download_error)}")
    if t.problems:
        # Halb verarbeitete Tracks (Issue #761): ohne diese Zeile sah niemand die Notiz
        hinweise.append(f"⚠️ Nachbearbeitung fehlgeschlagen: {_esc(', '.join(t.problems))}")
    if t.duplicate_of:
        hinweise.append(f"♻️ Schon in der Sammlung: {_esc(Path(t.duplicate_of).name)}")
    for h in hinweise:
        line += "\n    " + h
    return line


_FB_PATTERN = re.compile(r"^fb:(like|dislike|later):(\d+)$")


def feedback_callback_data(value: str, sc_id: int) -> str:
    """Erzeugt Telegram-Callback-Data im Format 'fb:<value>:<sc_id>' (max. 64 Byte)."""
    return f"fb:{value}:{sc_id}"


def parse_feedback_callback(data: str | None) -> tuple[str, int] | None:
    """Genau 'fb:(like|dislike|later):<nur Ziffern>' -> (value, sc_id), alles andere None. Wirft nie."""
    if not data or not isinstance(data, str):
        return None
    m = _FB_PATTERN.match(data)
    if not m:
        return None
    try:
        return m.group(1), int(m.group(2))
    except (ValueError, TypeError):
        return None


def feedback_keyboard(items: list[tuple[int, int]]) -> dict | None:
    """{"inline_keyboard": [[{"text": "<n> 👍", "callback_data": ...like...},
                                {"text": "<n> 👎", ...dislike...}, {"text": "<n> ⏳", ...later...}], ...]}
    eine Reihe pro Eintrag in items, Reihenfolge wie items. Leere Liste -> None."""
    if not items:
        return None
    rows = []
    for n, sc_id in items:
        rows.append([
            {"text": f"{n} 👍", "callback_data": feedback_callback_data("like", sc_id)},
            {"text": f"{n} 👎", "callback_data": feedback_callback_data("dislike", sc_id)},
            {"text": f"{n} ⏳", "callback_data": feedback_callback_data("later", sc_id)},
        ])
    return {"inline_keyboard": rows}


def build_digest_messages(
    tracks: list[Track],
    max_items: int | None = None,
    header: str | None = None,
    *,
    numbered: bool = False,
    cfg: Config | None = None,
    persist_items: bool = True,
) -> list[DigestMessage]:
    """Heutige Logik von build_digest (Gruppen, Umbruch bei 3900 Zeichen, Fortsetzungs-Kopf,
    „… und N weitere“), zusätzlich:
    numbered=True: jeder Track-Eintrag beginnt mit "<b>{n}.</b> "; n zählt ab 1 in Anzeige-
    reihenfolge über alle Nachrichten; jede Nachricht enthält höchstens 10 Tracks (sonst neue
    Nachricht mit Fortsetzungs-Kopf); items enthält (n, t.id) der Tracks dieser Nachricht.
    numbered=False: Text exakt wie bisher, items leer.
    persist_items=True: Store-Tracks, die in den Nachrichten erscheinen, per upsert_store_item
    in store_items eintragen (Track-DB aus cfg["state"]["track_db_path"]); Gate-Tracks analog
    per upsert_gate_item in gate_items. persist_items=False (z. B. Dry-Run): keine DB-Writes.
    cfg None: Config.load("config.yaml"). Scheitert das Laden oder das Eintragen: log.warning,
    Digest wird trotzdem gebaut."""
    shown = tracks if max_items is None else tracks[:max_items]

    store_tracks = [
        t for t in shown
        if t.download_kind == DownloadKind.STORE and (t.purchase_url or t.download_link)
    ]
    gate_tracks = [t for t in shown if t.download_kind in _GATE_KINDS and t.download_link]
    if persist_items and (store_tracks or gate_tracks):
        cfg_to_use = cfg
        if cfg_to_use is None:
            from .models import Config
            try:
                cfg_to_use = Config.load("config.yaml")
            except Exception as e:
                log.warning("Konnte config.yaml für Store-Items nicht laden: %s", e)
                cfg_to_use = None

        if cfg_to_use is not None and "state" in cfg_to_use.raw and "track_db_path" in cfg_to_use["state"]:
            try:
                from .db import TrackDB
                with TrackDB(cfg_to_use["state"]["track_db_path"]) as db:
                    for t in store_tracks:
                        db.upsert_store_item(
                            t.id, t.title, t.artist, t.purchase_url or t.download_link, t.purchase_title
                        )
                    for t in gate_tracks:
                        db.upsert_gate_item(
                            t.id, t.title, t.artist, t.download_link, t.download_kind.value
                        )
            except Exception as e:
                log.warning("Konnte Store-/Gate-Items nicht in DB eintragen: %s", e)
    groups: dict[str, list[Track]] = defaultdict(list)
    for t in shown:
        groups[_BUCKET_LABEL[t.download_kind]].append(t)

    messages: list[DigestMessage] = []
    cur = digest_head(tracks, header) + "\n\n"
    cur_items: list[tuple[int, int]] = []
    n = 1

    for title in _ORDER:
        if title not in groups:
            continue
        group_head = f"<b>{title}</b>\n"
        if (len(cur) + len(group_head) > 3900 or (numbered and len(cur_items) >= 10)) and cur.strip():
            messages.append(DigestMessage(text=cur, items=cur_items))
            cur = ""
            cur_items = []
        cur += group_head
        for t in groups[title]:
            prefix = f"<b>{n}.</b> " if numbered else ""
            entry = prefix + _fmt_track(t, detail_url=track_detail_url(cfg, t.id)) + "\n\n"
            if (len(cur) + len(entry) > 3900) or (numbered and len(cur_items) >= 10):
                if cur.strip():
                    messages.append(DigestMessage(text=cur, items=cur_items))
                cur = f"<b>{title}</b> (Fortsetzung)\n"
                cur_items = []
            cur += entry
            if numbered:
                cur_items.append((n, t.id))
                n += 1
    if max_items is not None and len(tracks) > max_items:
        note = f"\n<i>… und {len(tracks) - max_items} weitere (max_items_per_digest={max_items})</i>\n"
        if len(cur) + len(note) > 3900:
            if cur.strip():
                messages.append(DigestMessage(text=cur, items=cur_items))
            cur = ""
            cur_items = []
        cur += note
    if cur.strip():
        messages.append(DigestMessage(text=cur, items=cur_items))
    return messages


def build_digest(tracks: list[Track], max_items: int | None, header: str | None = None) -> list[str]:
    """Unverändertes Verhalten: [m.text for m in build_digest_messages(..., numbered=False)]"""
    return [m.text for m in build_digest_messages(tracks, max_items, header=header, numbered=False)]


def send_digest(
    cfg: Config,
    messages: list[DigestMessage],
    chat_id: str | None = None,
    *,
    buttons: bool,
    on_sent: Callable[[list[int]], None] | None = None,
) -> None:
    """Wie send_telegram (sendMessage über telegram_call, parse_mode HTML, ohne Link-Vorschau,
    fehlende Zugangsdaten -> nur loggen und drucken). Bei buttons=True und nicht leeren items
    zusätzlich "reply_markup": feedback_keyboard(items). Ist on_sent gesetzt, wird es nach
    jeder erfolgreich gesendeten Nachricht mit deren SoundCloud-IDs aufgerufen."""
    token, chat = cfg.telegram_token, chat_id or cfg.telegram_chat_id
    if not token or not chat:
        log.warning("TELEGRAM_BOT_TOKEN/CHAT_ID fehlen – Digest wird nur geloggt")
        for m in messages:
            print(re.sub(r"<[^>]+>", "", m.text))
        return
    for m in messages:
        payload: dict[str, Any] = {
            "chat_id": chat,
            "text": m.text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if buttons and m.items:
            kb = feedback_keyboard(m.items)
            if kb:
                payload["reply_markup"] = kb
        telegram_call(token, "sendMessage", json=payload)
        if on_sent is not None and m.items:
            on_sent([sc_id for _, sc_id in m.items])


def send_telegram(cfg: Config, messages: list[str], chat_id: str | None = None) -> None:
    token, chat = cfg.telegram_token, chat_id or cfg.telegram_chat_id
    if not token or not chat:
        log.warning("TELEGRAM_BOT_TOKEN/CHAT_ID fehlen – Digest wird nur geloggt")
        for m in messages:
            print(re.sub(r"<[^>]+>", "", m))
        return
    for m in messages:
        telegram_call(token, "sendMessage", json={"chat_id": chat, "text": m, "parse_mode": "HTML",
                                                  "disable_web_page_preview": True})


# ---------------------------------------------------------------- Export-Datei (Box-Stil, für Download-Tool)
_WIDTH = 81
_BAR = "═" * _WIDTH


def _center(text: str) -> str:
    return text.center(_WIDTH)


def _now_str() -> str:
    d = datetime.now(ZoneInfo("Europe/Berlin"))
    return f"{d.day}.{d.month}.{d.year}, {d:%H:%M:%S}"


def _single_line(text: str | None) -> str:
    """Ersetzt Zeilenumbrüche durch Leerzeichen, damit zeilenbasierte Exporte intakt bleiben."""
    return re.sub(r"[\r\n]+", " ", text or "").strip()


def _fmt_track_txt(t: Track) -> str:
    """Ein Feld pro Track im Format [Genre]  |  Artist - Titel  |  URL (kompatibel zu Extension-Exports)."""
    genre = _single_line(t.genre)
    tag = genre if genre else "Unknown Genre"
    if t.reference_hit:
        tag = f"REF: {tag}"
    if t.quality_report and t.quality_report.get("clipped"):
        tag = f"CLIPPED: {tag}"
    link = t.download_link if (t.download_link and t.download_kind not in (DownloadKind.NATIVE, DownloadKind.NONE)) else t.url
    return f"[{tag}]  |  {_single_line(t.artist)} - {_single_line(t.title)}  |  {_single_line(link)}"


def build_export_txt(tracks: list[Track], folder_name: str = "sc-digger") -> str:
    """Baut die Export-Datei im Stil bekannter SoundCloud-Extension-Exporte, als Anhang zum Download-Tool."""
    groups: dict[str, list[Track]] = defaultdict(list)
    for t in tracks:
        groups[_BUCKET_LABEL[t.download_kind]].append(t)

    lines = [
        _BAR,
        _center("SOUNDCLOUD EXTENSION - SC-DIGGER EXPORT"),
        _BAR,
        "",
        "🎵 Generated by: sc-digger",
        f"📅 Export Date: {_now_str()}",
        f"📁 Folder Name: {folder_name}",
        "🌐 Website: https://soundcloud.com",
        "",
    ]
    for label in _ORDER:
        group = groups.get(label)
        if not group:
            continue
        lines += [_BAR, _center(f"FOLDER: {label.split(' ', 1)[1].upper()}"), _BAR, ""]
        lines += [_fmt_track_txt(t) for t in group]
        lines.append("")

    lines += [
        _BAR,
        _center("EXPORT SUMMARY"),
        _BAR,
        "",
        f"📊 Total Tracks Exported: {len(tracks)}",
        f"📁 Folder Name: {folder_name}",
        "🎵 Generated by: sc-digger",
        "",
        _BAR,
    ]
    return "\n".join(lines)


def send_telegram_document(cfg: Config, filename: str, content: str, chat_id: str | None = None) -> None:
    """Schickt die Export-Datei als herunterladbaren Anhang im Chat.

    Fehlen Token oder Chat, wird nur gewarnt und nichts gesendet; scheitert Telegram, wirft
    telegram_call wie bisher. Bei Erfolg schreibt die Funktion eine INFO-Zeile mit Dateiname,
    Byte-Größe und message_id, damit der Versand im Betriebslog belegbar ist.
    """
    token, chat = cfg.telegram_token, chat_id or cfg.telegram_chat_id
    if not token or not chat:
        log.warning("TELEGRAM_BOT_TOKEN/CHAT_ID fehlen – Export-Datei wird nicht verschickt")
        return
    daten = content.encode("utf-8")
    antwort = telegram_call(token, "sendDocument", timeout=30, data={"chat_id": chat},
                            files={"document": (filename, daten, "text/plain")})
    message_id = (antwort.get("result") or {}).get("message_id")
    log.info("Export-Anhang gesendet: %s (%d Bytes, message_id=%s)", filename, len(daten), message_id)


_HTML_TAG_RE = re.compile(r"<(/?)([a-zA-Z]+)(?:\s[^>]*)?>")
_DANGLING_ENTITY_RE = re.compile(r"&[a-zA-Z0-9#]*$")


def _truncate_telegram_html(text: str, limit: int = 1024) -> str:
    """Kürzt Telegram-HTML auf höchstens limit Zeichen, ohne Tags oder Entities aufzubrechen."""
    if len(text) <= limit:
        return text

    def _safe_prefix(raw: str, max_len: int) -> tuple[str, str]:
        cut = raw[:max_len]
        # Abgeschnittenes '<...' am Ende entfernen
        last_lt = cut.rfind("<")
        if last_lt > cut.rfind(">"):
            cut = cut[:last_lt]
        # Abgeschnittene HTML-Entity '&...' am Ende entfernen
        cut = _DANGLING_ENTITY_RE.sub("", cut)
        stack: list[str] = []
        for m in _HTML_TAG_RE.finditer(cut):
            is_close, name = bool(m.group(1)), m.group(2).lower()
            if is_close:
                if stack and stack[-1] == name:
                    stack.pop()
            else:
                stack.append(name)
        closing = "".join(f"</{tag}>" for tag in reversed(stack))
        return cut, closing

    max_len = limit
    for _ in range(4):
        cut, closing = _safe_prefix(text, max_len)
        if len(cut) + len(closing) <= limit:
            return cut + closing
        max_len = max(0, limit - len(closing))
    return re.sub(r"<[^>]+>", "", text)[:limit]


def send_telegram_photo(
    cfg: Config,
    photo_bytes: bytes | None,
    caption: str | None = None,
    *,
    chat_id: str | None = None,
    filename: str = "stats.png",
) -> None:
    """Schickt ein PNG mit HTML-Caption an Telegram.

    Fehlen Token oder Chat, wird nur geloggt (wie bei send_telegram_document). Ohne
    photo_bytes geht nur der Text raus. Telegram-Grenze: Captions dürfen 1024 Zeichen
    nicht überschreiten, danach folgt der volle Text als eigene Nachricht. Ein Fehler
    beim Foto darf den Aufrufer nicht abbrechen: dann wird der Text nachgeschickt.
    """
    token, chat = cfg.telegram_token, chat_id or cfg.telegram_chat_id
    if not token or not chat:
        log.warning("TELEGRAM_BOT_TOKEN/CHAT_ID fehlen – Statistik-Foto wird nicht verschickt")
        return
    if photo_bytes:
        short = _truncate_telegram_html(caption, 1024) if caption and len(caption) > 1024 else caption
        try:
            telegram_call(token, "sendPhoto", timeout=30,
                          data={"chat_id": chat, "caption": short, "parse_mode": "HTML"},
                          files={"photo": (filename, photo_bytes, "image/png")})
        except TelegramError as e:
            log.warning("sendPhoto fehlgeschlagen: %s", e)
            if caption:
                telegram_call(token, "sendMessage",
                              json={"chat_id": chat, "text": caption, "parse_mode": "HTML"})
            return
        if caption and len(caption) > 1024:
            telegram_call(token, "sendMessage",
                          json={"chat_id": chat, "text": caption, "parse_mode": "HTML"})
    elif caption:
        telegram_call(token, "sendMessage",
                      json={"chat_id": chat, "text": caption, "parse_mode": "HTML"})


def send_telegram_voice(
    cfg: Config,
    voice_path: Path,
    caption: str | None = None,
    *,
    chat_id: str | None = None,
) -> None:
    """Sendet eine Audiodatei als Voice-Message (Telegram-Methode sendVoice),
    nach dem Muster von send_telegram_photo: multipart-Versand mit
    data={"chat_id": ..., "caption": ...} und files={"voice":
    (name, filehandle, "audio/ogg")}. chat_id-Parameter überschreibt
    cfg.telegram_chat_id (für Tests).
    Ohne Token/Chat-ID: nur Log-Meldung, kein Versand.
    TelegramError wird NICHT abgefangen, sondern geworfen (Behandler:
    preview_reply)."""
    token, chat = cfg.telegram_token, chat_id or cfg.telegram_chat_id
    if not token or not chat:
        log.warning("TELEGRAM_BOT_TOKEN/CHAT_ID fehlen – Voice-Nachricht wird nicht verschickt")
        return
    path = Path(voice_path)
    with open(path, "rb") as fh:
        telegram_call(
            token,
            "sendVoice",
            timeout=60,
            data={"chat_id": chat, "caption": caption or ""},
            files={"voice": (path.name, fh, "audio/ogg")},
        )


def send_kaufliste(cfg: Config, *, dry_run: bool = False, chat_id: str | None = None) -> None:
    """Liest store_items aus der DB, formatiert als Telegram-Nachricht.
    Format pro Eintrag: "🛒 <Artist> – <Title>\n   → <purchase_title or 'Kaufen'>: <purchase_url>"
    Maximal cfg["digest"].get("kaufliste_max_items", 30) Einträge, neueste zuerst (last_seen DESC).
    Sendet via output.telegram_call(token, "sendMessage", json={...}), auch ohne Token
    (telegram_call meldet das als TelegramError, ohne Token im Text).
    Bei 0 Einträgen: kurze Meldung "Kaufliste ist leer."
    dry_run=True: nur auf stdout ausgeben, kein telegram_call."""
    from .db import TrackDB
    import html

    db_path = cfg["state"]["track_db_path"]
    with TrackDB(db_path) as db:
        items = db.get_store_items()

    limit = 30
    if "digest" in cfg.raw and isinstance(cfg.raw["digest"], dict):
        limit = cfg.raw["digest"].get("kaufliste_max_items", 30)
    items = items[:limit]

    if not items:
        chunks = ["Kaufliste ist leer."]
    else:
        entries = []
        for it in items:
            artist = html.escape(it.get("artist") or "")
            title = html.escape(it.get("title") or "")
            p_title = html.escape(it.get("purchase_title") or "Kaufen")
            url = html.escape(it.get("purchase_url") or "")
            entries.append(f"🛒 {artist} – {title}\n   → {p_title}: {url}")

        chunks = []
        current_chunk: list[str] = []
        current_len = 0
        MAX_MSG_LEN = 4000

        for entry in entries:
            added_len = len(entry) + (2 if current_chunk else 0)
            if current_chunk and (current_len + added_len > MAX_MSG_LEN):
                chunks.append("\n\n".join(current_chunk))
                current_chunk = [entry]
                current_len = len(entry)
            else:
                current_chunk.append(entry)
                current_len += added_len
        if current_chunk:
            chunks.append("\n\n".join(current_chunk))

    if dry_run:
        for chunk in chunks:
            print(re.sub(r"<[^>]+>", "", chunk))
        return

    token = cfg.telegram_token or ""
    chat = chat_id or cfg.telegram_chat_id or ""

    for chunk in chunks:
        payload: dict[str, Any] = {
            "chat_id": chat,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        telegram_call(token, "sendMessage", json=payload)


def send_scout_error(
    cfg: Config,
    source: str,
    message: str,
    *,
    chat_id: str | None = None,
) -> None:
    """Meldet den Fehler einer Scout-Quelle per Telegram.

    Die Nachricht nennt die Quelle, damit im Digest erkennbar ist, welcher Scout
    ausgefallen ist. Fehler von telegram_call werden wie bei send_kaufliste nicht
    abgefangen; der Aufrufer entscheidet, ob er den Lauf fortsetzt.
    """
    token = cfg.telegram_token or ""
    chat = chat_id or cfg.telegram_chat_id or ""
    text = f"⚠️ Scout {source} fehlgeschlagen: {_esc(message)}"
    payload: dict[str, Any] = {
        "chat_id": chat,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    telegram_call(token, "sendMessage", json=payload)


def send_scout_digest(
    cfg: Config,
    items: list[dict[str, Any]],
    *,
    max_items: int = 5,
    chat_id: str | None = None,
) -> None:
    """Sendet den Digest-Block „🛒 Neu bei Bandcamp/Beatport".

    items sind die in diesem Lauf neu in store_items geschriebenen Einträge
    (neueste zuerst). Es werden höchstens max_items gezeigt. Bei leerer Liste
    wird nichts gesendet.
    """
    if not items:
        return

    entries = []
    for it in items[:max_items]:
        artist = _esc(it.get("artist") or "")
        title = _esc(it.get("title") or "")
        p_title = _esc(it.get("purchase_title") or "Kaufen")
        url = html.escape(it.get("purchase_url") or "")
        entries.append(f"🛒 {artist} – {title}\n   → {p_title}: {url}")

    text = "🛒 Neu bei Bandcamp/Beatport\n\n" + "\n\n".join(entries)
    token = cfg.telegram_token or ""
    chat = chat_id or cfg.telegram_chat_id or ""
    payload: dict[str, Any] = {
        "chat_id": chat,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    telegram_call(token, "sendMessage", json=payload)
