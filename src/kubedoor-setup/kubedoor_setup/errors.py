"""Public errors never include upstream response bodies or credentials."""


class SetupError(Exception):
    def __init__(self, message, status=400, code='setup_error', details=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        # 给用户看的处理办法（几行文字）：安装页在失败项下展开显示，不进接口的报错文字；没有就是空列表
        self.details = list(details or [])
