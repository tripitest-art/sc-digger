"""Filter-Pipeline: BPM, Scoring (perzentil-basiert), Download-Klassifizierung."""
from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .db import ArtistReputation, TrackDB
from .models import Config, DownloadKind, Track

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")

GATE_HOSTS = {
    "hypeddit.com": DownloadKind.HYPEDDIT,
    "droploud.com": DownloadKind.DROPLOUD,
    "toneden.io": DownloadKind.TONEDEN,
    "theartistunion.com": DownloadKind.ARTIST_UNION,
}
STORE_HOSTS = ("bandcamp.com", "beatport.com", "traxsource.com", "juno.co.uk")
CLOUD_HOSTS = ("drive.google.com", "dropbox.com")
WETRANSFER_HOSTS = ("wetransfer.com", "we.tl")
MEGA_HOSTS = ("mega.nz", "mega.co.nz", "mega.io")

DOWNLOAD_PRIORITY: tuple[DownloadKind, ...] = (
    DownloadKind.NATIVE,
    DownloadKind.CLOUD,
    DownloadKind.STORE,
    DownloadKind.WETRANSFER,
    DownloadKind.MEGA,
    DownloadKind.HYPEDDIT,
    DownloadKind.DROPLOUD,
    DownloadKind.TONEDEN,
    DownloadKind.ARTIST_UNION,
    DownloadKind.NONE,
)


def _host(url: str) -> str:
    try:
        h = urlparse(url).hostname or ""
    except ValueError:
        return ""
    return h.lower().removeprefix("www.")


def _host_matches(host: str, needle: str) -> bool:
    return host == needle or host.endswith("." + needle)


# ---------------------------------------------------------------- BPM
BPM_IN_TEXT = re.compile(r"(?<!\d)(1[0-9]{2})\s*bpm\b", re.I)


def estimate_bpm(t: Track) -> float | None:
    """SoundCloud hat kein BPM-Feld. Titel, Tags, Beschreibung nach 'xxx bpm' durchsuchen."""
    hay = " ".join([t.title, " ".join(t.tags), t.description[:600]])
    m = BPM_IN_TEXT.search(hay)
    return float(m.group(1)) if m else None


def filter_bpm(tracks: list[Track], cfg: Config) -> list[Track]:
    lo, hi = cfg["search"]["bpm_min"], cfg["search"]["bpm_max"]
    policy = cfg["search"]["bpm_unknown_policy"]
    out = []
    for t in tracks:
        t.bpm = estimate_bpm(t)
        if t.bpm is None:
            if policy == "keep":
                t.notes.append("BPM unbekannt")
                out.append(t)
        elif lo <= t.bpm <= hi:
            out.append(t)
    return out


# ---------------------------------------------------------------- DJ-Sets
def is_dj_set(t: Track, max_minutes: float) -> bool:
    """True genau dann, wenn t.duration_ms > max_minutes * 60_000 (strikt größer).
    Unbekannte Dauer (0 oder None) -> False. Titelwörter („mix“, „set“, „session“ …)
    werden NICHT ausgewertet."""
    if not t.duration_ms or t.duration_ms <= 0:
        return False
    return t.duration_ms > max_minutes * 60_000


def is_mix_title(t: Track, patterns: list[str]) -> bool:
    """True, wenn eines der Regex-Muster (re.search, re.IGNORECASE) auf t.title passt.
    t.title None -> "". Ungültiges Muster: log.warning mit dem Muster, überspringen, nie werfen.
    Leere Liste -> False."""
    if not patterns or t is None:
        return False
    title = t.title or ""
    for pat in patterns:
        try:
            if re.search(pat, title, re.IGNORECASE):
                return True
        except re.error:
            log.warning("Ungültiges Regex-Muster für Mix-Titel: %r", pat)
            continue
    return False



