"""The new product names and the one-release compatibility names."""

import importlib
import pkgutil
from pathlib import Path

import lazar_library


def test_old_and_new_imports_share_every_module() -> None:
    names = [name for _, name, _ in pkgutil.walk_packages(lazar_library.__path__, "lazar_library.")]
    assert names
    for old in names:
        if old.endswith(".env"):
            continue
        new = old.replace("lazar_library.", "minerva.", 1)
        module = importlib.import_module(new)
        assert importlib.import_module(old) is module, old
        assert module.__spec__ is not None
        assert module.__spec__.name == new, old


def test_commands_and_environment_names_are_available(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    from minerva.environment import Settings

    assert (
        Settings.model_validate({"MINERVA_DATA_DIR": str(tmp_path / "new")}).data_dir
        == tmp_path / "new"
    )
    assert (
        Settings.model_validate({"LAZAR_LIBRARY_DATA_DIR": str(tmp_path / "old")}).data_dir
        == tmp_path / "old"
    )
    for command in ("minerva", "lazar-library"):
        result = subprocess.run(  # noqa: S603  # Fixed project executable.
            [os.path.join(os.path.dirname(sys.executable), command), "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "minerva" in result.stdout.lower()


def test_git_credentials_accept_both_names() -> None:
    import os
    import subprocess
    from pathlib import Path

    helper = Path(__file__).parents[1] / "docker" / "git-credential.sh"
    for key in ("MINERVA_GIT_TOKEN", "LAZAR_LIBRARY_GIT_TOKEN"):
        environment = {"PATH": os.environ["PATH"], key: "test-token"}
        result = subprocess.run(  # noqa: S603  # Fixed project executable.
            [str(helper), "get"],
            input="protocol=https\nhost=github.com\n\n",
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "password=test-token" in result.stdout


def test_git_credentials_only_answer_for_the_configured_https_host() -> None:
    import os
    import subprocess
    from itertools import product
    from pathlib import Path

    helper = Path(__file__).parents[1] / "docker" / "git-credential.sh"
    for prefix, protocol, host in product(
        ("MINERVA", "LAZAR_LIBRARY"), ("https", "http"), ("git.example", "other.example")
    ):
        environment = {
            "PATH": os.environ["PATH"],
            f"{prefix}_GIT_TOKEN": "test-token",
            f"{prefix}_GIT_HOST": "git.example",
        }
        result = subprocess.run(  # noqa: S603  # Fixed project executable.
            [str(helper), "get"],
            input=f"protocol={protocol}\nhost={host}\n\n",
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        assert ("password=test-token" in result.stdout) == (
            protocol == "https" and host == "git.example"
        )


def test_old_and_new_commands_share_a_store(tmp_path: Path) -> None:
    import json
    import os
    import subprocess
    import sys

    folder = os.path.dirname(sys.executable)
    env = {**os.environ, "MINERVA_DATA_DIR": str(tmp_path)}
    note = {
        "collection": "note",
        "key": "idea:mint-tea",
        "title": "Mint tea",
        "text": "After dinner",
        "data": {"kind": "idea", "project": "teahouse", "status": "draft"},
    }
    subprocess.run(  # noqa: S603  # Fixed project executable.
        [os.path.join(folder, "lazar-library"), "put", "--request-key", "rename-test"],
        input=json.dumps(note),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    read = subprocess.run(  # noqa: S603  # Fixed project executable.
        [os.path.join(folder, "minerva"), "get", "note", "idea:mint-tea"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(read.stdout)["text"] == note["text"]


def test_release_workflow_publishes_both_image_names() -> None:
    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/image.yml").read_text()
    )
    assert workflow["env"]["IMAGE"] == "ghcr.io/mauricedesaxe/minerva"
    assert workflow["env"]["LEGACY_IMAGE"] == "ghcr.io/mauricedesaxe/lazar-library"
    build = workflow["jobs"]["publish"]["steps"][-1]["run"]
    assert '--tag "$IMAGE:${GITHUB_REF_NAME#v}"' in build
    assert '--tag "$LEGACY_IMAGE:${GITHUB_REF_NAME#v}"' in build
