"""Die Service-Version steht nur in pyproject.toml (BRO-0168).

``broker_gateway.__version__``, ``GET /v1/health`` und der Image-Tag des
gateway-Service in ``compose.yaml`` müssen ihr folgen. Weicht eine Stelle
ab, wird dieser Test rot.
"""

from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import broker_gateway
from broker_gateway.main import app

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pyproject_version() -> str:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def test_package_version_matches_pyproject() -> None:
    assert broker_gateway.__version__ == _pyproject_version()


def test_init_has_no_version_literal() -> None:
    source = (REPO_ROOT / "src" / "broker_gateway" / "__init__.py").read_text(encoding="utf-8")
    assert '__version__ = "' not in source
    assert "__version__ = '" not in source


def test_health_reports_pyproject_version() -> None:
    response = TestClient(app).get("/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": _pyproject_version()}


def test_compose_gateway_image_tag_matches_pyproject() -> None:
    compose = yaml.safe_load((REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
    image = compose["services"]["gateway"]["image"]

    assert image == f"broker-gateway:{_pyproject_version()}"


def test_read_version_falls_back_to_pyproject_without_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _missing(_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(_name)

    monkeypatch.setattr(broker_gateway, "_dist_version", _missing)

    assert broker_gateway._read_version() == _pyproject_version()


def test_read_version_prefers_package_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker_gateway, "_dist_version", lambda _name: "9.9.9")

    assert broker_gateway._read_version() == "9.9.9"
