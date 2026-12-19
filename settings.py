from services.health import health_log
import os


class ConfigurationError(ValueError):
    """A setting name and fixed explanation safe for startup logs."""


def positive(name, default, minimum=1, maximum=2**31 - 1):
    """Read a bounded integer setting and report invalid configuration by name."""
    try:
        value = int(os.getenv(name, default))
        if not minimum <= value <= maximum:
            raise ValueError
        return value
    except ValueError:
        health_log(os.getenv("PDF_SERVICE_RELEASE", "3.0"), ["CONFIG_INVALID"], [name])
        raise ConfigurationError(f"{name} must be an integer between {minimum} and {maximum}.") from None


MAX_REQUEST_BYTES = positive("MAX_REQUEST_BYTES", 1048576)
MAX_PDF_BYTES = positive("MAX_PDF_BYTES", 1048576)
MAX_DATA_KEYS = positive("MAX_DATA_KEYS", 500)
MAX_KFS_ROWS = positive("MAX_KFS_ROWS", 360)
TIMEOUT = positive("GENERATION_TIMEOUT_SECONDS", 30)

VERSION = "3.0"
