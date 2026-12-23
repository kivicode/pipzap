import re
from typing import Any, Dict, List, Optional, Set, Tuple

import tomlkit
import tomlkit.items
from loguru import logger
from packaging.utils import canonicalize_name

from pipzap.core.dependencies import Dependency, DepKeyT, ProjectDependencies
from pipzap.core.source_format import SourceFormat
from pipzap.exceptions import ParsingError
from pipzap.parsing.workspace import Workspace
from pipzap.utils.io import read_toml
from pipzap.utils.requirement_string import parse_requirement_string


_EXTRA_ONLY_MARKER = re.compile(r"^\s*extra\s*==\s*'[^']+'(\s+or\s+extra\s*==\s*'[^']+')*\s*$")
"""A marker that merely says "this edge is the project's own optional-dependency declaration"."""


class DependenciesParser:
    """Parser for uv project dependencies from `pyproject.toml` and `uv.lock`."""

    @classmethod
    def parse(cls, workspace: Workspace, source_format: SourceFormat) -> ProjectDependencies:
        """Parse project dependencies from `pyproject.toml` and `uv.lock` into an internal runtime representation.

        Args:
            workspace: The workspace containing the project files.
            source_format: The format of the original dependencies definition.

        Returns:
            A ProjectDependencies instance with all dependencies and the extract information,
            such as groups, extras, etc.
        """
        original_project: Optional[dict] = None
        if workspace.backup and workspace.backup.suffix == ".toml":
            original_project = read_toml(workspace.backup)

        project = read_toml(workspace.base / "pyproject.toml")
        lock = read_toml(workspace.base / "uv.lock")
        lock.setdefault("package", [])

        indexes = cls._parse_indexes(project)
        direct = cls._build_direct_dependencies(project, indexes)
        graph, indirect_markers_map = cls._build_dependency_graph(lock, direct)
        cls._set_indirect_markers(direct, indirect_markers_map)
        cls._set_pinned_version(lock, direct)

        py_version = project["project"]["requires-python"]
        parsed = ProjectDependencies(direct, graph, source_format, py_version, original_project, project)
        logger.debug(f"Parsed dependencies:\n{str(parsed)}")
        return parsed

    @staticmethod
    def _parse_indexes(project: Dict[(str, Any)]) -> Dict[(str, str)]:
        """Parses index definitions from `[tool.uv.index]`.

        Args:
            project: Parsed pyproject.toml dictionary.

        Returns:
            Dictionary mapping index names to their URLs.
        """
        index_list = project.get("tool", {}).get("uv", {}).get("index", [])
        return {index["name"]: index["url"] for index in index_list}

    @classmethod
    def _build_direct_dependencies(cls, project: Dict[str, Any], indexes: Dict[str, str]) -> List[Dependency]:
        """Builds a list of direct dependencies from `pyproject.toml`.

        Args:
            project: Parsed `pyproject.toml` dictionary.
            indexes: Dictionary of index names to URLs.

        Returns:
            List of Dependency instances for all direct dependencies.
        """
        direct = []
        uv_tool = project.get("tool", {}).get("uv", {})
        sources = uv_tool.get("sources", {})

        if not isinstance(sources, (dict, tomlkit.items.Table, tomlkit.items.InlineTable)):
            if len(sources) != 0:
                raise ParsingError(
                    "[tool.uv.sources] is expected to be a dict-like struct or an empty list, "
                    f"got {type(sources)=}, {len(sources)=}"
                )

            uv_tool["sources"] = sources = {}

        # [project.dependencies]
        for req in project.get("project", {}).get("dependencies", []):
            direct.append(cls._parse_requirement(req, set(), set(), sources, indexes))

        # [project.optional-dependencies]
        for extra, deps in project.get("project", {}).get("optional-dependencies", {}).items():
            for req in deps:
                direct.append(cls._parse_requirement(req, set(), {extra}, sources, indexes))

        # [dependency-groups]
        for group, deps in project.get("dependency-groups", {}).items():
            for dep in deps:
                if not isinstance(dep, str):
                    logger.warning(f"Found a non-flat dependency-group: {dep}. This is not implemented yet.")
                    continue

                direct.append(cls._parse_requirement(dep, {group}, set(), sources, indexes))

        return direct

    @staticmethod
    def _parse_requirement(
        req_str: str,
        groups: Set[str],
        extras: Set[str],
        sources: Dict[str, Any],
        indexes: Dict[str, str],
    ) -> Dependency:
        """Parse a single requirement string into a Dependency object."""
        req = parse_requirement_string(req_str)
        name = req.name
        source = sources.get(name, {})

        return Dependency(
            name=name,
            groups=frozenset(groups),
            extras=frozenset(extras),
            marker=str(req.marker) if req.marker else None,
            index=indexes.get(source.get("index")) if "index" in source else None,
            required_extras=frozenset(req.extras or []),
        )

    @staticmethod
    def _build_dependency_graph(
        lock: Dict[str, Any], deps: List[Dependency]
    ) -> Tuple[Dict[DepKeyT, List[DepKeyT]], Dict[str, Set[str]]]:
        """Parse the resolved dependency graph from uv.lock and collect indirect markers."""
        graph: Dict[DepKeyT, List[DepKeyT]] = {}
        indirect_markers_map: Dict[str, Set[str]] = {}

        for package in lock.get("package", []):
            name = canonicalize_name(package["name"])
            key: DepKeyT = (name, frozenset(), frozenset())
            source = package.get("source", {})
            is_root = source.get("editable") == "." or source.get("virtual") == "."
            edges: List[DepKeyT] = []
            for entry in package.get("dependencies", []):
                child = canonicalize_name(entry["name"])
                if entry.get("marker"):
                    if is_root and _EXTRA_ONLY_MARKER.fullmatch(entry["marker"]):
                        continue
                    indirect_markers_map.setdefault(child, set()).add(entry["marker"])
                else:
                    edges.append((child, frozenset(), frozenset()))

            # Multiple lock entries can cover disjoint environments. Only shared edges are guaranteed.
            if key in graph:
                edges = [edge for edge in edges if edge in graph[key]]
            graph[key] = edges

        for dep in deps:
            base_key: DepKeyT = (dep.key[0], frozenset(), frozenset())
            if base_key in graph:
                graph[dep.key] = graph[base_key]

        return graph, indirect_markers_map

    @staticmethod
    def _set_indirect_markers(deps: List[Dependency], indirect_markers_map: Dict[str, Set[str]]) -> None:
        """Set indirect markers on direct dependencies."""
        for dep in deps:
            if canonicalize_name(dep.name) not in indirect_markers_map:
                continue

            dep.indirect_markers = frozenset(indirect_markers_map[canonicalize_name(dep.name)])

    @staticmethod
    def _set_pinned_version(lock: Dict[str, Any], deps: List[Dependency]) -> None:
        """Fills the pinned versions of the dependencies from `uv.lock`."""
        versions: Dict[str, Optional[str]] = {
            canonicalize_name(package["name"]): package.get("version") for package in lock["package"]
        }
        for dep in deps:
            dep.pinned_version = version = versions.get(dep.key[0])

            if not version:
                logger.warning(f"Unable to determine a pinned version of {dep.name}")
