"""Eigene Tests fuer Spiegel und Beobachter bei Trennung, Neuverbindung und Stopp (Code-Review 21.12.2026)."""
import importlib.util
import json
import pathlib
import socket
import sys
import threading
import time
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from mqtt_pruefbroker import Pruefbroker  # noqa: E402

BASIS = pathlib.Path(__file__).resolve().parents[1]
QUELLE = "openWB/counter/7/get/power"
ZIEL = "openWB/mqtt/counter/2/get/power"
FEHLER = "openWB/counter/7/get/fault_state"


def _lade(name):
    spec = importlib.util.spec_from_file_location(name, BASIS / name / (name + ".py"))
    modul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modul)
    return modul


sp, bb = _lade("spiegel"), _lade("beobachter")


def _warte(bedingung, s=15.0):
    ende = time.monotonic() + s
    while time.monotonic() < ende:
        if bedingung():
            return True
        time.sleep(0.02)
    return bedingung()


def _zeilen(pfad):
    return [json.loads(z) for z in pfad.read_text(encoding="ascii").splitlines()] if pfad.exists() else []


class Relais:
    """TCP-Weiterleitung zum Pruefbroker, die sich trennen und wieder oeffnen laesst."""

    def __init__(self, ziel_port):
        self.ziel_port = ziel_port
        self.offen = True
        self.verbindungen = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._annehmen, daemon=True).start()

    def _annehmen(self):
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            if not self.offen:
                client.close()
                continue
            broker = socket.create_connection(("127.0.0.1", self.ziel_port))
            self.verbindungen += [client, broker]
            for a, b in ((client, broker), (broker, client)):
                threading.Thread(target=self._leite, args=(a, b), daemon=True).start()

    @staticmethod
    def _leite(a, b):
        try:
            while True:
                daten = a.recv(4096)
                if not daten:
                    break
                b.sendall(daten)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def trenne(self):
        self.offen = False
        for s in self.verbindungen:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.verbindungen = []

    def stopp(self):
        self.trenne()
        self.sock.close()


@pytest.fixture
def aufbau():
    """Anlage und Test je hinter einem Relais, dazu eine gestellte Uhr."""
    a, t = Pruefbroker(), Pruefbroker()
    ra, rt = Relais(a.port), Relais(t.port)
    yield types.SimpleNamespace(anlage=a, test=t, weg_anlage=ra, weg_test=rt, uhr=[1000.0])
    for x in (ra, rt, a, t):
        x.stopp()


@pytest.fixture
def spiegel(aufbau, tmp_path):
    """Der Pruefzyklus laeuft nie von selbst; die Tests rufen pruefe_frische auf."""
    s = sp.Spiegel({
        "quelle": {"host": "127.0.0.1", "port": aufbau.weg_anlage.port},
        "ziel": {"host": "127.0.0.1", "port": aufbau.weg_test.port},
        "frische_s": 60, "pruef_intervall_s": 3600, "protokoll": str(tmp_path / "spiegel.jsonl"),
        "zuordnungen": [{"quelle": "openWB/counter/7/get/", "ziel": "openWB/mqtt/counter/2/get/",
                         "felder": ["power"]}]}, uhr=lambda: aufbau.uhr[0])
    s.ereignisse = lambda: [z["ereignis"] for z in _zeilen(tmp_path / "spiegel.jsonl")]
    s.start()
    assert _warte(lambda: s.ereignisse() == ["verbunden"] and s.ziel.is_connected())
    assert _warte(lambda: aufbau.anlage.verbindungen[-1].abos == [QUELLE])
    yield s
    s.stopp()


def _verbinde_quelle_neu(aufbau, spiegel):
    aufbau.weg_anlage.trenne()
    assert _warte(lambda: "getrennt" in spiegel.ereignisse())
    aufbau.weg_anlage.offen = True
    assert _warte(lambda: spiegel.ereignisse().count("verbunden") == 2)


