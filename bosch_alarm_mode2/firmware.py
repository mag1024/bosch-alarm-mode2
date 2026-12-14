"""Look up the latest firmware for a panel and its modules in the Radionix firmware catalog."""

from dataclasses import dataclass
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import PanelModel
from .panel import NetworkModule

CATALOG_URL = "https://raw.githubusercontent.com/jayvarads/firmware-updates/main/catalog.json"

# Catalog keys for a panel model in the firmware catalog.
PANEL_CATALOG_KEYS: dict[str, str] = {
    "Solution 2000": "Solution_2000_3000",
    "Solution 3000": "Solution_2000_3000",
    "Solution 2100": "Solution_2100_3100",
    "Solution 3100": "Solution_2100_3100",
    "Solution 4000": "Solution_4000",
    "Solution 4100": "Solution_4100",
    "B3512 (US1B)": "B_Series",
    "B4512 (US1B)": "B_Series",
    "B5512 (US1B)": "B_Series",
    "B6512 (US1B)": "B_Series",
    "B8512G (US1A)": "G_Series",
    "B9512G (US1A)": "G_Series",
}

# B428-M has hardware major version 3, B426-M has hardware major version 2.
NETWORK_MODULE_CATALOG_KEYS: dict[int, str] = {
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

    def panel_release(self, model: PanelModel) -> FirmwareRelease | None:
        """Return the latest firmware for a panel model, if the catalog has it."""
        return self._lookup((PANEL_CATALOG_KEYS.get(model.name, ""),))

    def network_module_release(self, module: NetworkModule) -> FirmwareRelease | None:
        """Return the latest firmware for a network module, if the catalog has it."""
        return self._lookup((NETWORK_MODULE_CATALOG_KEYS.get(_major_version(module.hardware_version), ""),))

    def _lookup(self, keys: tuple[str, ...]) -> FirmwareRelease | None:
        for key in keys:
            if (entry := self._data.get(key)) is None:
                continue
            try:
                return FirmwareRelease(
                    version=entry["latest_version"],
                    filename=entry["filename"],
                    download_url=entry["download_url"],
                    sha256=entry.get("sha256") or None,
                    release_notes_url=entry.get("release_notes_url") or None,
                )
            except (KeyError, TypeError, AttributeError) as err:
                raise FirmwareCatalogError(f"Malformed firmware catalog entry {key}") from err
        return None


def panel_in_catalog(model: PanelModel) -> bool:
    """Return whether the catalog can carry firmware for this panel model."""
    return model.name in PANEL_CATALOG_KEYS


def network_module_in_catalog(module: NetworkModule) -> bool:
    """Return whether the catalog can carry firmware for this network module."""
    return _major_version(module.hardware_version) in NETWORK_MODULE_CATALOG_KEYS


def _major_version(version: str) -> int:
    return int(version.removeprefix("v").split(".")[0])


async def fetch_catalog(session: ClientSession, url: str = CATALOG_URL) -> FirmwareCatalog:
    """Fetch the firmware catalog."""
    try:
        async with session.get(url, timeout=ClientTimeout(total=30)) as response:
            response.raise_for_status()
            data = await response.json(content_type=None)
    except (ClientError, TimeoutError, ValueError) as err:
        raise FirmwareCatalogError(f"Failed to fetch firmware catalog: {err}") from err
    if not isinstance(data, dict):
        raise FirmwareCatalogError("Firmware catalog is not a JSON object")
    return FirmwareCatalog(data)
