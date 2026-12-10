"""Telegram-Bot-Listener für On-Demand-Checks: Playlist oder Track-Station (Algorithmus).

Läuft dauerhaft neben dem täglichen Cron-Job. Reagiert nur auf Nachrichten aus dem
konfigurierten TELEGRAM_CHAT_ID (kein offener Bot). Schickt man einen SoundCloud-Link,
bekommt man den kompletten Playlist-Inhalt bzw. die "Station" (das, was SoundCloud
per Algorithmus zu einem Track als Radio vorschlägt) zurück – gleiches Format wie
der tägliche Digest (Chat-Nachricht + Export-Datei), aber ohne Perzentil-Filter.

Wichtig für den Betrieb: Der Bot ist Hauptprozess des Containers. Beendet er sich,
stirbt auch der Cron für den täglichen Lauf. Deshalb beendet er sich nie von selbst,
auch nicht bei fehlenden Zugangsdaten oder Telegram-Ausfällen.
"""
from __future__ import annotations

import html
import inspect
import logging
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .curator import MAX_CANDIDATES, candidates_file, candidates_from_counts, write_candidates
from .db import TrackDB, log_activity
from .harmonic import compatible_keys, find_mix_candidates, format_mix_list
from .heartbeat import STATUS_AUS, STATUS_FEHLER, HeartbeatThread
from .main import run_link
from .models import Config
from .output import TelegramError, parse_feedback_callback, telegram_call, telegram_download
from .output import State, send_telegram_voice
from . import mixesdb, output, preview, rekordbox
from .cleanup import audit_inbox_duplicates, format_duplicate_report
from .fingerprint import compute_fingerprint, decode_fingerprint, encode_fingerprint
from .preview import extract_preview_from_url
from .redact import install_redacting_logging
from .runlock import RunLockBusy, run_lock
from .similarity import SIMILAR_FAILED, build_similar_by_track, build_similar_reply
from .soundcloud import SoundCloudClient, SoundCloudError
from .stats import calculate_stats, format_stats
from .web.configedit import save_local
from .web.today import collect_today

log = logging.getLogger("sc_digger.bot")

URL_RE = re.compile(r"https?://(?:on\.)?(?:www\.|m\.)?soundcloud\.com/\S+", re.I)

MIX_USAGE = "Aufruf: /mix <Camelot-Key> <BPM> [Toleranz], z. B. /mix 5A 155 oder /mix 8B 160 2"
SET_USAGE = (
    "Nutzung: /set <Suchtext> — z. B. /set Robert Natus Schranz Total.\n"
    "Danach /set 2 für den zweiten Treffer der Liste."
)
SET_MAX_TREFFER = 5      # Treffer der Suche in der Antwort
SET_MAX_ZEILEN = 25      # Zeilen der Tracklist in der Antwort
SET_STATE: dict[str, list[str]] = {}   # chat_id -> letzte Treffertitel
STATS_USAGE = "Aufruf: /stats [Tage (1–365, Standard: 7)]"
PREVIEW_USAGE = "Aufruf: /preview <Suchtext oder id oder sc:<SoundCloud-ID>>"
SIMILAR_USAGE = "Aufruf: /similar <SoundCloud-Link | Track-ID>"
SIMILAR_TRACK_NOT_FOUND = "Track nicht in der Datenbank gefunden."
SIMILAR_NO_FEATURES = "Für diesen Track liegen weder Embeddings noch Fingerprints vor."
REJECTED_USAGE = "Aufruf: /rejected [Anzahl (1–100, Standard: 10)]"
RETRY_USAGE = "Aufruf: /retry <id>"
DUPLICATE_USAGE = "Aufruf: /is_duplicate <SoundCloud-ID> [Notiz]"
NOT_DUPLICATE_USAGE = "Aufruf: /not_duplicate <SoundCloud-ID> [Notiz]"

# Länge des temporären Snippets für die /similar-Suche: SoundCloud-Stream-Previews sind
# rund 30 s lang, mehr käme aus der Download-Quelle ohnehin nicht.
SIMILAR_FETCH_DURATION_S = 30.0

SYNC_XML_DISABLED = "Rekordbox-XML ist abgeschaltet (rekordbox.xml_enabled)."
SYNC_XML_FAILED = "Rekordbox-XML konnte nicht geschrieben werden, siehe Container-Log."

# Befehle nach denselben Bereichen wie die Navigation des Dashboards (#600), damit Bot und Web
# gleich heißen. Die Zeilen sind wortgleich zur früheren flachen Liste; Akzeptanztests prüfen sie.
HELP_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Start", (
        "/heute -> offene Aufgaben: unbewertete Vorschläge, Gates, neu verfügbare Tracks",
        "/stats [Tage] -> Statistiken über Scans, Inbox und Feedback",
    )),
    ("Entdecken", (
        "/kaufliste -> zeigt die aktuelle Kaufliste offener Store-Tracks",
        "/curator_mining -> Profile aus 👍-Tracks vorschlagen",
        "/preview &lt;Suchtext oder id&gt; -> 20s-Snippet eines heruntergeladenen Tracks als Sprachnachricht",
        "/preview sc:&lt;SoundCloud-ID&gt; -> 20s-Snippet direkt aus dem SoundCloud-Stream (nicht heruntergeladen)",
        "/similar &lt;SoundCloud-Link | Track-ID&gt; -> Top-5 ähnliche Aufnahmen aus der Sammlung",
    )),
    ("Eingang", (
        "/rejected [Anzahl] -> zuletzt abgelehnte Downloads aus der Quarantäne",
        "/retry &lt;id&gt; -> abgelehnten Track zur erneuten Prüfung freigeben",
        "/cleanup_inbox -> Dubletten in der Inbox auflisten (nur lesend)",
    )),
    ("Bibliothek", (
        "/is_duplicate &lt;SoundCloud-ID&gt; [Notiz] -> Track als schon vorhanden markieren (Matcher-Fehler)",
        "/not_duplicate &lt;SoundCloud-ID&gt; [Notiz] -> Track trotz Matcher-Treffer freigeben",
    )),
    ("Auflegen", (
        "/mix 5A 155 -> harmonisch passende Tracks aus der Sammlung (±3 BPM)",
        "/sync_xml -> Rekordbox-XML der Inbox sofort neu schreiben",
    )),
)

HELP_TEXT = (
    "sc-digger Bot\n\n"
    "Schick mir einen SoundCloud-Link oder eine Audiodatei:\n"
    "• Playlist/Set-Link -> ich zeige dir alle Tracks der Playlist\n"
    "• einzelner Track-Link -> ich zeige dir die 'Station' dazu "
    "(das, was der SoundCloud-Algorithmus als Radio vorschlägt)\n"
    "• Audio-/Sprachnachricht -> die Top-5 ähnlichen Aufnahmen aus der Sammlung\n\n"
    "Befehle nach Bereich (wie im Dashboard):\n"
    + "\n".join(
        f"<b>{name}</b>\n" + "\n".join(f"• {zeile}" for zeile in zeilen) + "\n"
        for name, zeilen in HELP_SECTIONS
    )
    # /set steht nicht in HELP_SECTIONS: Akzeptanztest #610 nagelt deren Befehlslisten fest.
    + "\n<b>Setlisten</b>\n"
    "/set &lt;Suchtext&gt; -> MixesDB-Setlist suchen und fehlende Tracks anzeigen\n"
    "/set &lt;Nummer&gt; -> Tracklist des gefundenen Sets anzeigen (z. B. /set 2)\n"
    + "\nKein täglicher Filter, du bekommst die volle Liste mit Stats und Download-Einordnung."
)


def _send_text(cfg: Config, chat_id: str, text: str,
               reply_markup: dict | None = None) -> None:
    """Sendet text per sendMessage an chat_id, zunächst mit parse_mode='HTML'.
    Scheitert Telegram am HTML (Status 400 bzw. Entity-Parsing-Fehler), wird die Nachricht
    ohne parse_mode als reiner Text erneut gesendet, damit der Bot nie stumm bleibt."""
    base = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_markup:
        base["reply_markup"] = reply_markup
    try:
        telegram_call(cfg.telegram_token, "sendMessage",
                      json={**base, "parse_mode": "HTML"})
    except TelegramError as e:
        if "400" not in str(e) and "parse entities" not in str(e):
            raise
        log.warning("HTML-Versand fehlgeschlagen (%s), sende als Klartext erneut", e)
        telegram_call(cfg.telegram_token, "sendMessage", json=base)


