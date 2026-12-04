import pytest
from fastapi.testclient import TestClient

from infrasim.api.app import create_app


@pytest.fixture
def c():
    with TestClient(create_app("sqlite://", "db-primary-outage")) as client:
        yield client


def test_scenarios_seeded_and_crud(c):
    names = [s["name"] for s in c.get("/api/scenarios").json()]
    assert "db-primary-outage" in names and "baseline" in names
    sc = c.get("/api/scenarios/baseline").json()
    sc["name"] = "mine"
    assert c.post("/api/scenarios", json=sc).status_code == 201
    assert c.delete("/api/scenarios/mine").status_code == 200 and c.get("/api/scenarios/mine").status_code == 404
    sc["name"] = "cyclic"
    sc["topology"]["dependencies"].append({"source": "db-primary", "target": "svc-ordering"})
    assert c.post("/api/scenarios", json=sc).status_code == 422


def test_control_flow(c):
    assert c.get("/api/simulation").json()["status"] == "idle"
    s = c.post("/api/simulation/step?n=20").json()
    assert s["sim_time_s"] == 1200 and s["status"] == "paused"
    assert c.post("/api/simulation/speed", json={"speed": 120}).json()["speed"] == 120
    assert c.post("/api/simulation/speed", json={"speed": -1}).status_code == 422
    st = c.get("/api/state").json()
    assert st["components"]["svc-ordering"]["status"] == "down"
    assert "db-primary" in st["components"]["svc-ordering"]["root_causes"]
    assert c.post("/api/simulation/reset").json()["sim_time_s"] == 0
    assert c.post("/api/simulation/run").json()["status"] == "completed"
    assert c.post("/api/simulation/load", json={"scenario": "nope"}).status_code == 404


def test_fault_injection_and_events(c):
    c.post("/api/simulation/load", json={"scenario": "baseline"})
    c.post("/api/simulation/step?n=5")
    r = c.post("/api/faults", json={"id": "x", "type": "outage", "target": "san-1"})
    assert r.status_code == 201
    assert c.post("/api/faults", json={"id": "x", "type": "outage", "target": "san-1"}).status_code == 409
    assert c.post("/api/faults", json={"id": "y", "type": "outage", "target": "ghost"}).status_code == 404
    c.post("/api/simulation/step?n=3")
    assert c.get("/api/state").json()["components"]["svc-payments"]["status"] == "down"
    evs = c.get("/api/events?min_severity=4").json()
    assert evs and all(e["severity"] == 4 for e in evs)
    assert c.post("/api/faults/x/recover").json()["end_s"] is not None  # takes effect at the next advance
    c.post("/api/simulation/step?n=1")
    assert c.get("/api/faults").json()[0]["state"] == "recovering"
    assert c.post("/api/faults/none/recover").status_code == 404
    assert len(c.get("/api/faults").json()) == 1


def test_metrics_topology_impact(c):
    c.post("/api/simulation/step?n=10")
    m = c.get("/api/components/db-primary/metrics").json()
    assert len(m) == 11 and {"cpu_pct", "response_ms", "status"} <= m[0].keys()
    assert c.get("/api/components/ghost/metrics").status_code == 404
    assert len(c.get("/api/topology").json()["components"]) >= 20
    imp = c.get("/api/impact/san-1").json()
    assert imp["impaired"]["svc-ordering"]["status"] == "down" and "db-primary" in imp["dependents"]
    redundant = c.get("/api/impact/sw-core-1").json()["impaired"]
    assert redundant["svc-ordering"]["status"] != "down"
    assert c.get("/api/impact/ghost").status_code == 404


def test_run_save_replay_load(c):
    c.post("/api/simulation/run")
    rid = c.post("/api/simulation/save").json()["run_id"]
    run = c.get(f"/api/runs/{rid}").json()
    assert run["status"] == "completed" and run["summary"]
    assert c.get(f"/api/runs/{rid}/events").json() and c.get(f"/api/runs/{rid}/metrics/svc-ordering").json()
    assert c.post(f"/api/runs/{rid}/replay").json()["identical"] is True
    assert c.post(f"/api/runs/{rid}/load").json()["sim_time_s"] == 0
    assert len(c.get("/api/runs").json()) == 1
    assert c.delete(f"/api/runs/{rid}").status_code == 200 and c.get(f"/api/runs/{rid}").status_code == 404
    assert c.get("/api/services/impact").json()


def test_dashboard_pages_render(c):
    c.post("/api/simulation/step?n=25")
    for url in ["/", "/ui/status", "/ui/topology", "/ui/chart?component=db-primary", "/ui/services-chart", "/ui/timeline",
                "/ui/services", "/ui/events", "/ui/runs"]:
        r = c.get(url)
        assert r.status_code == 200, url
    assert "Plotly.react" in c.get("/ui/topology").text
    assert "svc-ordering" not in c.get("/ui/services").text or "Online Ordering" in c.get("/ui/services").text
    r = c.post("/ui/action/inject", data={"type": "outage", "target": "web-1", "severity": "1", "ramp_s": "0"})
    assert r.status_code == 200 and "manual-" in r.text
    assert c.post("/ui/action/bogus").status_code == 404
