class WebFailure(Exception):
    def __init__(self, code, *, retry=False):
        super().__init__(code)
        self.code, self.retry = code, retry
