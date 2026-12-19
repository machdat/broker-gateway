"""broker-gateway.

Die Service-Version steht nur in ``pyproject.toml`` (BRO-0168). Zur
Laufzeit kommt sie aus den Paket-Metadaten; fehlen die (Quellbaum ohne
Installation), wird ``pyproject.toml`` neben ``src/`` gelesen.
"""

from importlib.metadata import PackageNotFoundError, version as _dist_version
from pathlib import Path

_DIST_NAME = "broker-gateway"
_PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _read_version() -> str:
    try:
        return _dist_version(_DIST_NAME)
    except PackageNotFoundError:
        import tomllib

        with _PYPROJECT.open("rb") as fh:
            return tomllib.load(fh)["project"]["version"]


__version__ = _read_version()
