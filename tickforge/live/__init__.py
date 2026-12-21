"""Live Crypto WebSocket market-data feeds, tick recorder, and Shadow/Paper Trading engine."""

from tickforge.live.feeds import (
    CryptoFeedConfig,
    LiveTickEvent,
    default_symbol_precision,
    iter_crypto_ws_ticks,
)
from tickforge.live.paper_trader import (
    PaperSessionConfig,
    PaperSessionResult,
    StreamingPaperBroker,
    run_paper_trading_session,
)
from tickforge.live.recorder import RecordingSummary, record_live_stream

__all__ = [
    "CryptoFeedConfig",
    "LiveTickEvent",
    "PaperSessionConfig",
    "PaperSessionResult",
    "RecordingSummary",
    "StreamingPaperBroker",
    "default_symbol_precision",
    "iter_crypto_ws_ticks",
    "record_live_stream",
    "run_paper_trading_session",
]
