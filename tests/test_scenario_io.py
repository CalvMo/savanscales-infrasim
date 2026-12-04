import json

import pytest
from fastapi.testclient import TestClient

from infrasim.api.app import create_app
from infrasim.cli import main
from infrasim.engine.simulation import SimulationEngine
from infrasim.scenarios.io import ScenarioImportError, export_scenario, import_scenario
from infrasim.scenarios.library import builtin_scenarios


def test_roundtrip_preserves_behaviour(scenario):
    text = export_scenario(scenario)
    assert json.loads(text)["format"] == "infrasim.scenario"
    back = import_scenario(text)
    assert back == scenario
    a, b = SimulationEngine(scenario), SimulationEngine(back)
    a.run_to_completion(); b.run_to_completion()
    assert [t.samples for t in a.history] == [t.samples for t in b.history]


def test_accepts_bare_scenario_object(scenario):
    assert import_scenario(scenario.model_dump_json()) == scenario


@pytest.mark.parametrize("payload,msg", [
    ("not json", "not valid JSON"),
    ("[1]", "JSON object"),
    ('{"format": "other", "version": 1}', "unsupported format"),
    ('{"format": "infrasim.scenario", "version": 99, "scenario": {}}', "unsupported version"),
    ('{"format": "infrasim.scenario", "version": 1}', "missing 'scenario'"),
    ('{"name": "x"}', "invalid scenario"),
])
def test_rejects_bad_input(payload, msg):
    with pytest.raises(ScenarioImportError, match=msg):
        import_scenario(payload)


def test_rejects_cycle_and_unknown_fault_target(scenario):
    d = json.loads(scenario.model_dump_json())
    d["topology"]["dependencies"].append({"source": "db", "target": "svc"})
    with pytest.raises(ScenarioImportError, match="cycle"):
        import_scenario(json.dumps(d))
    d = json.loads(scenario.model_dump_json())
    d["faults"][0]["target"] = "ghost"
    with pytest.raises(ScenarioImportError, match="unknown component"):
        import_scenario(json.dumps(d))


def test_size_limit():
    with pytest.raises(ScenarioImportError, match="too large"):
        import_scenario(b" " * (5 * 1024 * 1024 + 1))


@pytest.fixture
def c():
    with TestClient(create_app("sqlite://", "baseline")) as client:
        yield client


def test_api_export_import(c):
    r = c.get("/api/scenarios/db-primary-outage/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert ".infrasim.json" in r.headers["content-disposition"]
    doc = json.loads(r.text)
    doc["scenario"]["name"] = "copy"
    up = lambda **kw: c.post("/api/scenarios/import", files={"file": ("s.json", json.dumps(doc))}, **kw)
    assert up().status_code == 201 and c.get("/api/scenarios/copy").json()["name"] == "copy"
    assert up().status_code == 409
    assert up(params={"overwrite": "true"}).status_code == 201
    bad = c.post("/api/scenarios/import", files={"file": ("s.json", "{nope")})
    assert bad.status_code == 422 and "not valid JSON" in bad.json()["detail"]
    assert c.get("/api/scenarios/ghost/export").status_code == 404


def test_api_export_run_snapshot_with_manual_fault(c):
    c.post("/api/simulation/step?n=5")
    c.post("/api/faults", json={"id": "m", "type": "outage", "target": "api-1"})
    c.post("/api/simulation/step?n=5")
    rid = c.post("/api/simulation/save").json()["run_id"]
    r = c.get(f"/api/runs/{rid}/export")
    sc = import_scenario(r.text)
    assert [f.id for f in sc.faults] == ["m"] and c.get("/api/runs/999/export").status_code == 404


def test_ui_import_and_listing(c):
    page = c.get("/ui/scenarios").text
    assert "db-primary-outage" in page and "/export" in page
    sc = builtin_scenarios()["baseline"].model_copy(update={"name": "ui copy"})
    r = c.post("/ui/scenarios/import", files={"file": ("s.json", export_scenario(sc))})
    assert "Imported &#39;ui copy&#39;" in r.text or "Imported 'ui copy'" in r.text
    assert "already exists" in c.post("/ui/scenarios/import", files={"file": ("s.json", export_scenario(sc))}).text
    assert "not valid JSON" in c.post("/ui/scenarios/import", files={"file": ("s.json", "x")}).text
    assert c.get("/api/scenarios/ui copy/export").status_code == 200


def test_cli_roundtrip(tmp_path, capsys):
    db, out = f"sqlite:///{tmp_path / 't.db'}", str(tmp_path / "s.json")
    main(["export", "compound-incident", "-o", out, "--db", db])
    main(["import", out, "--db", db, "--overwrite"])
    assert "imported 'compound-incident'" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["import", out, "--db", db])  # exists, no --overwrite