def handle_kaufliste_command(cfg: Config, chat_id: str | None = None) -> None:
    """Bearbeitet den /kaufliste-Befehl und sendet die aktuelle Kaufliste."""
    target_chat = chat_id or cfg.telegram_chat_id or ""
    try:
        if chat_id is not None:
            output.send_kaufliste(cfg, chat_id=chat_id)
        else:
            output.send_kaufliste(cfg)
    except Exception:
        log.exception("Fehler beim Senden der Kaufliste")
        if target_chat:
            _send_text(cfg, target_chat, "Kaufliste fehlgeschlagen, siehe Container-Log.")


class CuratorMiningResult(str):
    """Formatierter Text plus Kandidaten für die Inline-Buttons; bleibt als str nutzbar."""

    candidates: list[tuple[str, str, int]]

    def __new__(cls, text: str, candidates: list[tuple[str, str, int]]) -> "CuratorMiningResult":
        obj = super().__new__(cls, text)
        obj.candidates = candidates
        return obj


def _permalink_slug(permalink: str | None) -> str:
    """SoundCloud-URL oder Permalink -> reiner Slug (klein, ohne Domain und Slashes)."""
    value = str(permalink or "").strip().lower()
    if not value:
        return ""
    # Kein Substring-Test auf die Domain (CodeQL: unvollständige Sanitisierung, z. B.
    # "soundcloud.com.evil.tld"). Enthält der Wert einen Pfad, zerlegt urlparse ihn in Host+Pfad.
    if "://" in value or "/" in value:
        value = urlsplit(value if "://" in value else f"https://{value}").path
    value = value.split("?", 1)[0].split("#", 1)[0].strip("/")
    return value.split("/", 1)[0] if value else ""


def _known_account_slugs(cfg: Config) -> set[str]:
    """Slugs aller bereits gefolgten und als Referenz hinterlegten Accounts."""
    search_cfg = cfg.raw.get("search") or {}
    known: set[str] = set()
    for item in (search_cfg.get("followed_users") or []) + (search_cfg.get("reference_accounts") or []):
        slug = _permalink_slug(item)
        if slug:
            known.add(slug)
    return known


def curator_follow_callback_data(permalink: str) -> str:
    """Callback-Data 'cf:<slug>' für einen Curator-Button (Telegram-Grenze: 64 Byte)."""
    slug = _permalink_slug(permalink)
    if not slug or len(slug) > 60:
        raise ValueError(f"Kein gültiger SoundCloud-Permalink: {permalink!r}")
    return f"cf:{slug}"


def parse_curator_follow_callback(data: str | None) -> str | None:
    """Callback-Data 'cf:<slug>' -> Slug; None bei fremdem Präfix oder ungültigen Daten."""
    try:
        if not isinstance(data, str):
            return None
        text = data.strip()
        if not text.startswith("cf:"):
            return None
        slug = _permalink_slug(text[3:])
        if not slug or len(slug) > 60:
            return None
        return slug
    except Exception:
        return None


def curator_mining_keyboard(candidates: list[tuple[str, str, int]]) -> dict | None:
    """Inline-Keyboard mit einem Follow-Button je Kandidat (permalink, display_name, count)."""
    if not candidates:
        return None
    rows: list[list[dict]] = []
    for permalink, display_name, _count in candidates:
        slug = _permalink_slug(permalink)
        if not slug:
            continue
        label = str(display_name or slug).strip() or slug
        rows.append([{
            "text": f"➕ {label}",
            "callback_data": curator_follow_callback_data(slug),
        }])
    return {"inline_keyboard": rows} if rows else None


def add_user_to_followed_config(cfg: Config, permalink: str) -> bool:
    """Trägt den Account dauerhaft in search.followed_users der lokalen Override-Datei ein.
    True nur bei einem neuen, gespeicherten Eintrag; wirft nie."""
    try:
        slug = _permalink_slug(permalink)
        if not slug:
            return False
        if slug in _known_account_slugs(cfg):
            return False

        local_env = os.environ.get("SC_DIGGER_CONFIG_LOCAL")
        local_path = Path(local_env) if local_env else None
        if local_path is None:
            log.warning("SC_DIGGER_CONFIG_LOCAL nicht gesetzt – %s nicht gespeichert", slug)
            return False

        search_cfg = cfg.raw.setdefault("search", {})
        followed = list(search_cfg.get("followed_users") or [])
        followed.append(f"https://soundcloud.com/{slug}")

        local_doc: dict = {}
        if local_path.is_file():
            text = local_path.read_text(encoding="utf-8")
            if text.strip():
                parsed = yaml.safe_load(text)
                if isinstance(parsed, dict):
                    local_doc = parsed
        local_search = local_doc.get("search")
        if not isinstance(local_search, dict):
            local_search = {}
        local_search["followed_users"] = followed
        local_doc["search"] = local_search

        save_local(local_path, local_doc)
        search_cfg["followed_users"] = followed
        cfg.raw["search"] = search_cfg
        return True
    except Exception:
        log.exception("Account %r konnte nicht in Followed Users gespeichert werden", permalink)
        return False


def _artist_slug(name: str | None) -> str:
    """Künstlername -> vermuteter SoundCloud-Permalink-Slug (klein, mit Bindestrichen).

    Die Track-DB speichert keinen Profil-Link. Für den Follow-Button wird der Name
    deshalb in die übliche Permalink-Form gebracht; zu lange oder unbrauchbare Namen
    bekommen keinen Button (Telegram-Grenze für callback_data: 64 Byte).
    """
    text = str(name or "").strip().lower()
    for src, dst in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(src, dst)
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return slug if 0 < len(slug) <= 60 else ""


def run_curator_mining(sc, cfg: Config) -> str:
    """Aggregiert Liker/Reposter über alle 👍-Tracks und Künstler aus der Sammlung,
    filtert bekannte Accounts, gibt formatierten Text zurück. Kein Telegram-Aufruf
    (macht der Bot-Handler)."""
    track_db_path = cfg.raw.get("state", {}).get("track_db_path")
    if not track_db_path:
        return "Keine neuen Curator-Vorschläge."

    cm_cfg = cfg.raw.get("curator_mining") or {}
    min_appearances = int(cm_cfg.get("min_appearances", 2))
    max_likers = int(cm_cfg.get("max_likers_per_track", 50))
    min_collection_tracks = int(cm_cfg.get("min_collection_tracks", 3))

    with TrackDB(track_db_path) as db:
        sc_ids = db.get_liked_sc_ids()
        collection_artists = db.get_top_collection_artists(min_tracks=min_collection_tracks)

    known = _known_account_slugs(cfg)
    # Sammlungs-Kandidaten werden als Slug verglichen, gefolgte Accounts stehen teils
    # als URL, teils als reiner Name in der Config.
    known |= {_artist_slug(item) for item in list(known)}

    counter: Counter[str] = Counter()
    usernames: dict[str, str] = {}
    original_permalinks: dict[str, str] = {}

    for sc_id in sc_ids:
        likers = sc.get_likers(sc_id, max_results=max_likers) or []
        reposters = sc.get_reposters(sc_id, max_results=max_likers) or []
        for u in likers + reposters:
            permalink = u.get("permalink")
            if not permalink:
                continue
            p_clean = str(permalink).strip().rstrip("/").split("/")[-1]
            p_lower = p_clean.lower()
            if p_lower in known:
                continue
            counter[p_lower] += 1
            if p_lower not in original_permalinks:
                original_permalinks[p_lower] = p_clean
            if p_lower not in usernames:
                usernames[p_lower] = u.get("username") or p_clean

    candidates = candidates_from_counts(counter, min_appearances=min_appearances,
                                        limit=len(counter))
    try:
        write_candidates(candidates_file(cfg.raw), candidates[:MAX_CANDIDATES])
    except (OSError, KeyError, TypeError):
        log.warning("Curator-Kandidaten konnten nicht gespeichert werden")

    max_display = MAX_CANDIDATES
    sections: list[str] = []
    button_candidates: list[tuple[str, str, int]] = []

    if candidates:
        lines = ["🔍 Curator-Vorschläge (aus gelikten Tracks)", ""]
        for p_lower, count in candidates[:max_display]:
            permalink = original_permalinks[p_lower]
            username = usernames.get(p_lower, permalink)
            lines.append(f"• {html.escape(username)} (soundcloud.com/{permalink}) – {count}× gesehen")
            button_candidates.append((p_lower, username, count))

        if len(candidates) > max_display:
            lines.append(f"… und {len(candidates) - max_display} weitere")
        sections.append("\n".join(lines))

    if collection_artists:
        lines = ["📚 Sammlungs-Favoriten (häufige Artists deiner Sammlung)", ""]
        seen = {p_lower for p_lower, _count in candidates}
        shown = 0
        for artist_name, count in collection_artists[:max_display]:
            slug = _artist_slug(artist_name)
            if not slug or slug in known or slug in seen:
                continue
            lines.append(f"• {html.escape(artist_name)} (soundcloud.com/{slug}) – {count} Tracks")
            button_candidates.append((slug, artist_name, count))
            seen.add(slug)
            shown += 1
        if shown:
            sections.append("\n".join(lines))

    if not sections:
        return "Keine neuen Curator-Vorschläge."

    return CuratorMiningResult("\n\n".join(sections), button_candidates)


