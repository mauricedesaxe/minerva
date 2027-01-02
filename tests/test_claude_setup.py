"""Tests for Claude Code marketplace/plugins, skills/minerva/SKILL.md, serve --init, and MCPB."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import tomllib
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from returns.result import Failure, Success

from minerva import cli
from minerva.cli import VERBS
from minerva.cli_arguments import parser
from minerva.environment import Settings, default_data_dir, read_settings
from minerva.library import Library
from minerva.serving.server import create_server
from tools.build_mcpb import FIXED_ZIP_TIME, SERVER_ENTRYPOINT, build_mcpb

ROOT = Path(__file__).resolve().parents[1]

# Minimal syntactically valid argv per registered CLI verb (without --init).
_SAMPLE_ARGV: dict[str, list[str]] = {
    "put": ["put", "--request-key", "rk1"],
    "get": ["get", "note", "idea:one"],
    "delete": ["delete", "note", "idea:one", "--request-key", "rk1"],
    "list": ["list", "note"],
    "search": ["search", "mint tea", "--mode", "local"],
    "index": ["index"],
    "backup": ["backup", "status"],
    "backup run": ["backup", "run"],
    "export": ["export", "--to-d1-sql", "out.sql"],
    "import": ["import", "--from-sql", "in.sql"],
    "serve": ["serve", "--stdio"],
    "access add": ["access", "add", "ada"],
    "access list": ["access", "list"],
    "access remove": ["access", "remove", "ada"],
    "note move": ["note", "move", "note", "idea:one", "--from", "shared", "--to", "garden"],
    "ingest status": ["ingest", "status"],
    "ingest process": ["ingest", "process", "--route", "a"],
}


def test_bounded_only_serve_init_may_default_or_create_data_dir(
    tmp_path: Path, *, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bounded check over every registered CLI verb in VERBS:
    only `minerva serve --init` may default an unset MINERVA_DATA_DIR or create a missing
    data directory; every other verb and `serve` without `--init` must refuse without creating it.
    """
    assert set(_SAMPLE_ARGV) == set(VERBS), "Every verb in VERBS must be covered by the bound"

    # 1. No verb other than `serve` even accepts `--init`.
    for verb_name, argv in _SAMPLE_ARGV.items():
        if verb_name == "serve":
            continue
        with pytest.raises(SystemExit) as exited:
            _ = parser().parse_args([*argv, "--init"])
        assert exited.value.code == 2
        _ = capsys.readouterr()

    # 2. With MINERVA_DATA_DIR unset, every verb in VERBS (including `serve` without `--init`)
    # refuses with exit code 1 and creates nothing under HOME or XDG_DATA_HOME.
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("MINERVA_DATA_DIR", raising=False)
    monkeypatch.delenv("LAZAR_LIBRARY_DATA_DIR", raising=False)

    for verb_name, argv in _SAMPLE_ARGV.items():
        code = cli.main(argv)
        captured = capsys.readouterr()
        assert code == 1, f"{verb_name} unexpectedly succeeded with unset MINERVA_DATA_DIR"
        assert "MINERVA_DATA_DIR" in captured.err, f"{verb_name} stderr: {captured.err}"
        assert list(isolated_home.iterdir()) == [], f"{verb_name} created files in HOME"

    # 3. With MINERVA_DATA_DIR pointing to a missing directory, `serve` without `--init` and
    # read/write verbs refuse without creating that directory.
    missing_dir = tmp_path / "does-not-exist"
    monkeypatch.setenv("MINERVA_DATA_DIR", str(missing_dir))
    for argv in (
        ["serve", "--stdio"],
        ["list", "note"],
        ["get", "note", "idea:one"],
        ["search", "mint", "--mode", "local"],
        ["access", "add", "ada"],
    ):
        code = cli.main(argv)
        _ = capsys.readouterr()
        assert code == 1, f"{argv} unexpectedly succeeded with missing data dir"
        assert not missing_dir.exists(), f"{argv} created missing data dir"


def test_default_data_dir_matches_platform_conventions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    assert default_data_dir(platform="darwin") == tmp_path / "Library/Application Support/minerva"
    assert default_data_dir(platform="linux") == tmp_path / ".local/share/minerva"

    xdg = tmp_path / "custom-xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    assert default_data_dir(platform="linux") == xdg / "minerva"