def filter_sets(tracks: list[Track], cfg: Config) -> list[Track]:
    """Nur für discover: neue Liste ohne DJ-Sets, Reihenfolge bleibt.
    Grenze: cfg["search"].get("max_duration_min", 12).
    Wurde mindestens einer entfernt: log.info("DJ-Sets aussortiert: %d (länger als %s min)", anzahl, grenze)"""
    limit = cfg["search"].get("max_duration_min", 12)
    kept = [t for t in tracks if not is_dj_set(t, limit)]
    removed = len(tracks) - len(kept)
    if removed > 0:
        log.info("DJ-Sets aussortiert: %d (länger als %s min)", removed, limit)
    patterns = cfg["search"].get("set_title_patterns") or []
    if patterns:
        mix_kept = [t for t in kept if not is_mix_title(t, patterns)]
        mix_removed = len(kept) - len(mix_kept)
        if mix_removed > 0:
            log.info("Mix-Titel aussortiert: %d", mix_removed)
        kept = mix_kept
    return kept



def mark_sets(tracks: list[Track], cfg: Config) -> list[Track]:
    """Für alle Modi: entfernt nichts. Für jedes DJ-Set t.set_minutes = round(t.duration_ms / 60_000),
    andere Tracks bleiben unverändert. Gibt dieselbe Liste zurück."""
    limit = cfg["search"].get("max_duration_min", 12)
    for t in tracks:
        if is_dj_set(t, limit):
            t.set_minutes = round(t.duration_ms / 60_000)
    return tracks


# ---------------------------------------------------------------- Genre-Relevanz
def genre_relevant(t: Track, keywords: list[str]) -> bool:
    """Prüft Titel/Genre/Tags auf eines der Suchwörter.

    Für reference_activity() nötig: Reposts/Likes von Referenz-Accounts sind sonst
    ungefiltert deren gesamte Aktivität (Trance, House, Boiler-Room-Sets, ...), nicht
    nur der Schranz/Hard-Techno-Ausschnitt, an dem die Reference-Boost-Logik interessiert ist.
    """
    hay = " ".join([t.title, t.genre, " ".join(t.tags)]).lower()
    return any(k.lower() in hay for k in keywords)


# ---------------------------------------------------------------- Dedup
def dedupe(tracks: list[Track]) -> list[Track]:
    seen: dict[int, Track] = {}
    for t in tracks:
        seen.setdefault(t.id, t)
    return list(seen.values())


# ---------------------------------------------------------------- Spam-Signale & Scoring
def spam_signals(t: Track, phrases: list[str]) -> list[str]:
    """Gründe (Klartext), warum t nach Promo-Netzwerk aussieht; [] wenn unauffällig. Feste Reihenfolge:
    1. "Reposts > 3× Likes"                 wenn t.reposts >= 10 und t.reposts > 3 * t.likes
    2. "viele Reposts, kaum Kommentare"     wenn t.reposts >= 50 und t.comments <= 1
    3. "Promo-Text: <phrase in Kleinbuchstaben>" für die ERSTE Phrase aus phrases, die (Groß/klein egal)
       in t.title, t.description oder einem Eintrag von t.tags vorkommt; höchstens eine solche Zeile.
    None-Felder zählen als leer. Wirft nicht."""
    reasons: list[str] = []
    try:
        reposts = t.reposts or 0
        likes = t.likes or 0
        comments = t.comments or 0

        if reposts >= 10 and reposts > 3 * likes:
            reasons.append("Reposts > 3× Likes")

        if reposts >= 50 and comments <= 1:
            reasons.append("viele Reposts, kaum Kommentare")

        title = (t.title or "").lower()
        desc = (t.description or "").lower()
        tags = [str(tag).lower() for tag in (t.tags or []) if tag]

        for p in phrases:
            if not p:
                continue
            p_lower = p.strip().lower()
            if p_lower in title or p_lower in desc or any(p_lower in tag for tag in tags):
                reasons.append(f"Promo-Text: {p_lower}")
                break
    except Exception as e:
        log.warning("Fehler in spam_signals: %s", e)

    return reasons