def mix_reply(cfg: Config, text: str) -> str:
    """Antwort auf "/mix <key> <bpm> [toleranz]" (auch "/mix@botname …").
    Wörter nach dem Befehl: genau 2 oder 3, sonst MIX_USAGE.
    Key ungültig (compatible_keys wirft ValueError), BPM oder Toleranz keine Zahl, BPM außerhalb 60–250
    oder Toleranz nicht in (0, 20] -> MIX_USAGE. Komma als Dezimaltrenner erlaubt ("157,5"). Toleranz Standard 3.0.
    Sonst: TrackDB(cfg["state"]["track_db_path"]) öffnen,
    find_mix_candidates(db, key, bpm, bpm_tolerance=tol, limit=30), Ergebnis von
    format_mix_list(key, bpm, recs, bpm_tolerance=tol) mit html.escape(..., quote=False) zurückgeben
    (der Bot sendet mit parse_mode HTML). Fehler beim DB-Zugriff werden NICHT hier abgefangen."""
    parts = text.strip().split()
    if not parts or parts[0].split("@")[0].lower() != "/mix":
        return MIX_USAGE
    args = parts[1:]
    if len(args) not in (2, 3):
        return MIX_USAGE

    try:
        compatible_keys(args[0])
    except ValueError:
        return MIX_USAGE
    key = args[0]

    try:
        bpm = float(args[1].replace(",", "."))
    except ValueError:
        return MIX_USAGE
    if not (60.0 <= bpm <= 250.0):
        return MIX_USAGE

    if len(args) == 3:
        try:
            tol = float(args[2].replace(",", "."))
        except ValueError:
            return MIX_USAGE
        if not (0.0 < tol <= 20.0):
            return MIX_USAGE
    else:
        tol = 3.0

    track_db_path = cfg["state"]["track_db_path"]
    with TrackDB(track_db_path) as db:
        recs = find_mix_candidates(db, key, bpm, bpm_tolerance=tol, limit=30)
    result = format_mix_list(key, bpm, recs, bpm_tolerance=tol)
    return html.escape(result, quote=False)


def preview_stream_reply(cfg: Config, sc_id: int, chat_id: str | None = None) -> str | None:
    """Stream-Preview für einen SoundCloud-Track senden. Wirft nie.

    Aktiv nur, wenn cfg preview.stream_enabled. Bei Erfolg wird send_telegram_voice
    mit einer temporären OGG-Datei aufgerufen (tempfile, danach immer löschen) und
    None zurückgegeben. Sonst eine Klartext-Fehlermeldung: deaktiviert, kein
    Stream-Preview verfügbar, Verarbeitung fehlgeschlagen. Keine Exception in den
    Bot-Loop, keine Secrets in den Texten.
    """
    try:
        if not cfg["preview"]["stream_enabled"]:
            return "Stream-Preview ist deaktiviert (preview.stream_enabled: false)."

        try:
            stream_url = SoundCloudClient().preview_url(int(sc_id))
        except Exception as e:
            log.warning("Stream-Preview-URL für %s nicht ermittelbar: %s", sc_id, e)
            return "Stream-Preview konnte nicht ermittelt werden."

        if not stream_url:
            return f"kein Stream-Preview für SoundCloud-ID {sc_id} verfügbar."

        out_ogg = Path(tempfile.gettempdir()) / f"sc-digger-stream-{int(sc_id)}.ogg"
        try:
            if not extract_preview_from_url(
                stream_url, out_ogg, start_s=0.0, duration_s=20.0, bitrate_kbps=64
            ):
                return "Stream-Preview konnte nicht erstellt werden (ffmpeg-Fehler)."
            send_telegram_voice(cfg, out_ogg, caption=f"SoundCloud {sc_id}", chat_id=chat_id)
            return None
        except TelegramError as e:
            return f"Stream-Preview konnte nicht gesendet werden: {e}."
        finally:
            try:
                if out_ogg.is_file():
                    out_ogg.unlink()
            except OSError:
                pass
    except Exception:
        log.exception("Unerwarteter Fehler bei der Stream-Preview")
        return "Stream-Preview fehlgeschlagen, siehe Container-Log."


def preview_reply(cfg: Config, text: str, chat_id: str | None = None) -> str | None:
    """Antwort auf '/preview <Argument>'. Muster: stats_reply. Sendet NIE selbst
    Textnachrichten; Rückgabe ist der Text, den handle_message per _send_text
    schickt, oder None, wenn die Voice-Message bereits gesendet wurde.
    1. Fehlendes Argument -> PREVIEW_USAGE. (Alles außer reinen Ziffern ist
       Suchtext; reine Ziffern sind die lokale Track-id.)
    2. Reine Ziffern -> lokale Track-id: TrackDB.get_track_by_id(int).
       Kein Treffer -> "Kein Track mit id <id> in der Track-DB."
    3. Sonst Suchtext: TrackDB.search_tracks(arg). Kein Treffer ->
       "Kein Treffer für '<arg>'."; mehrere Treffer -> Liste mit max. 5 Zeilen
       "<id>: <artist> – <title>", bei mehr als 5 Treffern die Zeile
       "… und weitere, bitte genauer suchen"; Hinweis: "Mit /preview <id>
       senden." (id = lokale Track-DB-id.) Genau ein Treffer -> weiter mit 4.
    4. Datei (TrackRecord.path) existiert nicht ->
       "Datei nicht gefunden: <pfad>."
    5. extract_preview(input_path, out_ogg, start_s=None, duration_s=20.0,
       bitrate_kbps=64) -> False (Zieldatei in tempfile.gettempdir(),
       Aufräumen im finally) -> "Preview konnte nicht erstellt werden
       (ffmpeg-Fehler)."
    6. Erfolg: send_telegram_voice(cfg, out_ogg,
       caption="<artist> – <title>", chat_id=chat_id), danach temporäre
       OGG-Datei löschen; Rückgabe None.
       TelegramError beim Versand -> "Preview konnte nicht gesendet werden:
       <Fehlermeldung ohne Token>."
    Wirft in keinem Fall (keine Exception an den Bot-Loop)."""
    try:
        parts = text.strip().split()
        arg = " ".join(parts[1:]).strip() if len(parts) > 1 else ""
        if not arg:
            return PREVIEW_USAGE

        if arg.startswith("sc:"):
            digits = arg[3:]
            if not digits.isdigit():
                return PREVIEW_USAGE
            sig = inspect.signature(preview_stream_reply)
            if "chat_id" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return preview_stream_reply(cfg, int(digits), chat_id=chat_id)
            return preview_stream_reply(cfg, int(digits))

        track_db_path = cfg["state"]["track_db_path"]
        try:
            with TrackDB(track_db_path) as db:
                if arg.isdigit():
                    rec = db.get_track_by_id(int(arg))
                    recs = [rec] if rec is not None else []
                else:
                    recs = db.search_tracks(arg)
        except Exception as e:
            log.warning("Preview-Suche fehlgeschlagen für %r: %s", arg, e)
            return "Preview konnte nicht erstellt werden (Datenbankfehler)."

        if arg.isdigit() and not recs:
            return f"Kein Track mit id {arg} in der Track-DB."
        if not recs:
            return f"Kein Treffer für '{arg}'."
        if len(recs) > 1:
            lines = [f"{rec.id}: {rec.artist} – {rec.title}" for rec in recs[:5]]
            if len(recs) > 5:
                lines.append("… und weitere, bitte genauer suchen")
            lines.append("Mit /preview <id> senden.")
            return "\n".join(lines)

        rec = recs[0]
        audio_path = Path(rec.path)
        if not audio_path.is_file():
            return f"Datei nicht gefunden: {rec.path}."

        out_ogg = Path(tempfile.gettempdir()) / f"sc-digger-preview-{rec.id}.ogg"
        try:
            prev_cfg = cfg.raw.get("preview") or {}
            duration_s = float(prev_cfg.get("duration_s", 20.0))
            riser_s = float(prev_cfg.get("riser_s", 5.0))
            kwargs = {
                "start_s": None,
                "duration_s": duration_s,
                "bitrate_kbps": 64,
            }
            sig = inspect.signature(preview.extract_preview)
            if "riser_s" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                kwargs["riser_s"] = riser_s

            ok = preview.extract_preview(audio_path, out_ogg, **kwargs)
            if not ok:
                return "Preview konnte nicht erstellt werden (ffmpeg-Fehler)."
            try:
                output.send_telegram_voice(
                    cfg, out_ogg, caption=f"{rec.artist} – {rec.title}", chat_id=chat_id
                )
            except TelegramError as e:
                return f"Preview konnte nicht gesendet werden: {e}."
            return None
        finally:
            try:
                if out_ogg.is_file():
                    out_ogg.unlink()
            except OSError:
                pass
    except Exception:
        log.exception("Unerwarteter Fehler bei /preview")
        return "Preview fehlgeschlagen, siehe Container-Log."


