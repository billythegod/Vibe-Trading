"""Provider-specific spelling and interval contracts at the public routing boundary."""

from unittest.mock import patch

import pandas as pd
import pytest

from src.market_data import fetch_market_data, normalize_crypto_symbol


@pytest.mark.parametrize("quote", ["USDC", "BUSD", "USDT"])
def test_crypto_alias_batch_keeps_requested_keys_only(quote):
    seen = []

    class Loader:
        name = "okx"

        def fetch(self, codes, *args, **kwargs):
            seen.extend(codes)
            return {
                c.replace("/", "-").upper(): pd.DataFrame({"close": [100.]}, index=pd.to_datetime(["2026-11-27"]))
                for c in codes
            }

    codes = [f"BTC/{quote}", f"BTC{quote}", f"btc-{quote.lower()}"]
    data = fetch_market_data(
        codes=codes, start_date="2026-11-27", end_date="2026-11-27",
        source="okx", loader_resolver=lambda _: Loader, include_provenance=True,
    )
    assert seen == [f"BTC-{quote}"]
    assert set(data["_provenance"]) == set(codes)
    assert not data.get("_unresolved")
    assert {key for key in data if not key.startswith("_")} == set(codes)


def test_crypto_alias_boundaries():
    for symbol in ["123USDC", "XAUUSD", "AB.US", "BTC-USDT-PERP", "local:BTC/USDC", "USDC"]:
        assert normalize_crypto_symbol(symbol) == symbol
    assert normalize_crypto_symbol("1000pepe/usdc") == "1000PEPE-USDC"


def test_ccxt_never_invents_daily_bars_for_an_unknown_interval():
    from backtest.loaders.ccxt_loader import DataLoader

    with patch.object(DataLoader, "_get_exchange", side_effect=AssertionError("unexpected network")) as get_exchange:
        with pytest.raises(ValueError, match="interval"):
            DataLoader().fetch(["BTC-USDC"], "2026-11-27", "2026-11-27", interval="7m")
        get_exchange.assert_not_called()


@pytest.mark.parametrize("source,code,interval,reason", [
    ("sina", "600519.SH", "1D", "unsupported_market"),
    ("pykrx", "005930.KS", "1H", "interval_mismatch"),
    ("akshare", "600519.SH", "5m", "interval_mismatch"),
    ("baostock", "600519.SH", "5m", "interval_mismatch"),
    ("tencent", "600519.SH", "1m", "interval_mismatch"),
])
def test_exact_incompatible_route_does_not_dispatch(tmp_path, source, code, interval, reason):
    from src.data_gateway.service import MarketDataGateway, Config

    gateway = MarketDataGateway(Config(tmp_path))
    try:
        with patch.object(gateway, "submit_source", side_effect=AssertionError("must skip")) as submit:
            data = gateway.bars(codes=[code], start_date="2026-11-27", end_date="2026-11-27",
                                source=source, exact_source=True, public_only=True, interval=interval)["data"]
            submit.assert_not_called()
        assert data["_diagnostics"][code][0]["reason"] == reason
        assert data["_unresolved"] == [code]
    finally:
        gateway.close()


@pytest.mark.parametrize("code", ["BTC/USDC", "BTCUSDC", "BTC-USDT", "BTC-BUSD"])
def test_explicit_dollar_loader_cannot_supply_a_different_quote(tmp_path, code):
    from src.data_gateway.history_router import candidates
    from src.data_gateway.service import MarketDataGateway, Config

    assert candidates(code, "1D", "yfinance") == []
    gateway = MarketDataGateway(Config(tmp_path))
    try:
        with patch.object(gateway, "submit_source") as submit:
            data = gateway.bars(codes=[code], start_date="2026-11-27", end_date="2026-11-27",
                                source="yfinance", exact_source=True, public_only=True)["data"]
            submit.assert_not_called()
        assert data["_diagnostics"][code] == [{"source": "yfinance", "reason": "quote_mismatch"}]
    finally:
        gateway.close()

    seen = []

    class DollarLoader:
        name = "yfinance"

        def fetch(self, codes, *args, **kwargs):
            seen.extend(codes)
            return {c: pd.DataFrame({"close": [100.]}, index=pd.to_datetime(["2026-11-27"])) for c in codes}

    payload = fetch_market_data(
        codes=[code, "BTC-USD"], start_date="2026-11-27", end_date="2026-11-27",
        source="okx", loader_resolver=lambda _: DollarLoader, include_provenance=True,
    )
    assert seen == ["BTC-USD"]
    assert payload["_unresolved"] == [code]
    assert set(payload["_provenance"]) == {"BTC-USD"}


