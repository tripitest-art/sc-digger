"""Digest-, Store-, Watch-, Feedback- und Quarantäne-Abfragen für das Dashboard."""
from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..collection import NameIndex, NameKey, name_key, normalize, remixer_tokens
from ..db import FEEDBACK_VALUES, log_activity
from ..linksource import normalize_url
from ..output import State
from ..redact import redact
from .common import (
    _AUDIO_EXT,
    DEFAULT_LIMIT,
    DIGEST_SORT_FIELDS,
    MAX_LIMIT,
    _connect_readonly,
    _like_clause,
    _table_exists,
)

log = logging.getLogger(__name__)


@dataclass
class StoreItemResult:
    """Ein offener Store-Track (Bandcamp/Beatport) samt aktueller Bewertung."""

    sc_id: int
    title: str
    artist: str
    purchase_url: str
    purchase_title: str | None
    first_seen: str
    last_seen: str
    feedback: str | None = None
    done_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StoreSearchResult:
    """Eine Seite der Kaufliste samt Gesamtzahl der Treffer."""

    total: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def query_store_items(
    track_db_path: str | Path,
    *,
    search: str | None = None,
    feedback: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> StoreSearchResult:
    """Liest Store-Items rein lesend aus store_items mit LEFT JOIN auf sc_feedback.

    Sortiert nach ``store_items.last_seen`` DESC, ``store_items.id`` DESC. ``search`` sucht
    wie im Digest als Wortsuche über Artist und Titel, ``feedback`` filtert exakt auf
    ``like``/``dislike``/``later`` (``none``: noch ohne Bewertung). ``limit`` wird auf
    ``MAX_LIMIT`` begrenzt, ``total`` zählt alle Treffer unabhängig von ``limit``.
    Fehlt die Datei oder eine Tabelle, kommt ein leeres Ergebnis zurück; die Funktion wirft nie.
    """
    limit = max(0, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))

    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if not _table_exists(db, "store_items"):
                return StoreSearchResult()
            has_feedback = _table_exists(db, "sc_feedback")
            join = (
                " LEFT JOIN sc_feedback ON sc_feedback.sc_id = store_items.sc_id"
                if has_feedback else ""
            )
            feedback_column = (
                "sc_feedback.value AS feedback" if has_feedback else "NULL AS feedback"
            )

            # done_at kam erst mit Migration 25; eine ältere DB soll die Seite nicht
            # kippen (rein lesend, es wird nichts nachgerüstet).
            has_done = any(
                r[1] == "done_at" for r in db.execute("PRAGMA table_info(store_items)")
            )
            done_column = "store_items.done_at AS done_at" if has_done else "NULL AS done_at"

            where: list[str] = []
            params: list[Any] = []
            if search:
                clause, extra = _like_clause(search)
                if clause:
                    where.append(f"({clause})")
                    params.extend(extra)
            if feedback:
                fb = feedback.strip().lower()
                if not has_feedback:
                    # Ohne sc_feedback-Tabelle gibt es keine Bewertungen: „none“ trifft
                    # alle Store-Items, jeder andere Filter keinen einzigen.
                    if fb != "none":
                        return StoreSearchResult()
                elif fb == "none":
                    where.append("sc_feedback.value IS NULL")
                elif fb in FEEDBACK_VALUES:
                    where.append("sc_feedback.value = ?")
                    params.append(fb)

            clause_sql = f" WHERE {' AND '.join(where)}" if where else ""
            total = int(db.execute(
                f"SELECT COUNT(*) FROM store_items{join}{clause_sql}", params
            ).fetchone()[0])
            rows = db.execute(
                "SELECT store_items.sc_id, store_items.title, store_items.artist, "
                "store_items.purchase_url, store_items.purchase_title, "
                f"store_items.first_seen, store_items.last_seen, {feedback_column}, {done_column} "
                f"FROM store_items{join}{clause_sql} "
                "ORDER BY store_items.last_seen DESC, store_items.id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
    except sqlite3.Error:
        return StoreSearchResult()

    items = [
        StoreItemResult(
            sc_id=int(row["sc_id"]),
            title=str(row["title"] or ""),
            artist=str(row["artist"] or ""),
            purchase_url=str(row["purchase_url"] or ""),
            purchase_title=row["purchase_title"],
            first_seen=str(row["first_seen"] or ""),
            last_seen=str(row["last_seen"] or ""),
            feedback=row["feedback"],
            done_at=row["done_at"],
        ).to_dict()
        for row in rows
    ]
    return StoreSearchResult(total=total, items=items)


def query_watched_tracks(track_db_path: str | Path) -> list[dict[str, Any]]:
    """Liest alle Einträge aus availability_watch rein lesend (_connect_readonly).

    Fehlt die DB-Datei oder die Tabelle availability_watch, oder tritt ein sqlite3.Error /
    OSError auf, wird [] zurückgegeben (ohne eine Datei anzulegen); die Funktion wirft nie.

    Falls die Tabelle track_snapshots existiert, werden artist und title aus dem jeweils
    jüngsten Snapshot (MAX(id) pro sc_id) ergänzt; falls store_items existiert und
    Snapshot-Werte fehlen, werden artist/title aus store_items ergänzt (sonst None).

    Sortierung:
      1. Neu verfügbare Tracks zuerst (available_at IS NULL ASC),
      2. innerhalb verfügbarer Tracks nach available_at DESC,
      3. danach nach last_checked DESC, sc_id ASC.

    Jedes Element der Ergebnisliste hat exakt diese Schlüssel:
      {
          "sc_id": int,
          "artist": str | None,
          "title": str | None,
          "last_kind": str,
          "first_checked": str,
          "last_checked": str,
          "available_at": str | None,
          "is_available": bool,
      }
      (wobei is_available True ist gdw. available_at nicht None/leer ist).
    """
    path = Path(track_db_path)
    if not path.is_file():
        return []

    try:
        with closing(_connect_readonly(path)) as db:
            if not _table_exists(db, "availability_watch"):
                return []

            has_snapshots = _table_exists(db, "track_snapshots")
            has_store = _table_exists(db, "store_items")

            select_cols = [
                "w.sc_id",
                "w.first_checked",
                "w.last_checked",
                "w.last_kind",
                "w.available_at",
            ]
            joins: list[str] = []

            if has_snapshots:
                select_cols.extend(["s.artist AS snap_artist", "s.title AS snap_title"])
                joins.append(
                    "LEFT JOIN track_snapshots s ON s.id = ("
                    "SELECT MAX(id) FROM track_snapshots WHERE sc_id = w.sc_id"
                    ")"
                )
            else:
                select_cols.extend(["NULL AS snap_artist", "NULL AS snap_title"])

            if has_store:
                select_cols.extend(["si.artist AS store_artist", "si.title AS store_title"])
                joins.append("LEFT JOIN store_items si ON si.sc_id = w.sc_id")
            else:
                select_cols.extend(["NULL AS store_artist", "NULL AS store_title"])

            join_clause = (" " + " ".join(joins)) if joins else ""
            sql = (
                f"SELECT {', '.join(select_cols)} "
                f"FROM availability_watch w{join_clause} "
                "ORDER BY "
                "w.available_at IS NULL ASC, "
                "w.available_at DESC, "
                "w.last_checked DESC, "
                "w.sc_id ASC"
            )

            rows = db.execute(sql).fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                snap_artist = row["snap_artist"]
                snap_title = row["snap_title"]
                store_artist = row["store_artist"]
                store_title = row["store_title"]

                artist = snap_artist if (snap_artist is not None and str(snap_artist).strip() != "") else store_artist
                title = snap_title if (snap_title is not None and str(snap_title).strip() != "") else store_title

                avail_at = row["available_at"]
                is_available = bool(avail_at and str(avail_at).strip())

                items.append({
                    "sc_id": int(row["sc_id"]),
                    "artist": str(artist) if artist is not None else None,
                    "title": str(title) if title is not None else None,
                    "last_kind": str(row["last_kind"] or ""),
                    "first_checked": str(row["first_checked"] or ""),
                    "last_checked": str(row["last_checked"] or ""),
                    "available_at": str(avail_at) if (avail_at is not None and str(avail_at).strip()) else None,
                    "is_available": is_available,
                })
            return items
    except (sqlite3.Error, OSError) as exc:
        log.warning("Fehler beim Abfragen von availability_watch aus %s: %s", path, exc)
        return []


@dataclass
class DigestItem:
    """Repräsentiert einen im Digest oder On-Demand vorgeschlagenen Track."""

    sc_id: int
    url: str
    title: str
    artist: str | None
    reported_at: str
    download_kind: str  # 'native', 'gate', 'store', 'stream'
    gate_url: str | None = None
    purchase_url: str | None = None
    feedback: str | None = None  # 'like', 'dislike', 'later'
    in_collection: bool = False
    in_inbox: bool = False
    plays: int = 0
    likes: int = 0
    reposts: int = 0
    comments: int = 0
    gate_done_at: str | None = None  # Abhak-Marke aus gate_items.done_at (#648)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DigestSearchResult:
    """Suchergebnis für die Digest-Historie."""

    total: int = 0
    items: list[DigestItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"total": self.total, "items": [i.to_dict() for i in self.items]}


_LEADING_FREE_TAG_RE = re.compile(
    r"^\s*(?:\(\s*free\s*(?:download|dl)\s*\)|\[\s*free\s*(?:download|dl)\s*\])",
    re.IGNORECASE,
)


def _parse_artist_title(raw: str) -> tuple[str | None, str]:
    """Trennt wie bisher am ersten ' - ' oder ' – ' (zuerst ' - ', dann ' – ').
    Neu: Vom abgetrennten Künstlerteil wird ein führender Gratis-Hinweis entfernt, danach
    getrimmt. Gratis-Hinweis = eine Klammer (rund oder eckig) am Anfang, deren Inhalt ohne
    Berücksichtigung der Groß-/Kleinschreibung 'free dl', 'free download' oder 'freedl' ist
    (Leerraum innen und danach egal), z. B. '(FREE DL)', '[Free Download]', '[FREEDL]'.
    Mehrere solche Hinweise hintereinander werden alle entfernt. Hinweise, die nicht am Anfang
    des Künstlerteils stehen, bleiben ('Artist (FREE DL)' bleibt unverändert), ebenso Namen,
    die nur mit dem Wort 'Free' beginnen ('Free Spirit').
    Ist der Künstlerteil danach leer, ist das Ergebnis (None, <Rest nach dem Trenner>).
    Der Titelteil bleibt unverändert. Ohne Trenner weiter (None, raw.strip())."""
    for sep in (" - ", " – "):
        if sep in raw:
            parts = raw.split(sep, 1)
            artist_part = parts[0].strip()
            title_part = parts[1].strip()
            while True:
                m = _LEADING_FREE_TAG_RE.match(artist_part)
                if not m:
                    break
                artist_part = artist_part[m.end():].lstrip()
            artist = artist_part.strip() or None
            return artist, title_part
    return None, raw.strip()


def query_digest(
    state_db_path: str | Path,
    track_db_path: str | Path,
    *,
    inbox_dir: str | Path | None = None,
    search: str = "",
    status_filter: str = "",  # '', 'collection', 'inbox', 'open'
    download_kind: str = "",  # '', 'native', 'gate', 'store', 'stream'
    feedback: str = "",       # '', 'like', 'dislike', 'later', 'none'
    sort: str | None = None,
    descending: bool = False,
    limit: int = 50,
    offset: int = 0,
    since: str | None = None,
) -> DigestSearchResult:
    """Liest chronologisch (neueste zuerst) aus seen.sqlite (seen-Tabelle) und joint
    Informationen aus track_db (tracks, sc_feedback, store_items, gate_items).
    Gleicht den Status (in_inbox, in_collection) primär per SoundCloud-ID ([<sc_id>],
    zusätzlich über die Spalte tracks.sc_id für per Fingerprint übernommene Sammlungsdateien)
    und als Fallback per Fuzzy-Match auf Artist & Title (unter Beachtung von Remixer-Tokens)
    ab. Zusätzlich zählt die in ``tracks.source_url`` gespeicherte SoundCloud-URL (Issue #307,
    Vergleichsform über ``linksource.normalize_url``): gleiche URL heißt vorhanden, auch wenn
    die Datei anders heißt. Ist inbox_dir übergeben und vorhanden, werden dortige Audio-Dateien
    ebenfalls berücksichtigt.
    Fehlt eine DB-Datei oder Tabelle, wirft die Funktion nicht, sondern liefert leere/partielle Ergebnisse.
    Nur lesend; limit wird auf max. 200 begrenzt.
    ``since`` (UTC "YYYY-MM-DD HH:MM:SS", Issue #710): nur seen-Zeilen mit reported_at > since;
    die Startseite zählt so, was seit dem letzten Besuch neu ist.
    """
    state_path = Path(state_db_path)
    if not state_path.is_file():
        return DigestSearchResult()

    feedback_map: dict[int, str] = {}
    store_map: dict[int, str] = {}
    gate_map: dict[int, str] = {}
    gate_done_map: dict[int, str] = {}
    snapshot_map: dict[int, dict[str, int]] = {}
    inbox_ids: set[int] = set()
    archive_ids: set[int] = set()
    # Vergleichsformen der gespeicherten SoundCloud-URLs je Status (Issue #307). Leere URLs
    # werden nicht aufgenommen, sonst würde ein Eintrag ohne URL über "" fälschlich passen.
    inbox_urls: set[str] = set()
    archive_urls: set[str] = set()
    # Inbox-Dateien und DB-Zeilen landen im selben Namens-Index; abgefragt wird mit der
    # gemeinsamen Logik aus collection.names_match (früher ein eigener Fuzzy-Matcher).
    inbox_index = NameIndex()
    archive_index = NameIndex()
    # Handkorrekturen des Matchers (Issue #325): sie gehen jedem automatischen Treffer vor.
    match_overrides: dict[int, str] = {}

    if inbox_dir:
        inbox_p = Path(inbox_dir)
        if inbox_p.is_dir():
            for p in inbox_p.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in _AUDIO_EXT:
                    continue
                try:
                    rel = p.relative_to(inbox_p)
                except ValueError:
                    continue
                # Dateien unter "<Inbox>/_rejected/duplicate/" wurden geladen und als Dublette
                # einer Sammlungsdatei aussortiert; sie zählen deshalb zur Sammlung (Issue #301).
                # Nur dieser Präfix ist erlaubt, alles andere mit "_"/"." bleibt ausgeschlossen.
                parts = rel.parts
                dup_prefix = len(parts) >= 3 and parts[0] == "_rejected" and parts[1] == "duplicate"
                rest = parts[2:] if dup_prefix else parts
                if any(part.startswith(("_", ".")) for part in rest):
                    continue
                m = re.match(r"^\[(\d+)\]", p.name)
                if m:
                    if dup_prefix:
                        archive_ids.add(int(m.group(1)))
                    else:
                        inbox_ids.add(int(m.group(1)))
                stem = re.sub(r"^\[\d+\]\s*", "", p.stem)
                file_key = name_key(None, stem)
                if file_key.tokens:
                    if dup_prefix:
                        archive_index.add(str(p), file_key)
                    else:
                        inbox_index.add(str(p), file_key)

    track_path = Path(track_db_path)
    if track_path.is_file():
        try:
            with closing(_connect_readonly(track_path)) as tdb:
                if _table_exists(tdb, "sc_feedback"):
                    for row in tdb.execute("SELECT sc_id, value FROM sc_feedback"):
                        if row["sc_id"] is not None:
                            feedback_map[int(row["sc_id"])] = str(row["value"] or "")
                if _table_exists(tdb, "store_items"):
                    for row in tdb.execute("SELECT sc_id, purchase_url FROM store_items"):
                        if row["sc_id"] is not None and row["purchase_url"]:
                            store_map[int(row["sc_id"])] = str(row["purchase_url"])
                if _table_exists(tdb, "gate_items"):
                    # done_at kam erst mit Migration 25; eine ältere DB soll den Digest
                    # nicht kippen, dort gilt jedes Gate als offen.
                    gate_cols = {r[1] for r in tdb.execute("PRAGMA table_info(gate_items)")}
                    done_sql = "done_at" if "done_at" in gate_cols else "NULL AS done_at"
                    for row in tdb.execute(f"SELECT sc_id, gate_url, {done_sql} FROM gate_items"):
                        if row["sc_id"] is not None and row["gate_url"]:
                            gate_map[int(row["sc_id"])] = str(row["gate_url"])
                            if row["done_at"]:
                                gate_done_map[int(row["sc_id"])] = str(row["done_at"])
                if _table_exists(tdb, "tracks"):
                    cols = {col["name"] for col in tdb.execute("PRAGMA table_info(tracks)").fetchall()}
                    has_artist_title = "artist" in cols and "title" in cols
                    # Ältere Tabellen ohne source_url bleiben unterstützt (Issue #307).
                    has_source_url = "source_url" in cols
                    # Ältere DBs ohne sc_id (Migration 14) behalten das bisherige Verhalten.
                    has_sc_id = "sc_id" in cols
                    for row in tdb.execute("SELECT * FROM tracks"):
                        p_str = str(row["path"] or "")
                        st_str = str(row["status"] or "").lower()
                        row_url = normalize_url(row["source_url"]) if has_source_url else ""
                        # Die per Fingerprint übertragene sc_id erkennt Sammlungsdateien
                        # auch ohne [<id>]-Präfix (ROADMAP 3.12); sie gilt vor dem Namensabgleich.
                        row_sc_id = row["sc_id"] if has_sc_id else None
                        if row_sc_id is not None:
                            if st_str == "inbox":
                                inbox_ids.add(int(row_sc_id))
                            elif st_str in ("archive", "adopted"):
                                archive_ids.add(int(row_sc_id))
                        m = re.search(r"\[(\d+)\]", p_str)
                        if m:
                            tid = int(m.group(1))
                            if st_str == "inbox":
                                inbox_ids.add(tid)
                            elif st_str in ("archive", "adopted"):
                                archive_ids.add(tid)
                        # Die URL zählt unabhängig von der SoundCloud-ID im Dateinamen; nur
                        # inbox/archive/adopted und nicht-leere URLs werden aufgenommen.
                        if row_url and st_str == "inbox":
                            inbox_urls.add(row_url)
                        elif row_url and st_str in ("archive", "adopted"):
                            archive_urls.add(row_url)
                        artist = str(row["artist"] or "") if has_artist_title and "artist" in row.keys() else ""
                        title = str(row["title"] or "") if has_artist_title and "title" in row.keys() else ""
                        if not artist and not title and p_str:
                            stem = re.sub(r"^\[\d+\]\s*", "", Path(p_str).stem)
                            row_key = name_key(None, stem)
                        else:
                            row_key = name_key(artist, title)
                        if not row_key.tokens:
                            continue
                        if st_str == "inbox":
                            inbox_index.add(p_str, row_key)
                        elif st_str in ("archive", "adopted"):
                            archive_index.add(p_str, row_key)
                # Handkorrekturen des Matchers (Issue #325). Ältere DBs ohne die Migration
                # bleiben unterstützt, dann wirkt nur der automatische Abgleich.
                if _table_exists(tdb, "match_overrides"):
                    for row in tdb.execute("SELECT sc_id, override_type FROM match_overrides"):
                        if row["sc_id"] is not None:
                            match_overrides[int(row["sc_id"])] = str(row["override_type"] or "")
                # Neuesten Engagement-Snapshot je Track ergänzen (Issue #257). Die Abfrage steht
                # zuletzt, damit eine minimale Fremd-Tabelle ohne diese Spalten die übrigen Maps
                # nicht verwirft; ORDER BY liefert je sc_id den jüngsten Snapshot zuerst.
                if _table_exists(tdb, "track_snapshots"):
                    for row in tdb.execute(
                        "SELECT sc_id, plays, likes, reposts, comments FROM track_snapshots "
                        "ORDER BY sc_id ASC, datetime(recorded_at) DESC, id DESC"
                    ):
                        if row["sc_id"] is None:
                            continue
                        sid = int(row["sc_id"])
                        if sid in snapshot_map:
                            continue
                        snapshot_map[sid] = {
                            "plays": int(row["plays"] or 0),
                            "likes": int(row["likes"] or 0),
                            "reposts": int(row["reposts"] or 0),
                            "comments": int(row["comments"] or 0),
                        }
        except sqlite3.Error:
            pass

    try:
        with closing(_connect_readonly(state_path)) as sdb:
            if not _table_exists(sdb, "seen"):
                return DigestSearchResult()
            seen_cols = {col["name"] for col in sdb.execute("PRAGMA table_info(seen)").fetchall()}
            has_artist = "artist" in seen_cols
            select_cols = "id, url, title, reported_at, artist" if has_artist else "id, url, title, reported_at"
            # since als Parameter, nie im SQL-Text: der Wert kommt aus einem Cookie.
            where, args = ("WHERE reported_at > ? ", [since]) if since else ("", [])
            rows = sdb.execute(
                f"SELECT {select_cols} FROM seen {where}ORDER BY reported_at DESC, id DESC", args
            ).fetchall()
    except sqlite3.Error:
        return DigestSearchResult()

    items: list[DigestItem] = []
    for r in rows:
        sc_id = int(r["id"])
        raw_title = str(r["title"] or "")
        artist, title = _parse_artist_title(raw_title)
        if artist is None and has_artist and r["artist"] and str(r["artist"]).strip():
            artist = str(r["artist"]).strip()
            title = raw_title
        url = str(r["url"] or "")
        reported_at = str(r["reported_at"] or "")

        full_title = f"{artist} {title}".strip() if artist else title
        # Remixer-Tokens nur aus dem Titel: ein Klammer-Zusatz im Artist-Namen ist kein Remixer.
        q_key = NameKey(
            tokens=frozenset(normalize(full_title)),
            remix=frozenset(remixer_tokens(title)),
        )

        # Die gespeicherte URL des Eintrags in Vergleichsform: trifft sie eine tracks-Zeile
        # mit passendem Status, gilt der Track als vorhanden – unabhängig vom Dateinamen.
        digest_url = normalize_url(url)
        in_inbox = (
            (sc_id in inbox_ids)
            or (digest_url in inbox_urls)
            or inbox_index.find(q_key) is not None
        )
        in_coll = (
            (sc_id in archive_ids)
            or (digest_url in archive_urls)
            or archive_index.find(q_key) is not None
        )
        # Handkorrektur des Matchers schlägt alle automatischen Treffer (Issue #325).
        override = match_overrides.get(sc_id)
        if override == "already_in_collection":
            in_coll = True
        elif override == "not_duplicate":
            in_coll = False

        purchase_url = store_map.get(sc_id)
        gate_url = gate_map.get(sc_id)
        if purchase_url:
            kind = "store"
        elif gate_url:
            kind = "gate"
        elif in_inbox or in_coll:
            kind = "native"
        else:
            kind = "stream"

        snap = snapshot_map.get(sc_id, {})
        item = DigestItem(
            sc_id=sc_id,
            url=url,
            title=title,
            artist=artist,
            reported_at=reported_at,
            download_kind=kind,
            purchase_url=purchase_url,
            gate_url=gate_url if kind == "gate" else None,
            gate_done_at=gate_done_map.get(sc_id) if kind == "gate" else None,
            feedback=feedback_map.get(sc_id),
            in_collection=in_coll,
            in_inbox=in_inbox,
            plays=snap.get("plays", 0),
            likes=snap.get("likes", 0),
            reposts=snap.get("reposts", 0),
            comments=snap.get("comments", 0),
        )

        if search:
            s_low = search.strip().lower()
            t_low = item.title.lower()
            a_low = (item.artist or "").lower()
            raw_low = raw_title.lower()
            if s_low not in t_low and s_low not in a_low and s_low not in raw_low:
                continue

        if status_filter:
            st = status_filter.strip().lower()
            if st == "collection" and not item.in_collection:
                continue
            elif st == "inbox" and not item.in_inbox:
                continue
            elif st == "open" and (item.in_collection or item.in_inbox):
                continue

        if download_kind:
            dk = download_kind.strip().lower()
            if item.download_kind != dk:
                continue

        if feedback:
            fb = feedback.strip().lower()
            if fb == "none":
                if item.feedback is not None:
                    continue
            elif item.feedback != fb:
                continue

        items.append(item)

    if sort and sort in DIGEST_SORT_FIELDS:
        def _digest_sort_key(it: DigestItem) -> tuple[bool, Any]:
            if sort == "date":
                v = it.reported_at or ""
            elif sort == "artist":
                v = (it.artist or "").lower()
            elif sort == "title":
                v = (it.title or "").lower()
            elif sort == "download_kind":
                v = (it.download_kind or "").lower()
            elif sort == "status":
                if it.in_collection:
                    v = "sammlung"
                elif it.in_inbox:
                    v = "inbox"
                else:
                    v = "offen"
            elif sort == "feedback":
                v = (it.feedback or "").lower()
            elif sort == "plays":
                v = int(it.plays or 0)
            elif sort == "likes":
                v = int(it.likes or 0)
            else:
                v = ""
            is_empty = (v == "")
            if descending:
                return (not is_empty, v)
            return (is_empty, v)

        items.sort(key=_digest_sort_key, reverse=descending)

    limit = max(0, min(int(limit), 200))
    offset = max(0, int(offset))
    total = len(items)
    paged_items = items[offset : offset + limit] if limit > 0 else []

    return DigestSearchResult(total=total, items=paged_items)


def save_track_feedback(
    track_db_path: str | Path,
    sc_id: int,
    value: str,
) -> bool:
    """Speichert das Feedback eines Tracks in ``sc_feedback`` der Track-DB.

    Gültige Werte: ``'like'``, ``'dislike'``, ``'later'``. Letzte Wahl gewinnt (Upsert je
    SoundCloud-ID), ``updated_at`` wird auf jetzt gesetzt. Gibt ``True`` bei Erfolg zurück,
    ``False`` bei ungültigem Wert, fehlender Datei/Tabelle oder DB-Fehler – wirft nie.

    Die Verbindung wird im Modus ``rw`` geöffnet: ein unbekannter Pfad legt so keine leere
    Datenbank an, sondern führt zu ``False`` (gleiches Prinzip wie die lesenden Abfragen).
    """
    if value not in FEEDBACK_VALUES:
        return False
    try:
        sc_id_int = int(sc_id)
    except (TypeError, ValueError):
        return False
    try:
        uri = f"file:{Path(track_db_path).as_posix()}?mode=rw"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute(
                """
                INSERT INTO sc_feedback (sc_id, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(sc_id) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (sc_id_int, value),
            )
            # Verlauf (#596): scheitert der Eintrag, bleibt die Bewertung trotzdem gespeichert.
            log_activity(db, "web", "feedback", sc_id=sc_id_int, detail=value)
            db.commit()
    except sqlite3.Error:
        return False
    return True


def save_match_override(
    track_db_path: str | Path,
    sc_id: int,
    override_type: str,
) -> bool:
    """Speichert oder löscht die Handkorrektur zu einer SoundCloud-ID in match_overrides.

    override_type "already_in_collection" oder "not_duplicate": TrackDB.set_match_override(sc_id, override_type, "Dashboard").
    override_type "clear": TrackDB.remove_match_override(sc_id); True auch, wenn nichts zu löschen war.
    Anderer Typ, nicht zahlige sc_id, fehlende Datenbankdatei oder DB-Fehler: False, nichts wird geschrieben.
    Eine fehlende Datei wird nicht angelegt. Wirft nie.
    """
    if isinstance(sc_id, bool) or not isinstance(sc_id, int):
        return False
    if override_type not in ("already_in_collection", "not_duplicate", "clear"):
        return False
    try:
        path = Path(track_db_path)
        if not path.is_file():
            return False
        from . import database

        with database.TrackDB(path) as db:
            if override_type == "clear":
                db.remove_match_override(sc_id)
            else:
                db.set_match_override(sc_id, override_type, "Dashboard")
            if log_activity(db.db, "web", "match_override", sc_id=sc_id, detail=override_type):
                db.db.commit()
        return True
    except Exception as exc:
        log.debug("save_match_override fehlgeschlagen: %s", exc)
        return False


# ------------------------------------------------------------- Quarantäne (Issue #341)


def _rejected_like_clause(search: str) -> tuple[str, list[Any]]:
    """Wortsuche für die Quarantäne-Liste über Titel, URL und Ablehnungsgrund.

    Wie :func:`_like_clause` müssen alle Wörter passen (UND); ``%`` und ``_`` werden
    escaped, damit sie keine Platzhalter sind. Die Tabelle ``rejected`` hat keine
    Artist-Spalte, deshalb sucht die Quarantäne über Titel, URL und Grund.
    """
    clauses: list[str] = []
    params: list[Any] = []
    for word in str(search).split():
        escaped = (
            word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        clauses.append(
            "(title LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\' "
            "OR reason LIKE ? ESCAPE '\\')"
        )
        params.extend((f"%{escaped}%",) * 3)
    return " AND ".join(clauses), params


def query_rejected_tracks(
    state_db_path: str | Path,
    *,
    search: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """Liest abgelehnte Tracks rein lesend aus der Tabelle ``rejected`` der State-DB.

    Gibt ``{'total': int, 'items': [...]}`` zurück, sortiert nach ``rejected_at`` DESC und
    ``id`` DESC; ``search`` ist eine Wortsuche über Titel, URL und Ablehnungsgrund.
    ``limit`` wird auf :data:`MAX_LIMIT` begrenzt, ``total`` zählt alle Treffer unabhängig
    von ``limit``. Jeder Treffer enthält zusätzlich ``artist``, soweit der gespeicherte
    Titel die Form ``Artist - Titel`` hat (die Quarantäne-Tabelle kennt keine eigene
    Artist-Spalte). Fehlt die Datei oder die Tabelle, kommt ein leeres Ergebnis zurück;
    die Funktion wirft nie und legt keine Datei an.
    """
    limit = max(0, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))

    where: list[str] = []
    params: list[Any] = []
    if search:
        clause, extra = _rejected_like_clause(search)
        if clause:
            where.append(f"({clause})")
            params.extend(extra)
    clause_sql = f" WHERE {' AND '.join(where)}" if where else ""

    try:
        with closing(_connect_readonly(state_db_path)) as db:
            if not _table_exists(db, "rejected"):
                return {"total": 0, "items": []}
            rej_cols = {col["name"] for col in db.execute("PRAGMA table_info(rejected)").fetchall()}
            has_artist = "artist" in rej_cols
            total = int(db.execute(
                f"SELECT COUNT(*) FROM rejected{clause_sql}", params
            ).fetchone()[0])
            select_cols = (
                "id, url, title, reason, cutoff_hz, rejected_at, artist"
                if has_artist else
                "id, url, title, reason, cutoff_hz, rejected_at"
            )
            rows = db.execute(
                f"SELECT {select_cols} "
                f"FROM rejected{clause_sql} "
                "ORDER BY rejected_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
    except sqlite3.Error:
        return {"total": 0, "items": []}

    items: list[dict[str, Any]] = []
    for row in rows:
        title = str(row["title"] or "")
        artist, _ = _parse_artist_title(title)
        if artist is None and has_artist and row["artist"] and str(row["artist"]).strip():
            artist = str(row["artist"]).strip()
        items.append({
            "id": int(row["id"]),
            "url": str(row["url"] or ""),
            "title": title,
            "artist": artist,
            "reason": str(row["reason"] or ""),
            "cutoff_hz": row["cutoff_hz"],
            "rejected_at": str(row["rejected_at"] or ""),
        })
    return {"total": total, "items": items}


def retry_quarantined_track(
    state_db_path: str | Path,
    track_id: int,
    track_db_path: str | Path | None = None,
) -> bool:
    """Gibt einen Track aus der Quarantäne frei (wie Bot-Befehl ``/retry <id>``).

    Entfernt den Eintrag über ``State.unmark_rejected`` aus ``rejected`` und vorsorglich
    aus ``seen``, damit der Track beim nächsten Lauf erneut geprüft wird. Gibt ``True``
    zurück, wenn ein Quarantäne-Eintrag gelöscht wurde, sonst ``False``. Fehlt die Datei,
    wird sie nicht angelegt; die Funktion wirft nie.
    """
    state_path = Path(state_db_path)
    if not state_path.is_file():
        return False
    try:
        with State(state_path) as state:
            removed = state.unmark_rejected(int(track_id))
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return False
    if removed and track_db_path:
        t_path = Path(track_db_path)
        if t_path.is_file():
            from . import database

            with database.TrackDB(t_path) as db:
                log_activity(db.db, "web", "retry", sc_id=int(track_id))
                db.db.commit()
    return removed


def query_download_retries(
    state_db_path: str | Path,
    *,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """Liest die Download-Retry-Warteschlange (``download_retries`` in ``seen.sqlite``) rein lesend.

    Sortiert ``pending`` vor ``failed``, danach jüngste zuerst. Fehlt die Datei oder
    die Tabelle, kommt eine leere Struktur ohne Ausnahme zurück (legt nichts an).
    """
    empty = {"total": 0, "pending": 0, "failed": 0, "items": []}
    path = Path(state_db_path)
    if not path.is_file():
        return empty

    lim = max(0, min(int(limit), MAX_LIMIT))
    off = max(0, int(offset))
    try:
        with closing(_connect_readonly(path)) as db:
            if not _table_exists(db, "download_retries"):
                return empty
            total = int(db.execute("SELECT COUNT(*) FROM download_retries").fetchone()[0])
            pending = int(
                db.execute("SELECT COUNT(*) FROM download_retries WHERE status = 'pending'").fetchone()[0]
            )
            failed = int(
                db.execute("SELECT COUNT(*) FROM download_retries WHERE status = 'failed'").fetchone()[0]
            )
            rows = db.execute(
                "SELECT id, sc_id, url, title, artist, attempts, last_error, status, created_at, updated_at "
                "FROM download_retries "
                "ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END ASC, updated_at DESC, id DESC "
                "LIMIT ? OFFSET ?",
                (lim, off),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return empty

    items = [
        {
            "id": int(r["id"]),
            "sc_id": int(r["sc_id"]),
            "url": str(r["url"] or ""),
            "title": str(r["title"] or ""),
            "artist": str(r["artist"] or ""),
            "attempts": int(r["attempts"] or 0),
            "last_error": redact(str(r["last_error"])) if r["last_error"] else "",
            "status": str(r["status"] or "pending"),
            "created_at": str(r["created_at"] or ""),
            "updated_at": str(r["updated_at"] or ""),
        }
        for r in rows
    ]
    return {"total": total, "pending": pending, "failed": failed, "items": items}


def dismiss_download_retry(
    state_db_path: str | Path,
    sc_id: int,
    track_db_path: str | Path | None = None,
) -> bool:
    """Entfernt einen Eintrag aus ``download_retries`` (Verwerfen im Dashboard, #771).

    Protokolliert bei Erfolg einen Verlaufseintrag ``dismiss_retry`` in ``activity_log``,
    sofern ``track_db_path`` existiert. Legt eine fehlende DB-Datei nicht an und wirft nie.
    """
    path = Path(state_db_path)
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(str(path), timeout=30.0)) as db:
            if not _table_exists(db, "download_retries"):
                return False
            cur = db.execute("DELETE FROM download_retries WHERE sc_id = ?", (int(sc_id),))
            db.commit()
            removed = cur.rowcount > 0
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return False
    if removed and track_db_path:
        t_path = Path(track_db_path)
        if t_path.is_file():
            try:
                from . import database

                with database.TrackDB(t_path) as tdb:
                    log_activity(tdb.db, "web", "dismiss_retry", sc_id=int(sc_id))
                    tdb.db.commit()
            except (sqlite3.Error, OSError):
                pass
    return removed