def _fetch_audio_via_soundcloud(url: str, dest: Path) -> Path:
    """Standard-Audiobeschaffung für /similar: Track auflösen, Stream-Quelle holen und
    daraus ein temporäres OGG an dest schreiben. Nutzt die vorhandenen Helfer
    (SoundCloudClient, preview.extract_preview_from_url), lädt also nichts in die Sammlung.
    Wirft bei Fehlern; der Aufrufer loggt und antwortet mit dem Standard-Fehlertext."""
    sc = SoundCloudClient()
    track = sc.resolve_track(url)
    stream_url = sc.preview_url(int(track.id))
    if not stream_url:
        raise SoundCloudError(f"keine Stream-Quelle für {url}")
    if not extract_preview_from_url(
        stream_url, dest, start_s=0.0, duration_s=SIMILAR_FETCH_DURATION_S, bitrate_kbps=64
    ):
        raise RuntimeError(f"Audio für {url} nicht extrahierbar")
    return dest


def _compute_fingerprint_values(path: Path) -> list[int] | None:
    """Fingerprint-Rohwerte einer Datei als Liste oder None. Die Fehlerdetails (fpcalc
    fehlt, kaputtes Audio) loggt bereits fingerprint.compute_fingerprint."""
    fp = compute_fingerprint(Path(path))
    return list(fp.values) if fp is not None else None


def similar_reply_from_track_id(db: TrackDB, track_id: int, *, top_n: int = 5) -> str:
    """Ähnlichkeitssuche für einen existierenden Track aus der Track-DB:
    1. get_track_by_id(track_id) -> None: SIMILAR_TRACK_NOT_FOUND
    2. Versuch klangliche Suche per Embeddings: build_similar_by_track(db, track_id, top_n=top_n)
    3. Liefert build_similar_by_track None (kein Embedding vorhanden):
       Fallback auf Chromaprint, falls track.fingerprint vorhanden:
       values = decode_fingerprint(track.fingerprint)
       Antwort = build_similar_reply(db, values, top_n=top_n)
       (Liefert der Track selbst BER <= MAX_BER, wird er in find_similar automatisch gefiltert)
       Liegt auch kein Fingerprint vor: SIMILAR_NO_FEATURES
    Wirft nie, fängt DB-Fehler ab und liefert SIMILAR_FAILED.
    """
    try:
        track = db.get_track_by_id(track_id)
        if track is None:
            return SIMILAR_TRACK_NOT_FOUND

        emb_reply = build_similar_by_track(db, track_id, top_n=top_n)
        if emb_reply is not None:
            return emb_reply

        if track.fingerprint:
            values = decode_fingerprint(track.fingerprint)
            if values:
                return build_similar_reply(db, values, top_n=top_n)

        return SIMILAR_NO_FEATURES
    except Exception:
        log.exception("Fehler bei der Ähnlichkeitssuche für Track-ID %s", track_id)
        return SIMILAR_FAILED


def similar_reply_from_url(
    cfg: Config,
    db: TrackDB,
    url: str,
    *,
    fetch_audio=None,
    compute_fp=None,
    top_n: int = 5,
) -> str:
    """„Mehr davon“ zu einem SoundCloud-Link: Audio temporär besorgen, Fingerprint rechnen,
    Top-5 ähnliche Aufnahmen als Text liefern (gleiche Antwort wie bei einer Datei).

    Prüft vor dem Download, ob db.get_track_by_source_url(url) einen Track liefert
    und build_similar_by_track(db, track.id, top_n=top_n) nicht None ist.
    In diesem Fall wird das klangliche Embedding-Ergebnis sofort zurückgegeben (kein Audio-Fetch).
    Andernfalls unverändert Fallback auf den bestehenden Download- und Chromaprint-Weg.

    fetch_audio(url, dest_path) und compute_fp(path) sind injizierbar (Tests); ohne Übergabe
    laufen die Standard-Helfer _fetch_audio_via_soundcloud und _compute_fingerprint_values.
    Bei Download-/Fingerprint-Fehler: loggen und SIMILAR_FAILED (kein Raise). Die temporäre
    Datei wird in jedem Fall entfernt, damit der Container nicht vollläuft.

    cfg bleibt in der Signatur (Issue-Schnittstelle, einheitlich zu den anderen Bot-Antworten),
    die Standard-Helfer kommen ohne Konfiguration aus.
    """
    try:
        track = db.get_track_by_source_url(url)
        if track is not None:
            emb_reply = build_similar_by_track(db, track.id, top_n=top_n)
            if emb_reply is not None:
                return emb_reply
    except Exception:
        log.exception("Fehler beim Prüfen vorhandener Embeddings für URL %s", url)

    fetch = fetch_audio if fetch_audio is not None else _fetch_audio_via_soundcloud
    compute = compute_fp if compute_fp is not None else _compute_fingerprint_values

    tmp: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="sc-digger-similar-", suffix=".audio")
        os.close(fd)
        tmp = Path(tmp_name)
        fetch(url, tmp)
        values = compute(tmp)
        if not values:
            log.warning("Kein Fingerprint für %s (Quelle %s)", tmp, url)
            return SIMILAR_FAILED
        return build_similar_reply(db, list(values), top_n=top_n)
    except Exception:
        log.exception("Ähnliche Aufnahmen zu %s nicht ermittelbar", url)
        return SIMILAR_FAILED
    finally:
        if tmp is not None:
            try:
                if tmp.is_file():
                    tmp.unlink()
            except OSError:
                pass


def _download_telegram_audio(cfg: Config, file_id: str, dest: Path) -> Path:
    """Lädt eine von Telegram gesendete Audiodatei nach dest.

    Erst getFile über `output.telegram_call` (Bot-Methode), dann die Rohbytes über
    `output.telegram_download`. Beide Wege werfen TelegramError ohne Token in der Meldung.
    """
    info = telegram_call(cfg.telegram_token, "getFile", http="get", params={"file_id": file_id})
    file_path = (info.get("result") or {}).get("file_path")
    if not file_path:
        raise TelegramError("getFile: Telegram lieferte keinen file_path")
    return telegram_download(cfg.telegram_token, file_path, dest)


def similar_reply_from_audio(cfg: Config, db: TrackDB, audio_path: Path, *, top_n: int = 5) -> str:
    """„Mehr davon“ zu einer an den Bot gesendeten Audio-Datei.

    Fingerprint über den Standard-Helfer (_compute_fingerprint_values -> compute_fingerprint),
    danach dieselbe Antwort wie beim Link-Weg (build_similar_reply).
    Findet db.find_by_fingerprint(...) einen Track, für den build_similar_by_track(db, t.id, top_n=top_n)
    nicht None liefert, wird dieses bevorzugt. Andernfalls unverändert build_similar_reply(db, list(values), top_n=top_n).
    Jeder Fehler (faules Audio, fpcalc fehlt, DB nicht lesbar) wird geloggt und als SIMILAR_FAILED geliefert;
    die Funktion wirft nie.
    """
    try:
        values = _compute_fingerprint_values(Path(audio_path))
        if not values:
            log.warning("Kein Fingerprint für gesendete Datei %s", audio_path)
            return SIMILAR_FAILED

        encoded = encode_fingerprint(values)
        if encoded:
            matched_tracks = db.find_by_fingerprint(encoded)
            for t in matched_tracks:
                res = build_similar_by_track(db, t.id, top_n=top_n)
                if res is not None:
                    return res

        return build_similar_reply(db, list(values), top_n=top_n)
    except Exception:
        log.exception("Ähnliche Aufnahmen für gesendete Datei %s nicht ermittelbar", audio_path)
        return SIMILAR_FAILED