def test_loeschen_wird_nach_trennung_des_ziels_nachgeholt(aufbau, spiegel):
    aufbau.anlage.veroeffentliche(QUELLE, "4711")
    assert _warte(lambda: aufbau.test.retained == {ZIEL: b"4711"})
    aufbau.weg_test.trenne()
    assert _warte(lambda: "ziel_getrennt" in spiegel.ereignisse())
    aufbau.uhr[0] += 61
    spiegel.pruefe_frische()
    assert aufbau.test.retained == {ZIEL: b"4711"}
    aufbau.weg_test.offen = True
    assert _warte(lambda: aufbau.test.retained == {})
    assert _warte(lambda: "ziel_wieder_verbunden" in spiegel.ereignisse())


def test_retained_altwert_macht_nicht_wieder_frisch(aufbau, spiegel):
    aufbau.anlage.veroeffentliche(QUELLE, "4711")
    assert _warte(lambda: aufbau.test.retained == {ZIEL: b"4711"})
    aufbau.uhr[0] += 61
    spiegel.pruefe_frische()
    assert _warte(lambda: aufbau.test.retained == {})
    _verbinde_quelle_neu(aufbau, spiegel)
    time.sleep(0.3)
    assert aufbau.test.retained == {}
    assert "wieder_frisch" not in spiegel.ereignisse()
    aufbau.anlage.veroeffentliche(QUELLE, "4712")
    assert _warte(lambda: aufbau.test.retained == {ZIEL: b"4712"})
    assert _warte(lambda: spiegel.ereignisse()[-1] == "wieder_frisch")


def test_retained_altwert_verlaengert_die_frische_nicht(aufbau, spiegel):
    aufbau.anlage.veroeffentliche(QUELLE, "4711")
    assert _warte(lambda: aufbau.test.retained == {ZIEL: b"4711"})
    aufbau.uhr[0] += 40
    _verbinde_quelle_neu(aufbau, spiegel)
    assert _warte(lambda: len(aufbau.test.verbindungen[-1].publish) == 2)
    assert aufbau.test.retained == {ZIEL: b"4711"}
    aufbau.uhr[0] += 21
    spiegel.pruefe_frische()
    assert _warte(lambda: aufbau.test.retained == {})


def test_stopp_leert_das_ziel(aufbau, spiegel):
    aufbau.anlage.veroeffentliche(QUELLE, "4711")
    assert _warte(lambda: aufbau.test.retained == {ZIEL: b"4711"})
    spiegel.stopp()
    assert _warte(lambda: aufbau.test.retained == {})
    assert spiegel.ereignisse() == ["verbunden"]


def test_stopp_ohne_ziel_meldet_und_endet(aufbau, spiegel):
    aufbau.weg_test.trenne()
    assert _warte(lambda: "ziel_getrennt" in spiegel.ereignisse())
    spiegel.stopp()
    assert spiegel.ereignisse()[-1] == "ziel_nicht_geleert"


def test_volle_platte_beendet_die_verbindung_nicht(aufbau, spiegel, tmp_path, capsys):
    """Ein Fehler im Callback beendet sonst den Netzwerk-Thread von paho, ohne dass der Dienst endet."""
    protokoll, spiegel.protokoll = spiegel.protokoll, str(tmp_path)
    aufbau.weg_test.trenne()
    aufbau.weg_anlage.trenne()
    assert _warte(lambda: capsys.readouterr().err.count("Protokoll nicht schreibbar") >= 1)
    aufbau.weg_test.offen = aufbau.weg_anlage.offen = True
    assert _warte(lambda: len(aufbau.anlage.verbindungen) == 2 and aufbau.anlage.verbindungen[-1].abos == [QUELLE])
    assert _warte(spiegel.ziel.is_connected)
    aufbau.anlage.veroeffentliche(QUELLE, "4711")
    assert _warte(lambda: aufbau.test.retained == {ZIEL: b"4711"})
    spiegel.protokoll = protokoll


