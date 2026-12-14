"""Resource paths for the TATA two-wheeler journey, relative to the service package."""

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
JOURNEY = Path("TATA-TW-Journey")
APPLICATION_FOLDER = JOURNEY / "TW_Digital_Application_Form"
TERMS_FOLDER = JOURNEY / "TW-Terms&Conditions"
TOPUP_FOLDER = JOURNEY / "TW-Top-Up T&C"
KFS_FOLDER = JOURNEY / "TW-Key_Factor_Statement"
APPLICATION_FONTS = BASE_DIR / "config" / APPLICATION_FOLDER / "fonts"
KFS_PRODUCT = BASE_DIR / "config" / JOURNEY / "kfs_product.json"
