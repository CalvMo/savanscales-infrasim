import pytest
from fastapi.testclient import TestClient

from infrasim.api.app import create_app
from infrasim.cli import main
from infrasim.comparison import ComparisonError
from infrasim.engine.simulation import SimulationEngine
from infrasim.persistence.db import Repository
from infrasim.report import build_report, describe_config, findings
from infrasim.comparison import compare_runs
from infrasim.scenarios.library import builtin_scenarios


@pytest.fixture
def repo_runs():
    repo, ids = Repository("sqlite://"), []
    for name in ("flash-crowd-overload", "flash-crowd-autoscaled"):
        e = SimulationEngine(builtin_scenarios()[name]); e.run_to_completion()
        ids.append(repo.save_run(e))
    return repo, ids


def test_markdown_report_contents(repo_runs):
    repo, (a, b) = repo_runs
    md, media = build_report(repo, [a, b], "md")
    assert media == "text/markdown" and md.startswith("# InfraSim comparison report")
    for needle in ("## Findings", "Best outcome", "flash-crowd-autoscaled", "svc-ordering", "autoscaling polic", "surge x"):
        assert needle in md


def test_findings_identify_best_run(repo_runs):
    repo, (a, b) = repo_runs
    f = findings(compare_runs(repo, [a, b]))
    assert f[0].startswith("Best outcome") and "autoscaled" in f[0] and "overload" in f[1]


def test_html_report_is_escaped_and_has_charts(repo_runs):
    repo, (a, b) = repo_runs
    html, media = build_report(repo, [a, b], "html", component="svc-ordering")
    assert media == "text/html" and html.count("plotly-graph-div") >= 4 and "src=\"https://cdn.plot.ly" in html
    offline, _ = build_report(repo, [a, b], "html", offline=True)
    assert "src=\"https://cdn.plot.ly" not in offline and len(offline) > 1_000_000


def test_describe_config_lists_levers(repo_runs):
    repo, (a, b) = repo_runs
    assert any("autoscaling" in p for p in describe_config(repo.get_run(b)))
    assert not any("autoscaling" in p for p in describe_config(repo.get_run(a)))


def test_validation(repo_runs):
    repo, (a, b) = repo_runs
    with pytest.raises(ComparisonError, match="format"):
        build_report(repo, [a, b], "docx")
    with pytest.raises(ComparisonError):
        build_report(repo, [a], "md")


def test_api_download():
    with TestClient(create_app("sqlite://", "baseline")) as c:
        for name in ("baseline", "db-primary-outage"):
            c.post("/api/simulation/load", json={"scenario": name})
            c.post("/api/simulation/run")
            c.post("/api/simulation/save")
        r = c.get("/api/runs/compare/report?ids=1,2&format=md")
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"] and "# InfraSim" in r.text
        assert c.get("/api/runs/compare/report?ids=1,2").text.startswith("<!DOCTYPE html>")
        assert c.get("/api/runs/compare/report?ids=1").status_code == 422
        assert c.get("/api/runs/compare/report?ids=1,2&format=docx").status_code == 422
        assert "/api/runs/compare/report?ids=1,2" in c.get("/ui/compare?run=1&run=2").text


def test_cli_report(repo_runs, tmp_path, capsys):
    db = tmp_path / "t.db"
    repo = Repository(f"sqlite:///{db}")
    ids = []
    for name in ("baseline", "db-primary-outage"):
        e = SimulationEngine(builtin_scenarios()[name]); e.run_to_completion(); ids.append(repo.save_run(e))
    out = tmp_path / "r.md"
    main(["report", *map(str, ids), "--format", "md", "-o", str(out), "--db", f"sqlite:///{db}"])
    assert "Per-service impact" in out.read_text(encoding="utf-8")


def test_pdf_report(repo_runs):
    repo, (a, b) = repo_runs
    pdf, media = build_report(repo, [a, b], "pdf", component="svc-ordering", metric="error_pct")
    assert media == "application/pdf" and pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF") and len(pdf) > 5000


def test_pdf_via_api_and_cli(tmp_path):
    with TestClient(create_app("sqlite://", "baseline")) as c:
        for name in ("baseline", "db-primary-outage"):
            c.post("/api/simulation/load", json={"scenario": name}); c.post("/api/simulation/run"); c.post("/api/simulation/save")
        r = c.get("/api/runs/compare/report?ids=1,2&format=pdf")
        assert r.status_code == 200 and r.content.startswith(b"%PDF-") and r.headers["content-disposition"].endswith('.pdf"')
        assert "format=pdf" in c.get("/ui/compare?run=1&run=2").text
    db = f"sqlite:///{tmp_path / 't.db'}"
    repo = Repository(db)
    ids = []
    for name in ("baseline", "db-primary-outage"):
        e = SimulationEngine(builtin_scenarios()[name]); e.run_to_completion(); ids.append(repo.save_run(e))
    out = tmp_path / "r.pdf"
    main(["report", *map(str, ids), "--format", "pdf", "-o", str(out), "--db", db])
    assert out.read_bytes().startswith(b"%PDF-")
