"""Dünner Client für die inoffizielle SoundCloud api-v2.

Hinweise:
- Es gibt keinen offiziellen öffentlichen Zugang für neue Apps. Die client_id
  wird aus dem Frontend-JS von soundcloud.com gelesen und wechselt gelegentlich.
- Es werden nur öffentliche Metadaten gelesen. Kein Login, keine Downloads hier.
- Wenn diese Schicht bricht, ist sie die einzige Stelle, die angepasst werden muss.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Iterator, Sequence

from urllib.parse import urljoin, urlparse

import requests

from .models import Track

log = logging.getLogger(__name__)

API = "https://api-v2.soundcloud.com"
NET_BACKOFF_S: tuple[float, ...] = (5, 15, 45, 90)  # Wartezeit vor Versuch 2, 3, 4, 5
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_SHORTLINK_HOST = "on.soundcloud.com"
_MAX_REDIRECTS = 5


def _is_soundcloud_host(host: str) -> bool:
    return host == "soundcloud.com" or host.endswith(".soundcloud.com")


def _is_https_host(url: str, host_ok) -> bool:
    """True, wenn ``url`` https ist und der per urlparse gelesene Host ``host_ok`` erfüllt."""
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme.lower() == "https" and host_ok((parsed.hostname or "").lower())
    except ValueError:
        return False


class SoundCloudError(RuntimeError):
    pass


class ClientIdError(SoundCloudError):
    """client_id nicht aus dem Frontend lesbar. Betrifft jede api-v2-Anfrage."""


class RateLimitError(SoundCloudError):
    """SoundCloud antwortet auch nach allen Wiederholungen mit 429."""


class TokenStatus(str, Enum):
    MISSING = "missing"
    VALID = "valid"
    INVALID = "invalid"
    UNKNOWN = "unknown"


def check_auth_token(
    token: str | None,
    *,
    client_id: str | None = None,
    get: Callable | None = None,
    timeout: float = 15.0,
) -> TokenStatus:
    """Prüft den SOUNDCLOUD_AUTH_TOKEN gegen /me.

    token None oder "" -> MISSING, ohne Netzwerkanfrage.
    Sonst genau ein GET auf https://api-v2.soundcloud.com/me mit OAuth-Header und optionaler client_id.
    200 -> VALID, 401/403 -> INVALID, andere Statuscodes oder Netzfehler -> UNKNOWN.
    Das Token wird nie geloggt.
    """
    if not token:
        return TokenStatus.MISSING

    getter = get if get is not None else requests.get
    headers = {
        "Authorization": f"OAuth {token}",
        "User-Agent": UA,
    }
    params = {"client_id": client_id} if client_id else {}

    try:
        resp = getter(f"{API}/me", headers=headers, params=params, timeout=timeout)
        if resp.status_code == 200:
            return TokenStatus.VALID
        if resp.status_code in (401, 403):
            return TokenStatus.INVALID
        log.warning("SoundCloud /me antwortete mit Status %s", resp.status_code)
        return TokenStatus.UNKNOWN
    except Exception as exc:
        log.warning("SoundCloud /me Anfrage fehlgeschlagen: %s", type(exc).__name__)
        return TokenStatus.UNKNOWN


def _parse_created_at(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _neuer_als(raw_created_at: str | None, since: datetime) -> bool | None:
    """Ordnet einen Track relativ zum Zeitfenster ein.

    True = neu genug, False = zu alt, None = ``created_at`` nicht lesbar. Die Unterscheidung
    ist der Punkt: „zu alt“ ist normal, „nicht lesbar“ heißt, dass ein Track ungeprüft
    herausfällt — das darf nicht wie ein gewöhnlicher Alterstreffer aussehen (Regel 7).
    """
    created = _parse_created_at(raw_created_at)
    if created is None:
        return None
    return created >= since


class SoundCloudClient:
    def __init__(self, request_delay: float = 0.6):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.client_id: str | None = None
        self.delay = request_delay
        self.net_down = False
        self._lib = None  # soundcloud-v2-Lib, nur für Reposts/Likes der Referenz-Accounts

    def get_client_id(self) -> str:
        """Gibt die client_id zurück; ermittelt sie bei Bedarf aus dem Frontend."""
        self._ensure_client_id()
        assert self.client_id is not None
        return self.client_id

    @property
    def lib(self):
        """Lazy-init der soundcloud-v2-Lib (kommt mit scdl, steht aber explizit in requirements)."""
        if self._lib is None:
            import soundcloud as sc_lib
            self._lib = sc_lib.SoundCloud()
        return self._lib

    # ---------- Netzwerk ----------
    def _net_get(self, url: str, **kw) -> requests.Response:
        """GET mit Wiederholung bei Verbindungsfehlern (z. B. kurzer DNS-Aussetzer).

        Ohne das fällt eine ganze Quelle aus dem Digest, obwohl der nächste Versuch
        Sekunden später klappt. HTTP-Statuscodes behandelt der Aufrufer.
        Nach einem endgültigen Fehlschlag wird net_down gesetzt: weitere Zugriffe
        scheitern dann sofort, bis wieder einer gelingt.
        """
        if self.net_down:
            r = self.s.get(url, **kw)
            self.net_down = False
            return r
        for attempt in range(len(NET_BACKOFF_S) + 1):
            try:
                r = self.s.get(url, **kw)
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt == len(NET_BACKOFF_S):
                    self.net_down = True
                    raise
                wait = NET_BACKOFF_S[attempt]
                log.warning("Netzwerkfehler (%s), neuer Versuch in %ds", type(e).__name__, wait)
                time.sleep(wait)
            else:
                self.net_down = False
                return r
        raise AssertionError("unerreichbar")

    # ---------- client_id ----------
    def _fetch_client_id(self) -> str:
        html = self._net_get("https://soundcloud.com", timeout=20).text
        scripts = re.findall(r'<script crossorigin src="(https://[^"]+\.js)"', html)
        for url in reversed(scripts):
            js = self._net_get(url, timeout=20).text
            m = re.search(r'client_id\s*[:=]\s*"([a-zA-Z0-9]{32})"', js)
            if m:
                return m.group(1)
        raise ClientIdError("client_id konnte nicht ermittelt werden")

    def _ensure_client_id(self) -> None:
        if not self.client_id:
            self.client_id = self._fetch_client_id()
            log.info("client_id ermittelt")

    # ---------- HTTP ----------
    def _get(self, path_or_url: str, params: dict | None = None) -> dict:
        self._ensure_client_id()
        url = path_or_url if path_or_url.startswith("http") else f"{API}{path_or_url}"
        params = dict(params or {})
        params["client_id"] = self.client_id
        last_status = None
        for attempt in range(3):
            r = self._net_get(url, params=params, timeout=20)
            last_status = r.status_code
            if r.status_code == 401 or r.status_code == 403:
                # client_id abgelaufen -> neu holen
                self.client_id = None
                self._ensure_client_id()
                params["client_id"] = self.client_id
                continue
            if r.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code in (500, 502, 503, 504):
                if attempt < 2:
                    wait = 2 * (attempt + 1)
                    log.warning("SoundCloud HTTP %d für %s, neuer Versuch in %ds",
                                r.status_code, url, wait)
                    time.sleep(wait)
                    continue
            r.raise_for_status()
            time.sleep(self.delay)
            return r.json()
        if last_status == 429:
            raise RateLimitError(f"Request fehlgeschlagen: {url}")
        raise SoundCloudError(f"Request fehlgeschlagen: {url}")

    def _paginate(self, path: str, params: dict, limit: int) -> Iterator[dict]:
        page = self._get(path, {**params, "limit": min(limit, 50)})
        seen = 0
        while True:
            for item in page.get("collection", []):
                yield item
                seen += 1
                if seen >= limit:
                    return
            nxt = page.get("next_href")
            if not nxt:
                return
            page = self._get(nxt)

    # ---------- Mapping ----------
    @staticmethod
    def _to_track(d: dict) -> Track | None:
        # Playlist-Stubs oder gelöschte Tracks überspringen
        if d.get("kind") != "track" or not d.get("title"):
            return None
        user = d.get("user") or {}
        tag_list = d.get("tag_list") or ""
        tags = re.findall(r'"([^"]+)"|(\S+)', tag_list)
        tags = [a or b for a, b in tags]
        return Track(
            id=d["id"],
            title=d["title"],
            url=d.get("permalink_url", ""),
            artist=user.get("username", ""),
            artist_url=user.get("permalink_url", ""),
            created_at=d.get("created_at", ""),
            duration_ms=d.get("full_duration") or d.get("duration") or 0,
            genre=d.get("genre") or "",
            tags=tags,
            description=d.get("description") or "",
            bpm=None,  # SoundCloud liefert kein verlässliches BPM-Feld
            plays=d.get("playback_count") or 0,
            likes=d.get("likes_count") or d.get("favoritings_count") or 0,
            reposts=d.get("reposts_count") or 0,
            comments=d.get("comment_count") or 0,
            downloadable=bool(d.get("downloadable")),
            has_downloads_left=bool(d.get("has_downloads_left", True)),
            purchase_url=d.get("purchase_url"),
            purchase_title=d.get("purchase_title"),
            artwork_url=d.get("artwork_url") or None,
        )

    # ---------- Stream-Preview ----------
    @staticmethod
    def _transcoding_url(raw: dict) -> str | None:
        """Wählt aus raw["media"]["transcodings"] die progressive URL, sonst die
        erste URL mit format.protocol == "hls". Kein media, leere Liste oder
        keine passende URL -> None. ANNAHME (nicht im Repo belegt): das
        api-v2-Track-Dict enthält media.transcodings[] mit url und format.protocol.
        """
        media = raw.get("media") or {}
        transcodings = media.get("transcodings") or []
        hls = None
        for tc in transcodings:
            url = tc.get("url")
            if not url:
                continue
            protocol = (tc.get("format") or {}).get("protocol")
            if protocol == "progressive":
                return url
            if protocol == "hls" and hls is None:
                hls = url
        return hls

    def preview_url(self, track_id: int) -> str | None:
        """Liefert die eigentliche Stream-Preview-URL oder None.

        Zwei Stufen (ANNAHME, nicht im Repo belegt):
        1. Track-Dict über _get holen und per _transcoding_url die transcoding.url
           wählen (progressive bevorzugt). Ohne URL -> None.
        2. Diese transcoding.url mit angehängter client_id erneut via _get laden;
           die Antwort ist JSON und enthält {"url": "<stream-url>"}. Fehlt "url"
           oder ist es leer -> None.

        SoundCloudError aus _get wird propagiert.
        """
        raw = self._get(f"/tracks/{int(track_id)}")
        transcoding_url = self._transcoding_url(raw)
        if not transcoding_url:
            return None
        resolved = self._get(transcoding_url)
        stream_url = resolved.get("url") if isinstance(resolved, dict) else None
        return stream_url or None

    # ---------- öffentliche API ----------
    def search_tracks(self, query: str, limit: int = 10) -> list[Track]:
        """Freie Suche: api-v2 /search/tracks mit params {"q": query} (kein Datumsfilter, kein sort),
        über self._paginate; Einträge, die _to_track verwirft (Playlists, Stubs), entfallen."""
        out: list[Track] = []
        for raw in self._paginate("/search/tracks", {"q": query}, limit):
            t = self._to_track(raw)
            if t:
                out.append(t)
        return out

    def search_tag(self, tag: str, max_age_days: int, limit: int) -> list[Track]:
        """Neueste Tracks zu einem Tag. Filter created_at.to/from serverseitig."""
        since = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        params = {
            "q": tag,
            "filter.created_at": "last_week" if max_age_days <= 7 else "last_month",
            "sort": "recent",
        }
        out: list[Track] = []
        unlesbar: list[str] = []
        for raw in self._paginate("/search/tracks", params, limit):
            t = self._to_track(raw)
            if not t:
                continue
            aktuell = _neuer_als(t.created_at, since)
            if aktuell is None:
                unlesbar.append(t.created_at)
                continue
            if not aktuell:
                continue
            out.append(t)
        if unlesbar:
            log.warning(
                "Tag %r: %d Track(s) ohne lesbares created_at verworfen (Beispiel: %r)",
                tag, len(unlesbar), unlesbar[0],
            )
        log.info("Tag %r: %d Tracks", tag, len(out))
        return out

    def user_uploads(self, profile_url: str, max_age_days: int, limit: int = 30) -> list[Track]:
        info = self._get("/resolve", {"url": profile_url})
        uid = info.get("id")
        if not uid:
            log.warning("Profil nicht auflösbar: %s", profile_url)
            return []
        since = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        out: list[Track] = []
        unlesbar: list[str] = []
        for raw in self._paginate(f"/users/{uid}/tracks", {}, limit):
            t = self._to_track(raw)
            if not t:
                continue
            aktuell = _neuer_als(t.created_at, since)
            if aktuell is None:
                unlesbar.append(t.created_at)
                continue
            if not aktuell:
                continue
            out.append(t)
        if unlesbar:
            log.warning(
                "Profil %s: %d Track(s) ohne lesbares created_at verworfen (Beispiel: %r)",
                profile_url, len(unlesbar), unlesbar[0],
            )
        return out

    # ---------- Playlists ----------
    def _hydrate_stubs(self, items: list[dict]) -> list[dict]:
        """Playlists liefern viele Tracks nur als Stub (nur id/kind). Per /tracks?ids= nachladen."""
        full = [i for i in items if i.get("title")]
        stub_ids = [i["id"] for i in items if not i.get("title") and i.get("id")]
        for i in range(0, len(stub_ids), 30):
            chunk = stub_ids[i:i + 30]
            data = self._get("/tracks", {"ids": ",".join(map(str, chunk))})
            # /tracks?ids= liefert eine Liste, kein {"collection": ...}
            full += data if isinstance(data, list) else data.get("collection", [])
        return full

    def playlist_tracks(self, playlist_url: str, limit: int | None = None) -> tuple[str, list[Track]]:
        """Alle Tracks einer Playlist (in Playlist-Reihenfolge). Gibt (Titel, Tracks) zurück.

        SoundCloud liefert nur die ersten Tracks vollständig, der Rest sind Stubs (nur id).
        Die werden nachgeladen, sonst fehlen bei langen Playlists die meisten Tracks.
        """
        playlist_url = self._unshorten(playlist_url)
        info = self._get("/resolve", {"url": playlist_url})
        kind = info.get("kind")
        if kind not in ("playlist", "system-playlist"):
            raise SoundCloudError(f"Keine Playlist-URL (kind={kind!r}): {playlist_url}")
        title = info.get("title", "Playlist")
        raw = info.get("tracks", [])[:limit] if limit else info.get("tracks", [])
        by_id = {r["id"]: r for r in self._hydrate_stubs(raw)}
        ordered = [by_id[r["id"]] for r in raw if r.get("id") in by_id]
        tracks = [t for t in (self._to_track(r) for r in ordered) if t]
        log.info("Playlist %r: %d von %d Tracks lesbar", title, len(tracks), len(raw))
        return title, tracks

    def likes_of_user(self, profile_url: str, limit: int = 200) -> tuple[str, list[Track]]:
        """Likes eines Profils wie eine Playlist behandeln."""
        info = self._get("/resolve", {"url": profile_url})
        if info.get("kind") != "user":
            raise SoundCloudError(f"Keine Profil-URL: {profile_url}")
        out = []
        for raw in self._paginate(f"/users/{info['id']}/track_likes", {}, limit):
            t = self._to_track(raw.get("track") or raw)
            if t:
                out.append(t)
        return f"Likes von {info.get('username', '?')}", out

    # ---------- Empfehlungen zu einem Track ----------
    def resolve_track(self, track_url: str) -> Track:
        info = self._get("/resolve", {"url": self._unshorten(track_url)})
        t = self._to_track(info)
        if not t:
            raise SoundCloudError(f"Kein Track: {track_url}")
        return t

    def related(self, track_id: int, limit: int = 50) -> list[Track]:
        """SoundClouds 'Related Tracks' – der Algorithmus hinter dem Track-Radio."""
        out = []
        for raw in self._paginate(f"/tracks/{track_id}/related", {}, limit):
            t = self._to_track(raw)
            if t:
                out.append(t)
        log.info("Related zu %s: %d Tracks", track_id, len(out))
        return out

    def station(self, track_id: int, limit: int = 50) -> list[Track]:
        """Track-Radio (Station). Fällt auf related() zurück, falls der Endpunkt nicht antwortet."""
        try:
            page = self._get(f"/system-playlists/soundcloud:system-playlists:track-stations:{track_id}")
            raw = page.get("tracks", [])
            tracks = [t for t in (self._to_track(r) for r in self._hydrate_stubs(raw)) if t]
            if tracks:
                return tracks[:limit]
        except Exception as e:
            log.info("Station nicht verfügbar (%s) -> related()", e)
        return self.related(track_id, limit)

    def get_likers(self, track_id: int, max_results: int = 50) -> list[dict]:
        """Gibt Liste von User-Dicts zurück (keys: 'id', 'permalink', 'username').
        Paginiert bis max_results; bei API-Fehler leere Liste, kein raise."""
        if max_results <= 0:
            return []
        try:
            users: list[dict] = []
            for item in self._paginate(f"/tracks/{track_id}/likers", {}, max_results):
                user_data = item.get("user") if isinstance(item.get("user"), dict) else item
                users.append({
                    "id": user_data.get("id"),
                    "permalink": user_data.get("permalink"),
                    "username": user_data.get("username"),
                })
                if len(users) >= max_results:
                    break
            return users
        except Exception as e:
            log.warning("Fehler beim Abrufen der Liker für Track %s: %s", track_id, e)
            return []

    def get_reposters(self, track_id: int, max_results: int = 50) -> list[dict]:
        """Wie get_likers, Endpunkt /tracks/{id}/reposters."""
        if max_results <= 0:
            return []
        try:
            users: list[dict] = []
            for item in self._paginate(f"/tracks/{track_id}/reposters", {}, max_results):
                user_data = item.get("user") if isinstance(item.get("user"), dict) else item
                users.append({
                    "id": user_data.get("id"),
                    "permalink": user_data.get("permalink"),
                    "username": user_data.get("username"),
                })
                if len(users) >= max_results:
                    break
            return users
        except Exception as e:
            log.warning("Fehler beim Abrufen der Reposter für Track %s: %s", track_id, e)
            return []

    # ---------- Links auflösen (Bot) ----------
    def _unshorten(self, url: str) -> str:
        """Löst on.soundcloud.com-Share-Links (App 'Teilen'-Button) zur echten URL auf.

        Der api-v2 /resolve-Endpunkt kennt nur soundcloud.com-URLs, keine Kurzlinks.
        Abgerufen wird nur ein https-Link mit exakt diesem Host (Substring-Treffer wie
        ``http://intern:8123/?on.soundcloud.com`` ließen den Server sonst beliebige Ziele im
        Heimnetz anfragen). Weiterleitungen folgt die Methode von Hand: jedes Ziel muss https auf
        soundcloud.com sein, sonst wird es nicht abgerufen und die Original-URL zurückgegeben.
        """
        if not _is_https_host(url, lambda h: h == _SHORTLINK_HOST):
            return url
        current = url
        try:
            for _ in range(_MAX_REDIRECTS + 1):
                r = self.s.get(current, allow_redirects=False, timeout=15)
                location = r.headers.get("Location") if 300 <= r.status_code < 400 else None
                if not location:
                    return current
                nxt = urljoin(current, location)
                if not _is_https_host(nxt, _is_soundcloud_host):
                    log.warning("Kurzlink leitet auf ein fremdes Ziel um, wird nicht gefolgt: %s", url)
                    return url
                current = nxt
        except requests.RequestException:
            log.warning("Konnte Kurzlink nicht auflösen, versuche Original-URL: %s", url)
            return url
        log.warning("Kurzlink: zu viele Weiterleitungen, versuche Original-URL: %s", url)
        return url

    def resolve_kind(self, url: str) -> str | None:
        """'track' | 'playlist' | 'user' | None für eine beliebige SoundCloud-URL."""
        info = self._get("/resolve", {"url": self._unshorten(url)})
        kind = info.get("kind")
        return "playlist" if kind == "system-playlist" else kind

    def track_station(self, url: str, limit: int = 50) -> tuple[str, list[Track]]:
        """Station (Algorithmus-Radio) zu einem Track-Link. Gibt (Label, Tracks) zurück.

        Der Seed-Track steht an erster Stelle der Ergebnisliste; Duplikate des Seeds aus
        der gelieferten Station werden entfernt. Das Limit gilt für die Station (die
        Ergebnisliste hat damit bis zu limit + 1 Einträge). Ist die Station leer, besteht
        die Liste nur aus dem Seed.
        """
        seed = self.resolve_track(url)
        station_tracks = [t for t in self.station(seed.id, limit) if t.id != seed.id]
        tracks = [seed, *station_tracks]
        label = f"{seed.artist} – {seed.title}".strip(" –")
        return label, tracks

    def tracks_by_ids(self, track_ids: Sequence[int], batch_size: int = 30) -> list[Track]:
        """Metadaten zu mehreren IDs über /tracks?ids=… in Chunks. Gelöschte/private Tracks
        fehlen im Ergebnis. Ein fehlgeschlagener Chunk wird geloggt (WARNING) und übersprungen."""
        tracks: list[Track] = []
        for i in range(0, len(track_ids), batch_size):
            chunk = track_ids[i : i + batch_size]
            try:
                data = self._get("/tracks", {"ids": ",".join(map(str, chunk))})
                items = data if isinstance(data, list) else data.get("collection", [])
                for item in items:
                    t = self._to_track(item)
                    if t:
                        tracks.append(t)
            except Exception as e:
                log.warning("Fehler beim Batch-Abruf der IDs %s: %s", chunk, e)
        return tracks

    # ---------- Referenz-Accounts ----------
    def reference_activity(self, profile_url: str, max_age_days: int, limit: int = 50) -> list[Track]:
        """Reposts + Likes eines Referenz-Accounts (bessere Signalqualität als Tag-Suche).

        Nur einzelne Tracks zählen, Playlist-Reposts/-Likes werden übersprungen. Beide Feeds
        sind absteigend nach Datum sortiert, deshalb bricht die Schleife beim ersten zu alten
        Item ab, statt die volle Historie zu holen.

        Genau EIN /resolve-Aufruf pro Profil: prüft auf user-Profile und extrahiert id einmalig.
        """
        url = self._unshorten(profile_url)
        info = self._get("/resolve", {"url": url})  # Einmaliger Aufruf für kind + id

        if info.get("kind") != "user":
            raise SoundCloudError(f"Kein User-Profil: {profile_url}")

        user_id = info["id"]

        since = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        out: list[Track] = []
        for source in (self.lib.get_user_reposts(user_id), self.lib.get_user_likes(user_id)):
            n = 0
            for item in source:
                item_created = getattr(item, "created_at", None)
                if item_created is not None and item_created < since:
                    break
                track_obj = getattr(item, "track", None)
                if track_obj is None:
                    continue
                t = self._from_lib_track(track_obj)
                if t:
                    out.append(t)
                n += 1
                if n >= limit:
                    break
        return out

    @staticmethod
    def _from_lib_track(o) -> Track | None:
        """Mapping für Objekte der soundcloud-v2-Lib (Referenz-Feeds)."""
        if getattr(o, "kind", "track") != "track" or not getattr(o, "title", None):
            return None
        user = getattr(o, "user", None)
        tag_list = getattr(o, "tag_list", "") or ""
        tags = [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', tag_list)]
        created = getattr(o, "created_at", None)
        created_iso = created.isoformat() if hasattr(created, "isoformat") else (created or "")
        return Track(
            id=o.id,
            title=o.title,
            url=getattr(o, "permalink_url", "") or "",
            artist=getattr(user, "username", "") if user else "",
            artist_url=getattr(user, "permalink_url", "") if user else "",
            created_at=created_iso,
            duration_ms=getattr(o, "full_duration", None) or getattr(o, "duration", 0) or 0,
            genre=getattr(o, "genre", "") or "",
            tags=tags,
            description=getattr(o, "description", "") or "",
            bpm=None,
            plays=getattr(o, "playback_count", 0) or 0,
            likes=getattr(o, "likes_count", 0) or 0,
            reposts=getattr(o, "reposts_count", 0) or 0,
            comments=getattr(o, "comment_count", 0) or 0,
            downloadable=bool(getattr(o, "downloadable", False)),
            has_downloads_left=bool(getattr(o, "has_downloads_left", True)),
            purchase_url=getattr(o, "purchase_url", None),
            purchase_title=getattr(o, "purchase_title", None),
        )