def test_beobachter_schreibfehler_wird_gemeldet(tmp_path, capsys):
    b = bb.Beobachter({"seiten": [{"name": "anlage", "host": "a", "topics": [FEHLER]},
                                  {"name": "test", "host": "t", "topics": [FEHLER]}], "protokoll": str(tmp_path)})
    b.schreibe_takt()
    assert "2 Zeilen verloren" in capsys.readouterr().err


def test_beobachter_trennung_und_retained(aufbau, tmp_path):
    pfad = tmp_path / "beobachter.jsonl"
    aufbau.anlage.veroeffentliche(FEHLER, "0")
    b = bb.Beobachter({"seiten": [
        {"name": "anlage", "host": "127.0.0.1", "port": aufbau.weg_anlage.port, "topics": [FEHLER]},
        {"name": "test", "host": "127.0.0.1", "port": aufbau.weg_test.port, "topics": [FEHLER]}],
        "takt_s": 3600, "protokoll": str(pfad)}, uhr=lambda: aufbau.uhr[0])

    def anlage(ereignis):
        return [z for z in _zeilen(pfad) if z["ereignis"] == ereignis and z["seite"] == "anlage"]

    def takt():
        b.schreibe_takt()
        return {k: anlage("takt")[-1][k] for k in ("wert", "alter_s", "retained")}

    b.start()
    try:
        assert _warte(lambda: len(b.werte) == 1)
        assert takt() == {"wert": "0", "alter_s": 0.0, "retained": True}
        aufbau.anlage.veroeffentliche(FEHLER, "0")
        assert _warte(lambda: b.werte[("anlage", FEHLER)][2] is False)
        aufbau.uhr[0] += 30
        aufbau.weg_anlage.trenne()
        assert _warte(lambda: len(anlage("getrennt")) == 1)
        aufbau.weg_anlage.offen = True
        assert _warte(lambda: len(anlage("verbunden")) == 2)
        time.sleep(0.3)
        assert takt() == {"wert": "0", "alter_s": 30.0, "retained": False}

        aufbau.weg_anlage.trenne()
        assert _warte(lambda: len(anlage("getrennt")) == 2)
        aufbau.anlage.veroeffentliche(FEHLER, "2")
        aufbau.weg_anlage.offen = True
        assert _warte(lambda: len(anlage("aenderung")) == 2)
        assert (anlage("aenderung")[1]["wert"], anlage("aenderung")[1]["retained"]) == ("2", True)
        assert takt() == {"wert": "2", "alter_s": 0.0, "retained": True}
    finally:
        b.stopp()
    assert len(anlage("getrennt")) == 2


@pytest.mark.parametrize("dienst", ["spiegel", "beobachter"])
def test_ablehnung_wird_protokolliert(dienst, tmp_path):
    pfad = tmp_path / "p.jsonl"
    abgelehnt = types.SimpleNamespace(is_failure=True)
    client = types.SimpleNamespace(subscribe=lambda *a: pytest.fail("kein Abonnement nach Ablehnung"))
    if dienst == "spiegel":
        s = sp.Spiegel({"quelle": {"host": "q"}, "ziel": {"host": "z"}, "frische_s": 60, "protokoll": str(pfad),
                        "zuordnungen": [{"quelle": "openWB/counter/7/get/", "ziel": "openWB/mqtt/counter/2/get/",
                                         "felder": ["power"]}]})
        s.quelle.on_connect(client, None, None, abgelehnt)
        s.ziel.on_connect(client, None, None, abgelehnt)
        assert [z["ereignis"] for z in _zeilen(pfad)] == ["abgelehnt", "ziel_abgelehnt"]
    else:
        b = bb.Beobachter({"seiten": [{"name": "anlage", "host": "a", "topics": [FEHLER]},
                                      {"name": "test", "host": "t", "topics": [FEHLER]}], "protokoll": str(pfad)})
        b.clients["test"].on_connect(client, None, None, abgelehnt)
        assert [(z["ereignis"], z["seite"]) for z in _zeilen(pfad)] == [("abgelehnt", "test")]