def handle_audio_message(cfg: Config, chat_id: str, audio: dict) -> None:
    """Reagiert auf eine Audio-/Sprachnachricht: Datei holen, Fingerprint, Top-5 als Text.

    Lädt die Datei in eine temporäre Datei (wird immer wieder gelöscht, der Container darf
    nicht volllaufen), öffnet die Track-DB und schickt die Antwort über `_send_text`.
    Ohne file_id passiert nichts; jeder Fehler wird geloggt und als SIMILAR_FAILED
    beantwortet. Wirft nie.
    """
    file_id = (audio or {}).get("file_id")
    if not file_id:
        return

    tmp: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="sc-digger-audio-", suffix=".audio")
        os.close(fd)
        tmp = Path(tmp_name)
        _download_telegram_audio(cfg, file_id, tmp)
        with TrackDB(cfg["state"]["track_db_path"]) as db:
            reply = similar_reply_from_audio(cfg, db, tmp)
        _send_text(cfg, chat_id, html.escape(reply, quote=False))
    except Exception:
        log.exception("Fehler bei gesendeter Audio-Datei")
        _send_text(cfg, chat_id, SIMILAR_FAILED)
    finally:
        if tmp is not None:
            try:
                if tmp.is_file():
                    tmp.unlink()
            except OSError:
                pass


def sync_xml_reply(cfg: Config, now: datetime | None = None) -> str:
    """Schreibt die Rekordbox-XML über rekordbox.write_rekordbox_xml(cfg) neu und gibt die Antwort zurück.

    - Fehlt cfg["rekordbox"] oder ist xml_enabled falsch: SYNC_XML_DISABLED, es wird nichts geschrieben.
    - write_rekordbox_xml liefert None (z. B. Ziel in der Sammlung): SYNC_XML_FAILED.
    - Sonst die Zahl der Tracks aus dem Attribut Entries des Knotens COLLECTION der geschriebenen Datei
      lesen und f"✅ Rekordbox-XML neu geschrieben: {n} Tracks ({stamp})" zurückgeben,
      stamp = (now or datetime.now()).strftime("%d.%m.%Y %H:%M"). Immer "Tracks", auch bei 0 oder 1.
    - Jede Ausnahme (auch beim Lesen der Datei): log.exception, SYNC_XML_FAILED. Wirft nie.
    """
    try:
        rb_cfg = cfg.raw.get("rekordbox") if isinstance(cfg.raw, dict) else None
        if not rb_cfg or not isinstance(rb_cfg, dict) or not rb_cfg.get("xml_enabled"):
            return SYNC_XML_DISABLED

        xml_path = rekordbox.write_rekordbox_xml(cfg)
        if xml_path is None:
            return SYNC_XML_FAILED

        root = ET.parse(xml_path).getroot()
        collection = root.find("COLLECTION")
        n = collection.get("Entries") if collection is not None else None
        stamp = (now or datetime.now()).strftime("%d.%m.%Y %H:%M")
        return f"✅ Rekordbox-XML neu geschrieben: {n} Tracks ({stamp})"
    except Exception:
        log.exception("Fehler beim Neuschreiben der Rekordbox-XML")
        return SYNC_XML_FAILED


def cleanup_inbox_reply(cfg: Config) -> str:
    """Antwort auf '/cleanup_inbox'. Read-only Übersicht über Dubletten in der Inbox.
    Liest inbox_dir aus cfg["download"], scannt via audit_inbox_duplicates und
    formatiert via format_duplicate_report.
    Bei Textlänge > 3800 Zeichen wird gekürzt mit Hinweis auf CLI 'cleanup-inbox'.
    Wirft nie."""
    try:
        dl_cfg = cfg.raw.get("download") if isinstance(cfg.raw, dict) else None
        inbox_dir = dl_cfg.get("inbox_dir") if isinstance(dl_cfg, dict) else None
        if not inbox_dir:
            return "Kein inbox_dir in config konfiguriert."
        inbox = Path(inbox_dir)
        groups = audit_inbox_duplicates(inbox)
        report = format_duplicate_report(groups, inbox=inbox)
        if len(report) > 3800:
            report = report[:3800] + "\n\n… gekürzt. Vollständige Liste per CLI: cleanup-inbox"
        return report
    except Exception:
        log.exception("Fehler beim /cleanup_inbox-Befehl")
        return "Inbox-Cleanup fehlgeschlagen, siehe Container-Log."


def rejected_reply(cfg: Config, text: str) -> str:
    """Antwort auf '/rejected [limit]' (1–100, Standard: 10). Ungültiges Argument -> REJECTED_USAGE."""
    parts = text.strip().split()
    limit = 10
    if len(parts) == 2:
        try:
            limit = int(parts[1])
        except ValueError:
            return REJECTED_USAGE
        if not (1 <= limit <= 100):
            return REJECTED_USAGE
    elif len(parts) > 2:
        return REJECTED_USAGE

    state_db_path = (cfg.raw.get("state") or {}).get("db_path")
    if not state_db_path:
        return "Quarantäne nicht konfiguriert (state.db_path fehlt)."

    with State(state_db_path) as state:
        items = state.list_rejected(limit)
    if not items:
        return "Keine abgelehnten Tracks in der Quarantäne."

    lines = [f"🚫 Abgelehnte Downloads ({len(items)}):"]
    for item in items:
        title = html.escape(item["title"] or "", quote=False)
        reason = html.escape(item["reason"] or "ohne Grund", quote=False)
        cutoff = f", {item['cutoff_hz'] / 1000:.0f} kHz" if item.get("cutoff_hz") else ""
        lines.append(f"• <code>{item['id']}</code> – {title}: {reason}{cutoff}")
    lines.append("")
    lines.append("Zurückholen: /retry &lt;id&gt;")
    return "\n".join(lines)


def retry_reply(cfg: Config, text: str) -> str:
    """Bearbeitet '/retry <id>': entfernt den Track aus Quarantäne und seen, damit der
    nächste Suchlauf ihn wieder als Neuentdeckung prüft. Ungültiges Argument -> RETRY_USAGE."""
    parts = text.strip().split()
    if len(parts) != 2:
        return RETRY_USAGE
    try:
        track_id = int(parts[1])
    except ValueError:
        return RETRY_USAGE
    if track_id <= 0:
        return RETRY_USAGE

    state_db_path = (cfg.raw.get("state") or {}).get("db_path")
    if not state_db_path:
        return "Quarantäne nicht konfiguriert (state.db_path fehlt)."

    with State(state_db_path) as state:
        deleted = state.unmark_rejected(track_id)
    if deleted:
        track_db_path = (cfg.raw.get("state") or {}).get("track_db_path")
        if track_db_path and Path(track_db_path).is_file() and os.access(track_db_path, os.W_OK):
            with TrackDB(track_db_path) as db:
                log_activity(db.db, "bot", "retry", sc_id=track_id)
                db.db.commit()
        return (f"Track {track_id} zurückgesetzt und aus der Quarantäne freigegeben – "
                "wird beim nächsten Suchlauf neu geprüft.")
    return f"Track {track_id} ist nicht in der Quarantäne."


def _parse_match_override_args(text: str) -> tuple[int, str] | None:
    """Liest den Rest von '/is_duplicate|/not_duplicate <SoundCloud-ID> [Notiz]'.

    ``None``, wenn die ID fehlt oder nicht rein numerisch ist; die Notiz darf Leerzeichen
    enthalten und bleibt sonst leer.
    """
    parts = text.strip().split()
    if len(parts) < 2:
        return None
    raw = parts[1]
    if not re.fullmatch(r"[0-9]+", raw) or int(raw) <= 0:
        return None
    return int(raw), " ".join(parts[2:])


