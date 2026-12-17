"""Look up the latest firmware for a panel and its modules in the Radionix firmware catalog."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .const import PANEL_FAMILY, PANEL_MODELS, PanelModel
from .panel import NetworkModule

if TYPE_CHECKING:
    from aiohttp import ClientSession

CATALOG_URL = "https://raw.githubusercontent.com/jayvarads/firmware-updates/main/catalog.json"

_PANEL_CATALOG_KEYS: dict[PanelModel | PANEL_FAMILY, str] = {
    PANEL_MODELS[0x20]: "Solution_2000_3000",
    PANEL_MODELS[0x21]: "Solution_2000_3000",
    PANEL_MODELS[0x26]: "Solution_2100_3100",
    PANEL_MODELS[0x27]: "Solution_2100_3100",
    PANEL_MODELS[0x28]: "Solution_4000",
    PANEL_MODELS[0x29]: "Solution_4100",
    PANEL_FAMILY.B_SERIES: "B_Series",
    PANEL_FAMILY.G_SERIES: "G_Series",
}

# B428-M has hardware major version 3, B426-M has hardware major version 2.
_NETWORK_MODULE_CATALOG_KEYS: dict[int, str] = {
    2: "Module_B426_M",
    3: "Module_B428_M",
}


class FirmwareCatalogError(Exception):
    """The firmware catalog could not be fetched or parsed."""


@dataclass(frozen=True)
class FirmwareRelease:
    version: str
    filename: str
    download_url: str
    sha256: str | None
    release_notes_url: str | None


class FirmwareCatalog:
    """A fetched copy of the firmware catalog."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    @classmethod
    async def fetch(cls, session: ClientSession, url: str = CATALOG_URL) -> FirmwareCatalog:
        """Fetch the firmware catalog."""
        from aiohttp import ClientError, ClientTimeout

        try:
            async with session.get(url, timeout=ClientTimeout(total=30)) as response:
                response.raise_for_status()
                data = await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as err:
            raise FirmwareCatalogError(f"Failed to fetch firmware catalog: {err}") from err
        if not isinstance(data, dict):
            raise FirmwareCatalogError("Firmware catalog is not a JSON object")
        return cls(data)

    @staticmethod
    def supports_panel(model: PanelModel) -> bool:
        """Return whether the catalog can carry firmware for this panel model."""
        return _panel_catalog_key(model) is not None

    @staticmethod
    def supports_network_module(module: NetworkModule) -> bool:
        """Return whether the catalog can carry firmware for this network module."""
        return _network_module_catalog_key(module) is not None

    def panel_release(self, model: PanelModel) -> FirmwareRelease | None:
        """Return the latest firmware for a panel model, if the catalog has it."""
        return self._lookup(_panel_catalog_key(model))

    def network_module_release(self, module: NetworkModule) -> FirmwareRelease | None:
        """Return the latest firmware for a network module, if the catalog has it."""
        return self._lookup(_network_module_catalog_key(module))

    def _lookup(self, key: str | None) -> FirmwareRelease | None:
        if not key or (entry := self._data.get(key)) is None:
            return None
        if not isinstance(entry, dict):
            raise FirmwareCatalogError(f"Malformed firmware catalog entry {key}")

        def _req(field: str) -> str:
            val = entry.get(field)
            if not isinstance(val, str) or not val:
                raise FirmwareCatalogError(f"Malformed firmware catalog entry {key}")
            return val

        def _opt(field: str) -> str | None:
            val = entry.get(field)
            if val is not None and not isinstance(val, str):
                raise FirmwareCatalogError(f"Malformed firmware catalog entry {key}")
            return val or None

        return FirmwareRelease(
            version=_normalize_version(_req("latest_version")),
            filename=_req("filename"),
            download_url=_req("download_url"),
            sha256=_opt("sha256"),
            release_notes_url=_opt("release_notes_url"),
        )


def _panel_catalog_key(model: PanelModel) -> str | None:
    return _PANEL_CATALOG_KEYS.get(model) or _PANEL_CATALOG_KEYS.get(model.family)


def _network_module_catalog_key(module: NetworkModule) -> str | None:
    if (parts := _parse_version(module.hardware_version)) is None:
        return None
    return _NETWORK_MODULE_CATALOG_KEYS.get(parts[0])


def _parse_version(version: str) -> tuple[int, ...] | None:
    parts = version.removeprefix("v").split(".")
    if parts and all(p.isascii() and p.isdigit() for p in parts):
        return tuple(int(p) for p in parts)
    return None


def _normalize_version(version: str) -> str:
    """Normalize zero-padded numeric version segments (e.g. 'v1.00.000' -> 'v1.0.0')."""
    if (parts := _parse_version(version)) is not None:
        return "v" + ".".join(map(str, parts))
    return version