def account_slug(url_or_slug: str | None) -> str:
    """Kurzname eines SoundCloud-Profils in Kleinbuchstaben: letztes Pfadsegment einer URL
    (Query-String und abschließendes "/" entfernt) oder der Kurzname selbst, Leerzeichen am Rand
    entfernt. None oder leer -> "". Wirft nicht."""
    if not url_or_slug:
        return ""
    try:
        s = str(url_or_slug).strip()
        if not s:
            return ""
        parsed = urlparse(s)
        path = parsed.path if (parsed.scheme or "/" in s) else s
        segments = [seg for seg in path.split("/") if seg]
        slug = segments[-1] if segments else ""
        return slug.lower()
    except Exception:
        return ""


def is_blocked(t: Track, blocked: list[str]) -> bool:
    """True, wenn account_slug(t.artist_url) nicht leer ist und einem account_slug(b) für b in blocked
    entspricht. Leere Einträge in blocked werden ignoriert."""
    if not t or not blocked:
        return False
    artist_slug = account_slug(getattr(t, "artist_url", None))
    if not artist_slug:
        return False
    blocked_slugs = {account_slug(b) for b in blocked}
    blocked_slugs.discard("")
    return artist_slug in blocked_slugs


def _percentile_rank(value: float, sorted_vals: list[float]) -> float:
    """Anteil der Werte, die <= value sind (0-100)."""
    if not sorted_vals:
        return 0.0
    import bisect
    return 100.0 * bisect.bisect_right(sorted_vals, value) / len(sorted_vals)


def engagement_velocity(
    t: Track,
    now: datetime | None = None,
    *,
    min_age_hours: float = 1.0,
) -> float:
    """Berechnet die Engagement-Geschwindigkeit (Likes pro Stunde seit Upload).

    - t.created_at wird als ISO-8601-Zeitstempel (UTC) geparst.
    - now: Referenzzeitpunkt (default: datetime.now(timezone.utc)). Naive Zeitstempel
      werden als UTC interpretiert.
    - min_age_hours: Mindestalter in Stunden (Glättung gegen Division durch Null oder
      hohe Spikes bei sekundenalten Uploads, default: 1.0).
    - Liegt der Upload in der Zukunft (Clock-Skew) oder ist das Alter < min_age_hours,
      wird min_age_hours verwendet.
    - Bei ungültigem oder fehlendem created_at (None, leer, Syntaxfehler) -> 0.0.
    - Ist t.likes None oder <= 0 -> 0.0.
    - Rückgabe: float >= 0.0 (Likes / effektive Stunden)."""
    if t is None:
        return 0.0
    likes = getattr(t, "likes", None)
    if likes is None or likes <= 0:
        return 0.0

    created_raw = getattr(t, "created_at", None)
    if not created_raw:
        return 0.0

    try:
        created_str = str(created_raw).strip()
        if not created_str:
            return 0.0
        created_dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
        else:
            created_dt = created_dt.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return 0.0

    if now is None:
        ref_now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        ref_now = now.replace(tzinfo=timezone.utc)
    else:
        ref_now = now.astimezone(timezone.utc)

    age_hours = (ref_now - created_dt).total_seconds() / 3600.0
    effective_hours = max(age_hours, min_age_hours)
    if effective_hours <= 0:
        return 0.0

    return float(likes / effective_hours)


