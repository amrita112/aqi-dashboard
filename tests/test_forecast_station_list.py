"""The nightly forecast and monthly refit use the Supabase station list.

Until Nov 2026 both read scripts/ingest/target_stations.json, which nothing
refreshes any more, so new stations would never have been forecast and closed
ones never cleaned up. Also checks the safety rule that goes with the change:
rows are deleted for "no longer listed" stations only when the list came from
Supabase, never from the (possibly old) fallback file.

Fake Supabase clients throughout; nothing touches the live database.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.forecast import nightly_forecast as nf  # noqa: E402
from scripts.forecast import refit_params as rp  # noqa: E402
from scripts.ingest.lib.manifest import is_authoritative  # noqa: E402

TODAY = date(2026, 11, 24)


class FakeClient:
    """Serves `rows` to any select; records what each delete was limited to."""

    def __init__(self, rows):
        self.rows, self.deleted = rows, []

    def table(self, name):
        return _Query(self, name)


class _Query:
    def __init__(self, db, table):
        self.db, self.table, self.op, self.filters = db, table, "select", []

    def __getattr__(self, name):
        def step(*args, **_):
            if name == "delete":
                self.op = "delete"
            elif name in ("in_", "gte"):
                self.filters.append((name, *args))
            return self
        return step

    def execute(self):
        class R:
            data = self.db.rows if self.op == "select" else []
        if self.op == "delete":
            self.db.deleted.append((self.table, self.filters))
        return R()


def manifest(source):
    return {"loaded_from": source,
            "stations": [{"monitor_id": "listed", "name": "A", "city": "Pune"}]}


ROWS = [{"monitor_id": "listed"}, {"monitor_id": "unlisted"}]


def test_only_the_supabase_list_is_authoritative():
    assert is_authoritative(manifest("supabase"))
    assert not is_authoritative(manifest("file"))
    assert not is_authoritative({"stations": []})      # unknown origin: not safe


# ── both jobs get their list from the shared loader ──────────────────────────

class LoaderCalled(Exception):
    pass


def _loader(*_, **__):
    raise LoaderCalled


def test_nightly_uses_the_shared_loader(monkeypatch):
    monkeypatch.setattr(nf, "make_client", lambda: object())
    monkeypatch.setattr(nf, "load_target_stations", _loader)
    monkeypatch.setattr(sys, "argv", ["nightly_forecast", "--dry-run"])
    with pytest.raises(LoaderCalled):
        nf.main()


def test_refit_uses_the_shared_loader(monkeypatch):
    monkeypatch.setattr(rp, "load_target_stations", _loader)
    monkeypatch.setattr(sys, "argv", ["refit_params", "--dry-run", "--source", "db"])
    with pytest.raises(LoaderCalled):
        rp.main()


# ── nightly: future forecasts of departed stations ───────────────────────────

def test_nightly_removes_departed_station_future_rows():
    client = FakeClient(ROWS)
    assert nf.remove_departed(client, manifest("supabase"), TODAY) == ["unlisted"]
    assert client.deleted == [("forecast_daily", [
        ("in_", "monitor_id", ["unlisted"]),
        ("gte", "target_date", "2026-11-24")])]        # past rows are kept


def test_nightly_deletes_nothing_on_the_fallback_file(capsys):
    client = FakeClient(ROWS)
    assert nf.remove_departed(client, manifest("file"), TODAY) == []
    assert client.deleted == []
    assert "SKIPPED" in capsys.readouterr().out


# ── refit: --prune-orphans ───────────────────────────────────────────────────

@pytest.mark.parametrize("source, prune, deletes", [
    ("supabase", True, True),
    ("supabase", False, False),
    ("file", True, False),
    ("file", False, False),
])
def test_refit_prunes_only_when_asked_and_list_is_current(source, prune, deletes):
    client = FakeClient(ROWS)
    assert rp.report_orphans(client, manifest(source), prune) == ["unlisted"]
    expected = [("forecast_params", [("in_", "monitor_id", ["unlisted"])])]
    assert client.deleted == (expected if deletes else [])
