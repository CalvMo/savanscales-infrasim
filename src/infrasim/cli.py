"""Command line: `infrasim serve` or `infrasim run <scenario>`."""
from __future__ import annotations

import argparse


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="infrasim")
    sub = p.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="start the web UI and API")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    sv.add_argument("--db", default="sqlite:///infrasim.db")
    rn = sub.add_parser("run", help="run a built-in scenario headless and print service impact")
    rn.add_argument("scenario")
    rn.add_argument("--seed", type=int)
    sub.add_parser("list", help="list built-in scenarios")
    ex = sub.add_parser("export", help="write a scenario to a JSON file (stdout if no -o)")
    ex.add_argument("scenario")
    ex.add_argument("-o", "--output")
    ex.add_argument("--db", default="sqlite:///infrasim.db")
    im = sub.add_parser("import", help="validate a scenario JSON file and add it to the database")
    im.add_argument("file")
    im.add_argument("--db", default="sqlite:///infrasim.db")
    im.add_argument("--overwrite", action="store_true")
    rp = sub.add_parser("report", help="write a comparison report for 2-6 saved runs (first id is the reference)")
    rp.add_argument("runs", type=int, nargs="+")
    rp.add_argument("-o", "--output", help="file to write (default: report.html or report.md)")
    rp.add_argument("--format", choices=("html", "md", "pdf"), default="html")
    rp.add_argument("--component")
    rp.add_argument("--metric", default="response_ms")
    rp.add_argument("--offline", action="store_true", help="embed plotly.js so the HTML works without internet")
    rp.add_argument("--db", default="sqlite:///infrasim.db")
    rs = sub.add_parser("run-schedules", help="run due report schedules once (cron-friendly), or one by name; optionally write files")
    rs.add_argument("--name", help="run this schedule now regardless of its timer")
    rs.add_argument("--out-dir", help="also write the generated reports into this directory")
    rs.add_argument("--db", default="sqlite:///infrasim.db")
    a = p.parse_args(argv)

    from .scenarios.library import builtin_scenarios
    if a.cmd == "list":
        for sc in builtin_scenarios().values():
            print(f"{sc.name:30s} {sc.description}")
    elif a.cmd == "run-schedules":
        from pathlib import Path
        from .persistence.db import Repository
        from .schedules import ReportScheduler, ScheduleError
        repo = Repository(a.db)
        sch = ReportScheduler(repo)
        try:
            done = {a.name: sch.run_now(a.name)} if a.name else sch.run_due()
        except KeyError:
            p.error(f"unknown schedule '{a.name}'")
        except ScheduleError as exc:
            p.error(str(exc))
        for name, ids in done.items():
            for rid in ids:
                rep = repo.get_report(rid)
                if a.out_dir:
                    Path(a.out_dir).mkdir(parents=True, exist_ok=True)
                    (Path(a.out_dir) / rep.filename).write_bytes(rep.content)
                print(f"{name}: report #{rid} {rep.filename} ({rep.size} bytes)")
        if not done:
            print("no schedules due")
    elif a.cmd == "report":
        from .comparison import ComparisonError
        from .persistence.db import Repository
        from .report import build_report
        try:
            content, _ = build_report(Repository(a.db), a.runs, a.format, a.component, a.metric, a.offline)
        except ComparisonError as exc:
            p.error(str(exc))
        out = a.output or f"report.{a.format}"
        if isinstance(content, bytes):
            with open(out, "wb") as fh:
                fh.write(content)
        else:
            with open(out, "w", encoding="utf-8") as fh:
                fh.write(content)
        print(f"wrote {out}")
    elif a.cmd == "export":
        from .persistence.db import Repository
        from .scenarios.io import export_scenario
        sc = builtin_scenarios().get(a.scenario) or Repository(a.db).get_scenario(a.scenario)
        if sc is None:
            p.error(f"unknown scenario '{a.scenario}'")
        text = export_scenario(sc)
        if a.output:
            with open(a.output, "w", encoding="utf-8") as fh:
                fh.write(text)
            print(f"wrote {a.output}")
        else:
            print(text, end="")
    elif a.cmd == "import":
        from .persistence.db import Repository
        from .scenarios.io import ScenarioImportError, import_scenario
        try:
            with open(a.file, "rb") as fh:
                sc = import_scenario(fh.read())
        except (OSError, ScenarioImportError) as exc:
            p.error(str(exc))
        repo = Repository(a.db)
        if repo.get_scenario(sc.name) and not a.overwrite:
            p.error(f"scenario '{sc.name}' already exists (use --overwrite)")
        repo.save_scenario(sc)
        print(f"imported '{sc.name}' ({len(sc.topology.components)} components, {len(sc.faults)} faults)")
    elif a.cmd == "run":
        from .engine.analysis import service_impacts
        from .engine.simulation import SimulationEngine
        scs = builtin_scenarios()
        if a.scenario not in scs:
            p.error(f"unknown scenario; choose from {', '.join(scs)}")
        eng = SimulationEngine(scs[a.scenario], a.seed)
        eng.run_to_completion()
        for ev in eng.log.events:
            print(f"[{ev.ts/60:6.1f}m] {ev.severity.label:8s} {ev.message}")
        print()
        for i in service_impacts(eng):
            print(f"{i.service_id:14s} availability {i.availability_pct:5.1f}%  down {i.downtime_s/60:4.0f}m  "
                  f"degraded {i.degraded_s/60:4.0f}m  peak {i.peak_response_ms:7.0f}ms  lost {i.lost_requests:,.0f} req")
    else:
        import uvicorn
        from .api.app import create_app
        uvicorn.run(create_app(a.db), host=a.host, port=a.port)


if __name__ == "__main__":
    main()
