"""Bilingual text for the published OpenAPI document.

Every summary and description is written in English first, then Traditional
Chinese: a description puts the Chinese in its own paragraphs after the English
ones, and a one-line summary joins the two with `` / ``. FastAPI adds a few
texts of its own (the default ``200`` and ``422`` responses); this module gives
them the same form so the whole document follows one rule.

每個 summary 與 description 都先寫英文、再寫繁體中文：description 的中文
自成段落、放在英文段落之後；單行 summary 以 `` / `` 連接兩種語言。FastAPI
自動加入的文字（預設的 ``200``、``422`` 回應）由本模組改成同樣的格式。
"""

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI

SUMMARY_SEPARATOR = " / "

FASTAPI_DEFAULT_TEXT = {
    "Successful Response": "Successful Response\n\n成功回應。",
    "Validation Error": "Validation Error\n\n參數驗證失敗。",
}


def _translate_defaults(node: Any) -> None:
    if isinstance(node, dict):
        text = node.get("description")
        if isinstance(text, str) and text in FASTAPI_DEFAULT_TEXT:
            node["description"] = FASTAPI_DEFAULT_TEXT[text]
        for value in node.values():
            _translate_defaults(value)
    elif isinstance(node, list):
        for value in node:
            _translate_defaults(value)


def install_bilingual_openapi(app: FastAPI) -> None:
    """Make ``app.openapi()`` return FastAPI's defaults in the bilingual form."""
    build: Callable[[], dict[str, Any]] = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            _translate_defaults(build())
        assert app.openapi_schema is not None
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]
