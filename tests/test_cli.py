from pathlib import Path

import pytest

from pipzap.cli import PipZapCLI


def test_cli_version_flag(dummy_pyproject, cli_args):
    """Tests CLI exits cleanly with version flag."""
    args = cli_args(file=dummy_pyproject, version=True)
    PipZapCLI().run(args=args)


def test_cli_output_exists_error(dummy_pyproject, tmp_path, cli_args):
    """Tests CLI raises error when output file exists without override."""
    out_file = tmp_path / "out.txt"
    out_file.write_text("existing content")

    args = cli_args(file=dummy_pyproject, output=out_file, override=False)
    cli = PipZapCLI()

    with pytest.raises(ValueError, match="already exists"):
        cli.run(do_raise=True, args=args)


@pytest.mark.parametrize("ignore, expected", [([], 1), (["-i", "urllib3"], 0)])
def test_cli_dry_run_exit_codes(tmp_path, monkeypatch, ignore, expected):
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[project]\nname="sample"\nversion="1"\nrequires-python=">=3.10"\n'
        '[project.optional-dependencies]\napi=["requests==2.32.3", "urllib3"]\n'
    )
    project.chmod(0o600)
    lock = tmp_path / "uv.lock"
    lock.write_text("existing lock")
    output = tmp_path / "output.toml"
    output.write_text("existing output")
    files = [project, lock, output]
    before = [(p.read_bytes(), p.stat().st_ino, p.stat().st_mode, p.stat().st_mtime_ns) for p in files]
    cli = PipZapCLI()
    args = cli.parser.parse_args(["--dry-run", "--no-isolation", "-o", str(output), *ignore])
    assert cli.run(do_raise=True, args=args) == expected
    assert [
        (p.read_bytes(), p.stat().st_ino, p.stat().st_mode, p.stat().st_mtime_ns) for p in files
    ] == before


def test_cli_ignore_merges_flag_and_pyproject_config(tmp_path, cli_args):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "x"\n\n[tool.pipzap]\nignore = ["torch"]\n')

    args = cli_args(file=pyproject, ignore=["numpy"])

    assert PipZapCLI._collect_ignored(args) == ["numpy", "torch"]


def test_cli_error_exit_code(tmp_path, cli_args):
    args = cli_args(file=tmp_path / "does-not-exist.toml")

    assert PipZapCLI().run(args=args) == 2


@pytest.mark.parametrize("last", ["sub/pyproject.toml", "existing.txt"])
def test_cli_ignore_does_not_swallow_the_file(cli_args, tmp_path, monkeypatch, last):
    """`--ignore pytest FILE` is parsed by argparse as two ignored names and no file."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "existing.txt").write_text("")
    args = cli_args(file=None, ignore=["pytest", last])

    PipZapCLI._rescue_file_from_ignore(args)

    assert args.file == Path(last)
    assert args.ignore == ["pytest"]


def test_cli_ignore_only_package_names_are_kept(cli_args):
    args = cli_args(file=None, ignore=["pytest", "coverage", "ruamel.yaml"])

    PipZapCLI._rescue_file_from_ignore(args)

    assert args.file is None
    assert args.ignore == ["pytest", "coverage", "ruamel.yaml"]


@pytest.mark.parametrize("configured", ['"torch"', "[1, 2]"])
def test_cli_ignore_config_must_be_a_list_of_strings(tmp_path, cli_args, configured):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(f'[project]\nname = "x"\n\n[tool.pipzap]\nignore = {configured}\n')

    with pytest.raises(ValueError, match="must be a list of strings"):
        PipZapCLI._collect_ignored(cli_args(file=pyproject))


def test_cli_ignore_is_repeatable_and_multi_value():
    args = PipZapCLI().parser.parse_args(["-i", "a", "b", "--ignore", "c", "--keep", "d"])

    assert args.ignore == ["a", "b", "c", "d"]
