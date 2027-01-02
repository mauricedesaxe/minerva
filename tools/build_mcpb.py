#!/usr/bin/env python3
"""Build a deterministic MCPB v0.4 bundle (minerva.mcpb) for Claude Desktop."""

from __future__ import annotations

import argparse
import hashlib
import json
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXED_ZIP_TIME: tuple[int, int, int, int, int, int] = (2020, 1, 1, 0, 0, 0)
REGULAR_FILE_ATTR = 0o100644 << 16
EXCLUDED_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo"})
EXCLUDED_FILENAMES = frozenset({".DS_Store"})

SERVER_ENTRYPOINT = '''"""MCPB v0.4 entry point for Minerva."""

import os
import re

from minerva.cli import main

_UNEXPANDED = re.compile(r"^\\$\\{user_config\\.[^}]+\\}$")


def _clean_user_config_env() -> None:
    """Drop empty or unexpanded user_config placeholders so serve --init defaults apply."""
    for name in (
        "MINERVA_DATA_DIR",
        "MINERVA_NAMESPACE",
        "GEMINI_API_KEY",
        "TURBOPUFFER_API_KEY",
        "TURBOPUFFER_REGION",
    ):
        value = os.environ.get(name)
        if value is not None and (not value.strip() or _UNEXPANDED.match(value.strip())):
            del os.environ[name]


if __name__ == "__main__":
    _clean_user_config_env()
    raise SystemExit(main(["serve", "--stdio", "--init"]))
'''


@dataclass(frozen=True)
class BuildResult:
    output: Path
    sha256: str
    entry_count: int
    version: str


def read_project_version(repo_root: Path = ROOT) -> str:
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError("pyproject.toml is missing [project] table")
    version = project.get("version")
    if not isinstance(version, str):
        raise ValueError("pyproject.toml is missing string project.version")
    return version


def build_manifest(version: str) -> dict[str, object]:
    return {
        "manifest_version": "0.4",
        "name": "minerva",
        "display_name": "Minerva",
        "version": version,
        "description": (
            "Private, versioned SQLite notes and knowledge library with instant word search "
            "and optional semantic search."
        ),
        "long_description": (
            "Minerva stores versioned notes, sources, and records in a single local SQLite file "
            "on your computer. Local word search works immediately with no external accounts. "
            "Optionally configure Gemini and TurboPuffer keys to enable search by meaning."
        ),
        "author": {
            "name": "mauricedesaxe",
            "url": "https://github.com/mauricedesaxe",
        },
        "repository": {
            "type": "git",
            "url": "https://github.com/mauricedesaxe/minerva.git",
        },
        "homepage": "https://github.com/mauricedesaxe/minerva",
        "documentation": "https://github.com/mauricedesaxe/minerva/blob/main/docs/connect.md",
        "support": "https://github.com/mauricedesaxe/minerva/issues",
        "icon": "icon.png",
        "server": {
            "type": "uv",
            "entry_point": "server.py",
            "mcp_config": {
                "command": "uv",
                "args": [
                    "run",
                    "--directory",
                    "${__dirname}",
                    "--extra",
                    "serve",
                    "--locked",
                    "python",
                    "server.py",
                ],
                "env": {
                    "MINERVA_DATA_DIR": "${user_config.data_dir}",
                    "MINERVA_NAMESPACE": "${user_config.minerva_namespace}",
                    "GEMINI_API_KEY": "${user_config.gemini_api_key}",
                    "TURBOPUFFER_API_KEY": "${user_config.turbopuffer_api_key}",
                    "TURBOPUFFER_REGION": "${user_config.turbopuffer_region}",
                },
            },
        },
        "user_config": {
            "data_dir": {
                "type": "directory",
                "title": "Library folder (optional)",
                "description": (
                    "Optional folder where Minerva stores library.sqlite3. Leave blank to use the "
                    "OS default (~/Library/Application Support/minerva on macOS, "
                    "~/.local/share/minerva on Linux), created automatically with owner-only "
                    "permissions."
                ),
                "required": False,
            },
            "minerva_namespace": {
                "type": "string",
                "title": "TurboPuffer namespace (optional)",
                "description": "Optional namespace prefix when search by meaning is enabled.",
                "required": False,
            },
            "gemini_api_key": {
                "type": "string",
                "title": "Gemini API key (optional)",
                "description": (
                    "Optional Gemini API key for semantic embeddings. Local word search needs no key."
                ),
                "sensitive": True,
                "required": False,
            },
            "turbopuffer_api_key": {
                "type": "string",
                "title": "TurboPuffer API key (optional)",
                "description": "Optional TurboPuffer API key for search by meaning.",
                "sensitive": True,
                "required": False,
            },
            "turbopuffer_region": {
                "type": "string",
                "title": "TurboPuffer region (optional)",
                "description": "Optional TurboPuffer region, such as gcp-us-central1.",
                "required": False,
            },
        },
        "tools": [
            {"name": "save", "description": "Save a new version of a note or record."},
            {"name": "delete", "description": "Delete a record while keeping earlier versions."},
            {"name": "read", "description": "Read a record or an earlier version of it."},
            {"name": "list", "description": "Page through records in a collection."},
            {"name": "search", "description": "Search notes, sources, and Git files."},
            {"name": "versions", "description": "List saved version numbers of a record."},
            {"name": "index_status", "description": "Check search mode and pending index work."},
            {
                "name": "ingest_save",
                "description": "Save a normalized external source document and optionally queue enrichment.",
            },
            {
                "name": "ingest_pending",
                "description": "List pending source enrichment jobs.",
            },
            {
                "name": "ingest_claim",
                "description": "Claim a pending source enrichment job with a lease.",
            },
            {
                "name": "ingest_submit",
                "description": "Submit model-generated enrichment for a claimed source job.",
            },
            {
                "name": "ingest_status",
                "description": "Check ingestion job counts and daily enrichment spend.",
            },
        ],
        "compatibility": {
            "platforms": ["darwin", "linux"],
            "runtimes": {
                "python": ">=3.12,<3.13",
            },
        },
        "keywords": ["minerva", "notes", "memory", "sqlite", "mcp", "knowledge"],
        "license": "LicenseRef-MITNC-1.0",
    }


