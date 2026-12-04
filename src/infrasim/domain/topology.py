"""Topology: validated dependency graph backed by NetworkX.

Edges point from dependent -> dependency (``A -> B`` means A depends on B).
"""
from __future__ import annotations

from dataclasses import dataclass

import networkx as nx

from .models import Component, ComponentKind, Dependency, DependencyKind, TopologyDefinition


class TopologyError(ValueError):
    pass


@dataclass(frozen=True)
class DependencyGroup:
    """A set of redundant hard dependencies (or a single dependency)."""

    members: tuple[str, ...]


class Topology:
    def __init__(self, definition: TopologyDefinition):
        self.definition = definition
        self.components: dict[str, Component] = {c.id: c for c in definition.components}
        self.graph = nx.DiGraph()
        self.graph.add_nodes_from(self.components)
        for dep in definition.dependencies:
            for end in (dep.source, dep.target):
                if end not in self.components:
                    raise TopologyError(f"dependency references unknown component '{end}'")
            if self.graph.has_edge(dep.source, dep.target):
                raise TopologyError(f"duplicate dependency {dep.source} -> {dep.target}")
            self.graph.add_edge(dep.source, dep.target, dep=dep)
        if not nx.is_directed_acyclic_graph(self.graph):
            cycle = nx.find_cycle(self.graph)
            raise TopologyError("dependency cycle: " + " -> ".join(f"{a}" for a, _ in cycle))
        # dependencies-first evaluation order
        self.eval_order: list[str] = list(reversed(list(nx.topological_sort(self.graph))))
        self._hard_groups, self._soft = self._build_groups()

    def _build_groups(self) -> tuple[dict[str, list[DependencyGroup]], dict[str, list[str]]]:
        hard: dict[str, list[DependencyGroup]] = {c: [] for c in self.components}
        soft: dict[str, list[str]] = {c: [] for c in self.components}
        for cid in self.components:
            named: dict[str, list[str]] = {}
            for _, tgt, data in self.graph.out_edges(cid, data=True):
                dep: Dependency = data["dep"]
                if dep.kind is DependencyKind.SOFT:
                    soft[cid].append(tgt)
                elif dep.group:
                    named.setdefault(dep.group, []).append(tgt)
                else:
                    hard[cid].append(DependencyGroup((tgt,)))
            hard[cid].extend(DependencyGroup(tuple(sorted(m))) for _, m in sorted(named.items()))
        return hard, soft

    # -- structure queries -------------------------------------------------
    def hard_groups(self, cid: str) -> list[DependencyGroup]:
        return self._hard_groups[cid]

    def soft_dependencies(self, cid: str) -> list[str]:
        return self._soft[cid]

    def dependencies_of(self, cid: str) -> set[str]:
        """Everything `cid` transitively relies on."""
        return nx.descendants(self.graph, cid)

    def dependents_of(self, cid: str) -> set[str]:
        """Everything that transitively relies on `cid` (blast radius candidates)."""
        return nx.ancestors(self.graph, cid)

    def by_kind(self, kind: ComponentKind) -> list[Component]:
        return [c for c in self.components.values() if c.kind is kind]

    def depth(self) -> dict[str, int]:
        """Layer index: business services at 0, deeper infrastructure at higher values."""
        depth: dict[str, int] = {}
        for cid in reversed(self.eval_order):  # dependents first
            preds = list(self.graph.predecessors(cid))
            depth[cid] = 0 if not preds else 1 + max(depth[p] for p in preds)
        return depth

    def require(self, cid: str) -> Component:
        try:
            return self.components[cid]
        except KeyError:
            raise TopologyError(f"unknown component '{cid}'") from None