def _store_match_override(cfg: Config, sc_id: int, note: str, override_type: str) -> str | None:
    """Speichert die Korrektur; ``None`` heißt gespeichert, sonst der Antworttext.

    Fehlt ``state.track_db_path``, wird nichts angelegt – nur der Hinweis zurückgegeben.
    """
    db_path = (cfg.raw.get("state") or {}).get("track_db_path")
    if not db_path:
        return "Track-DB nicht konfiguriert."
    with TrackDB(db_path) as db:
        db.set_match_override(sc_id, override_type, note=note)
        log_activity(
            db.db,
            "bot",
            f"match_override:{override_type}",
            sc_id=sc_id,
            detail=note or None,
        )
        db.db.commit()
    return None


def duplicate_override_reply(cfg: Config, text: str) -> str:
    """Antwort auf '/is_duplicate <sc_id> [Notiz]': merkt den Track als vorhanden vor.

    Für Falsch-Negative des Matchers. Fehlt die ID oder ist sie nicht rein numerisch,
    kommt nur DUPLICATE_USAGE zurück und es wird nichts gespeichert.
    """
    parsed = _parse_match_override_args(text)
    if parsed is None:
        return DUPLICATE_USAGE
    sc_id, note = parsed
    error = _store_match_override(cfg, sc_id, note, "already_in_collection")
    if error is not None:
        return error
    note_part = f" (Notiz: {note})" if note else ""
    return (
        f"SoundCloud-Track {sc_id} ist als vorhanden markiert{note_part}. "
        "Er wird ab jetzt nicht mehr als neu geladen."
    )


def not_duplicate_reply(cfg: Config, text: str) -> str:
    """Antwort auf '/not_duplicate <sc_id> [Notiz]': gibt einen Falsch-Positiv wieder frei.

    Fehlerfälle wie bei :func:`duplicate_override_reply`, nur mit NOT_DUPLICATE_USAGE.
    """
    parsed = _parse_match_override_args(text)
    if parsed is None:
        return NOT_DUPLICATE_USAGE
    sc_id, note = parsed
    error = _store_match_override(cfg, sc_id, note, "not_duplicate")
    if error is not None:
        return error
    note_part = f" (Notiz: {note})" if note else ""
    return (
        f"SoundCloud-Track {sc_id} ist kein Duplikat{note_part}. "
        "Er wird ab jetzt wieder als neu geprüft."
    )


