class MaxxiError(Exception):
    pass


class ValidationError(MaxxiError):
    pass


class ProtocolError(MaxxiError):
    pass


class AuthenticationError(MaxxiError):
    pass


class SessionRejectedError(AuthenticationError):
    pass


class SessionStoreError(MaxxiError):
    pass


class TransportError(MaxxiError):
    pass


class BackendError(MaxxiError):
    def __init__(self, code: int) -> None:
        if type(code) is not int or code == 0:
            raise ValidationError("BackendError requires a nonzero integer code.")
        self.code = code
        super().__init__(f"Backend reported error code {code}.")

    def __repr__(self) -> str:
        return f"BackendError({self.code})"
