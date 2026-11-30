from pathlib import Path
import tomllib


def test_runtime_http_client_is_a_base_dependency():
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = pyproject["project"]["dependencies"]

    assert any(dependency.startswith("httpx") for dependency in dependencies)
