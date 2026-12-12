"""Versionierte SQLite-Schema-Migrationen für die Track-Datenbank."""
from __future__ import annotations

import sqlite3
from typing import Sequence

MIGRATIONS: list[tuple[int, str, str]] = [
    (
        1,
        "0001_initial_track_db",
        """
        CREATE TABLE IF NOT EXISTS tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE NOT NULL,
            mtime REAL NOT NULL,
            size INTEGER NOT NULL,
            format TEXT,
            bitrate_kbps REAL,
            cutoff_hz INTEGER,
            quality_status TEXT NOT NULL DEFAULT 'unknown',
            quality_details TEXT,
            bpm REAL,
            bpm_source TEXT,
            key_camelot TEXT,
            key_name TEXT,
            lufs REAL,
            true_peak_dbfs REAL,
            loudness_range_lu REAL,
            artist TEXT,
            title TEXT,
            source_url TEXT,
            fingerprint TEXT,
            fingerprint_duration REAL,
            status TEXT NOT NULL DEFAULT 'archive',
            feedback TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_tracks_path ON tracks(path);
        CREATE INDEX IF NOT EXISTS idx_tracks_status ON tracks(status);
        CREATE INDEX IF NOT EXISTS idx_tracks_fingerprint ON tracks(fingerprint);
        CREATE INDEX IF NOT EXISTS idx_tracks_quality_status ON tracks(quality_status);

        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
            job_type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            payload TEXT,
            result TEXT,
            error TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_jobs_status_type ON jobs(status, job_type);
        CREATE INDEX IF NOT EXISTS idx_jobs_track_id ON jobs(track_id);
        """,
    ),
    (
        2,
        "0002_sc_feedback",
        """
        CREATE TABLE IF NOT EXISTS sc_feedback (
            sc_id INTEGER PRIMARY KEY,
            url TEXT,
            value TEXT NOT NULL CHECK (value IN ('like', 'dislike', 'later')),
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """,
    ),
    (
        3,
        "0003_store_items",
        """
        CREATE TABLE IF NOT EXISTS store_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sc_id INTEGER UNIQUE NOT NULL,
            title TEXT NOT NULL,
            artist TEXT NOT NULL,
            purchase_url TEXT NOT NULL,
            purchase_title TEXT,
            first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_store_items_last_seen ON store_items(last_seen);
        """,
    ),
    (
        4,
        "0004_track_snapshots",
        """
        CREATE TABLE IF NOT EXISTS track_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sc_id INTEGER NOT NULL,
            artist TEXT NOT NULL,
            title TEXT,
            plays INTEGER NOT NULL DEFAULT 0,
            likes INTEGER NOT NULL DEFAULT 0,
            reposts INTEGER NOT NULL DEFAULT 0,
            comments INTEGER NOT NULL DEFAULT 0,
            recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_track_snapshots_sc_id ON track_snapshots(sc_id);
        CREATE INDEX IF NOT EXISTS idx_track_snapshots_recorded_at ON track_snapshots(recorded_at);
        """,
    ),
    (
        5,
        "0005_exploration_tag_stats",
        """
        CREATE TABLE IF NOT EXISTS exploration_tag_stats (
            tag TEXT PRIMARY KEY,
            uses INTEGER NOT NULL,
            successes INTEGER NOT NULL,
            last_used_at TEXT,
            last_success_at TEXT
        );
        """,
    ),
    (
        6,
        "0006_track_snapshots_tags",
        """
        ALTER TABLE track_snapshots ADD COLUMN tags TEXT;
        """,
    ),
    (
        7,
        "0007_tracks_breakdown_ratio",
        """
        ALTER TABLE tracks ADD COLUMN breakdown_ratio REAL;
        """,
    ),
    (
        8,
        "0008_tracks_adopted_at",
        """
        ALTER TABLE tracks ADD COLUMN adopted_at TEXT;
        CREATE INDEX IF NOT EXISTS idx_tracks_adopted_at ON tracks(adopted_at);
        """,
    ),
    (
        9,
        "0009_tracks_rekordbox_metadata",
        """
        ALTER TABLE tracks ADD COLUMN rb_rating INTEGER;
        ALTER TABLE tracks ADD COLUMN rb_play_count INTEGER;
        ALTER TABLE tracks ADD COLUMN rb_bpm REAL;
        ALTER TABLE tracks ADD COLUMN rb_key TEXT;
        ALTER TABLE tracks ADD COLUMN rb_cues TEXT;
        CREATE INDEX IF NOT EXISTS idx_tracks_rb_rating ON tracks(rb_rating);
        """,
    ),
    (
        10,
        "0010_gate_items",
        """
        CREATE TABLE IF NOT EXISTS gate_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sc_id INTEGER UNIQUE NOT NULL,
            title TEXT NOT NULL,
            artist TEXT NOT NULL,
            gate_url TEXT NOT NULL,
            gate_type TEXT,
            first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_gate_items_last_seen ON gate_items(last_seen);
        """,
    ),
    (
        # Nummer 11 statt der im Issue genannten 10: 10 ist bereits durch 0010_gate_items belegt.
        11,
        "0011_tracks_energy",
        """
        ALTER TABLE tracks ADD COLUMN energy INTEGER;
        CREATE INDEX IF NOT EXISTS idx_tracks_energy ON tracks(energy);
        """,
    ),
    (
        12,
        "0012_tracks_duration",
        """
        ALTER TABLE tracks ADD COLUMN duration REAL;
        CREATE INDEX IF NOT EXISTS idx_tracks_duration ON tracks(duration);
        """,
    ),
    (
        13,
        "0013_track_embeddings",
        """
        CREATE TABLE IF NOT EXISTS track_embeddings (
            track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
            model TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vector BLOB NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_track_embeddings_model ON track_embeddings(model);
        """,
    ),
    (
        14,
        "0014_tracks_sc_id",
        """
        ALTER TABLE tracks ADD COLUMN sc_id INTEGER;
        CREATE INDEX IF NOT EXISTS idx_tracks_sc_id ON tracks(sc_id);
        """,
    ),
    (
        15,
        "0015_match_overrides",
        """
        CREATE TABLE IF NOT EXISTS match_overrides (
            sc_id INTEGER PRIMARY KEY,
            override_type TEXT NOT NULL CHECK (override_type IN ('already_in_collection', 'not_duplicate')),
            note TEXT,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """,
    ),
    (
        16,
        "0016_tracks_analysis_confidence",
        "ALTER TABLE tracks ADD COLUMN bpm_confidence REAL; "
        "ALTER TABLE tracks ADD COLUMN key_confidence REAL; "
        "ALTER TABLE tracks ADD COLUMN key_margin REAL;",
    ),
    (
        17,
        "0017_availability_watch",
        """
        CREATE TABLE IF NOT EXISTS availability_watch (
            sc_id INTEGER PRIMARY KEY,
            first_checked TEXT NOT NULL,   -- ISO-Zeitstempel der ersten Prüfung (UTC, "YYYY-MM-DD HH:MM:SS")
            last_checked TEXT NOT NULL,    -- ISO-Zeitstempel der jüngsten Prüfung
            last_kind TEXT NOT NULL,       -- DownloadKind.value der jüngsten Prüfung (z. B. "none", "direct", "hypeddit")
            available_at TEXT              -- ISO-Zeitstempel, an dem erstmals != "none" beobachtet wurde; NULL solange unvollständig
        );
        """,
    ),
    (
        18,
        "0018_taste_score",
        """
        ALTER TABLE tracks ADD COLUMN taste_score REAL;
        CREATE TABLE IF NOT EXISTS taste_model (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            embedding_model TEXT NOT NULL,
            trained_at TEXT NOT NULL,
            n_pos INTEGER NOT NULL,
            n_neg INTEGER NOT NULL,
            model_json TEXT NOT NULL
        );
        """,
    ),
    (
        # Nummer 19 statt der im Auftrag genannten 20: 19 ist die nächste freie Version.
        19,
        "0019_tracks_helligkeit",
        """
        ALTER TABLE tracks ADD COLUMN spectral_centroid_hz REAL;
        """,
    ),
    (
        # Nummer 20 statt der im Issue #561 genannten 19: 19 ist auf main bereits durch
        # 0019_tracks_helligkeit (#544) belegt und ausgerollt. Eine zweite 19 lehnt
        # check_migrations ab, und eine umgewidmete 19 liefe auf dem Server nie.
        #
        # Profil-Namensraum: alle profilabhängigen Tabellen bekommen profile_id mit
        # Vorgabe 'schranz', die bisher globalen Schlüssel gelten je Profil. SQLite kann
        # Primärschlüssel und UNIQUE nicht per ALTER ändern, deshalb der Tabellenneubau
        # (neu anlegen, umkopieren, alte löschen, umbenennen). Die Indizes verschwinden
        # mit DROP TABLE und werden danach neu angelegt.
        #
        # Die CREATE TABLE IF NOT EXISTS in alter Form vor jedem Neubau sind für echte
        # Datenbanken wirkungslos. Sie fangen Datenbanken ab, in denen eine frühere
        # Migration als angewendet vermerkt ist, die Tabelle aber fehlt (so gebaut in
        # tests/test_analysis_confidence_db.py); ohne sie bräche das Umkopieren ab.
        #
        # taste_model.id bleibt als berechnete Spalte (immer 1) erhalten, obwohl das Issue
        # sie nicht nennt: sc_digger/web/database.py (taste_model_info) und die
        # Akzeptanztests zu #479/#480 lesen "WHERE id = 1" bzw. row["id"], und beide darf
        # diese Aufgabe nicht ändern. Die Spalte nimmt keine Werte an und zählt bei
        # "INSERT ... VALUES" nicht mit; sie kann weg, sobald das Web das Profil kennt.
        20,
        "0020_profiles",
        """
        ALTER TABLE tracks ADD COLUMN profile_id TEXT NOT NULL DEFAULT 'schranz';

        CREATE TABLE IF NOT EXISTS taste_model (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            embedding_model TEXT NOT NULL,
            trained_at TEXT NOT NULL,
            n_pos INTEGER NOT NULL,
            n_neg INTEGER NOT NULL,
            model_json TEXT NOT NULL
        );
        CREATE TABLE taste_model_neu (
            profile_id TEXT PRIMARY KEY NOT NULL DEFAULT 'schranz',
            embedding_model TEXT NOT NULL,
            trained_at TEXT NOT NULL,
            n_pos INTEGER NOT NULL,
            n_neg INTEGER NOT NULL,
            model_json TEXT NOT NULL,
            id INTEGER GENERATED ALWAYS AS (1) VIRTUAL
        );
        INSERT INTO taste_model_neu
            (profile_id, embedding_model, trained_at, n_pos, n_neg, model_json)
            SELECT 'schranz', embedding_model, trained_at, n_pos, n_neg, model_json
            FROM taste_model;
        DROP TABLE taste_model;
        ALTER TABLE taste_model_neu RENAME TO taste_model;

        CREATE TABLE IF NOT EXISTS exploration_tag_stats (
            tag TEXT PRIMARY KEY,
            uses INTEGER NOT NULL,
            successes INTEGER NOT NULL,
            last_used_at TEXT,
            last_success_at TEXT
        );
        CREATE TABLE exploration_tag_stats_neu (
            profile_id TEXT NOT NULL DEFAULT 'schranz',
            tag TEXT NOT NULL,
            uses INTEGER NOT NULL,
            successes INTEGER NOT NULL,
            last_used_at TEXT,
            last_success_at TEXT,
            PRIMARY KEY (profile_id, tag)
        );
        INSERT INTO exploration_tag_stats_neu
            (profile_id, tag, uses, successes, last_used_at, last_success_at)
            SELECT 'schranz', tag, uses, successes, last_used_at, last_success_at
            FROM exploration_tag_stats;
        DROP TABLE exploration_tag_stats;
        ALTER TABLE exploration_tag_stats_neu RENAME TO exploration_tag_stats;

        CREATE TABLE IF NOT EXISTS store_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sc_id INTEGER UNIQUE NOT NULL,
            title TEXT NOT NULL,
            artist TEXT NOT NULL,
            purchase_url TEXT NOT NULL,
            purchase_title TEXT,
            first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE store_items_neu (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id TEXT NOT NULL DEFAULT 'schranz',
            sc_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            artist TEXT NOT NULL,
            purchase_url TEXT NOT NULL,
            purchase_title TEXT,
            first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (profile_id, sc_id)
        );
        INSERT INTO store_items_neu
            (id, profile_id, sc_id, title, artist, purchase_url, purchase_title, first_seen, last_seen)
            SELECT id, 'schranz', sc_id, title, artist, purchase_url, purchase_title, first_seen, last_seen
            FROM store_items;
        DROP TABLE store_items;
        ALTER TABLE store_items_neu RENAME TO store_items;
        CREATE INDEX IF NOT EXISTS idx_store_items_last_seen ON store_items(last_seen);

        CREATE TABLE IF NOT EXISTS gate_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sc_id INTEGER UNIQUE NOT NULL,
            title TEXT NOT NULL,
            artist TEXT NOT NULL,
            gate_url TEXT NOT NULL,
            gate_type TEXT,
            first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE gate_items_neu (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id TEXT NOT NULL DEFAULT 'schranz',
            sc_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            artist TEXT NOT NULL,
            gate_url TEXT NOT NULL,
            gate_type TEXT,
            first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (profile_id, sc_id)
        );
        INSERT INTO gate_items_neu
            (id, profile_id, sc_id, title, artist, gate_url, gate_type, first_seen, last_seen)
            SELECT id, 'schranz', sc_id, title, artist, gate_url, gate_type, first_seen, last_seen
            FROM gate_items;
        DROP TABLE gate_items;
        ALTER TABLE gate_items_neu RENAME TO gate_items;
        CREATE INDEX IF NOT EXISTS idx_gate_items_last_seen ON gate_items(last_seen);
        """,
    ),
    (
        21,
        "0021_track_tags",
        """
        -- Issue #563: freie Tags je Track. Der Tag steht normalisiert in der Tabelle
        -- (sc_digger.tags.normalize_tag); mit dem Track verschwinden auch seine Tags.
        CREATE TABLE track_tags (
            track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
            tag TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (track_id, tag)
        );
        CREATE INDEX idx_track_tags_tag ON track_tags(tag);
        """,
    ),
    (
        22,
        "0022_smartlists",
        """
        -- Issue #564: gespeicherte Smartlist-Regeln. rules_json enthält das geprüfte und
        -- normalisierte Regelwerk (sc_digger.smartlists.parse_rules), nie die rohe Eingabe.
        CREATE TABLE smartlists (
            name TEXT PRIMARY KEY,
            rules_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
    ),
    (
        23,
        "0023_smartlists_profile",
        """
        -- Issue #565: Smartlists gehören zu einem Profil; derselbe Name darf in zwei Profilen
        -- vorkommen. SQLite kann den Primärschlüssel nicht per ALTER ändern, deshalb der
        -- Tabellenneubau wie in 0020 (neu anlegen, umkopieren, alte löschen, umbenennen).
        -- Bestandsdaten gehören zum Standardprofil. Eine Zeile ohne Namen (der alte
        -- Primärschlüssel ließ NULL zu, save_smartlist nie) war nicht abrufbar und entfällt.
        CREATE TABLE smartlists_neu (
            profile_id TEXT NOT NULL DEFAULT 'schranz',
            name TEXT NOT NULL,
            rules_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (profile_id, name)
        );
        INSERT INTO smartlists_neu (profile_id, name, rules_json, created_at, updated_at)
            SELECT 'schranz', name, rules_json, created_at, updated_at
            FROM smartlists WHERE name IS NOT NULL;
        DROP TABLE smartlists;
        ALTER TABLE smartlists_neu RENAME TO smartlists;
        """,
    ),
    (
        24,
        "0024_activity_log",
        """
        -- Issue #596: Verlauf „Zuletzt geändert“. Wer was wann geändert hat (Bewertung,
        -- Matcher-Korrektur, …), damit Fehlgriffe nachträglich sichtbar und rücknehmbar sind.
        -- Einträge älter als ACTIVITY_KEEP_DAYS löscht log_activity beim Schreiben.
        CREATE TABLE IF NOT EXISTS activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            source TEXT NOT NULL,
            action TEXT NOT NULL,
            sc_id INTEGER,
            detail TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_activity_log_at ON activity_log(at);
        """,
    ),
    (
        25,
        "0025_done_at",
        """
        -- Issue #638 (Teil 1 von #591): „erledigt“-Marke für Gates und Käufe. Die Zeile
        -- bleibt stehen, done_at trägt den Zeitpunkt; ein neuer Fund setzt sie auf NULL.
        ALTER TABLE gate_items ADD COLUMN done_at TEXT;
        ALTER TABLE store_items ADD COLUMN done_at TEXT;
        """,
    ),
    (
        26,
        "0026_jobs_attempts",
        """
        -- Issue #809: Wiederholungszähler für fehlgeschlagene Jobs, damit kaputte Jobs
        -- bei `requeue --failed` nicht endlos erneut eingereiht werden.
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
            job_type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            payload TEXT,
            result TEXT,
            error TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
        """,
    ),
]


def check_migrations(
    migrations: Sequence[tuple[int, str, str]] | None = None,
) -> list[str]:
    """Probleme der Migrationsliste als lesbare Zeilen auf Deutsch; leere Liste = in Ordnung.

    ``migrations=None`` prüft die Liste :data:`MIGRATIONS` zur Aufrufzeit, damit
    ``monkeypatch.setattr(db_mod, "MIGRATIONS", ...)`` wirkt.
    Geprüft wird je Eintrag ``(version, name, script)``:

    - ``version`` ist ein int (kein bool) und >= 1;
    - ``name`` ist ein nicht leerer str und beginnt mit ``f"{version:04d}_"``;
    - keine Version kommt doppelt vor (die Meldung nennt Version und beide Namen);
    - kein Name kommt doppelt vor (die Meldung nennt Name und beide Versionen).

    Lücken in den Versionen und jede Reihenfolge sind erlaubt, weil der Runner fehlende
    Versionen nachholt. Die Funktion wirft nicht, auch nicht bei unbrauchbaren Einträgen:
    an dieser Stelle soll ein Fehler in der Liste lesbar werden, nicht als Traceback.
    """
    eintraege = MIGRATIONS if migrations is None else migrations
    probleme: list[str] = []
    try:
        liste = list(eintraege)
    except TypeError:
        return ["Migrationsliste ist keine Liste von Einträgen."]

    gesehen_versionen: dict[int, str] = {}
    gesehen_namen: dict[str, int] = {}
    for nummer, eintrag in enumerate(liste, start=1):
        wer = f"Eintrag {nummer}"
        if not isinstance(eintrag, (tuple, list)) or len(eintrag) != 3:
            probleme.append(f"{wer} ist kein Tupel aus (version, name, script).")
            continue

        version, name = eintrag[0], eintrag[1]
        version_ok = (
            isinstance(version, int) and not isinstance(version, bool) and version >= 1
        )
        if not version_ok:
            probleme.append(
                f"{wer}: Version {version!r} ist keine ganze Zahl >= 1 (Name {name!r})."
            )
        name_ok = isinstance(name, str) and bool(name)
        if not name_ok:
            probleme.append(f"{wer}: Name {name!r} ist kein nicht leerer Text.")
        elif version_ok and not name.startswith(f"{version:04d}_"):
            probleme.append(
                f"{wer}: Name {name!r} beginnt nicht mit der Version {version:04d}_."
            )

        if version_ok:
            if version in gesehen_versionen:
                probleme.append(
                    f"Version {version} kommt doppelt vor: "
                    f"{gesehen_versionen[version]!r} und {name!r}."
                )
            else:
                gesehen_versionen[version] = name if isinstance(name, str) else repr(name)
        if name_ok:
            if name in gesehen_namen:
                probleme.append(
                    f"Name {name!r} kommt doppelt vor: "
                    f"Version {gesehen_namen[name]} und {version!r}."
                )
            else:
                gesehen_namen[name] = version

    return probleme


def _apply_migrations(
    db: sqlite3.Connection,
    migrations: Sequence[tuple[int, str, str]] | None = None,
) -> None:
    """Führt unaufgeführte Schema-Migrationen versioniert und atomar transaktional aus."""
    eintraege = MIGRATIONS if migrations is None else migrations
    probleme = check_migrations(eintraege)
    if probleme:
        raise ValueError("Migrationsliste ungültig: " + "; ".join(probleme))
    db.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version INTEGER PRIMARY KEY,"
        " name TEXT NOT NULL,"
        " applied_at TEXT DEFAULT CURRENT_TIMESTAMP)"
    )
    applied = {
        row[0] for row in db.execute("SELECT version FROM schema_migrations").fetchall()
    }

    for version, name, script in eintraege:
        if version not in applied:
            try:
                db.executescript(
                    f"BEGIN;\n{script}\n"
                    f"INSERT INTO schema_migrations (version, name) VALUES ({int(version)}, '{name}');\n"
                    f"COMMIT;"
                )
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
