import pytest
import tomlkit

from pipzap.cli import PipZapCLI
from pipzap.core import DependencyPruner, ProjectDependencies, SourceFormat
from pipzap.formatting.requirements import RequirementsTXTFormatter
from pipzap.formatting.uv import UVFormatter
from pipzap.parsing import DependenciesParser, Workspace
from pipzap.parsing.workspace import BackupPath


def parse(requirements, packages):
    project = {"project": {"dependencies": requirements}}
    direct = DependenciesParser._build_direct_dependencies(project, {})
    graph, markers = DependenciesParser._build_dependency_graph({"package": packages}, direct)
    DependenciesParser._set_indirect_markers(direct, markers)
    return ProjectDependencies(direct, graph, SourceFormat.UV, "3.10", uv_pyproject_source=project)


@pytest.mark.parametrize(
    "requirements",
    [
        ["parent; sys_platform == 'win32'", "child"],
        ["parent", "child[email]"],
        ["parent", "child", "child[email]"],
        ["parent", "child", "child; sys_platform == 'win32'"],
    ],
)
def test_protected_declarations_survive(requirements):
    project = parse(requirements, [{"name": "parent", "dependencies": [{"name": "child"}]}])
    assert DependencyPruner.prune(project).direct == project.direct


def test_conditional_intermediate_edge():
    project = parse(
        ["parent", "child"],
        [
            {"name": "parent", "dependencies": [{"name": "middle", "marker": "sys_platform == 'win32'"}]},
            {"name": "middle", "dependencies": [{"name": "child"}]},
        ],
    )
    assert DependencyPruner.prune(project).direct == project.direct


def test_optional_provider_cannot_remove_base_dependency():
    project = parse(["parent", "child"], [{"name": "parent", "dependencies": [{"name": "child"}]}])
    parent = project.direct[0]
    parent.groups = frozenset({"test"})
    project.graph[parent.key] = project.graph[("parent", frozenset(), frozenset())]
    assert DependencyPruner.prune(project).direct == project.direct


def test_keep_normalizes_and_accumulates():
    args = PipZapCLI().parser.parse_args(["pyproject.toml", "-k", "Some.Pkg", "foo", "--keep", "bar"])
    assert args.ignore == ["Some.Pkg", "foo", "bar"]
    project = parse(["parent", "some_pkg"], [{"name": "parent", "dependencies": [{"name": "some-pkg"}]}])
    assert len(DependencyPruner.prune(project).direct) == 1
    assert DependencyPruner.prune(project, args.ignore).direct == project.direct


def test_relock_restores_changed_pin_without_losing_other_removals(monkeypatch):
    project = parse(
        ["parent", "pin==1", "other"],
        [{"name": "parent", "dependencies": [{"name": "pin"}, {"name": "other"}]}],
    )
    project.source_format = SourceFormat.REQS
    with Workspace(None) as ws:
        path = ws.base / "pyproject.toml"
        lock = ws.base / "uv.lock"
        path.write_text(tomlkit.dumps(project.uv_pyproject_source))
        lock.write_text(
            'package = [{name="parent"}, {name="pin",version="1",dependencies=[{name="leaf"}]}, '
            '{name="other",version="1"}, {name="leaf"}]'
        )
        before = path.read_bytes(), lock.read_bytes()
        attempts = []

        def resolve(cmd, marker):
            deps = tomlkit.loads(path.read_text())["project"]["dependencies"]
            attempts.append(list(deps))
            if "pin==1" in deps:
                lock.write_bytes(before[1])
            else:
                lock.write_text(
                    'package = [{name="parent"}, {name="pin",version="2"}, {name="other",version="2"}]'
                )

        monkeypatch.setattr(ws, "run", resolve)
        result = DependencyPruner.prune(project, workspace=ws)
        assert attempts == [["parent"], ["parent", "pin==1"]]
        assert result.direct == project.direct[:2]
        assert (path.read_bytes(), lock.read_bytes()) == before


def test_distinct_declarations_keep_order():
    requirements = [
        "Some_Pkg<2; python_version < '3.10'",
        "some-pkg>=2; python_version >= '3.10'",
        "other[feature]",
        "other[another]",
    ]
    project = parse(requirements + requirements, [])
    with Workspace(None) as workspace:
        result = UVFormatter(workspace, project).format()
    assert tomlkit.loads(result)["project"]["dependencies"] == requirements