def artist_reputation_score(
    rep: ArtistReputation | None,
    cfg: dict[str, Any] | None = None,
) -> tuple[float, str | None]:
    """Berechnet Score-Bonus oder -Malus anhand der Artist-Reputation.

    cfg-Schlüssel (mit Standardwerten):
    - boost_per_like: float (5.0), boost_per_download: float (2.0), boost_per_star: float (2.0), max_boost: float (20.0)
    - min_dislikes_for_penalty: int (3), penalty: float (15.0)

    Rückgabe: (delta, note_text oder None).
    - Keine Downloads, keine Likes, keine Sterne und genug Dislikes -> (-penalty, 'Artist-Malus: <n> 👎')
    - Positiver Boost aus Likes/Downloads/Sternen (gedeckelt auf max_boost) -> (boost, 'Artist-Bonus: +<boost>')
    - Sonst: (0.0, None)
    """
    if rep is None:
        return 0.0, None
    c = cfg or {}
    boost_per_like = c.get("boost_per_like", 5.0)
    boost_per_download = c.get("boost_per_download", 2.0)
    boost_per_star = c.get("boost_per_star", 2.0)
    max_boost = c.get("max_boost", 20.0)
    min_dislikes = c.get("min_dislikes_for_penalty", 3)
    penalty = c.get("penalty", 15.0)

    likes = rep.likes or 0
    downloads = rep.downloads or 0
    dislikes = rep.dislikes or 0
    stars = getattr(rep, "stars", 0) or 0

    if likes == 0 and downloads == 0 and stars == 0 and dislikes >= min_dislikes:
        return -float(penalty), f"Artist-Malus: {dislikes} 👎"

    raw_boost = boost_per_like * likes + boost_per_download * downloads + boost_per_star * stars
    if raw_boost > 0:
        boost = float(min(max_boost, raw_boost))
        return boost, f"Artist-Bonus: +{boost:g}"
    return 0.0, None


