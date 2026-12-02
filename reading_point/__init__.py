"""阅点（Reading Point）手稿借阅与离线批注证据服务。

只依赖 Python 标准库；存储使用 SQLite，数据文件即重启后的事实来源。
"""

from .service import LibraryService
from .errors import (
    RPError,
    NotFound,
    BorrowNotFound,
    ManuscriptNotFound,
    PageNotFound,
    EditionNotFound,
    ManuscriptWithdrawn,
    PageNotPublic,
    InvalidPayload,
    Conflict,
)

__version__ = "1.0.0"
__all__ = [
    "LibraryService",
    "RPError",
    "NotFound",
    "BorrowNotFound",
    "ManuscriptNotFound",
    "PageNotFound",
    "EditionNotFound",
    "ManuscriptWithdrawn",
    "PageNotPublic",
    "InvalidPayload",
    "Conflict",
]
