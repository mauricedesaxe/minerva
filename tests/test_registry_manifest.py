"""The Official MCP Registry manifest matches this release and omits OCI-forbidden package fields.

The shared 2025-12-11 Package JSON Schema allows version, registryBaseUrl and fileSha256 for npm or
PyPI entries, so offline schema checks accept them, while the live registry's ValidateOCI handler
rejects all three with HTTP 400 and requires the version tag inside identifier alone.
"""

import copy
import json
import tomllib
from pathlib import Path
from typing import ClassVar, Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from minerva.environment import BackupSettings, OAuthSettings, Settings

ROOT = Path(__file__).parents[1]
SERVER_JSON = ROOT / "server.json"
PYPROJECT_TOML = ROOT / "pyproject.toml"
SCHEMA_URL = "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"


class _StrictModel(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)


class _Repository(_StrictModel):
    url: str
    source: Literal["github"]
    id: str


class _StreamableHttpTransport(_StrictModel):
    type: Literal["streamable-http"]
    url: str


class _InputVariable(_StrictModel):
    description: str
    default: str | None = None
    is_required: bool = Field(default=False, alias="isRequired")


class _NamedArgument(_StrictModel):
    type: Literal["named"]
    name: str
    value: str
    description: str
    is_required: bool = Field(default=False, alias="isRequired")
    variables: dict[str, _InputVariable] | None = None


class _EnvironmentVariable(_StrictModel):
    name: str
    description: str
    is_required: bool = Field(default=False, alias="isRequired")
    is_secret: bool = Field(default=False, alias="isSecret")
    placeholder: str | None = None


class _OciPackage(_StrictModel):
    registry_type: Literal["oci"] = Field(alias="registryType")
    identifier: str
    runtime_hint: Literal["docker"] = Field(alias="runtimeHint")
    transport: _StreamableHttpTransport
    runtime_arguments: list[_NamedArgument] = Field(alias="runtimeArguments")
    environment_variables: list[_EnvironmentVariable] = Field(alias="environmentVariables")


class _ServerManifest(_StrictModel):
    schema_url: Literal[
        "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"
    ] = Field(alias="$schema")
    name: Literal["io.github.mauricedesaxe/minerva"]
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1)
    website_url: str = Field(alias="websiteUrl")
    repository: _Repository
    packages: list[_OciPackage] = Field(min_length=1)


def test_server_manifest_matches_package_version_and_oci_tag() -> None:
    manifest = _ServerManifest.model_validate_json(SERVER_JSON.read_text())
    project_version = str(tomllib.loads(PYPROJECT_TOML.read_text())["project"]["version"])
    assert manifest.schema_url == SCHEMA_URL
    assert manifest.version == project_version

    [package] = manifest.packages
    assert package.identifier == f"ghcr.io/mauricedesaxe/minerva:{project_version}"


def test_server_manifest_environment_variables_validate_through_settings(tmp_path: Path) -> None:
    [package] = _ServerManifest.model_validate_json(SERVER_JSON.read_text()).packages
    known_aliases = (
        set(_field_aliases(Settings))
        | set(_field_aliases(BackupSettings))
        | set(_field_aliases(OAuthSettings))
    )
    declared_names = [variable.name for variable in package.environment_variables]
    assert len(declared_names) == len(set(declared_names))
    assert set(declared_names) <= known_aliases

    sample_values = {
        "MINERVA_DATA_DIR": str(tmp_path),
        "MINERVA_PUBLIC_URL": "https://minerva.example.com",
        "MINERVA_OAUTH_PASSWORD": "test-password-12chars",
        "MINERVA_NAMESPACE": "teahouse",
        "GEMINI_API_KEY": "gemini-test-key",
        "TURBOPUFFER_API_KEY": "tpuf-test-key",
        "TURBOPUFFER_REGION": "gcp-us-central1",
        "S3_BUCKET": "minerva-backups",
        "S3_ENDPOINT": "https://s3.example.com",
        "S3_REGION": "auto",
        "S3_ACCESS_KEY_ID": "access-key",
        "S3_SECRET_ACCESS_KEY": "secret-key",
    }
    assert set(declared_names) <= set(sample_values)
    assert Settings.model_validate(sample_values).namespace == "teahouse"
    assert BackupSettings.model_validate(sample_values).bucket == "minerva-backups"
    assert OAuthSettings.model_validate(sample_values).password_signin_enabled is True


def _field_aliases(model: type[BaseModel]) -> list[str]:
    return [field.alias for field in model.model_fields.values() if field.alias is not None]


@pytest.mark.parametrize(
    ("forbidden_field", "forbidden_value"),
    [
        ("version", "0.7.5"),
        ("registryBaseUrl", "https://ghcr.io"),
        ("fileSha256", "a" * 64),
    ],
)
def test_oci_package_manifest_rejects_fields_refused_by_official_registry(
    forbidden_field: str, forbidden_value: str
) -> None:
    raw = json.loads(SERVER_JSON.read_text())
    candidate = copy.deepcopy(raw)
    candidate["packages"][0].pop("version", None)
    candidate["packages"][0][forbidden_field] = forbidden_value

    with pytest.raises(ValidationError) as raised:
        _ = _ServerManifest.model_validate(candidate)
    locations = {error["loc"] for error in raised.value.errors()}
    assert ("packages", 0, forbidden_field) in locations
