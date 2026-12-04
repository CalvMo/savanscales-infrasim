import pytest
from fastapi.testclient import TestClient

from infrasim.api.app import create_app
from infrasim.comparison import ComparisonError, compare_runs, metric_overlay
from infrasim.engine.simulation import SimulationEngine
from infrasim.persistence.db import Repository
from infrasim.scenarios.library import builtin_scenarios
from infrasim.viz import compare as figs


@pytest.fixture
def repo_runs():
    repo, ids = Repository("sqlite://"), []
    for name in ("baseline", "db-primary-outage", "core-switch-failure"):
        e = SimulationEngine(builtin_scenarios()[name]); e.run_to_completion()
        ids.append(repo.save_run(e))
    return repo, ids


def test_deltas_relative_to_reference(repo_runs):
    repo, (base, outage, _) = repo_runs
    cmp = compare_runs(repo, [base, outage])
    rows = {(d.run_id, d.service_id): d for d in cmp.services}
    ref = rows[(base, "svc-ordering")]
    hit = rows[(outage, "svc-ordering")]
    assert ref.d_availability_pts == 0 and ref.d_lost_requests == 0
    assert hit.d_availability_pts == pytest.approx(hit.availability_pct - ref.availability_pct) and hit.d_availability_pts < -10
    assert hit.d_downtime_s > 0 and hit.d_lost_requests > 0
    assert cmp.reference.id == base and "svc-ordering" in cmp.service_ids() and "db-primary" in cmp.component_ids()


def test_overlay_series_and_validation(repo_runs):
    repo, (base, outage, sw) = repo_runs
    cmp = compare_runs(repo, [base, outage, sw])
    s = metric_overlay(repo, cmp, "svc-ordering", "response_ms")
    assert set(s) == {base, outage, sw} and max(s[outage][1]) == 30000 and max(s[base][1]) < 1000
    with pytest.raises(ComparisonError, match="unknown metric"):
        metric_overlay(repo, cmp, "svc-ordering", "bogus")
    with pytest.raises(ComparisonError, match="not present"):
        metric_overlay(repo, cmp, "nope", "cpu_pct")
    for bad in ([base], [base, base], [base, 999], list(range(1, 9))):
        with pytest.raises(ComparisonError):
            compare_runs(repo, bad)


def test_figures_build(repo_runs):
    repo, ids = repo_runs
    cmp = compare_runs(repo, ids)
    series = metric_overlay(repo, cmp, "svc-ordering", "response_ms")
    for fig in (figs.availability_figure(cmp), figs.downtime_figure(cmp), figs.lost_requests_figure(cmp),
                figs.overlay_figure(cmp, series, "svc-ordering", "response_ms")):
        assert len(fig.data) == 3
    assert figs.downtime_figure(cmp).data[1].y[0] > 0  # outage run has downtime (minutes)


@pytest.fixture
def c():
    with TestClient(create_app("sqlite://", "baseline")) as client:
        for name in ("baseline", "db-primary-outage"):
            client.post("/api/simulation/load", json={"scenario": name})
            client.post("/api/simulation/run")
            client.post("/api/simulation/save")
        yield client


def test_api_compare(c):
    r = c.get("/api/runs/compare", params={"ids": "1,2", "component": "svc-ordering", "metric": "error_pct"})
    assert r.status_code == 200
    body = r.json()
    assert body["reference"] == 1 and len(body["runs"]) == 2 and "svc-ordering" in body["components"]
    assert set(body["overlay"]["series"]) == {"1", "2"}
    assert c.get("/api/runs/compare", params={"ids": "1"}).status_code == 422
    assert c.get("/api/runs/compare", params={"ids": "1,x"}).status_code == 422
    assert c.get("/api/runs/compare", params={"ids": "1,2", "component": "zz"}).status_code == 422
    assert c.get("/api/runs/1").status_code == 200  # route ordering intact


def test_ui_compare(c):
    assert "select between" in c.get("/ui/compare?run=1").text
    page = c.get("/ui/compare?run=1&run=2").text
    for div in ("cmp_avail", "cmp_down", "cmp_lost", "cmp_overlay"):
        assert f'id="{div}"' in page
    assert "svc-ordering" in page and "(ref)" in page
    assert 'name="run"' in c.get("/ui/runs").text and "Compare selected" in c.get("/ui/runs").text


def test_ui_reference_is_oldest_selected(c):
    page = c.get("/ui/compare?run=2&run=1").text
    assert "#1 (ref)" in page and "#2 (ref)" not in page