def test_flat_export_preserves_requested_features(monkeypatch):
    project = parse(["some_pkg", "some_pkg[email]; sys_platform == 'win32'"], [])
    with Workspace(None) as ws:
        monkeypatch.setattr(ws, "run", lambda *_: "some-pkg==1\n")
        result = RequirementsTXTFormatter(ws, project).format()
    assert result.splitlines()[-2:] == ["some-pkg==1", 'some-pkg[email]==1; sys_platform == "win32"']


def test_keep_before_path_and_noop_in_place(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_OFFLINE", "1")
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname="demo"\nversion="1"\nrequires-python=">=3.8"\ndependencies=[]\n')
    before = path.stat().st_mtime_ns
    cli = PipZapCLI()
    args = cli.parser.parse_args(["-o", str(path), "--override", "--keep", "example", str(path)])
    cli.run(do_raise=True, args=args)
    assert args.file == path
    assert args.ignore == ["example"]
    assert path.stat().st_mtime_ns == before


def test_isolated_workspace_never_restores_over_user_files(tmp_path):
    target = tmp_path / "source"
    target.write_text("original")
    target.chmod(0o400)
    source = tmp_path / "pyproject.toml"
    source.symlink_to(target)
    lock = tmp_path / "uv.lock"
    lock.write_text("lock")
    sibling = tmp_path / "requirements.txt"
    sibling.write_text("original")
    backups = [BackupPath(lock.name, False), BackupPath(sibling.name, True)]
    with Workspace(source, extra_backup=backups) as ws:
        assert lock.read_text() == "lock"
        ws.path.write_text("modified")
        sibling.write_text("concurrent edit")
    assert source.is_symlink()
    assert target.stat().st_mode & 0o777 == 0o400
    assert target.read_text() == "original"
    assert sibling.read_text() == "concurrent edit"


def test_discovery_does_not_overwrite_existing_file(tmp_path, monkeypatch, cli_args):
    existing = tmp_path / "requirements-discovered.txt"
    existing.write_text("user data")
    monkeypatch.setattr("pipzap.cli.discover_dependencies", lambda _: {"foo"})
    paths = []

    def fail(self, workspace):
        paths.append(workspace.source_path)
        raise ValueError("conversion failed")

    monkeypatch.setattr("pipzap.cli.ProjectConverter.convert_to_uv", fail)
    with pytest.raises(ValueError, match="conversion failed"):
        PipZapCLI().run(do_raise=True, args=cli_args(file=tmp_path, discover=True))
    assert existing.read_text() == "user data"
    assert not paths[0].exists()


@pytest.mark.parametrize("transitive", [False, True])
def test_preserve_all_checks_base_even_when_child_is_in_other_scopes(monkeypatch, transitive):
    monkeypatch.setenv("UV_OFFLINE", "1")
    with Workspace(None) as ws:
        path = ws.base / "pyproject.toml"
        for name in ("parent", "child"):
            directory = ws.base / name
            directory.mkdir()
            (directory / "pyproject.toml").write_text(
                '[build-system]\nrequires=["setuptools"]\nbuild-backend="setuptools.build_meta"\n'
                f'[project]\nname="{name}"\nversion="1"\nrequires-python=">=3.8"\n'
            )
        if transitive:
            with (ws.base / "parent" / "pyproject.toml").open("a") as f:
                f.write('dependencies=["child"]\n[tool.uv.sources]\nchild={path="../child"}\n')
        path.write_text(
            '[project]\nname="root"\nversion="1"\nrequires-python=">=3.8"\n'
            'dependencies=["parent","child"]\n[project.optional-dependencies]\napi=["child"]\n'
            '[dependency-groups]\ntest=["child"]\n[tool.uv.sources]\n'
            'parent={path="parent"}\nchild={path="child"}\n'
        )
        ws.run(["uv", "lock"], "initial lock")
        lock = ws.base / "uv.lock"
        before = path.read_bytes(), lock.read_bytes()
        project = tomlkit.loads(path.read_text())
        direct = DependenciesParser._build_direct_dependencies(project, {})
        # Simulate a candidate edge that disappears on re-resolution.
        graph = {direct[0].key: [direct[1].key]}
        parsed = ProjectDependencies(direct, graph, SourceFormat.UV, "3.8", uv_pyproject_source=project)
        assert DependencyPruner.prune(parsed).direct == [direct[0], direct[3]]
        result = DependencyPruner.prune(parsed, preserve_all=True, workspace=ws)
        assert result.direct == ([direct[0], direct[3]] if transitive else direct)
        assert (path.read_bytes(), lock.read_bytes()) == before