def score_tracks(tracks: list[Track], cfg: Config, apply_filter: bool = True) -> list[Track]:
    """Berechnet zusätzlich für jeden Track im Pool vel = engagement_velocity(t, now),
    speichert vel auf t.velocity und bezieht w.get("velocity", 0.0) * _percentile_rank(vel, vel_sorted)
    in t.score ein (analog zu like_ratio, repost_ratio, comment_ratio). Fehlt velocity
    in weights oder ist 0.0, verhält sich das Scoring wie bisher."""
    sc = cfg["scoring"]
    blocked = sc.get("blocked_accounts")
    if apply_filter and blocked:
        kept = [t for t in tracks if not is_blocked(t, blocked)]
        removed = len(tracks) - len(kept)
        if removed > 0:
            log.info("Gesperrte Accounts aussortiert: %d", removed)
        tracks = kept

    pool = [t for t in tracks if t.plays >= sc["min_plays"]] if apply_filter else list(tracks)
    if len(pool) < 10:
        log.warning("Nur %d Kandidaten über min_plays -> Perzentile wenig aussagekräftig", len(pool))

    like_sorted = sorted(t.like_ratio for t in pool)
    rep_sorted = sorted(t.repost_ratio for t in pool)
    com_sorted = sorted(t.comment_ratio for t in pool)
    w = sc["weights"]
    now = datetime.now(timezone.utc)
    max_age = cfg["search"]["max_age_days"]

    for t in pool:
        t.velocity = engagement_velocity(t, now=now)
    vel_sorted = sorted(t.velocity for t in pool)
    vel_weight = w.get("velocity", 0.0)

    rep_cfg = sc.get("artist_reputation") or {}
    reputations: dict[str, ArtistReputation] = {}
    if rep_cfg.get("enabled", True):
        db_path = (cfg.raw.get("state") or {}).get("track_db_path")
        if db_path and Path(db_path).exists():
            try:
                with TrackDB(db_path) as db:
                    reputations = db.get_artist_reputations()
            except Exception as e:
                log.warning("Artist-Reputation konnte nicht geladen werden: %s", e)

    for t in pool:
        try:
            created = datetime.fromisoformat(t.created_at.replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            age_days = (now - created).days
        except (ValueError, TypeError, AttributeError):
            age_days = max_age
        recency = max(0.0, 1.0 - age_days / max_age)
        # log-Dämpfung: sehr viele Plays sollen nicht automatisch gewinnen
        t.score = (
            w.get("like_ratio", 0.0) * _percentile_rank(t.like_ratio, like_sorted)
            + w.get("repost_ratio", 0.0) * _percentile_rank(t.repost_ratio, rep_sorted)
            + w.get("comment_ratio", 0.0) * _percentile_rank(t.comment_ratio, com_sorted)
            + vel_weight * _percentile_rank(t.velocity, vel_sorted)
            + w.get("recency", 0.0) * 100.0 * recency
        )
        if t.reference_hit:
            t.score += sc.get("reference_boost", 0)
        reasons = spam_signals(t, sc.get("spam_phrases") or [])
        if reasons:
            t.score -= sc.get("spam_penalty", 0)
            t.notes.append("Promo-Verdacht: " + "; ".join(reasons))
        rep = reputations.get((t.artist or "").strip().lower())
        rep_delta, rep_note = artist_reputation_score(rep, rep_cfg)
        if rep_delta:
            t.score += rep_delta
        if rep_note:
            t.notes.append(rep_note)
    scores = sorted(t.score for t in pool)
    for t in pool:
        t.percentile = _percentile_rank(t.score, scores)

    if apply_filter:
        pool = [
            t for t in pool
            if t.like_ratio >= sc["min_like_ratio"] and t.percentile >= sc["min_percentile"]
        ]
    pool.sort(key=lambda t: t.score, reverse=True)
    return pool


# ---------------------------------------------------------------- Download-Klassifizierung
def classify_url(url: str) -> tuple[DownloadKind, str]:
    """Klassifiziert eine einzelne URL anhand von Host und Pfad."""
    h = _host(url)
    for gate_host, kind in GATE_HOSTS.items():
        if _host_matches(h, gate_host):
            return kind, url
    if any(_host_matches(h, w) for w in WETRANSFER_HOSTS):
        return DownloadKind.WETRANSFER, url
    if any(_host_matches(h, m) for m in MEGA_HOSTS):
        return DownloadKind.MEGA, url
    if any(_host_matches(h, s) for s in STORE_HOSTS):
        return DownloadKind.STORE, url
    if any(_host_matches(h, c) for c in CLOUD_HOSTS):
        return DownloadKind.CLOUD, url
    return DownloadKind.NONE, url


def classify_download(t_or_url: Track | str) -> Track | tuple[DownloadKind, str]:
    """Bestimmt den Download-Weg. Gates werden nur erkannt, nie durchlaufen.

    Kann entweder mit einem Track-Objekt (Pipeline) oder einer URL als String
    aufgerufen werden.
    """
    if isinstance(t_or_url, str):
        return classify_url(t_or_url)

    t = t_or_url
    if t.downloadable and t.has_downloads_left:
        t.download_kind = DownloadKind.NATIVE
        t.download_link = t.url
        return t

    candidates: list[str] = []
    if t.purchase_url:
        candidates.append(t.purchase_url)
    candidates += URL_RE.findall(t.description or "")

    store_hit = cloud_hit = wetransfer_hit = mega_hit = None
    for u in candidates:
        h = _host(u)
        for gate_host, kind in GATE_HOSTS.items():
            if _host_matches(h, gate_host):
                t.download_kind, t.download_link = kind, u
                return t
        if not cloud_hit and any(_host_matches(h, c) for c in CLOUD_HOSTS):
            cloud_hit = u
        if not store_hit and any(_host_matches(h, s) for s in STORE_HOSTS):
            store_hit = u
        if not wetransfer_hit and any(_host_matches(h, w) for w in WETRANSFER_HOSTS):
            wetransfer_hit = u
        if not mega_hit and any(_host_matches(h, m) for m in MEGA_HOSTS):
            mega_hit = u

    if cloud_hit:
        t.download_kind, t.download_link = DownloadKind.CLOUD, cloud_hit
    elif store_hit:
        t.download_kind, t.download_link = DownloadKind.STORE, store_hit
    elif wetransfer_hit:
        t.download_kind, t.download_link = DownloadKind.WETRANSFER, wetransfer_hit
    elif mega_hit:
        t.download_kind, t.download_link = DownloadKind.MEGA, mega_hit
    else:
        t.download_kind, t.download_link = DownloadKind.NONE, None
    return t
