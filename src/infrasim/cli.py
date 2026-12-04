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
    a = p.parse_args(argv)

    from .scenarios.library import builtin_scenarios
    if a.cmd == "list":
        for sc in builtin_scenarios().values():
            print(f"{sc.name:30s} {sc.description}")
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