def handle_message(cfg: Config, sc: SoundCloudClient, chat_id: str, text: str) -> None:
    text = text.strip()
    # Erstes Wort bereinigt um einen angehängten Bot-Namen (/help@bot bzw. "/help @bot")
    first_word = text.split()[0].split("@")[0].lower() if text else ""
    if first_word in ("/start", "/help"):
        _send_text(cfg, chat_id, HELP_TEXT)
        return

    if first_word == "/kaufliste":
        handle_kaufliste_command(cfg, chat_id=chat_id)
        return

    if first_word in ("/curator-mining", "/curator_mining"):
        try:
            msg = run_curator_mining(sc, cfg)
            keyboard = curator_mining_keyboard(getattr(msg, "candidates", None) or [])
            _send_text(cfg, chat_id, msg, reply_markup=keyboard)
        except Exception:
            log.exception("Fehler bei Curator-Mining")
            _send_text(cfg, chat_id, "Curator-Mining fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/mix":
        try:
            _send_text(cfg, chat_id, mix_reply(cfg, text))
        except Exception:
            log.exception("Fehler bei Mix-Suche")
            _send_text(cfg, chat_id, "Mix-Suche fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/set":
        try:
            _send_text(cfg, chat_id, set_reply(cfg, text, chat_id=chat_id))
        except Exception:
            log.exception("Fehler bei /set-Befehl")
            _send_text(cfg, chat_id, "Set-Abfrage fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/is_duplicate":
        try:
            _send_text(cfg, chat_id, duplicate_override_reply(cfg, text))
        except Exception:
            log.exception("Fehler bei /is_duplicate-Befehl")
            _send_text(cfg, chat_id, "Korrektur fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/not_duplicate":
        try:
            _send_text(cfg, chat_id, not_duplicate_reply(cfg, text))
        except Exception:
            log.exception("Fehler bei /not_duplicate-Befehl")
            _send_text(cfg, chat_id, "Korrektur fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/heute":
        try:
            _send_text(cfg, chat_id, heute_reply(cfg, text))
        except Exception:
            log.exception("Fehler bei /heute-Befehl")
            _send_text(cfg, chat_id, "Heute-Liste fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/stats":
        try:
            _send_text(cfg, chat_id, stats_reply(cfg, text))
        except Exception:
            log.exception("Fehler bei /stats-Befehl")
            _send_text(cfg, chat_id, "Statistikabfrage fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/rejected":
        try:
            _send_text(cfg, chat_id, rejected_reply(cfg, text))
        except Exception:
            log.exception("Fehler bei /rejected-Befehl")
            _send_text(cfg, chat_id, "Quarantäne-Abfrage fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/retry":
        try:
            _send_text(cfg, chat_id, retry_reply(cfg, text))
        except Exception:
            log.exception("Fehler bei /retry-Befehl")
            _send_text(cfg, chat_id, "Retry fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/sync_xml":
        try:
            _send_text(cfg, chat_id, sync_xml_reply(cfg))
        except Exception:
            log.exception("Fehler beim /sync_xml-Befehl")
            _send_text(cfg, chat_id, "XML-Sync fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/cleanup_inbox":
        try:
            _send_text(cfg, chat_id, cleanup_inbox_reply(cfg))
        except Exception:
            log.exception("Fehler beim /cleanup_inbox-Befehl")
            _send_text(cfg, chat_id, "Inbox-Cleanup fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/preview":
        try:
            reply = preview_reply(cfg, text, chat_id=chat_id)
            if reply is not None:
                _send_text(cfg, chat_id, reply)
        except Exception:
            log.exception("Fehler bei /preview-Befehl")
            _send_text(cfg, chat_id, "Preview fehlgeschlagen, siehe Container-Log.")
        return

    if first_word == "/similar":
        parts = text.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        track_id: int | None = None
        url_match = None
        if arg.isdigit():
            track_id = int(arg)
        else:
            url_match = URL_RE.search(arg)

        if track_id is None and not url_match:
            _send_text(cfg, chat_id, SIMILAR_USAGE)
            return

        try:
            with TrackDB(cfg["state"]["track_db_path"]) as db:
                if track_id is not None:
                    reply = similar_reply_from_track_id(db, track_id)
                else:
                    reply = similar_reply_from_url(cfg, db, url_match.group(0))
            _send_text(cfg, chat_id, html.escape(reply, quote=False))
        except Exception:
            log.exception("Fehler beim /similar-Befehl")
            _send_text(cfg, chat_id, SIMILAR_FAILED)
        return

    m = URL_RE.search(text)
    if not m:
        _send_text(cfg, chat_id, "Kein SoundCloud-Link erkannt.\n\n" + HELP_TEXT)
        return

    url = m.group(0)
    _send_text(cfg, chat_id, f"Prüfe {url} ...")
    try:
        from contextlib import ExitStack

        state_cfg = cfg.raw.get("state") if isinstance(cfg.raw, dict) else None
        db_path = state_cfg.get("db_path") if isinstance(state_cfg, dict) else None
        with ExitStack() as stack:
            if isinstance(db_path, (str, os.PathLike)) and str(db_path):
                try:
                    stack.enter_context(
                        run_lock(Path(db_path).parent, "bot-check", wait_s=30.0, poll_s=1.0)
                    )
                except OSError as e:
                    log.warning("Lauf-Sperre im Bot nicht verfügbar (%s), fahre ohne Sperre fort",
                                type(e).__name__)
            run_link(cfg, url, chat_id=chat_id, sc=sc)  # schickt Digest + Export selbst
    except RunLockBusy as e:
        log.warning("On-Demand-Check im Bot abgebrochen (Sperre belegt): %s", e)
        _send_text(cfg, chat_id, "Ein anderer Lauf ist gerade aktiv – bitte gleich nochmal probieren.")
        return
    except SoundCloudError as e:
        log.warning("SoundCloudError bei On-Demand-Check für %s: %s", url, e)
        _send_text(cfg, chat_id, f"Fehler: {e}")
        return
    except Exception:
        log.exception("Fehler bei On-Demand-Check für %s", url)
        _send_text(cfg, chat_id, "Da ist beim Verarbeiten etwas schiefgelaufen, siehe Container-Log.")


FEEDBACK_EMOJI: dict[str, str] = {
    "like": "👍",
    "dislike": "👎",
    "later": "⏳",
}


def mark_choice(keyboard: dict, sc_id: int, value: str) -> dict:
    """Gibt eine KOPIE zurück (Eingabe unverändert). In der Reihe, deren Buttons zu sc_id gehören:
    alle Texte ohne führendes "✅ ", der Button mit (value, sc_id) bekommt "✅ " vorangestellt.
    callback_data und alle anderen Reihen bleiben gleich."""
    if not isinstance(keyboard, dict):
        return {}
    res = {k: v for k, v in keyboard.items() if k != "inline_keyboard"}
    new_rows = []
    for row in keyboard.get("inline_keyboard", []):
        is_target_row = any(
            (p := parse_feedback_callback(b.get("callback_data"))) is not None and p[1] == sc_id
            for b in row
        )
        if not is_target_row:
            new_rows.append([dict(b) for b in row])
            continue
        new_row = []
        for b in row:
            btn = dict(b)
            txt = btn.get("text", "").removeprefix("✅ ")
            p = parse_feedback_callback(btn.get("callback_data"))
            if p == (value, sc_id):
                txt = f"✅ {txt}"
            btn["text"] = txt
            new_row.append(btn)
        new_rows.append(new_row)
    res["inline_keyboard"] = new_rows
    return res


def _mark_curator_button(reply_markup: dict | None, permalink: str) -> dict | None:
    """Kopiert das Keyboard; der Button zu permalink verliert sein Callback und wird zum ✅-Link."""
    if not isinstance(reply_markup, dict):
        return None
    rows: list[list[dict]] = []
    for row in reply_markup.get("inline_keyboard") or []:
        new_row = []
        for button in row:
            new_button = dict(button)
            if parse_curator_follow_callback(new_button.get("callback_data")) == permalink:
                label = str(new_button.get("text") or "")
                label = label.removeprefix("➕ ").removeprefix("✅ ").strip() or permalink
                new_button["text"] = f"✅ {label}"
                new_button.pop("callback_data", None)
                new_button["url"] = f"https://soundcloud.com/{permalink}"
            new_row.append(new_button)
        rows.append(new_row)
    result = dict(reply_markup)
    result["inline_keyboard"] = rows
    return result


def _handle_curator_follow(cfg: Config, cq: dict, permalink: str) -> None:
    """Callback auf einen Curator-Button: Account dauerhaft folgen und Button als erledigt zeigen."""
    cq_id = cq.get("id")
    already = permalink in _known_account_slugs(cfg)
    added = add_user_to_followed_config(cfg, permalink)
    if added:
        answer = f"✅ {permalink} zu Followed Users hinzugefügt"
    elif already:
        answer = f"{permalink} ist bereits in Followed Users"
    else:
        answer = f"{permalink} konnte nicht gespeichert werden"
    if cq_id:
        try:
            telegram_call(
                cfg.telegram_token,
                "answerCallbackQuery",
                json={"callback_query_id": cq_id, "text": answer},
            )
        except Exception as e:
            log.warning("Telegram-Fehler bei answerCallbackQuery: %s", e)

    msg = cq.get("message") or {}
    reply_markup = msg.get("reply_markup")
    if reply_markup and "message_id" in msg:
        try:
            telegram_call(
                cfg.telegram_token,
                "editMessageReplyMarkup",
                json={
                    "chat_id": (msg.get("chat") or {}).get("id"),
                    "message_id": msg["message_id"],
                    "reply_markup": _mark_curator_button(reply_markup, permalink),
                },
            )
        except Exception as e:
            log.warning("Telegram-Fehler bei editMessageReplyMarkup: %s", e)


def handle_callback(cfg: Config, cq: dict) -> None:
    """Ein callback_query-Objekt von Telegram. Wirft nie.
    1. cq["message"]["chat"]["id"] != TELEGRAM_CHAT_ID -> log.warning, KEIN Telegram-Aufruf, nichts speichern.
    2. parse_feedback_callback(cq["data"]) ist None -> answerCallbackQuery(callback_query_id, text="Unbekannte Aktion"), nichts speichern.
    3. with TrackDB(cfg["state"]["track_db_path"]) as db: db.set_sc_feedback(sc_id, value)
       Fehler -> log.warning, answerCallbackQuery mit Text, der "nicht gespeichert" enthält; Ende.
    4. answerCallbackQuery(callback_query_id, text="<Emoji> gespeichert")   (👍/👎/⏳)
    5. editMessageReplyMarkup(chat_id=<chat id wie im cq>, message_id=cq["message"]["message_id"],
       reply_markup=mark_choice(cq["message"]["reply_markup"], sc_id, value))
    Alle Aufrufe über telegram_call(cfg.telegram_token, "<Methode>", json={...})."""
    try:
        msg = cq.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        if not cfg.telegram_chat_id or str(chat_id) != str(cfg.telegram_chat_id):
            log.warning("Callback aus fremdem Chat ignoriert: id=%s", chat_id)
            return

        cq_id = cq.get("id")
        follow_slug = parse_curator_follow_callback(cq.get("data"))
        if follow_slug is not None:
            _handle_curator_follow(cfg, cq, follow_slug)
            return

        parsed = parse_feedback_callback(cq.get("data"))
        if parsed is None:
            if cq_id:
                try:
                    telegram_call(
                        cfg.telegram_token,
                        "answerCallbackQuery",
                        json={"callback_query_id": cq_id, "text": "Unbekannte Aktion"},
                    )
                except Exception as e:
                    log.warning("Telegram-Fehler bei answerCallbackQuery: %s", e)
            return

        value, sc_id = parsed
        try:
            with TrackDB(cfg["state"]["track_db_path"]) as db:
                db.set_sc_feedback(sc_id, value)
                log_activity(db.db, "bot", "feedback", sc_id=sc_id, detail=value)
                db.db.commit()
        except Exception as e:
            log.warning("Fehler beim Speichern des Feedbacks fuer Track %s: %s", sc_id, e)
            if cq_id:
                try:
                    telegram_call(
                        cfg.telegram_token,
                        "answerCallbackQuery",
                        json={"callback_query_id": cq_id, "text": "Feedback nicht gespeichert"},
                    )
                except Exception as te:
                    log.warning("Telegram-Fehler bei answerCallbackQuery: %s", te)
            return

        emoji = FEEDBACK_EMOJI.get(value, "")
        if cq_id:
            try:
                telegram_call(
                    cfg.telegram_token,
                    "answerCallbackQuery",
                    json={"callback_query_id": cq_id, "text": f"{emoji} gespeichert".strip()},
                )
            except Exception as e:
                log.warning("Telegram-Fehler bei answerCallbackQuery: %s", e)

        reply_markup = msg.get("reply_markup")
        if reply_markup and "message_id" in msg:
            try:
                new_kb = mark_choice(reply_markup, sc_id, value)
                telegram_call(
                    cfg.telegram_token,
                    "editMessageReplyMarkup",
                    json={
                        "chat_id": chat_id,
                        "message_id": msg["message_id"],
                        "reply_markup": new_kb,
                    },
                )
            except Exception as e:
                log.warning("Telegram-Fehler bei editMessageReplyMarkup: %s", e)
    except Exception:
        log.exception("Unerwarteter Fehler bei Callback-Verarbeitung")


def _idle_forever(reason: str) -> None:
    """Hält den Container am Leben, damit der tägliche Cron-Lauf weiterläuft."""
    log.warning("%s – Bot pausiert, der tägliche Lauf läuft trotzdem.", reason)
    while True:
        time.sleep(3600)


def listen(cfg: Config) -> None:
    token, chat_id = cfg.telegram_token, cfg.telegram_chat_id
    # Lebenszeichen für den Container-Healthcheck; der Thread läuft auch während _idle_forever
    # weiter, so sieht der Healthcheck den Status (aus/fehler) statt eines stummen Prozesses.
    db_path = (cfg.raw.get("state") or {}).get("db_path")
    heartbeat = HeartbeatThread(Path(db_path).parent if db_path else None, "bot")
    heartbeat.start()
    if not token or not chat_id:
        heartbeat.set_status(STATUS_AUS, "TELEGRAM_BOT_TOKEN/CHAT_ID fehlen")
        _idle_forever("TELEGRAM_BOT_TOKEN/CHAT_ID fehlen")

    if not str(chat_id).lstrip("-").isdigit():
        log.warning("TELEGRAM_CHAT_ID %r ist keine Zahl (Bot-Name statt Chat-ID?). Schreib dem Bot "
                    "eine Nachricht, die richtige ID erscheint dann hier im Log.", chat_id)

    sc = SoundCloudClient()

    # Beim Start: Backlog verwerfen, nicht beim Hochfahren alte Nachrichten abarbeiten.
    # Bei Netzproblemen wiederholen statt abzustürzen.
    while True:
        try:
            results = telegram_call(token, "getUpdates", http="get", params={"timeout": 0})["result"]
            offset = (results[-1]["update_id"] + 1) if results else 0
            break
        except TelegramError as e:
            if "Telegram 401" in str(e):
                heartbeat.set_status(STATUS_FEHLER, "Telegram lehnt den Bot-Token ab (401)")
                _idle_forever("Telegram lehnt den Bot-Token ab (401)")
            log.warning("Telegram nicht erreichbar (%s), neuer Versuch in 30 s", e)
            time.sleep(30)
        except Exception as e:
            log.warning("Unerwartete Antwort beim Start-getUpdates (%s), neuer Versuch in 30 s", e)
            time.sleep(30)

    log.info("Bot-Listener gestartet, warte auf Nachrichten (Chat %s)...", chat_id)
    while True:
        try:
            updates = telegram_call(token, "getUpdates", http="get", timeout=40,
                                    params={"offset": offset, "timeout": 30})["result"]
            for upd in updates:
                offset = upd["update_id"] + 1
                if upd.get("callback_query"):
                    handle_callback(cfg, upd["callback_query"])
                    continue
                msg = upd.get("message") or {}
                chat = msg.get("chat", {})
                if str(chat.get("id", "")) != str(chat_id):
                    # Nur ID/Typ/Vorname loggen, keinen Nachrichtentext: hilft beim Einrichten
                    log.warning("Nachricht aus fremdem Chat ignoriert: id=%s typ=%s name=%s",
                                chat.get("id"), chat.get("type"),
                                chat.get("first_name") or chat.get("title"))
                    continue
                if msg.get("text"):
                    handle_message(cfg, sc, chat_id, msg["text"])
                elif msg.get("audio") or msg.get("voice"):
                    handle_audio_message(cfg, chat_id, msg.get("audio") or msg.get("voice"))
        except TelegramError as e:
            log.warning("Telegram-Polling-Fehler (%s), versuche erneut", e)
            time.sleep(5)
        except Exception:
            log.exception("Unerwarteter Fehler im Bot-Loop")
            time.sleep(5)


def stats_reply(cfg: Config, text: str) -> str:
    """Antwort auf '/stats [Tage]' (1–365 Tage, Standard: 7). Bei ungültigem Argument STATS_USAGE."""
    parts = text.strip().split()
    if len(parts) == 1:
        days = 7
    elif len(parts) == 2:
        try:
            days = int(parts[1])
            if not (1 <= days <= 365):
                return STATS_USAGE
        except ValueError:
            return STATS_USAGE
    else:
        return STATS_USAGE

    state_cfg = cfg.raw.get("state", {}) if isinstance(cfg.raw, dict) else {}
    track_db_path = state_cfg.get("track_db_path")
    state_db_path = state_cfg.get("db_path")
    if not track_db_path or not state_db_path:
        return "Statistikdaten nicht konfiguriert."

    stats = calculate_stats(track_db_path, state_db_path, days=days)
    return format_stats(stats)


# Einzahl je Eintragsart; die Mehrzahl liefert collect_today im Label.
HEUTE_SINGULAR = {
    "unrated": "unbewerteter Vorschlag",
    "gates": "offenes Gate",
    "watch": "neu verfügbar",
    "later": "für später gemerkt",
}


def heute_reply(cfg: Config, text: str) -> str:
    """Antwort auf '/heute' (Argumente werden ignoriert). Nutzt dieselbe Quelle wie die
    Heute-Karte des Dashboards (collect_today), damit Telefon und Rechner nie auseinanderlaufen.
    Wirft nie: ein Fehler wird zu Klartext (Regel 7, nicht still scheitern)."""
    try:
        items = collect_today(cfg)
        zeilen = ["📋 Heute zu tun"]
        for item in items:
            label = HEUTE_SINGULAR.get(item.key, item.label) if item.count == 1 else item.label
            zeilen.append(f"• {item.count} {label} → {output.dashboard_url(cfg, item.href) or item.href}")
        if not items:
            zeilen.append("• nichts offen — gute Arbeit.")
        return "\n".join(zeilen)
    except Exception:
        log.exception("Heute-Liste nicht lesbar")
        return "Heute-Liste nicht lesbar, siehe Container-Log."


def set_reply(cfg: Config, text: str, *, chat_id: str = "") -> str:
    """Bearbeitet den /set-Befehl (Suche oder Tracklist-Anzeige)."""
    # 1. Argumente parsen
    m = re.match(r"^/set(?:@\w+)?(?:\s+(.*))?$", text.strip(), re.DOTALL | re.IGNORECASE)
    arg = (m.group(1) or "").strip() if m else ""

    if not arg:
        return SET_USAGE

    # 2. Argument ist Zahl n
    if arg.isdigit():
        n = int(arg)
        gemerkt = SET_STATE.get(chat_id)
        if not gemerkt:
            return "Keine Suche offen. Erst /set <Suchtext>."
        k = len(gemerkt)
        if not (1 <= n <= k):
            return f"Nur {k} Treffer gemerkt. Erst neu suchen: /set <Suchtext>."
        
        titel = gemerkt[n - 1]
        setlist = mixesdb.fetch_setlist(titel)
        if setlist is None:
            return f"Seite „{html.escape(titel, quote=False)}“ nicht auf MixesDB gefunden."

        state_cfg = cfg.raw.get("state", {}) if isinstance(cfg.raw, dict) else {}
        track_db_path = state_cfg.get("track_db_path") or ""
        coll_names = mixesdb.collection_names(track_db_path)
        check = mixesdb.check_setlist(setlist, coll_names)

        total = len(setlist.entries)
        m_count = len(check.missing)
        k_count = len(check.present)
        o_count = len(setlist.open_entries)

        header = (
            f"🎚 {html.escape(setlist.page, quote=False)}: "
            f"{total} Einträge, {m_count} fehlen, {k_count} vorhanden, {o_count} offen"
        )
        lines = [header]

        if m_count == 0 and total > 0 and k_count > 0:
            if o_count == 0:
                lines.append(f"Alle {total} Einträge liegen in der Sammlung.")
            else:
                lines.append(f"Alle {k_count} benannten Einträge liegen in der Sammlung.")
        elif total > 0 and m_count == 0:
            pass
        else:
            missing_entries = check.missing
            for entry in missing_entries[:SET_MAX_ZEILEN]:
                track_line = entry.track()
                if entry.label:
                    track_line += f" [{entry.label}"
                    if entry.catalog:
                        track_line += f" - {entry.catalog}"
                    track_line += "]"
                lines.append(html.escape(track_line, quote=False))
            
            if m_count > SET_MAX_ZEILEN:
                rest = m_count - SET_MAX_ZEILEN
                lines.append(f"… {rest} weitere fehlen (Liste gekürzt).")

        if o_count == 1:
            lines.append("1 Stelle ist im Wiki nicht benannt.")
        elif o_count > 1:
            lines.append(f"{o_count} Stellen sind im Wiki nicht benannt.")

        res = "\n".join(lines)
        if len(res) > 3900:
            res = res[:3900]
        return res

    # 3. Sonst Suche über mixesdb.search_sets
    treffer = mixesdb.search_sets(arg, limit=SET_MAX_TREFFER)
    if not treffer:
        return f"Keine MixesDB-Seite zu „{html.escape(arg, quote=False)}“ gefunden."

    SET_STATE[chat_id] = list(treffer[:SET_MAX_TREFFER])
    lines = [f"🔎 {len(treffer)} Treffer für „{html.escape(arg, quote=False)}“:"]
    for i, t in enumerate(treffer, start=1):
        lines.append(f"{i}. {html.escape(t, quote=False)}")
    lines.append("Antwort mit /set 1 für die Tracklist.")
    return "\n".join(lines)


def cli() -> None:
    install_redacting_logging(logging.INFO)
    listen(Config.load("config.yaml"))


if __name__ == "__main__":
    cli()