def test_read_settings_default_data_dir_opt_in_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MINERVA_DATA_DIR", raising=False)
    monkeypatch.delenv("LAZAR_LIBRARY_DATA_DIR", raising=False)

    strict = read_settings()
    assert isinstance(strict, Failure)
    assert "MINERVA_DATA_DIR" in strict.failure()

    defaulted = read_settings(allow_default_data_dir=True)
    assert isinstance(defaulted, Success)
    assert defaulted.unwrap().data_dir == default_data_dir()


def test_serve_init_creates_missing_dir_with_0700_and_initializes_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "nested" / "minerva-store"
    monkeypatch.setenv("MINERVA_DATA_DIR", str(target))
    monkeypatch.delenv("LAZAR_LIBRARY_DATA_DIR", raising=False)

    started: list[dict[str, object]] = []

    class _FakeServer:
        def run(self, **kwargs: object) -> None:
            started.append(dict(kwargs))

    def _fake_create_server(*_args: object, **_kwargs: object) -> _FakeServer:
        return _FakeServer()

    monkeypatch.setattr("minerva.serving.server.create_server", _fake_create_server)

    old_umask = os.umask(0o000)
    try:
        code = cli.main(["serve", "--stdio", "--init"])
    finally:
        _ = os.umask(old_umask)

    assert code == 0
    assert target.is_dir()
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert (target / "library.sqlite3").is_file()
    assert started == [{"transport": "stdio", "show_banner": False, "log_level": "warning"}]


def test_serve_init_uses_os_default_when_env_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("MINERVA_DATA_DIR", raising=False)
    monkeypatch.delenv("LAZAR_LIBRARY_DATA_DIR", raising=False)

    started: list[bool] = []
    monkeypatch.setattr(
        "minerva.serving.server.create_server",
        lambda *_a, **_k: SimpleNamespace(run=lambda **_kw: started.append(True)),
    )

    assert cli.main(["serve", "--stdio", "--init"]) == 0
    expected = default_data_dir()
    assert expected.is_dir()
    assert stat.S_IMODE(expected.stat().st_mode) == 0o700
    assert (expected / "library.sqlite3").is_file()
    assert started == [True]


