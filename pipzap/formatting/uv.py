from copy import deepcopy
from typing import Any, List, Optional, Set

import tomlkit
from packaging.utils import canonicalize_name

from pipzap.core.dependencies import DepKeyT
from pipzap.formatting.base import DependenciesFormatter
from pipzap.utils.requirement_string import parse_requirement_string


class UVFormatter(DependenciesFormatter):
    """Formats pruned dependencies back into a uv-style pyproject.toml by modifying the original structure."""

    def format(self) -> str:
        """Converts pruned dependencies back into a uv-style pyproject.toml string.

        Modifies the original pyproject.toml to retain only the pruned direct dependencies.

        Returns:
            A string representation of the updated pyproject.toml.
        """
        pyproject = self.dependencies.uv_pyproject_source
        assert pyproject, "[internal assertion] Source project must be provided"

        pyproject = deepcopy(pyproject)
        project = pyproject.get("project", {})

        keep_keys = {dep.key for dep in self.dependencies.direct}

        # [project.dependencies]
        project_deps = project.get("dependencies")
        if project_deps:
            project["dependencies"] = self._filter_section(project_deps, keep_keys)

        # [project.optional-dependencies]
        optional_deps = project.get("optional-dependencies", [])
        for extra in optional_deps:
            optional_deps[extra] = self._filter_section(optional_deps[extra], keep_keys, extra=extra)

        # [dependency-groups]
        groups_deps = pyproject.get("dependency-groups", [])
        for group in groups_deps:
            groups_deps[group] = self._filter_section(groups_deps[group], keep_keys, group)

        pyproject.get("tool", {}).pop("poetry", None)
        return tomlkit.dumps(pyproject)

    def _filter_section(
        self,
        section: List[Any],
        keep_keys: Set[DepKeyT],
        group: Optional[str] = None,
        extra: Optional[str] = None,
    ) -> List[str]:
        """Filters a section of dependencies to keep only those in keep_keys.

        Args:
            section: List of requirement strings from the original pyproject.toml.
            keep_keys: Set of (name, groups, extras) tuples to retain.
            group: The group context, if applicable.
            extra: The extra context, if applicable.

        Returns:
            Filtered list of requirement strings (deduplicated).
        """
        filtered: List[Any] = []
        seen: Set[str] = set()
        group_set = frozenset([group]) if group else frozenset()
        extra_set = frozenset([extra]) if extra else frozenset()

        for req_str in section:
            if not isinstance(req_str, str):
                filtered.append(req_str)
                continue

            name = canonicalize_name(parse_requirement_string(req_str).name)
            key = (name, group_set, extra_set)

            if req_str in seen:
                continue

            if key in keep_keys:
                seen.add(req_str)
                filtered.append(req_str)

        if filtered == section:
            return section
        result = tomlkit.array().multiline(True)
        result.extend(filtered)
        return result
