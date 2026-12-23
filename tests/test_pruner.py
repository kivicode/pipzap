import threading
from typing import Union

import pytest

from pipzap.core.dependencies import Dependency, DepKeyT, ProjectDependencies
from pipzap.core.pruner import DependencyPruner
from pipzap.core.source_format import SourceFormat
from pipzap.parsing.converter import ProjectConverter
from pipzap.parsing.parser import DependenciesParser
from pipzap.parsing.workspace import Workspace


def create_project_deps(direct_names: list, graph: dict) -> ProjectDependencies:
    """Helper to create ProjectDependencies for pruning tests."""

    def _make_dep(key_or_name: Union[DepKeyT, str]) -> DepKeyT:
        return Dependency(name=key_or_name).key if isinstance(key_or_name, str) else key_or_name

    return ProjectDependencies(
        direct=[Dependency(name=name) for name in direct_names],
        graph={_make_dep(k): [_make_dep(v) for v in vs] for k, vs in graph.items()},
        source_format=SourceFormat.UV,
        py_version="3.8",
        uv_pyproject_source=None,
        poetry_pyproject_source=None,
    )


@pytest.mark.parametrize(
    "direct_names, graph, expected_direct",
    [
        (["A", "B"], {"A": [], "B": []}, ["A", "B"]),  # No redundancy
        (["A", "B", "C"], {"A": ["B"], "B": ["C"], "C": []}, ["A"]),  # Transitive redundancy
        (["A", "B"], {"A": ["B"], "B": ["A"]}, ["A", "B"]),  # Circular dependency
        ([], {}, []),  # Empty graph
    ],
)
def test_pruning_scenarios(direct_names, graph, expected_direct):
    """Tests various pruning scenarios to ensure correct behavior."""
    proj_deps = create_project_deps(direct_names, graph)
    pruned = DependencyPruner.prune(proj_deps)
    assert {dep.name for dep in pruned.direct} == set(expected_direct)


def test_pruning_with_overlapping_extras():
    """Tests pruning with dependencies that have different extras."""
    dep1 = Dependency(name="pkg", extras=frozenset({"extra1"}))
    dep2 = Dependency(name="pkg", extras=frozenset({"extra2"}))

    proj_deps = create_project_deps([dep1.name, dep2.name], {dep1.key: [], dep2.key: []})
    pruned = DependencyPruner.prune(proj_deps)

    assert len(pruned.direct) == 2  # Both should remain due to different extras


def test_pruning_with_deep_transitive_chains():
    """Test pruning with a deep chain of transitive dependencies."""
    chain = [Dependency(name=f"pkg{i}") for i in range(50)]
    graph = {chain[i].key: [chain[i + 1].key] for i in range(49)}
    graph[chain[-1].key] = []

    proj_deps = create_project_deps([dep.name for dep in chain], graph)
    pruned = DependencyPruner.prune(proj_deps)

    assert len(pruned.direct) == 1 and pruned.direct[0].name == "pkg0"


def test_dependency_cycles():
    """Tests pruning with dependency cycles."""
    depA = Dependency(name="A")
    depB = Dependency(name="B")

    proj_deps = ProjectDependencies(
        direct=[depA, depB],
        graph={depA.key: [depB.key], depB.key: [depA.key]},
        source_format=SourceFormat.REQS,
        py_version="3.8",
        poetry_pyproject_source=None,
        uv_pyproject_source=None,
    )
    pruned = DependencyPruner.prune(proj_deps)
    assert {dep.name for dep in pruned.direct} == {"A", "B"}


def test_concurrent_dependency_resolution(make_pyproject):
    """Tests concurrent dependency resolution consistency."""
    content = {
        "project": {
            "name": "dummy",
            "version": "0.1.0",
            "dependencies": ["packaging==24.2"],
            "requires-python": "==3.8",
        },
        "tool": {"uv": {"sources": {}}},
    }
    file = make_pyproject(content)
    results = []

    def worker():
        with Workspace(file) as ws:
            converter = ProjectConverter("3.8")
            fmt = converter.convert_to_uv(ws)
            parsed = DependenciesParser.parse(ws, fmt)
            results.append(len(parsed.direct))

    threads = [threading.Thread(target=worker) for _ in range(5)]

    for t in threads:
        t.start()

    for t in threads:
        t.join()

    assert results == [1] * len(threads)


def test_invalid_python_version_specifications(make_pyproject):
    """Tests handling of invalid Python version specifications."""
    content = {
        "project": {
            "name": "test-project",
            "version": "0.1.0",
            "dependencies": ["packageA==1.0.0"],
            "requires-python": "invalid",
        },
        "tool": {"uv": {}},
    }

    with Workspace(make_pyproject(content)) as ws:
        converter = ProjectConverter("invalid")

        with pytest.raises(Exception):
            converter.convert_to_uv(ws)


def _dep(name, extras=(), groups=()):
    return Dependency(name=name, extras=frozenset(extras), groups=frozenset(groups))


def _scoped_project(direct, graph):
    return ProjectDependencies(
        direct=direct,
        graph={
            (k, frozenset(), frozenset()): [(v, frozenset(), frozenset()) for v in vs]
            for k, vs in graph.items()
        },
        source_format=SourceFormat.UV,
        py_version="3.8",
    )


