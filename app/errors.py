class GatewayError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, headers=None):
        self.code = code
        self.message = message
        self.status = status
        self.headers = headers or {}
        super().__init__(message)


class LanzouError(GatewayError):
    def __init__(self, message: str):
        super().__init__("ServiceUnavailable", message, 503)