@pytest.mark.parametrize("quote", ["USDT", "USDC"])
def test_market_tool_only_reads_public_spot_candles(monkeypatch, quote):
    import json
    from unittest.mock import Mock

    from backtest.loaders.ccxt_loader import DataLoader
    from src.config.accessor import get_env_config
    from src.tools.market_data_tool import MarketDataTool
    from src.tools.path_utils import FileRoots

    day = "2025-06-09"
    pair = f"BTC/{quote}"
    exchange = Mock(spec_set=["id", "fetch_ohlcv", "create_order", "cancel_order", "fetch_balance"])
    exchange.id = "binance"
    exchange.fetch_ohlcv.return_value = [[int(pd.Timestamp(day).timestamp() * 1000), 10, 12, 9, 11, 20]]
    monkeypatch.setattr(DataLoader, "_get_exchange", lambda self, kind: exchange)
    monkeypatch.setattr("backtest.loaders.base.loader_cache_enabled", lambda: False)
    with patch("src.trading.service.place_order") as submit:
        result = json.loads(MarketDataTool(roots=FileRoots.from_config(get_env_config().api)).execute(
            codes=[pair], start_date=day, end_date=day, source="ccxt",
            loader_resolver=lambda _: DataLoader, export_csv=False,
        ))
    submit.assert_not_called()
    assert [call[0] for call in exchange.method_calls] == ["fetch_ohlcv"]
    assert exchange.fetch_ohlcv.call_args.args == (pair, "1d")
    assert result[pair][0]["close"] == 11
    assert result["_provenance"][pair]["quote_currency"] == quote


def test_mismatched_quote_metadata_cannot_be_served_as_stablecoin():
    class WrongQuote:
        name = "okx"

        def fetch(self, codes, *args, **kwargs):
            bars = pd.DataFrame({"close": [100.]}, index=pd.to_datetime(["2025-06-09"]))
            bars.attrs["quote_currency"] = "USD"
            return {code: bars for code in codes}

    result = fetch_market_data(
        codes=["BTC/USDC", "BTC-USD"], start_date="2025-06-09", end_date="2025-06-09",
        source="okx", loader_resolver=lambda _: WrongQuote, include_provenance=True,
        max_fallback_attempts=1,
    )
    assert result["_unresolved"] == ["BTC/USDC"]
    assert "BTC/USDC" not in result and set(result["_provenance"]) == {"BTC-USD"}
    assert result["_diagnostics"]["BTC/USDC"]["attempts"] == [{"source": "okx", "reason": "quote_mismatch"}]


@pytest.mark.parametrize("source", ["ccxt", "okx"])
@pytest.mark.parametrize("interval", ["1D", "1H"])
def test_cached_candles_recover_spot_quote_without_exchange_requests(source, interval):
    from backtest.loaders import ccxt_loader, okx

    module = ccxt_loader if source == "ccxt" else okx
    cached = pd.DataFrame({"close": [100.]}, index=pd.to_datetime(["2025-06-09"]))
    client = "_get_exchange" if source == "ccxt" else "_okx_session"
    owner = ccxt_loader.DataLoader if source == "ccxt" else okx
    with patch.object(module, "cached_loader_fetch", return_value=cached), patch.object(owner, client) as factory:
        bars = module.DataLoader().fetch(["BTC-USDT"], "2025-06-09", "2025-06-09", interval=interval)
    frame = bars["BTC-USDT"]
    if interval == "1H":
        assert frame.index[0] == pd.Timestamp("2025-06-09", tz="UTC")
        assert frame.attrs["timezone"] == "UTC"
        assert frame.attrs["timestamp_basis"] == "bar_open"
    else:
        assert frame.index.tz is None
    assert frame.attrs["quote_currency"] == "USDT"
    assert factory.return_value.method_calls == []


def test_history_keeps_baostock_minutes_but_skips_daily_loaders():
    from src.data_gateway.history_router import candidates

    assert candidates("600519.SH", "5m", "baostock") == ["baostock"]
    assert candidates("600519.SH", "5m", "akshare") == []
    assert candidates("600519.SH", "1W", "tencent") == ["tencent"]
