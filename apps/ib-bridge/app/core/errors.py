class TradingAPIError(Exception):
    def __init__(self, message: str, *, code: str = "trading_api_error") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class TradingValidationError(TradingAPIError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="validation_error")


class PreSendQuoteRejected(TradingValidationError):
    """Reserved for the synchronous quote check before a single placeOrder call."""


class PreSendAccountObservationRejected(TradingValidationError):
    """Only raised before the first broker call of a submission."""


class TradingConnectionError(TradingAPIError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="connection_error")