def _graph_with_direct_keys(direct, graph):
    project = _scoped_project(direct, graph)
    for dep in direct:  # the parser also registers the edges under the scoped key of every direct dep
        project.graph[dep.key] = project.graph[(dep.name.lower(), frozenset(), frozenset())]
    return project


def test_prune_within_an_extra():
    """pytest and coverage are installed by pytest-cov: all three live in the same extra."""
    direct = [_dep(n, extras=["dev"]) for n in ["pytest-cov", "pytest", "coverage", "mypy"]]
    project = _graph_with_direct_keys(
        direct, {"pytest-cov": ["pytest", "coverage"], "pytest": [], "coverage": [], "mypy": []}
    )

    pruned = DependencyPruner.prune(project)

    assert sorted(d.name for d in pruned.direct) == ["mypy", "pytest-cov"]


def test_prune_within_a_dependency_group():
    direct = [_dep(n, groups=["test"]) for n in ["pytest-cov", "pytest"]]
    project = _graph_with_direct_keys(direct, {"pytest-cov": ["pytest"], "pytest": []})

    assert [d.name for d in DependencyPruner.prune(project).direct] == ["pytest-cov"]


def test_base_dependency_made_redundant_by_extra_is_kept():
    """`requests` in the base deps must stay even if an extra's package also brings it in."""
    direct = [_dep("requests"), _dep("some-plugin", extras=["dev"])]
    project = _graph_with_direct_keys(direct, {"requests": [], "some-plugin": ["requests"]})

    assert sorted(d.name for d in DependencyPruner.prune(project).direct) == ["requests", "some-plugin"]


def test_extra_dependency_made_redundant_by_base_is_pruned():
    direct = [_dep("pytest-cov"), _dep("pytest", extras=["dev"])]
    project = _graph_with_direct_keys(direct, {"pytest-cov": ["pytest"], "pytest": []})

    assert [d.name for d in DependencyPruner.prune(project).direct] == ["pytest-cov"]


def test_different_extras_do_not_prune_each_other():
    direct = [_dep("pytest-cov", extras=["test"]), _dep("pytest", extras=["dev"])]
    project = _graph_with_direct_keys(direct, {"pytest-cov": ["pytest"], "pytest": []})

    assert sorted(d.name for d in DependencyPruner.prune(project).direct) == ["pytest", "pytest-cov"]


def test_ignore_keeps_listed_packages_in_an_extra():
    direct = [_dep(n, extras=["dev"]) for n in ["pytest-cov", "pytest", "coverage"]]
    project = _graph_with_direct_keys(
        direct, {"pytest-cov": ["pytest", "coverage"], "pytest": [], "coverage": []}
    )

    pruned = DependencyPruner.prune(project, ["PyTest"])

    assert sorted(d.name for d in pruned.direct) == ["pytest", "pytest-cov"]


def test_conditional_dependency_does_not_prune_unconditional_one():
    """A windows-only `pytest-cov` must not remove the unconditional `pytest` of the same extra."""
    cov = Dependency(name="pytest-cov", extras=frozenset(["dev"]), marker="sys_platform == 'win32'")
    direct = [cov, _dep("pytest", extras=["dev"])]
    project = _graph_with_direct_keys(direct, {"pytest-cov": ["pytest"], "pytest": []})

    assert sorted(d.name for d in DependencyPruner.prune(project).direct) == ["pytest", "pytest-cov"]


def test_base_dependency_does_not_prune_dependency_group_one():
    """`uv sync --only-group test` skips the base dependencies, so `urllib3` has to stay in the group."""
    direct = [_dep("requests"), _dep("pytest", groups=["test"]), _dep("urllib3", groups=["test"])]
    project = _graph_with_direct_keys(direct, {"requests": ["urllib3"], "pytest": [], "urllib3": []})

    assert sorted(d.name for d in DependencyPruner.prune(project).direct) == ["pytest", "requests", "urllib3"]


def test_dependency_with_required_extras_is_never_pruned():
    """A transitive `pydantic` does not provide `pydantic[email]`."""
    direct = [
        _dep("fastapi"),
        Dependency(name="pydantic", required_extras=frozenset(["email"])),
    ]
    project = _graph_with_direct_keys(direct, {"fastapi": ["pydantic"], "pydantic": []})

    assert sorted(d.name for d in DependencyPruner.prune(project).direct) == ["fastapi", "pydantic"]


def test_all_declarations_of_a_key_are_protected_if_one_requests_extras():
    """`["pydantic[email]", "pydantic"]` in one extra share a key: neither may be pruned."""
    direct = [
        _dep("fastapi", extras=["api"]),
        Dependency(name="pydantic", extras=frozenset(["api"]), required_extras=frozenset(["email"])),
        _dep("pydantic", extras=["api"]),
    ]
    project = _graph_with_direct_keys(direct, {"fastapi": ["pydantic"], "pydantic": []})

    assert sorted(d.name for d in DependencyPruner.prune(project).direct) == [
        "fastapi",
        "pydantic",
        "pydantic",
    ]
