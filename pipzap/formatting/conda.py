from io import StringIO
from typing import Dict, FrozenSet, Optional, Set, Tuple

from packaging.utils import canonicalize_name
from ruamel.yaml import YAML

from pipzap.core.dependencies import DepKeyT
from pipzap.formatting.base import DependenciesFormatter
from pipzap.utils.requirement_string import parse_requirement_string


class CondaFormatter(DependenciesFormatter):
    """Formats pruned dependencies back into a conda environment.yml by modifying the original structure."""

    def format(self) -> str:
        yaml = YAML()
        yaml.preserve_quotes = True

        with self.workspace.backup.open(encoding="utf-8") as f:
            data = yaml.load(f)

        keep_keys = {dep.key for dep in self.dependencies.direct}

        if "dependencies" in data:
            for i, dep in enumerate(data["dependencies"]):
                if isinstance(dep, dict) and "pip" in dep:
                    data["dependencies"][i]["pip"] = self._filter_pip_section(dep["pip"], keep_keys)
                    break

        stream = StringIO()
        yaml.dump(data, stream)
        return stream.getvalue()

    def _filter_pip_section(self, pip_deps: list, keep_keys: Set[DepKeyT]) -> list:
        """Filters pip dependencies to keep only those in keep_keys.

        Args:
            pip_deps: List of pip requirement strings from the original environment.yml.
            keep_keys: Set of (name, groups, extras) tuples to retain.

        Returns:
            Filtered list of pip requirement strings (deduplicated).
        """

        filtered = []
        positions: Dict[Tuple[str, FrozenSet[str], str, Optional[str]], int] = {}

        for req_str in pip_deps:
            # Skip non-string entries (like -r references) or flag-style entries
            if not isinstance(req_str, str) or req_str.startswith("-"):
                filtered.append(req_str)
                continue

            try:
                req = parse_requirement_string(req_str)
                name = canonicalize_name(req.name)
            except Exception:
                # Keep unparseable entries
                filtered.append(req_str)
                continue

            key: DepKeyT = (name, frozenset(), frozenset())

            if key not in keep_keys:
                continue

            identity = (name, frozenset(req.extras), str(req.marker), req.url)
            if identity in positions:
                index = positions[identity]
                previous = parse_requirement_string(filtered[index])
                previous.specifier &= req.specifier
                filtered[index] = str(previous)
            else:
                positions[identity] = len(filtered)
                filtered.append(req_str)

        return filtered
