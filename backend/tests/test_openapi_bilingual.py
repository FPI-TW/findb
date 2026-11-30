"""Every summary and description in the OpenAPI document is bilingual.

The rule (see ``app/openapi_text.py`` and AGENTS.md): English first, then
Traditional Chinese. A description has at least two paragraphs; its first
paragraph has no Chinese and a later paragraph does. A summary is one line,
``English / 繁中``. Text a route or schema does not have is not required here;
``test_serve_openapi.py`` requires it for Serve.
"""

import re
from collections.abc import Iterator
from typing import Any

import pytest

from app.main import app
from app.openapi_text import SUMMARY_SEPARATOR

CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿]")


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    return app.openapi()


def _texts(node: Any, path: str = "") -> Iterator[tuple[str, str, str]]:
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}/{key}"
            # ``properties`` maps field names to schemas, so a field may itself
            # be called ``description`` or ``summary``.
            if key in {"description", "summary"} and isinstance(value, str):
                if not path.endswith("/properties"):
                    yield key, here, value
            yield from _texts(value, here)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _texts(value, f"{path}/{index}")


def is_bilingual_description(text: str) -> bool:
    paragraphs = [part for part in text.split("\n\n") if part.strip()]
    return (
        len(paragraphs) >= 2
        and not CJK.search(paragraphs[0])
        and any(CJK.search(part) for part in paragraphs[1:])
    )


def is_bilingual_summary(text: str) -> bool:
    if "\n" in text or SUMMARY_SEPARATOR not in text:
        return False
    english, chinese = text.rsplit(SUMMARY_SEPARATOR, 1)
    return bool(english.strip()) and not CJK.search(english) and bool(CJK.search(chinese))


def test_bilingual_checks_accept_the_rule_and_reject_one_language() -> None:
    assert is_bilingual_description("Latest close.\n\n最新收盤價。")
    assert not is_bilingual_description("Latest close.")
    assert not is_bilingual_description("最新收盤價。\n\nLatest close.")
    assert not is_bilingual_description("Latest close. 最新收盤價。")
    assert is_bilingual_summary("Search instruments / 搜尋標的")
    assert not is_bilingual_summary("Search instruments")
    assert not is_bilingual_summary("搜尋標的 / Search instruments")


def test_every_openapi_text_is_english_then_traditional_chinese(spec) -> None:
    failures = [
        path
        for kind, path, text in _texts(spec)
        if not (is_bilingual_summary(text) if kind == "summary" else is_bilingual_description(text))
    ]
    assert failures == []


def test_every_operation_summary_is_bilingual(spec) -> None:
    # FastAPI fills a missing summary from the function name, in English only,
    # so each route sets its own.
    missing = [
        f"{method.upper()} {path}"
        for path, item in spec["paths"].items()
        for method, operation in item.items()
        if not is_bilingual_summary(operation.get("summary", ""))
    ]
    assert missing == []
