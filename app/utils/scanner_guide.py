"""Content of the scanner setup guide (``/setup/scanner``).

The vendor hints live here as data. Adding a vendor is one entry in
:data:`VENDORS`; its texts are the translation keys ``scanner_guide.vendor.<key>.where`` and
``scanner_guide.vendor.<key>.trap``. No screenshots of vendor interfaces are kept in the
repository: they are copyrighted and age quickly.
"""

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path

# The ways a document gets from the scanner to DocuElevate (translation keys ``scanner_guide.way.<key>``).
WAYS: tuple[str, ...] = ("email", "folder", "phone")


@dataclass(frozen=True)
class DeviceSetting:
    """One value to type into the scanner, shown as ``label: value``."""

    key: str  # translation key ``scanner_guide.setting.<key>``
    value: str  # a literal value, or a translation key when ``translate_value`` is true
    translate_value: bool = False


# Values for a scanner that sends e-mail, in the order of the usual scan profile.
EMAIL_SETTINGS: tuple[DeviceSetting, ...] = (
    DeviceSetting("file_type", "PDF"),
    DeviceSetting("pages", "scanner_guide.value.one_file", translate_value=True),
    DeviceSetting("resolution", "300 dpi"),
    DeviceSetting("color", "scanner_guide.value.grey", translate_value=True),
    DeviceSetting("duplex", "scanner_guide.value.on", translate_value=True),
    DeviceSetting("subject", "scanner_guide.value.empty", translate_value=True),
)


@dataclass(frozen=True)
class Vendor:
    """A device family with a short hint and the long how-to in ``docs/howto``."""

    key: str
    howto: str | None = None  # file name below docs/howto, if there is one


VENDORS: tuple[Vendor, ...] = (
    Vendor("hp", "HPPrinterSetup.md"),
    Vendor("brother"),
    Vendor("epson"),
    Vendor("canon"),
    Vendor("scansnap", "SnapScanSetup.md"),
    Vendor("other"),
)

# After this many seconds without a document the page lists the usual causes.
TEST_TIMEOUT_SECONDS = 180
POLL_INTERVAL_SECONDS = 5
MAX_ARRIVALS = 5


# The recommended scanners are data, not code: edit this file to change models, prices or links.
RECOMMENDATIONS_FILE = Path(__file__).resolve().parent.parent / "data" / "scanner_recommendations.json"

# Ways a recommended scanner reaches DocuElevate (translation keys ``scanner_guide.recommend.route.<key>``).
RECOMMENDATION_ROUTES: tuple[str, ...] = ("email", "cloud")

# Mails that reach the hosted service through Postmark may be at most this large.
POSTMARK_MAIL_LIMIT_MB = 10


@dataclass(frozen=True)
class ScannerRecommendation:
    """One recommended sheet-fed scanner and how it reaches DocuElevate without a PC."""

    key: str
    name: str
    pages_per_minute: int
    sheets: int
    price_from_eur: int
    route: str  # one of RECOMMENDATION_ROUTES
    cloud_services: tuple[str, ...]
    setup_once_with_pc: bool
    price_url: str  # a price comparison page, never with partner or tracking parameters


@dataclass(frozen=True)
class ScannerRecommendations:
    """The recommendation list with the month its prices were checked."""

    as_of: str  # YYYY-MM
    price_source: str
    models: tuple[ScannerRecommendation, ...]


@cache
def load_recommendations(path: Path = RECOMMENDATIONS_FILE) -> ScannerRecommendations:
    """Read the recommended scanners from *path* (cached; the file changes only with a release)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    models = []
    for entry in data["models"]:
        if entry["route"] not in RECOMMENDATION_ROUTES:
            raise ValueError(f"Unknown route {entry['route']!r} for scanner {entry['key']!r}")
        models.append(
            ScannerRecommendation(
                key=entry["key"],
                name=entry["name"],
                pages_per_minute=int(entry["pages_per_minute"]),
                sheets=int(entry["sheets"]),
                price_from_eur=int(entry["price_from_eur"]),
                route=entry["route"],
                cloud_services=tuple(entry.get("cloud_services", ())),
                setup_once_with_pc=bool(entry.get("setup_once_with_pc", False)),
                price_url=entry["price_url"],
            )
        )
    return ScannerRecommendations(as_of=data["as_of"], price_source=data["price_source"], models=tuple(models))
