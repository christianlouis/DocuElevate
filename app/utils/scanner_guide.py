"""Content of the scanner setup guide (``/setup/scanner``).

The vendor hints live here as data. Adding a vendor is one entry in
:data:`VENDORS`; its texts are the translation keys ``scanner_guide.vendor.<key>.where`` and
``scanner_guide.vendor.<key>.trap``. No screenshots of vendor interfaces are kept in the
repository: they are copyrighted and age quickly.
"""

from dataclasses import dataclass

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
