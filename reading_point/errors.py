"""领域错误类型。HTTP 层据 ``status`` 映射状态码。"""


class RPError(Exception):
    code = "rp_error"
    status = 400

    def __init__(self, message: str = "", *, details=None):
        super().__init__(message or self.code)
        self.message = message or self.code
        self.details = details or {}


class NotFound(RPError):
    code = "not_found"
    status = 404


class BorrowNotFound(NotFound):
    code = "borrow_not_found"


class ManuscriptNotFound(NotFound):
    code = "manuscript_not_found"


class PageNotFound(NotFound):
    code = "page_not_found"


class EditionNotFound(NotFound):
    code = "edition_not_found"


class SubmissionNotFound(NotFound):
    code = "submission_not_found"


class AnnotationNotFound(NotFound):
    code = "annotation_not_found"


class ManuscriptWithdrawn(RPError):
    """手稿已撤回：管理人承诺不再允许新借阅原稿。"""

    code = "manuscript_withdrawn"
    status = 409


class PageNotPublic(RPError):
    """目标页当前不对公众开放（已撤回或不在现行公开版次中）。

    对公开查询统一按 404 处理，避免存在性侧信道；内部保全通道另走
    ``preservation_*`` 查询。
    """

    code = "page_not_public"
    status = 404


class InvalidPayload(RPError):
    code = "invalid_payload"
    status = 422


class Conflict(RPError):
    code = "conflict"
    status = 409
