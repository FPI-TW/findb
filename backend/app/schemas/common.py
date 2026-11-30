"""Shared Pydantic schemas for the application.

應用程式共用的 Pydantic schema。
"""

from typing import Generic, Optional, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PaginationParams(BaseModel):
    """Pagination parameters.

    分頁參數。
    """

    page: int = Field(default=1, ge=1, description="Page number.\n\n頁碼。")
    page_size: int = Field(default=100, ge=1, le=1000, description="Rows per page.\n\n每頁筆數。")


class PaginationInfo(BaseModel):
    """Pagination metadata.

    分頁中繼資料。
    """

    page: int = Field(description="Current page number, starting at 1.\n\n目前頁碼，從 1 開始。")
    page_size: int = Field(description="Maximum rows per page.\n\n每頁最多筆數。")
    total_records: Optional[int] = Field(
        description="Rows matching the query on all pages.\n\n所有頁中符合查詢條件的總筆數。"
    )
    total_pages: Optional[int] = Field(
        description="Number of pages at this page_size.\n\n以此 page_size 計算的總頁數。"
    )
    next_cursor: Optional[str] = Field(
        default=None,
        description=(
            "Unused by page-number pagination; always null.\n\n頁碼分頁不使用此欄位；固定為 null。"
        ),
    )


class PaginatedResponse(BaseModel, Generic[T]):
    """Paginated response wrapper.

    分頁回應包裝格式。
    """

    success: bool = True
    data: list[T]
    pagination: PaginationInfo


class APIResponse(BaseModel, Generic[T]):
    """Standard API response wrapper.

    標準 API 回應包裝格式。
    """

    success: bool = True
    data: Optional[T] = None
    message: Optional[str] = None
    errors: Optional[list[str]] = None