def test_serve_init_refuses_file_at_data_dir(
    tmp_path: Path, *, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = tmp_path / "not-a-dir"
    _ = blocker.write_text("file", encoding="utf-8")
    monkeypatch.setenv("MINERVA_DATA_DIR", str(blocker))
    monkeypatch.delenv("LAZAR_LIBRARY_DATA_DIR", raising=False)

    assert cli.main(["serve", "--stdio", "--init"]) == 1
    assert "not a directory" in capsys.readouterr().err
    assert blocker.read_text(encoding="utf-8") == "file"


def test_skill_and_claude_marketplace_manifests_stay_in_sync() -> None:
    project_version = str(
        tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    )
    skill_text = (ROOT / "skills/minerva/SKILL.md").read_text(encoding="utf-8")
    assert skill_text.startswith("---\n")
    frontmatter = yaml.safe_load(skill_text.split("---\n", 2)[1])
    assert frontmatter["name"] == "minerva"
    assert isinstance(frontmatter["description"], str) and frontmatter["description"].strip()

    # No root .claude-plugin/plugin.json so OpenClaw Agent Plugins v1 is never shadowed.
    assert not (ROOT / ".claude-plugin/plugin.json").exists()

    marketplace = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
    assert marketplace["name"] == "minerva"
    assert marketplace["metadata"]["version"] == project_version
    sources = {entry["name"]: entry["source"] for entry in marketplace["plugins"]}
    assert sources == {"minerva": "./plugins/minerva", "minerva-local": "./plugins/minerva-local"}

    canonical_icon = (ROOT / "minerva/serving/icon.png").read_bytes()
    for plugin_name in ("minerva", "minerva-local"):
        plugin_dir = ROOT / "plugins" / plugin_name
        manifest = json.loads(
            (plugin_dir / ".claude-plugin/plugin.json").read_text(encoding="utf-8")
        )
        assert manifest["name"] == plugin_name
        assert manifest["version"] == project_version
        assert manifest["license"] == "LicenseRef-MITNC-1.0"
        assert (plugin_dir / "icon.png").read_bytes() == canonical_icon
        assert (plugin_dir / "skills/minerva/SKILL.md").read_text(encoding="utf-8") == skill_text
        assert (plugin_dir / "README.md").is_file()

    remote_manifest = json.loads(
        (ROOT / "plugins/minerva/.claude-plugin/plugin.json").read_text(encoding="utf-8")
    )
    assert "server_url" in remote_manifest["userConfig"]
    remote_mcp = remote_manifest["mcpServers"]["minerva"]
    assert remote_mcp["type"] == "http"
    assert "${user_config.server_url}" in remote_mcp["url"]

    local_manifest = json.loads(
        (ROOT / "plugins/minerva-local/.claude-plugin/plugin.json").read_text(encoding="utf-8")
    )
    local_mcp = local_manifest["mcpServers"]["minerva"]
    assert local_mcp["command"] == "uvx"
    args = local_mcp["args"]
    assert "--stdio" in args
    assert "--init" in args
    expected_ref = f"@v{project_version}"
    assert any(isinstance(arg, str) and arg.endswith(expected_ref) for arg in args), (
        f"uvx git ref must match {expected_ref}; got {args}"
    )
    assert local_mcp["env"]["MINERVA_DATA_DIR"] == "${CLAUDE_PLUGIN_DATA}/library"


def test_build_mcpb_is_deterministic_valid_v04_and_matches_registered_tools(
    tmp_path: Path,
) -> None:
    """Determinism and schema check: repeated builds produce byte-identical archives with fixed
    ZIP metadata, optional data_dir without macOS ~/Library collision, and all registered tools."""
    first = build_mcpb(tmp_path / "first.mcpb")
    second = build_mcpb(tmp_path / "second.mcpb")
    assert first.sha256 == second.sha256
    assert (tmp_path / "first.mcpb").read_bytes() == (tmp_path / "second.mcpb").read_bytes()

    server = create_server(Library(), Settings.model_validate({"MINERVA_DATA_DIR": str(tmp_path)}))
    registered_tools = {tool.name for tool in asyncio.run(server.list_tools())}

    with zipfile.ZipFile(first.output) as zf:
        infos = zf.infolist()
        names = [info.filename for info in infos]
        assert names == sorted(names)
        assert all(info.date_time == FIXED_ZIP_TIME for info in infos)
        assert all("__pycache__" not in name and not name.endswith(".pyc") for name in names)
        assert "manifest.json" in names
        assert "icon.png" in names
        assert "server.py" in names
        assert zf.read("icon.png") == (ROOT / "minerva/serving/icon.png").read_bytes()

        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["manifest_version"] == "0.4"
        assert manifest["server"]["type"] == "uv"
        assert manifest["server"]["entry_point"] == "server.py"
        assert manifest["icon"] == "icon.png"
        assert manifest["license"] == "LicenseRef-MITNC-1.0"
        data_dir_cfg = manifest["user_config"]["data_dir"]
        assert data_dir_cfg["required"] is False
        assert "default" not in data_dir_cfg
        assert manifest["user_config"]["gemini_api_key"]["sensitive"] is True
        assert manifest["user_config"]["turbopuffer_api_key"]["sensitive"] is True

        manifest_tools = {entry["name"] for entry in manifest["tools"]}
        assert manifest_tools == registered_tools


def test_mcpb_entrypoint_cleans_empty_and_unexpanded_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    entry = tmp_path / "server.py"
    _ = entry.write_text(SERVER_ENTRYPOINT, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("mcpb_server_entry", entry)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    clean = getattr(module, "_clean_user_config_env", None)
    assert callable(clean)

    monkeypatch.setenv("MINERVA_DATA_DIR", "${user_config.data_dir}")
    monkeypatch.setenv("GEMINI_API_KEY", "   ")
    monkeypatch.setenv("TURBOPUFFER_REGION", "gcp-us-central1")
    clean()
    assert "MINERVA_DATA_DIR" not in os.environ
    assert "GEMINI_API_KEY" not in os.environ
    assert os.environ["TURBOPUFFER_REGION"] == "gcp-us-central1"
