"""Safe errors shared by research persistence and HTTP routes."""


class ResearchError(Exception):
    def __init__(self, code, message, status=409, *, retry_after=None):
        super().__init__(code)
        self.code = code
        self.message = message
        self.status = status
        self.retry_after = retry_after


def missing():
    return ResearchError("not_found", "内容不存在、已到期或当前账号无法访问。", 404)