def _collect_tree(repo_root: Path, relative_dir: str) -> dict[str, bytes]:
    base = repo_root / relative_dir
    collected: dict[str, bytes] = {}
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(repo_root).parts
        if any(part in EXCLUDED_DIR_NAMES for part in rel_parts):
            continue
        if path.name in EXCLUDED_FILENAMES or path.suffix in EXCLUDED_SUFFIXES:
            continue
        collected[path.relative_to(repo_root).as_posix()] = path.read_bytes()
    return collected


def collect_entries(repo_root: Path = ROOT) -> tuple[str, dict[str, bytes]]:
    version = read_project_version(repo_root)
    manifest_bytes = (
        json.dumps(build_manifest(version), indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    entries: dict[str, bytes] = {
        "manifest.json": manifest_bytes,
        "icon.png": (repo_root / "minerva/serving/icon.png").read_bytes(),
        "server.py": SERVER_ENTRYPOINT.encode("utf-8"),
        "pyproject.toml": (repo_root / "pyproject.toml").read_bytes(),
        "uv.lock": (repo_root / "uv.lock").read_bytes(),
        "README.md": (repo_root / "README.md").read_bytes(),
        "LICENSE": (repo_root / "LICENSE").read_bytes(),
    }
    entries.update(_collect_tree(repo_root, "minerva"))
    entries.update(_collect_tree(repo_root, "lazar_library"))
    return version, entries


def build_mcpb(output: Path, *, repo_root: Path = ROOT) -> BuildResult:
    version, entries = collect_entries(repo_root)
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for arcname in sorted(entries):
            info = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = REGULAR_FILE_ATTR
            zf.writestr(info, entries[arcname], compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    return BuildResult(output=output, sha256=digest, entry_count=len(entries), version=version)


def main(argv: list[str] | None = None) -> int:
    argp = argparse.ArgumentParser(
        description="Build a deterministic MCPB v0.4 bundle (minerva.mcpb) for Claude Desktop."
    )
    _ = argp.add_argument(
        "--output",
        type=Path,
        default=ROOT / "dist/minerva.mcpb",
        help="Path to write the .mcpb archive (default: dist/minerva.mcpb).",
    )
    _ = argp.add_argument(
        "--sha256-out",
        type=Path,
        default=None,
        help="Optional path to write the '<sha256>  <filename>' checksum file.",
    )
    args = argp.parse_args(argv)
    output_path = Path(args.output)
    result = build_mcpb(output_path)
    line = f"{result.sha256}  {result.output.name}\n"
    if args.sha256_out is not None:
        sha_path = Path(args.sha256_out)
        sha_path.parent.mkdir(parents=True, exist_ok=True)
        _ = sha_path.write_text(line, encoding="utf-8")
    print(line, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
