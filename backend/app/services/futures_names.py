"""Display names of the TAIFEX futures products FinDB stores, keyed by product code.

TAIFEX quotes carry no product name. The futures normalizer names a product's
instrument from this table and, like every instrument name, only fills a name
that is still empty.
"""

from __future__ import annotations

FUTURES_PRODUCT_NAMES: dict[str, str] = {
    "TX": "臺股期貨",
    "MTX": "小型臺指期貨",
    "TMF": "微型臺指期貨",
    "TE": "電子期貨",
    "TF": "金融期貨",
}


def futures_product_name(product_code: str) -> str | None:
    """The listed display name, or ``None`` when the product is not named here."""
    return FUTURES_PRODUCT_NAMES.get(product_code.strip().upper())
