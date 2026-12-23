from dataclasses import replace
from typing import Dict, List, Optional, Set, Tuple

from loguru import logger
from packaging.utils import canonicalize_name

from pipzap.core.dependencies import Dependency, DepKeyT, ProjectDependencies
from pipzap.core.source_format import SourceFormat
from pipzap.formatting.uv import UVFormatter
from pipzap.parsing.workspace import Workspace
from pipzap.utils.io import read_toml


class DependencyPruner:
    """Prunes redundant (transitive) dependencies from parsed project dependencies tree."""

    @classmethod
    def prune(
        cls,
        resolved_deps: ProjectDependencies,
        keep: Optional[List[str]] = None,
        preserve_all: bool = False,
        workspace: Optional["Workspace"] = None,
    ) -> ProjectDependencies:
        """Identifies and removes the redundant/transitive dependencies.

        Args:
            resolved_deps: Parsed and resolved dependencies and the internal dependency tree to prune.
            keep: Package names to not prune.
            preserve_all: If True, retain the original declarations if any scope loses requirements.
            workspace: Workspace for re-locking (required if preserve_all is True).

        Returns:
            A copy of the original project dependencies with the redundant deps removed.
        """
        logger.debug(f"Direct deps: {', '.join(dep.name for dep in resolved_deps.direct)}")
        logger.debug(
            f"Pruning {len(resolved_deps.direct)} direct deps, "  #
            f"graph size: {len(resolved_deps.graph)}"
        )

        redundant = cls._find_redundant_deps(resolved_deps, keep or [])
        if workspace and redundant and (preserve_all or resolved_deps.source_format == SourceFormat.REQS):
            redundant = cls._verify_removals(resolved_deps, redundant, workspace, preserve_all)
        pruned = cls._filter_redundant(resolved_deps.direct, redundant)

        logger.info(f"Redundant: {', '.join(name for name, *_ in redundant or [('<empty>', '')])}")
        logger.info(
            f"Pruned {len(resolved_deps.direct) - len(pruned)} "  #
            f"redundant dependencies, kept {len(pruned)}"
        )

        return replace(resolved_deps, direct=pruned)

    @classmethod
    def _verify_removals(
        cls, original: ProjectDependencies, removals: Set[DepKeyT], workspace: Workspace, strict: bool
    ) -> Set[DepKeyT]:
        project = original.uv_pyproject_source
        if project is None:
            raise ValueError("Re-locking requires a parsed pyproject.toml")

        scopes: List[Tuple[str, ...]] = [("--no-default-groups",)]
        for extra in project["project"].get("optional-dependencies", {}):
            scopes.append(("--no-default-groups", "--extra", extra))
        for group in project.get("dependency-groups", {}):
            scopes.append(("--only-group", group))

        def export(scope: Tuple[str, ...]) -> Set[str]:
            output = workspace.run(
                ["uv", "export", "--frozen", "--no-hashes", "--no-header", "--no-emit-project", *scope],
                "preserve-all export",
            )
            return {
                line.strip()
                for line in output.splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            }

        project_path = workspace.base / "pyproject.toml"
        lock_path = workspace.base / "uv.lock"

        def versions(packages: list) -> Dict[str, Set[str]]:
            result: Dict[str, Set[str]] = {}
            for package in packages:
                result.setdefault(canonicalize_name(package["name"]), set()).add(package.get("version", ""))
            return result

        source, lock = project_path.read_bytes(), lock_path.read_bytes()
        packages = read_toml(lock_path).get("package", [])
        baseline = versions(packages)
        exports = {scope: export(scope) for scope in scopes} if strict else {}
        try:
            # Dropping a pin can upgrade an indirect dependency and change its entire dependency tree.
            for attempt in range(3):
                candidate = replace(original, direct=cls._filter_redundant(original.direct, removals))
                project_path.write_text(UVFormatter(workspace, candidate).format())
                lock_path.unlink()
                workspace.run(["uv", "lock"], "pruning verification")
                current = versions(read_toml(lock_path).get("package", []))
                if baseline.keys() <= current.keys() and all(
                    requirements <= export(scope) for scope, requirements in exports.items()
                ):
                    return removals

                changed = {key[0] for key in removals if current.get(key[0]) != baseline.get(key[0])}
                if not changed or attempt == 2:
                    break
                if attempt == 0 and not strict:
                    # First restore only constraints near the missing edges. Every retry must pass verification.
                    missing = baseline.keys() - current.keys()
                    nearby = set(missing)
                    for package in packages:
                        children = {canonicalize_name(d["name"]) for d in package.get("dependencies", [])}
                        if children & missing:
                            nearby.add(canonicalize_name(package["name"]))
                            nearby.update(children)
                    changed = (changed & nearby) or changed

                removals = {key for key in removals if key[0] not in changed}
                if not removals:
                    break
            logger.warning("Retaining original declarations to avoid losing dependencies")
            return set()
        finally:
            # Other formatters may export the original resolution after validation.
            project_path.write_bytes(source)
            lock_path.write_bytes(lock)

    @classmethod
    def _find_redundant_deps(cls, dependencies: ProjectDependencies, keep: List[str]) -> Set[DepKeyT]:
        """Identifies redundant direct dependencies, preserving those with direct or indirect markers.

        A dependency declared in an extra / dependency group is only redundant if the dependency that
        brings it in is installed whenever it is: i.e. it lives in the same extra / group, or (extras only,
        as groups can be synced without the base deps) in the base `[project.dependencies]`. A base dependency
        is never made redundant by an extra / group one, nor by one with an environment marker.
        A dependency requesting extras (`pkg[extra]`) is never made redundant, since the transitive edges
        don't tell whether they bring those extras in.
        """
        redundant = set()
        kept_names = {canonicalize_name(name) for name in keep}
        protected = {
            dep.key
            for dep in dependencies.direct
            if dep.marker or dep.indirect_markers or dep.required_extras or dep.key[0] in kept_names
        }

        for dep in dependencies.direct:
            if dep.key in protected:
                continue

            for other_dep in dependencies.direct:
                if other_dep.key[0] == dep.key[0] or not cls._installed_whenever(other_dep, dep):
                    continue

                # If other_dep can reach dep...
                if not cls._is_in_transitive(other_dep.key, dep.key, dependencies.graph):
                    continue

                # ...but if dep can also reach other_dep, it's a cycle; do not mark as redundant.
                if cls._is_in_transitive(dep.key, other_dep.key, dependencies.graph):
                    continue

                redundant.add(dep.key)
                break

        return redundant

    @staticmethod
    def _installed_whenever(other: Dependency, dep: Dependency) -> bool:
        """Checks that `other` is installed in every environment where `dep` is."""
        if other.marker is not None:
            return False  # e.g. `pytest-cov; sys_platform == 'win32'` says nothing about other platforms

        if dep.groups:
            # Groups can be synced on their own (`uv sync --only-group`), without the base dependencies.
            return other.groups == dep.groups

        if other.groups:
            return False

        if dep.extras:
            return not other.extras or other.extras == dep.extras  # extras are installed on top of the base

        return not other.extras  # a base dependency can only be covered by another base one

    @classmethod
    def _is_in_transitive(cls, root: DepKeyT, target: DepKeyT, graph: Dict[DepKeyT, List[DepKeyT]]) -> bool:
        """Checks if target (by package name) is in the transitive closure of root."""
        visited = set()
        stack = [root]

        while stack:
            current = stack.pop()
            if current[0] == target[0]:
                return True

            if current[0] in visited:
                continue

            visited.add(current[0])
            stack.extend(graph.get(current, graph.get((current[0], frozenset(), frozenset()), [])))

        return False

    @staticmethod
    def _filter_redundant(direct: List[Dependency], redundant: Set[DepKeyT]) -> List[Dependency]:
        """Removes the redundant dependencies from direct deps."""
        logger.debug(f"Filtering {len(direct)} deps against {len(redundant)} redundant")
        return [dep for dep in direct if dep.key not in redundant]
