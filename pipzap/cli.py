import argparse
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Dict, List, Optional, Set, Type

from loguru import logger
from packaging.utils import canonicalize_name

from pipzap import __uv_version__ as uv_version
from pipzap import __version__ as zap_version
from pipzap.core import DependencyPruner, SourceFormat
from pipzap.discovery import discover_dependencies
from pipzap.formatting import CondaFormatter, PoetryFormatter, RequirementsTXTFormatter, UVFormatter
from pipzap.formatting.base import DependenciesFormatter
from pipzap.parsing import DependenciesParser, ProjectConverter, Workspace
from pipzap.parsing.workspace import BackupPath
from pipzap.utils.io import read_toml

KNOWN_FORMATTERS: Dict[SourceFormat, Type[DependenciesFormatter]] = {
    SourceFormat.POETRY: PoetryFormatter,
    SourceFormat.REQS: RequirementsTXTFormatter,
    SourceFormat.UV: UVFormatter,
    SourceFormat.CONDA: CondaFormatter,
}


class PipZapCLI:
    def __init__(self) -> None:
        self.parser = argparse.ArgumentParser(
            description="Dependency pruning and merging tool",
            epilog=zap_version,
        )
        self._setup_parser()

    def run(self, do_raise: bool = False, args: Optional[argparse.Namespace] = None) -> int:
        """Runs PipZap.

        Returns:
            Exit code: 0 - ok (with `--dry-run`: nothing to prune), 1 - `--dry-run` found redundant dependencies,
            2 - an error occurred.
        """
        args = args or self.parser.parse_args()

        try:
            with ExitStack() as stack:
                status = self._process(args, stack)
            return status
        except Exception as err:
            if args.verbose:
                logger.exception(err)
            else:
                logger.error(err)
            if do_raise:
                raise
            return 2

    def _process(self, args: argparse.Namespace, stack: ExitStack) -> int:
        if not args.verbose:
            logger.remove()
            logger.add(sys.stderr, format="<level>• {message}</level>", level="INFO")

        version_level = logger.debug if not args.version else logger.info
        version_level(f"Starting PipZap v{zap_version} (uv v{uv_version})")

        if args.version:
            return 0

        self._rescue_file_from_ignore(args)

        if not args.file and Path("pyproject.toml").is_file():
            args.file = Path("pyproject.toml")  # lets pre-commit hooks run without any arguments

        if not args.file:
            self.parser.error("The following argument is required: file")

        scan_path: Optional[Path] = None
        if args.discover:
            scan_path = args.file
            if scan_path and scan_path.is_dir():
                potential_files = [
                    scan_path / "requirements.txt",
                    scan_path / "pyproject.toml",
                ]
                existing_file = next((f for f in potential_files if f.exists()), None)
                args.file = existing_file
            else:
                scan_path = args.file.parent

        if args.format is not None:
            args.format = SourceFormat(args.format)

        if not args.dry_run and args.output and args.output.is_file() and not args.override:
            raise ValueError(
                f"Output file {args.output} already exists. Specify --override to allow overriding",
            )

        discovered_packages: Optional[Set[str]] = None
        if args.discover:
            if not scan_path:
                raise ValueError("Discovery mode requires a valid scan path")

            discovered_packages = {canonicalize_name(name) for name in discover_dependencies(scan_path)}

            if args.file is None:
                temp_reqs_path = Path(stack.enter_context(TemporaryDirectory())) / "requirements.txt"
                temp_reqs_path.write_text("\n".join(sorted(discovered_packages)))
                args.file = temp_reqs_path
                logger.info("No source file found, using discovered packages only")

        ignore = self._collect_ignored(args)
        logger.success(f"Starting processing {args.file}")

        to_backup = [
            BackupPath("uv.lock", keep=False),
            BackupPath("requirements.txt", keep=True),
            BackupPath("pyproject.toml", keep=True),
        ]

        with Workspace(
            args.file, args.no_isolation and not args.dry_run, extra_backup=to_backup
        ) as workspace:
            logger.debug(f"Source data:\n{workspace.path.read_text()}")

            source_format = ProjectConverter(args.python_version).convert_to_uv(workspace)
            parsed = DependenciesParser.parse(workspace, source_format)
            pruned = DependencyPruner.prune(
                parsed,
                ignore,
                preserve_all=args.preserve_all,
                workspace=workspace,
            )

            unused = []
            if discovered_packages:
                retained = discovered_packages.union(canonicalize_name(name) for name in ignore)
                unused = [dep for dep in pruned.direct if dep.key[0] not in retained]
                pruned.direct = [dep for dep in pruned.direct if dep.key[0] in retained]
                filtered_count = len(unused)

                if filtered_count > 0:
                    if args.verbose:
                        logger.warning(f"Excluded {filtered_count} packages not found in source code")
                    else:
                        logger.info(f"Excluded {filtered_count} unused packages")

            if args.dry_run:
                return self._report_dry_run(parsed.direct, pruned.direct, unused)

            result = KNOWN_FORMATTERS[args.format or source_format](workspace, pruned).format()

        if not args.output:
            logger.success("Result:")
            print("\n" + result)
            return 0

        if args.output.is_file() and args.output.read_bytes() == result.encode("utf-8"):
            logger.info(f"{args.output} is unchanged")
            return 0
        args.output.write_text(result, encoding="utf-8")
        logger.success(f"Results written to {args.output}")

        return 0

    @staticmethod
    def _report_dry_run(before: list, after: list, unused: Optional[list] = None) -> int:
        """Prints the dependencies that would be pruned. Returns 1 if there are any, 0 otherwise."""
        unused = unused or []
        kept = {dep.key for dep in after + unused}
        redundant = [dep for dep in before if dep.key not in kept]

        if not redundant and not unused:
            logger.success("No redundant dependencies")
            return 0

        for removed, reason in (
            (redundant, "redundant direct dependencies (already installed transitively)"),
            (unused, "unused direct dependencies (not found by discovery)"),
        ):
            if not removed:
                continue
            logger.error(f"{len(removed)} {reason}:")
            for dep in removed:
                scope = [f"extra: {e}" for e in sorted(dep.extras)] + [
                    f"group: {g}" for g in sorted(dep.groups)
                ]
                logger.error(f"  {dep.name}" + (f" [{', '.join(scope)}]" if scope else ""))

        return 1

    @staticmethod
    def _rescue_file_from_ignore(args: argparse.Namespace) -> None:
        """Gives the file back if `--ignore a b FILE` swallowed it (`nargs="+"` is greedy).

        Without it, the file would be silently replaced by the `./pyproject.toml` fallback.
        """
        if args.file or not args.ignore:
            return

        last = args.ignore[-1]
        if Path(last).is_file() or "/" in last or "\\" in last:  # not by suffix: `ruamel.yaml` is a package
            args.file = Path(args.ignore.pop())
            args.ignore = args.ignore or None

    @staticmethod
    def _collect_ignored(args: argparse.Namespace) -> List[str]:
        """Merges `--ignore` with `[tool.pipzap] ignore = [...]` from the pyproject.toml being processed."""
        ignore = list(args.ignore or [])

        if args.file and Path(args.file).name == "pyproject.toml" and Path(args.file).is_file():
            configured = read_toml(Path(args.file)).get("tool", {}).get("pipzap", {}).get("ignore", [])
            if not isinstance(configured, list) or not all(isinstance(name, str) for name in configured):
                raise ValueError("[tool.pipzap].ignore must be a list of strings")

            ignore.extend(configured)

        return ignore

    def _setup_parser(self):
        self.parser.add_argument("file", type=Path, nargs="?", help="Path to the dependency file")
        self.parser.add_argument("-v", "--verbose", action="store_true", help="Produce richer logs")
        self.parser.add_argument(
            "-o",
            "--output",
            type=Path,
            default=None,
            help="Output file (defaults to stdout)",
        )
        self.parser.add_argument("--override", action="store_true", help="Allow overriding existing files")
        self.parser.add_argument(
            "--no-isolation",
            action="store_true",
            help="Don't isolate the resolution environment",
        )
        self.parser.add_argument(
            "-f",
            "--format",
            type=str,
            choices=[f.name.lower() for f in KNOWN_FORMATTERS],
            help="Output format for dependency list (defaults to the same as input)",
        )
        self.parser.add_argument(
            "-p",
            "--python-version",
            type=str,
            default=None,
            help="Python version (required for requirements.txt)",
        )
        self.parser.add_argument(
            "-i",
            "-k",
            "--ignore",
            "--keep",
            dest="ignore",
            type=str,
            action="extend",
            nargs="+",
            metavar="PACKAGE_NAME",
            help="Never prune these packages (also read from [tool.pipzap] ignore = [...] in pyproject.toml). "
            "`--keep` is an alias",
        )
        self.parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Don't write anything: print the redundant dependencies and exit with code 1 if there are any "
            "(0 if none, 2 on errors). Meant for CI and pre-commit",
        )
        self.parser.add_argument(
            "-V",
            "--version",
            action="store_true",
            help="Show the version of pipzap",
        )
        self.parser.add_argument(
            "-d",
            "--discover",
            action="store_true",
            help="Discover dependencies by scanning Python source files with pipreqs",
        )
        self.parser.add_argument(
            "--preserve-all",
            action="store_true",
            help="Keep original declarations if pruning loses requirements in any installation scope",
        )
