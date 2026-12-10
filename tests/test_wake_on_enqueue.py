"""Weckruf beim Einreihen eines Cue- oder Embedding-Jobs; der Timer bleibt Sicherheitsnetz.

Abnahme: ein Job in leerer Queue löst genau einen Weckruf aus, das Einreihen antwortet trotzdem
sofort, der Cooldown verhindert den zweiten Ruf, andere Job-Typen wecken nicht, ein nicht
erreichbarer Proxy lässt das Einreihen gelingen, und `gpu_wake.trigger_on_enqueue: false`
schaltet nur diesen Weg ab (Timer und Knopf bleiben).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

from sc_digger import gpu_wake
from sc_digger.db import JobType, TrackDB, TrackRecord, TrackStatus, enqueue_cue_job
from sc_digger.embeddings import enqueue_embedding_job
from sc_digger.gpu_wake import WAKE_JOB_TYPES
from sc_digger.models import Config
from sc_digger.web import workstation
from sc_digger.web.workstation import (
    read_state,
    request_wake_in_background,
    start_run,
    trigger_on_enqueue,
)

WAKE_URL = "http://wake.invalid/api/show"
PASSWORD = "egal"


class Resp:
    def __init__(self, status_code: int = 200):
        self.status_code = status_code


def _cfg(tmp_path: Path, *, wake_url: str | None = WAKE_URL, cooldown_s: int = 300,
         trigger: bool | None = None) -> Config:
    raw: dict = {
        "state": {
            "db_path": str(tmp_path / "seen.sqlite"),
            "track_db_path": str(tmp_path / "tracks.sqlite"),
            "gpu_wake_state": str(tmp_path / "gpu_wake.json"),
        },
        "gpu_wake": {"cooldown_s": cooldown_s},
    }
    if wake_url is not None:
        raw["gpu_wake"]["wake_url"] = wake_url
    if trigger is not None:
        raw["gpu_wake"]["trigger_on_enqueue"] = trigger
    return Config(raw=raw)


def _track(db: TrackDB, name: str = "a.wav") -> TrackRecord:
    return db.upsert_track(
        TrackRecord(path=f"/inbox/{name}", mtime=1.0, size=1, status=TrackStatus.INBOX)
    )


def _cue_job(db: TrackDB, name: str = "a.wav", *, cfg: Config | None = None):
    """Reiht einen Cue-Job ein; der Track ist in der DB, also hat er eine ID."""
    track = _track(db, name)
    assert track.id is not None
    return enqueue_cue_job(db, track, cfg=cfg)


def _warte_bis(bedingung, timeout: float = 10.0) -> bool:
    """Pollen bis die Bedingung hält (Weckruf läuft in einem eigenen Thread)."""
    ende = time.monotonic() + timeout
    while time.monotonic() < ende:
        if bedingung():
            return True
        time.sleep(0.01)
    return bedingung()


def _warte_bis_ruhig(timeout: float = 10.0) -> None:
    """Wartet, bis kein Weckruf-Thread dieses Prozesses mehr läuft."""
    assert _warte_bis(lambda: not workstation._inflight.locked(), timeout), "Weckruf hängt"


def _zaehle_post(monkeypatch, *, dauer_s: float = 0.0, antwort: int = 200) -> list[str]:
    """Ersetzt den HTTP-Aufruf des Weckrufs und sammelt die URLs."""
    rufe: list[str] = []

    def post(url, **kwargs):
        rufe.append(url)
        if dauer_s:
            time.sleep(dauer_s)
        return Resp(antwort)

    monkeypatch.setattr(workstation, "wake_workstation", lambda url, **_kw: post(url))
    return rufe


def test_cues_job_weckt_genau_einmal_und_blockiert_das_einreihen_nicht(tmp_path, monkeypatch):
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)
    rufe = _zaehle_post(monkeypatch, dauer_s=1.0)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        start = time.monotonic()
        job = _cue_job(db, cfg=cfg)
        dauer = time.monotonic() - start
        # Der Kaltstart der Workstation (hier 1 s simuliert) darf das Einreihen nicht aufhalten.
        assert dauer < 1.0, f"Einreihen blockierte {dauer:.2f} s"
        assert job is not None and job.job_type == "cues" and job.id is not None
        assert db.get_job_by_id(job.id) is not None

    _warte_bis_ruhig()
    assert rufe == [WAKE_URL]
    assert read_state(cfg).status == "gestartet"
    assert read_state(cfg).pending == 1


def test_zweiter_job_im_cooldown_weckt_nicht_noch_einmal(tmp_path, monkeypatch):
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)
    rufe = _zaehle_post(monkeypatch)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        _cue_job(db, "a.wav", cfg=cfg)
        _warte_bis_ruhig()
        _cue_job(db, "b.wav", cfg=cfg)
        _warte_bis_ruhig()

    assert rufe == [WAKE_URL]


def test_stoss_mehrerer_jobs_im_selben_lauf_weckt_nur_einmal(tmp_path, monkeypatch):
    """Der Nachtlauf reiht viele Tracks hintereinander ein; ein Weckruf genügt."""
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)
    rufe = _zaehle_post(monkeypatch, dauer_s=0.2)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        jobs = [_cue_job(db, f"{i}.wav", cfg=cfg) for i in range(4)]
        assert all(job is not None for job in jobs)
    _warte_bis_ruhig()

    assert rufe == [WAKE_URL]


def test_nur_caption_und_fingerprint_jobs_wecken_nicht(tmp_path, monkeypatch):
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    assert "caption" not in WAKE_JOB_TYPES and "fingerprint" not in WAKE_JOB_TYPES
    cfg = _cfg(tmp_path)
    rufe = _zaehle_post(monkeypatch)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        track = _track(db)
        assert track.id is not None
        db.enqueue_job(track.id, JobType.CAPTION)
        db.enqueue_job(track.id, JobType.FINGERPRINT)

    thread = request_wake_in_background(cfg)
    assert thread is not None
    thread.join(timeout=10)

    assert rufe == []
    assert read_state(cfg).status == "keine-jobs"


def test_wake_proxy_nicht_erreichbar_job_bleibt_angelegt(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)

    def kaputt(url, **kwargs):
        raise requests.ConnectionError(f"kein Proxy erreichbar für {url}")

    monkeypatch.setattr(gpu_wake.requests, "post", kaputt)

    with caplog.at_level("WARNING", logger="sc_digger.gpu_wake"):
        with TrackDB(cfg["state"]["track_db_path"]) as db:
            job = _cue_job(db, cfg=cfg)
            assert job is not None and job.id is not None
            gespeichert = db.get_job_by_id(job.id)
            assert gespeichert is not None and gespeichert.status == "pending"
        _warte_bis_ruhig()

    assert any(r.levelname == "WARNING" for r in caplog.records)
    assert read_state(cfg).status == "fehler"
    # Die Adresse des Proxys steht nie im Log.
    assert "wake.invalid" not in caplog.text


def test_trigger_on_enqueue_false_weckt_beim_einreihen_nicht(tmp_path, monkeypatch):
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path, trigger=False)
    rufe = _zaehle_post(monkeypatch)

    assert trigger_on_enqueue(cfg) is False
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        assert _cue_job(db, cfg=cfg) is not None
    assert not _warte_bis(lambda: rufe, timeout=0.3), "ohne Schalter darf kein Weckruf laufen"
    assert rufe == []

    # Knopf und Timer bleiben unabhängig vom Schalter.
    status, body = start_run(cfg)
    assert status == 202 and body["status"] == "gestartet"
    assert rufe == [WAKE_URL]
    assert gpu_wake.run_wake(cfg["state"]["track_db_path"], WAKE_URL,
                             post=lambda url, **kw: rufe.append(url) or Resp(200)) == 0
    assert len(rufe) == 2


def test_zweiter_weg_teilt_sich_cooldown_mit_dem_knopf(tmp_path, monkeypatch):
    """Ein Klick auf den Knopf und ein Einreihen im Cooldown-Fenster ergeben einen Weckruf."""
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)
    rufe = _zaehle_post(monkeypatch)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        assert _cue_job(db, cfg=cfg) is not None
    _warte_bis_ruhig()
    status, body = start_run(cfg)

    assert status == 409 and body["error"] == "lauf aktiv"
    assert rufe == [WAKE_URL]


def test_embedding_job_weckt_ebenfalls(tmp_path, monkeypatch):
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)
    rufe = _zaehle_post(monkeypatch)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        track = _track(db)
        assert track.id is not None
        job = enqueue_embedding_job(db, track, cfg=cfg)
        assert job is not None and job.job_type == "embedding"
    _warte_bis_ruhig()

    assert rufe == [WAKE_URL]


def test_ohne_wake_url_kein_weckruf_und_kein_thread(tmp_path, monkeypatch):
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path, wake_url=None)
    rufe = _zaehle_post(monkeypatch)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        assert _cue_job(db, cfg=cfg) is not None
    assert request_wake_in_background(cfg) is None
    assert not workstation._inflight.locked()
    assert rufe == []


def test_einreihen_ohne_cfg_weckt_nicht(tmp_path, monkeypatch):
    """Aufrufer ohne Konfiguration (z. B. Sandbox-Tests, Altcode) verhalten sich wie bisher."""
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)
    rufe = _zaehle_post(monkeypatch)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        assert _cue_job(db) is not None
    assert not workstation._inflight.locked()
    assert rufe == []


def test_backfill_runner_weckt_einmal_nach_dem_schwung(tmp_path, monkeypatch):
    """Der Embedding-Backfill reiht viele Jobs ein und weckt die Workstation genau einmal."""
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)
    rufe = _zaehle_post(monkeypatch)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        for name in ("a.wav", "b.wav", "c.wav"):
            pfad = tmp_path / name
            pfad.write_bytes(b"RIFF")
            gespeichert = db.upsert_track(
                TrackRecord(path=str(pfad), mtime=1.0, size=4, status=TrackStatus.INBOX,
                            format="wav")
            )
            assert gespeichert.id is not None
            # Bewertet = Feedback gesetzt; nur solche Tracks nimmt der Backfill standardmäßig.
            db.db.execute("UPDATE tracks SET feedback = 'like' WHERE id = ?", (gespeichert.id,))
        db.db.commit()

    from sc_digger.web.tasks import default_runners

    meldung = default_runners(cfg)["backfill-embeddings"]()
    _warte_bis_ruhig()

    assert "3 eingereiht" in meldung
    assert rufe == [WAKE_URL]


def test_zustandsdatei_bleibt_ein_format(tmp_path, monkeypatch):
    """Knopf und Einreihen benutzen dieselbe Zustandsdatei, kein zweites Format."""
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)
    _zaehle_post(monkeypatch)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        _cue_job(db, cfg=cfg)
    _warte_bis_ruhig()
    datei = Path(cfg["state"]["gpu_wake_state"])
    assert set(json.loads(datei.read_text(encoding="utf-8"))) == {
        "started_at", "status", "pending", "error"
    }


# --- Prozessende: der POST muss den Prozess noch verlassen --------------------------------

class _PostZaehler(BaseHTTPRequestHandler):
    """Nimmt Wake-POSTs an, antwortet verzögert und hält fest, ob der Aufrufer noch da war."""

    protocol_version = "HTTP/1.0"
    ergebnisse: list[str] = []
    verzoegerung_s = 0.6

    def do_POST(self) -> None:  # noqa: N802 (Handler-API)
        laenge = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(laenge)
        time.sleep(self.verzoegerung_s)
        try:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.wfile.flush()
            self.ergebnisse.append("ok")
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Der Aufrufer war beim Antworten weg — der Weckruf hat den Prozess nicht verlassen.
            self.ergebnisse.append("abgebrochen")

    def log_message(self, format: str, *args) -> None:  # noqa: A002 (Signatur der Basisklasse)
        pass


def _post_server() -> tuple[ThreadingHTTPServer, str, type[_PostZaehler]]:
    handler = type("PostZaehler", (_PostZaehler,), {"ergebnisse": []})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/api/show", handler


def test_kurzlebiger_prozess_schickt_den_post_noch_ab(tmp_path, monkeypatch):
    """CLI-Läufe enden direkt nach dem Einreihen; der Weckruf darf dabei nicht verloren gehen.

    Stellt das Prozessende nach: Subprozess reiht einen Cue-Job ein und beendet sich sofort,
    der lokale Server antwortet erst danach. Kommt „abgebrochen“ oder gar nichts an, stirbt der
    POST mit dem Prozess und der Job wartet still auf den nächsten Timer-Slot.
    """
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    server, url, handler = _post_server()
    try:
        cfg = _cfg(tmp_path, wake_url=url)
        cfg_datei = tmp_path / "cfg.json"
        cfg_datei.write_text(json.dumps(cfg.raw), encoding="utf-8")
        skript = tmp_path / "kurzlebig.py"
        skript.write_text(textwrap.dedent(f"""
            import json
            from sc_digger.db import TrackDB, TrackRecord, TrackStatus, enqueue_cue_job
            from sc_digger.models import Config

            cfg = Config(raw=json.loads(open({str(cfg_datei)!r}, encoding="utf-8").read()))
            with TrackDB(cfg["state"]["track_db_path"]) as db:
                track = db.upsert_track(TrackRecord(path="/inbox/a.wav", mtime=1.0, size=1,
                                                    status=TrackStatus.INBOX))
                enqueue_cue_job(db, track, cfg=cfg)
            # Prozess endet hier — wie `embed-backfill` direkt nach dem Einreihen.
        """), encoding="utf-8")
        env = {**os.environ}
        env.pop("SC_DIGGER_WAKE_URL", None)
        repo = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = repo + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        lauf = subprocess.run([sys.executable, str(skript)], env=env, cwd=str(tmp_path),
                              capture_output=True, text=True, timeout=180)
        # Dem Server Zeit geben, den abgebrochenen Versuch noch zu verbuchen.
        for _ in range(200):
            if handler.ergebnisse:
                break
            time.sleep(0.02)
    finally:
        server.shutdown()
        server.server_close()

    assert lauf.returncode == 0, lauf.stderr
    assert handler.ergebnisse == ["ok"], (
        f"POST kam nicht vollständig an: {handler.ergebnisse!r}; stderr={lauf.stderr[:500]}"
    )


def test_atexit_haken_wartet_auf_laufenden_weckruf(tmp_path, monkeypatch):
    """Der Exit-Haken hält den Prozess an, bis der Weckruf durch ist (Ersatz für den Subprozess)."""
    monkeypatch.delenv("SC_DIGGER_WAKE_URL", raising=False)
    cfg = _cfg(tmp_path)
    fertig: list[str] = []

    def post(url, **kwargs):
        time.sleep(0.3)
        fertig.append(url)
        return Resp(200)

    monkeypatch.setattr(workstation, "wake_workstation", lambda url, **_kw: post(url))

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        assert _cue_job(db, cfg=cfg) is not None

    # Wie beim Prozessende: der Haken kehrt erst zurück, wenn der Weckruf fertig ist.
    assert workstation.wait_for_pending_wakes(timeout=0.0) is False
    workstation._flush_wakes_at_exit()
    assert fertig == [WAKE_URL]
    assert workstation.wait_for_pending_wakes(timeout=0.0) is True
    assert not workstation._pending

