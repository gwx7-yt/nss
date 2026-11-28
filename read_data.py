from datetime import date, datetime, timedelta
import hmac
import json
import os
import math
import threading
import time
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse



import httpx
import pandas as pd
import psycopg2
from psycopg2 import extras
from flask import Flask, jsonify, request
from flask_cors import CORS
import requests, certifi
from requests.exceptions import SSLError, RequestException

from authoritative_prices import AuthoritativePricePublisher



from nepse import Nepse

DEFAULT_ALLOWED_CORS_ORIGINS = [
    "https://arthyq.com",
    "https://www.arthyq.com",
]


def _get_allowed_cors_origins():
    raw = os.environ.get("ALLOWED_CORS_ORIGINS", "").strip()
    if not raw:
        return list(DEFAULT_ALLOWED_CORS_ORIGINS)
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def _allow_insecure_nepse_tls():
    return os.environ.get("NEPSE_INSECURE_TLS", "").strip().lower() in {"1", "true", "yes"}


def _nepse_tls_verify():
    if _allow_insecure_nepse_tls():
        return False
    custom_bundle = os.environ.get("NEPSE_CA_BUNDLE", "").strip()
    return custom_bundle or certifi.where()


app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": _get_allowed_cors_origins()}})

nepse = Nepse()
nepse.setTLSVerification(not _allow_insecure_nepse_tls())

# The service-role credential stays exclusively in this server process.  The
# publisher accepts no browser-provided prices and fails closed when unconfigured.
authoritative_price_publisher = AuthoritativePricePublisher(nepse)

NEPSE_BASE = os.environ.get("NEPSE_BASE", "https://www.nepalstock.com").rstrip("/")
NEPSE_DEFAULT_HEADERS = {
    "User-Agent": os.environ.get(
        "NEPSE_USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    ),
    "Referer": os.environ.get("NEPSE_REFERER", "https://www.nepalstock.com/"),
    "Accept": "application/json, text/plain, */*",
}
CACHE_TTL_SECONDS = 15 * 60
MARKET_CACHE_TTL_SECONDS = int(os.environ.get("MARKET_CACHE_TTL_SECONDS", "45"))
RATE_LIMIT_MAX_REQUESTS = 30
MARKET_RATE_LIMIT_MAX_REQUESTS = int(os.environ.get("MARKET_RATE_LIMIT_MAX_REQUESTS", "120"))
RATE_LIMIT_WINDOW_SECONDS = 60
_cache_lock = threading.Lock()
_cache_store = {}
_rate_limit_lock = threading.Lock()
_rate_limit_bucket = {}
_ohlc_file_lock = threading.Lock()

routes = {
    "PriceVolume": "/PriceVolume",
    "Summary": "/Summary",
    "TopGainers": "/TopGainers",
    "TopLosers": "/TopLosers",
    "LiveMarket": "/LiveMarket",
    "IsNepseOpen": "/IsNepseOpen",
    "CompanyList": "/CompanyList",
    "SecurityList": "/SecurityList",
    "AllStocks": "/AllStocks",
    "StockPrice": "/StockPrice",
    "SectorOverview": "/SectorOverview",
    "NepseIndex": "/api/nepse-index",
    "NepseIndexGraph": "/api/nepse-index-graph",
}

OHLC_HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "ohlc_history.json")
  
def _safe_float(value, default=None):
    try:
        if value in (None, ""):
            return default
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default


def _safe_int(value, default=None):
    try:
        if value in (None, ""):
            return default
        return int(float(str(value).replace(",", "")))
    except (TypeError, ValueError):
        return default


def _cache_get(key, ttl_seconds=CACHE_TTL_SECONDS):
    now = time.time()
    with _cache_lock:
        entry = _cache_store.get(key)
        if not entry:
            return None
        effective_ttl = entry.get("ttl", ttl_seconds)
        if now - entry["ts"] >= effective_ttl:
            _cache_store.pop(key, None)
            return None
        return entry["value"]


def _cache_set(key, value, ttl_seconds=CACHE_TTL_SECONDS):
    with _cache_lock:
        _cache_store[key] = {"ts": time.time(), "ttl": ttl_seconds, "value": value}


def _cached_market_call(cache_key, loader, ttl_seconds=None):
    ttl = MARKET_CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    cached = _cache_get(cache_key, ttl_seconds=ttl)
    if cached is not None:
        return cached
    value = loader()
    _cache_set(cache_key, value, ttl_seconds=ttl)
    return value


def _safe_json_number(value):
    if value is None:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return float(value)


def _parse_time_to_unix_seconds(value):
    if value in (None, ""):
        return None

    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric > 1_000_000_000_000:
            return int(numeric / 1000)
        if numeric > 1_000_000_000:
            return int(numeric)
        return None

    value_str = str(value).strip()
    if not value_str:
        return None

    try:
        numeric = float(value_str)
        if numeric > 1_000_000_000_000:
            return int(numeric / 1000)
        if numeric > 1_000_000_000:
            return int(numeric)
    except ValueError:
        pass

    date_value = value_str.replace("Z", "+00:00")
    formats = [
        "%Y-%m-%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
    ]

    try:
        parsed = datetime.fromisoformat(date_value)
        return int(parsed.timestamp())
    except ValueError:
        pass

    for fmt in formats:
        try:
            parsed = datetime.strptime(value_str, fmt)
            return int(parsed.timestamp())
        except ValueError:
            continue

    return None


def _ensure_ohlc_history_store():
    directory = os.path.dirname(OHLC_HISTORY_PATH)
    if directory and not os.path.exists(directory):
        os.makedirs(directory, exist_ok=True)

    if not os.path.exists(OHLC_HISTORY_PATH):
        empty_payload = {"updatedAt": None, "symbols": {}}
        with open(OHLC_HISTORY_PATH, "w", encoding="utf-8") as handle:
            json.dump(empty_payload, handle, ensure_ascii=False, indent=2, sort_keys=True)


def _load_ohlc_history():
    if not os.path.exists(OHLC_HISTORY_PATH):
        return {"updatedAt": None, "symbols": {}}, "OHLC history store not found"

    try:
        with open(OHLC_HISTORY_PATH, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        return {"updatedAt": None, "symbols": {}}, f"Unable to read OHLC history store: {exc}"

    if not isinstance(payload, dict):
        return {"updatedAt": None, "symbols": {}}, "OHLC history store has invalid format"

    symbols = payload.get("symbols")
    if not isinstance(symbols, dict):
        payload["symbols"] = {}

    return payload, None


def _save_ohlc_history(payload):
    _ensure_ohlc_history_store()
    directory = os.path.dirname(OHLC_HISTORY_PATH)
    temp_path = os.path.join(directory, "ohlc_history.json.tmp")
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(temp_path, OHLC_HISTORY_PATH)


def _get_ohlc_candles_for_symbol(symbol):
    payload, message = _load_ohlc_history()
    candles = payload.get("symbols", {}).get(symbol.upper(), [])
    if not isinstance(candles, list):
        candles = []
    return candles, message


def _client_ip():
    forwarded_for = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded_for:
        # Use the rightmost proxy-appended hop rather than the leftmost client-spoofable value.
        parts = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        if parts:
            return parts[-1]
    return request.remote_addr or "unknown"


def _require_ohlc_admin_token():
    expected = os.environ.get("ARTHYQ_OHLC_ADMIN_TOKEN", "").strip()
    if not expected:
        return jsonify({"error": "OHLC admin endpoint is disabled"}), 503
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "Unauthorized"}), 401
    provided = auth_header[len("Bearer "):].strip()
    if not provided or not hmac.compare_digest(provided, expected):
        return jsonify({"error": "Unauthorized"}), 401
    return None


def _enforce_rate_limit(route_name, max_requests=RATE_LIMIT_MAX_REQUESTS):
    client_ip = _client_ip()

    key = f"{route_name}:{client_ip}"
    now = time.time()

    with _rate_limit_lock:
        bucket = _rate_limit_bucket.get(key)
        if not bucket or now - bucket["window_start"] >= RATE_LIMIT_WINDOW_SECONDS:
            _rate_limit_bucket[key] = {"window_start": now, "count": 1}
            return None

        bucket["count"] += 1
        if bucket["count"] > max_requests:
            retry_after = max(1, int(RATE_LIMIT_WINDOW_SECONDS - (now - bucket["window_start"])))
            return jsonify({"error": "Rate limit exceeded", "retryAfter": retry_after}), 429

    return None


def _extract_candles_from_history_payload(payload):
    if isinstance(payload, list):
        return payload

    if not isinstance(payload, dict):
        return []

    for key in ["content", "data", "history", "ohlc", "candles", "rows", "items"]:
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for nested_key in ["content", "data", "rows", "items"]:
                nested_val = value.get(nested_key)
                if isinstance(nested_val, list):
                    return nested_val

    return []


def _normalize_candle_row(raw):
    if not isinstance(raw, dict):
        return None

    time_value = (
        raw.get("time")
        or raw.get("timestamp")
        or raw.get("date")
        or raw.get("businessDate")
        or raw.get("tradeDate")
    )
    unix_time = _parse_time_to_unix_seconds(time_value)

    open_price = _safe_float(raw.get("open") if raw.get("open") is not None else raw.get("openPrice"))
    high_price = _safe_float(raw.get("high") if raw.get("high") is not None else raw.get("highPrice"))
    low_price = _safe_float(raw.get("low") if raw.get("low") is not None else raw.get("lowPrice"))
    close_price = _safe_float(
        raw.get("close")
        if raw.get("close") is not None
        else raw.get("closePrice", raw.get("lastTradedPrice"))
    )
    volume = _safe_float(
        raw.get("volume")
        if raw.get("volume") is not None
        else raw.get("totalTradeQuantity", raw.get("lastTradedVolume"))
    )

    if (
        unix_time is None
        or open_price is None
        or high_price is None
        or low_price is None
        or close_price is None
    ):
        return None

    return {
        "time": int(unix_time),
        "open": _safe_json_number(open_price),
        "high": _safe_json_number(high_price),
        "low": _safe_json_number(low_price),
        "close": _safe_json_number(close_price),
        "volume": _safe_json_number(volume) or 0.0,
    }

def _fetch_nepse_json(path):
    # Render can't resolve newweb.nepalstock.com.np in your case, so we skip it on purpose.
    bases = [
        "https://www.nepalstock.com",
        "https://nepalstock.com",
    ]

    # Only include NEPSE_BASE if it's NOT the broken newweb host
    base_env = (NEPSE_BASE or "").strip().rstrip("/")
    if base_env and "newweb.nepalstock.com.np" not in base_env:
        bases.insert(0, base_env)

    last_err = None
    verify = _nepse_tls_verify()

    for base in bases:
        base = (base or "").strip().rstrip("/")
        if not base:
            continue

        url = f"{base}{path}"

        try:
            r = requests.get(
                url,
                headers=NEPSE_DEFAULT_HEADERS,
                timeout=20,
                verify=verify,
            )
            r.raise_for_status()
            return r.json()
        except (SSLError, RequestException) as e:
            last_err = e
            continue

    raise last_err

def _get_nepse_session():
    # Try common attribute names used by different versions/implementations
    candidates = [
        "session",
        "_session",
        "_Nepse__session",
        "client",
        "_client",
        "_Nepse__client",
        "s",
        "_s",
    ]

    for name in candidates:
        obj = getattr(nepse, name, None)
        if obj is None:
            continue

        # Direct requests.Session-like
        if hasattr(obj, "get") and hasattr(obj, "cookies"):
            return obj

        # Wrapped client that contains a session
        inner = getattr(obj, "session", None)
        if inner is not None and hasattr(inner, "get") and hasattr(inner, "cookies"):
            return inner

    # Last resort: scan attributes for something session-ish
    for name in dir(nepse):
        if "session" not in name.lower():
            continue
        obj = getattr(nepse, name, None)
        if obj is not None and hasattr(obj, "get") and hasattr(obj, "cookies"):
            return obj

    return None


def _fetch_history_via_nepse(security_id):
    sess = _get_nepse_session()
    if sess is None:
        raise AttributeError("Could not locate an authenticated session inside Nepse() instance")

    url = f"{NEPSE_BASE}/api/nots/market/history/security/{security_id}"

    # Works for httpx.Client (no verify kw) and requests.Session
    try:
        resp = sess.get(
            url,
            headers=NEPSE_DEFAULT_HEADERS,
            timeout=20,
        )
    except TypeError:
        # fallback for other client signatures
        resp = sess.get(url)

    # httpx response has raise_for_status(), requests response too
    resp.raise_for_status()
    return resp.json()




def _fetch_symbol_for_security(security_id):
    try:
        payload = _fetch_nepse_json(f"/api/nots/security/{security_id}")
    except Exception:
        return str(security_id)

    if isinstance(payload, dict):
        for key in ["symbol", "stockSymbol", "ticker"]:
            value = payload.get(key)
            if value:
                return str(value)
        for key in ["data", "content"]:
            nested = payload.get(key)
            if isinstance(nested, dict):
                for nested_key in ["symbol", "stockSymbol", "ticker"]:
                    value = nested.get(nested_key)
                    if value:
                        return str(value)

    return str(security_id)


def _get_or_fetch_ta_history(security_id):
    cache_key = f"ta_history:{security_id}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    symbol = _fetch_symbol_for_security(security_id)
    raw_candles, _ = _get_ohlc_candles_for_symbol(symbol)
    candles = []
    for row in raw_candles:
        normalized = _normalize_candle_row(
            {
                "date": row.get("date"),
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": row.get("volume"),
            }
        )
        if normalized is not None:
            candles.append(normalized)

    candles.sort(key=lambda item: item["time"])

    history_payload = {
        "symbol": symbol,
        "securityId": security_id,
        "candles": candles,
    }

    _cache_set(cache_key, history_payload)
    return history_payload


def _sma(values, period, times):
    if len(values) < period:
        return []
    output = []
    window_sum = sum(values[:period])
    output.append({"time": times[period - 1], "value": _safe_json_number(window_sum / period)})
    for idx in range(period, len(values)):
        window_sum += values[idx] - values[idx - period]
        output.append({"time": times[idx], "value": _safe_json_number(window_sum / period)})
    return output


def _ema(values, period, times):
    if len(values) < period:
        return []
    output = []
    initial = sum(values[:period]) / period
    multiplier = 2 / (period + 1)
    ema_prev = initial
    output.append({"time": times[period - 1], "value": _safe_json_number(ema_prev)})
    for idx in range(period, len(values)):
        ema_prev = ((values[idx] - ema_prev) * multiplier) + ema_prev
        output.append({"time": times[idx], "value": _safe_json_number(ema_prev)})
    return output


def _rsi_wilder(values, period, times):
    if len(values) <= period:
        return []

    gains = []
    losses = []
    for idx in range(1, len(values)):
        change = values[idx] - values[idx - 1]
        gains.append(max(change, 0))
        losses.append(abs(min(change, 0)))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    output = []
    rs = float("inf") if avg_loss == 0 else avg_gain / avg_loss
    first_rsi = 100 - (100 / (1 + rs))
    output.append({"time": times[period], "value": _safe_json_number(first_rsi)})

    for idx in range(period, len(gains)):
        avg_gain = ((avg_gain * (period - 1)) + gains[idx]) / period
        avg_loss = ((avg_loss * (period - 1)) + losses[idx]) / period
        rs = float("inf") if avg_loss == 0 else avg_gain / avg_loss
        rsi_value = 100 - (100 / (1 + rs))
        output.append({"time": times[idx + 1], "value": _safe_json_number(rsi_value)})

    return output


def _ema_values_only(values, period):
    if len(values) < period:
        return [], period - 1
    multiplier = 2 / (period + 1)
    ema_list = [sum(values[:period]) / period]
    for idx in range(period, len(values)):
        ema_list.append(((values[idx] - ema_list[-1]) * multiplier) + ema_list[-1])
    return ema_list, period - 1


def _macd(values, times):
    ema12, start12 = _ema_values_only(values, 12)
    ema26, start26 = _ema_values_only(values, 26)
    if not ema12 or not ema26:
        return {"macd": [], "signal": [], "hist": []}

    start_idx = max(start12, start26)
    offset12 = start_idx - start12
    offset26 = start_idx - start26
    common_length = min(len(ema12) - offset12, len(ema26) - offset26)
    if common_length <= 0:
        return {"macd": [], "signal": [], "hist": []}

    macd_line_vals = []
    macd_times = []
    for i in range(common_length):
        idx_time = start_idx + i
        macd_line_vals.append(ema12[offset12 + i] - ema26[offset26 + i])
        macd_times.append(times[idx_time])

    signal_vals, signal_offset = _ema_values_only(macd_line_vals, 9)
    if not signal_vals:
        return {"macd": [], "signal": [], "hist": []}

    macd_series = []
    signal_series = []
    hist_series = []
    for i, signal_val in enumerate(signal_vals):
        idx = i + signal_offset
        time_val = macd_times[idx]
        macd_val = macd_line_vals[idx]
        hist_val = macd_val - signal_val
        macd_series.append({"time": time_val, "value": _safe_json_number(macd_val)})
        signal_series.append({"time": time_val, "value": _safe_json_number(signal_val)})
        hist_series.append({"time": time_val, "value": _safe_json_number(hist_val)})

    return {"macd": macd_series, "signal": signal_series, "hist": hist_series}


def _bollinger(values, period, std_multiplier, times):
    if len(values) < period:
        return {"upper": [], "middle": [], "lower": []}

    upper = []
    middle = []
    lower = []

    for idx in range(period - 1, len(values)):
        window = values[idx - period + 1 : idx + 1]
        mean = sum(window) / period
        variance = sum((x - mean) ** 2 for x in window) / period
        std_dev = math.sqrt(variance)

        middle_val = _safe_json_number(mean)
        upper_val = _safe_json_number(mean + (std_multiplier * std_dev))
        lower_val = _safe_json_number(mean - (std_multiplier * std_dev))

        time_val = times[idx]
        middle.append({"time": time_val, "value": middle_val})
        upper.append({"time": time_val, "value": upper_val})
        lower.append({"time": time_val, "value": lower_val})

    return {"upper": upper, "middle": middle, "lower": lower}


def _compute_indicator_series(candles, indicator_names):
    closes = [c["close"] for c in candles]
    times = [c["time"] for c in candles]
    series = {}

    for indicator in indicator_names:
        if indicator == "sma20":
            series[indicator] = _sma(closes, 20, times)
        elif indicator == "ema50":
            series[indicator] = _ema(closes, 50, times)
        elif indicator == "rsi14":
            series[indicator] = _rsi_wilder(closes, 14, times)
        elif indicator == "macd":
            series[indicator] = _macd(closes, times)
        elif indicator == "bb20":
            series[indicator] = _bollinger(closes, 20, 2, times)

    return series


def _get_cached_indicators(security_id, indicators):
    normalized = sorted(set(indicators))
    cache_key = f"ta_indicators:{security_id}:{','.join(normalized)}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    history_payload = _get_or_fetch_ta_history(security_id)
    candles = history_payload.get("candles", [])
    series = _compute_indicator_series(candles, normalized)

    result = {"securityId": security_id, "series": series}
    _cache_set(cache_key, result)
    return result


def _normalize_database_url():
    raw_url = os.environ.get("DATABASE_URL")
    if not raw_url:
        raise RuntimeError("DATABASE_URL is not set")

    # Some platforms still provide postgres:// but psycopg2 prefers postgresql://
    if raw_url.startswith("postgres://"):
        raw_url = "postgresql://" + raw_url[len("postgres://"):]

    parsed = urlparse(raw_url)
    query = parse_qs(parsed.query)
    if "sslmode" not in query:
        query["sslmode"] = ["require"]

    return urlunparse(parsed._replace(query=urlencode(query, doseq=True)))


def get_db_connection():
    return psycopg2.connect(_normalize_database_url())


DAILY_OHLC_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_ohlc (
    id BIGSERIAL PRIMARY KEY,
    trading_date DATE NOT NULL,
    security_id BIGINT NULL,
    symbol TEXT NOT NULL,
    security_name TEXT NULL,
    sector TEXT NULL,
    open_price DOUBLE PRECISION NULL,
    high_price DOUBLE PRECISION NULL,
    low_price DOUBLE PRECISION NULL,
    close_price DOUBLE PRECISION NULL,
    prev_close DOUBLE PRECISION NULL,
    volume DOUBLE PRECISION NULL,
    trade_qty DOUBLE PRECISION NULL,
    trade_value DOUBLE PRECISION NULL,
    pct_change DOUBLE PRECISION NULL,
    last_updated TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (symbol, trading_date)
);

CREATE INDEX IF NOT EXISTS idx_daily_ohlc_symbol
    ON daily_ohlc (symbol);

CREATE INDEX IF NOT EXISTS idx_daily_ohlc_trading_date
    ON daily_ohlc (trading_date);
"""

UPSERT_DAILY_OHLC_SQL = """
INSERT INTO daily_ohlc (
    trading_date,
    security_id,
    symbol,
    security_name,
    sector,
    open_price,
    high_price,
    low_price,
    close_price,
    prev_close,
    volume,
    trade_qty,
    trade_value,
    pct_change,
    last_updated
)
VALUES (
    COALESCE(%(last_updated)s::timestamptz::date, CURRENT_DATE),
    %(security_id)s,
    %(symbol)s,
    %(security_name)s,
    %(sector)s,
    %(open_price)s,
    %(high_price)s,
    %(low_price)s,
    %(close_price)s,
    %(prev_close)s,
    %(volume)s,
    %(trade_qty)s,
    %(trade_value)s,
    %(pct_change)s,
    %(last_updated)s
)
ON CONFLICT (symbol, trading_date)
DO UPDATE SET
    security_id = EXCLUDED.security_id,
    security_name = EXCLUDED.security_name,
    sector = EXCLUDED.sector,
    open_price = EXCLUDED.open_price,
    high_price = EXCLUDED.high_price,
    low_price = EXCLUDED.low_price,
    close_price = EXCLUDED.close_price,
    prev_close = EXCLUDED.prev_close,
    volume = EXCLUDED.volume,
    trade_qty = EXCLUDED.trade_qty,
    trade_value = EXCLUDED.trade_value,
    pct_change = EXCLUDED.pct_change,
    last_updated = EXCLUDED.last_updated;
"""


def init_db():
    """
    Creates daily_ohlc table + indexes.
    psycopg2 does best with one statement at a time, so we split by ';'.
    """
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            statements = [s.strip() for s in DAILY_OHLC_SCHEMA_SQL.split(";") if s.strip()]
            for stmt in statements:
                cur.execute(stmt)
        conn.commit()
    finally:
        conn.close()


_ohlc_ready = False


def ensure_ohlc_table():
    global _ohlc_ready
    if _ohlc_ready:
        return
    init_db()
    _ohlc_ready = True


def _parse_last_updated(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def refresh_daily_ohlc():
    """
    Pulls the latest daily snapshot from NEPSE and upserts into daily_ohlc.
    Safe to run multiple times per day due to UNIQUE(symbol, trading_date).
    """
    companies = nepse.getCompanyList()
    company_by_symbol = {c.get("symbol", "").upper(): c for c in companies if c.get("symbol")}

    rows = nepse.getPriceVolume()
    payloads = []

    for r in rows:
        symbol = str(r.get("symbol", "")).upper()
        if not symbol:
            continue

        comp = company_by_symbol.get(symbol, {})
        sector = comp.get("sectorName") or comp.get("marketSector") or None

        last_updated_dt = _parse_last_updated(r.get("lastUpdatedDateTime"))
        last_updated_str = last_updated_dt.isoformat() if last_updated_dt else None

        # volume fallback: prefer lastTradedVolume, then totalTradeQuantity
        volume_value = r.get("lastTradedVolume")
        if volume_value is None:
            volume_value = r.get("totalTradeQuantity")

        payloads.append(
            {
                "security_id": _safe_int(r.get("securityId")),
                "symbol": symbol,
                "security_name": r.get("securityName") or comp.get("securityName") or comp.get("companyName"),
                "sector": sector,
                "open_price": _safe_float(r.get("openPrice")),
                "high_price": _safe_float(r.get("highPrice")),
                "low_price": _safe_float(r.get("lowPrice")),
                "close_price": _safe_float(r.get("lastTradedPrice")),
                "prev_close": _safe_float(r.get("previousClose")),
                "volume": _safe_float(volume_value),
                "trade_qty": _safe_float(r.get("totalTradeQuantity")),
                "trade_value": _safe_float(r.get("totalTradeValue")),
                "pct_change": _safe_float(r.get("percentageChange")),
                "last_updated": last_updated_str,
            }
        )

    if not payloads:
        return {"upserted": 0, "message": "No rows from NEPSE"}

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            extras.execute_batch(cur, UPSERT_DAILY_OHLC_SQL, payloads, page_size=200)
        conn.commit()
        return {"upserted": len(payloads)}
    finally:
        conn.close()


def _fetch_all(query, params=None):
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=extras.RealDictCursor) as cur:
            cur.execute(query, params or ())
            return cur.fetchall()
    finally:
        conn.close()


def _fetch_one(query, params=None):
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=extras.RealDictCursor) as cur:
            cur.execute(query, params or ())
            return cur.fetchone()
    finally:
        conn.close()


@app.route("/")
def getIndex():
    content = "<BR>".join([f"<a href={value}> {key} </a>" for key, value in routes.items()])
    return f"Serving hot stock data <BR>{content}"


@app.route("/authoritative-prices/status")
def authoritativePriceStatus():
    """Non-sensitive operational state; this endpoint cannot trigger a publish."""
    return jsonify(authoritative_price_publisher.status())


@app.route(routes["Summary"])
def getSummary():
    rate_limited = _enforce_rate_limit("summary", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited
    return jsonify(_getSummary())


def _getSummary():
    def _load():
        response = {}
        for obj in nepse.getSummary():
            response[obj["detail"]] = obj["value"]
        return response

    return _cached_market_call("market:summary", _load)


@app.route(routes["IsNepseOpen"])
def isNepseOpen():
    rate_limited = _enforce_rate_limit("is_nepse_open", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited
    return jsonify(_cached_market_call("market:is_nepse_open", nepse.isNepseOpen))


@app.route(routes["TopGainers"])
def getTopGainers():
    rate_limited = _enforce_rate_limit("top_gainers", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited
    return jsonify(_cached_market_call("market:top_gainers", nepse.getTopGainers))


@app.route(routes["TopLosers"])
def getTopLosers():
    rate_limited = _enforce_rate_limit("top_losers", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited
    return jsonify(_cached_market_call("market:top_losers", nepse.getTopLosers))


@app.route(routes["LiveMarket"])
def getLiveMarket():
    rate_limited = _enforce_rate_limit("live_market", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited
    return jsonify(_cached_market_call("market:live_market", nepse.getLiveMarket))


@app.route(routes["CompanyList"])
def getCompanyList():
    rate_limited = _enforce_rate_limit("company_list", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited
    return jsonify(_cached_market_call("market:company_list", nepse.getCompanyList))


@app.route(routes["SecurityList"])
def getSecurityList():
    rate_limited = _enforce_rate_limit("security_list", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited
    return jsonify(_cached_market_call("market:security_list", nepse.getSecurityList))


@app.route(routes["PriceVolume"])
def getPriceVolume():
    rate_limited = _enforce_rate_limit("price_volume", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited
    return jsonify(_cached_market_call("market:price_volume", nepse.getPriceVolume))


@app.route(routes["SectorOverview"])
def getSectorOverview():
    rate_limited = _enforce_rate_limit("sector_overview", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited

    def _build_sector_overview():
        companies = _cached_market_call("market:company_list", nepse.getCompanyList)
        price_volume = {
            obj["symbol"]: obj
            for obj in _cached_market_call("market:price_volume", nepse.getPriceVolume)
            if obj.get("symbol")
        }
        sub_indices = {
            obj["index"]: obj
            for obj in _cached_market_call("market:sub_indices", nepse.getNepseSubIndices)
            if obj.get("index")
        }

        sector_mapper = {
            "Commercial Banks": "Banking SubIndex",
            "Development Banks": "Development Bank Index",
            "Finance": "Finance Index",
            "Hotels And Tourism": "Hotels And Tourism Index",
            "Hydro Power": "HydroPower Index",
            "Investment": "Investment Index",
            "Life Insurance": "Life Insurance",
            "Manufacturing And Processing": "Manufacturing And Processing",
            "Microfinance": "Microfinance Index",
            "Mutual Fund": "Mutual Fund",
            "Non Life Insurance": "Non Life Insurance",
            "Others": "Others Index",
            "Tradings": "Trading Index",
        }

        sectors = {}
        for company in companies:
            symbol = company.get("symbol")
            sector_name = company.get("sectorName", "Others")
            if not symbol:
                continue

            sector_info = sectors.setdefault(
                sector_name,
                {
                    "sectorName": sector_name,
                    "subIndex": sector_mapper.get(sector_name),
                    "subIndexData": {},
                    "totalTurnover": 0.0,
                    "totalTrades": 0,
                    "totalTradeQuantity": 0.0,
                    "companies": [],
                },
            )

            price_info = price_volume.get(symbol, {})
            turnover = _safe_float(price_info.get("turnover"), default=0.0) or 0.0
            trades = _safe_int(price_info.get("totalTrades"), default=0) or 0
            trade_quantity = price_info.get("totalTradedQuantity")
            if trade_quantity is None:
                trade_quantity = price_info.get("totalTradeQuantity")
            trade_quantity_value = _safe_float(trade_quantity, default=0.0) or 0.0

            sector_info["totalTurnover"] += turnover
            sector_info["totalTrades"] += trades
            sector_info["totalTradeQuantity"] += trade_quantity_value

            sector_info["companies"].append(
                {
                    "symbol": symbol,
                    "companyName": company.get("companyName"),
                    "sectorName": sector_name,
                    "lastTradedPrice": _safe_float(price_info.get("lastTradedPrice")),
                    "pointChange": _safe_float(price_info.get("pointChange")),
                    "percentageChange": _safe_float(price_info.get("percentageChange")),
                }
            )

        for sector_name, info in sectors.items():
            index_name = info["subIndex"]
            if index_name:
                index_data = sub_indices.get(index_name, {})
                if index_data:
                    info["subIndexData"] = {
                        "currentValue": _safe_float(index_data.get("currentValue")),
                        "pointChange": _safe_float(index_data.get("pointChange")),
                        "percentageChange": _safe_float(index_data.get("percentageChange")),
                    }
            info["companies"].sort(key=lambda company: company["symbol"])

        return {
            "updatedAt": datetime.utcnow().isoformat() + "Z",
            "sectors": sorted(sectors.values(), key=lambda item: item["sectorName"]),
        }

    return jsonify(_cached_market_call("market:sector_overview", _build_sector_overview))


@app.route(routes["NepseIndex"])
def getNepseIndexProxy():
    rate_limited = _enforce_rate_limit("nepse_index")
    if rate_limited:
        return rate_limited

    cache_key = "nepse_index"
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached)

    try:
        payload = nepse.getNepseIndex()
        _cache_set(cache_key, payload)
        return jsonify(payload)
    except Exception as exc:
        return jsonify({"error": "Unable to fetch NEPSE index", "details": str(exc)}), 502


def _fetch_nepse_index_graph_npt():
    """Fetch NEPSE intraday index graph using Nepal time (UTC+5:45) with bounded retries.

    Upstream NepseUnofficialApi.getPOSTPayloadID() uses server-local date.today().day (UTC on Render)
    and recurses infinitely on 401 NepseTokenExpired, which hangs Gunicorn workers between
    00:00 and 05:45 NPT. Computing the payload ID in NPT and capping retries avoids both bugs.
    """
    npt_day = (datetime.utcnow() + timedelta(hours=5, minutes=45)).day
    url = nepse.get_full_url(api_url="/api/nots/graph/index/58")
    for attempt in range(2):
        headers = nepse.getAuthorizationHeaders()
        dummy_id = nepse.getDummyID()
        e = nepse.getDummyData()[dummy_id] + dummy_id + 2 * npt_day
        salts = nepse.token_manager.salts
        salt_idx = 3 if (e % 10) < 5 else 1
        payload_id = e + salts[salt_idx] * npt_day - salts[salt_idx - 1]
        response = nepse.client.post(
            url,
            headers=headers,
            data=json.dumps({"id": payload_id}),
            timeout=10.0,
        )
        if 200 <= response.status_code < 300:
            return response.json()
        if response.status_code == 401 and attempt == 0:
            nepse.token_manager.update()
            continue
        raise RuntimeError(f"NEPSE graph upstream returned HTTP {response.status_code}")
    raise RuntimeError("NEPSE graph upstream failed after retry")


@app.route(routes["NepseIndexGraph"])
def getNepseIndexGraphProxy():
    rate_limited = _enforce_rate_limit("nepse_index_graph")
    if rate_limited:
        return rate_limited

    cache_key = "nepse_index_graph"
    cached = _cache_get(cache_key, ttl_seconds=MARKET_CACHE_TTL_SECONDS)
    if cached is not None:
        return jsonify(cached)

    try:
        payload = _fetch_nepse_index_graph_npt()
        _cache_set(cache_key, payload)
        return jsonify(payload)
    except Exception as exc:
        return jsonify({"error": "Unable to fetch NEPSE index graph", "details": str(exc)}), 502



@app.route("/api/ta/history")
def get_ta_history():
    rate_limited = _enforce_rate_limit("ta_history")
    if rate_limited:
        return rate_limited

    security_id_raw = request.args.get("securityId")
    security_id = _safe_int(security_id_raw)
    if security_id is None:
        return jsonify({"error": "securityId must be an integer"}), 400

    try:
        payload = _get_or_fetch_ta_history(security_id)
        return jsonify(payload)
    except httpx.HTTPStatusError as exc:
        return jsonify({"error": "Upstream NEPSE request failed", "status": exc.response.status_code}), 502
    except Exception as exc:
        return jsonify({"error": "Unable to fetch TA history", "details": str(exc)}), 502


@app.route("/api/ta/indicators")
def get_ta_indicators():
    rate_limited = _enforce_rate_limit("ta_indicators")
    if rate_limited:
        return rate_limited

    security_id_raw = request.args.get("securityId")
    security_id = _safe_int(security_id_raw)
    if security_id is None:
        return jsonify({"error": "securityId must be an integer"}), 400

    indicators_csv = (request.args.get("indicators") or "").strip().lower()
    requested = [item.strip() for item in indicators_csv.split(",") if item.strip()]
    allowed = {"sma20", "ema50", "rsi14", "macd", "bb20"}

    invalid = [name for name in requested if name not in allowed]
    if invalid:
        return jsonify({"error": "Unsupported indicators requested", "invalid": invalid}), 400

    if not requested:
        requested = ["sma20", "ema50", "rsi14", "macd", "bb20"]

    try:
        payload = _get_cached_indicators(security_id, requested)
        return jsonify(payload)
    except httpx.HTTPStatusError as exc:
        return jsonify({"error": "Upstream NEPSE request failed", "status": exc.response.status_code}), 502
    except Exception as exc:
        return jsonify({"error": "Unable to fetch TA indicators", "details": str(exc)}), 502


@app.route(routes["AllStocks"])
def getAllStocks():
    rate_limited = _enforce_rate_limit("all_stocks", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited

    def _build_all_stocks():
        company_list = _cached_market_call("market:company_list", nepse.getCompanyList)
        price_data = _cached_market_call("market:price_volume", nepse.getPriceVolume)
        price_by_symbol = {
            str(row.get("symbol", "")).upper(): row
            for row in (price_data or [])
            if isinstance(row, dict) and row.get("symbol")
        }
        all_stocks = []
        for company in company_list or []:
            try:
                symbol = company["symbol"]
                row = price_by_symbol.get(str(symbol).upper())
                if not row:
                    continue
                price = _safe_float(row.get("lastTradedPrice"))
                change = _safe_float(row.get("percentageChange"))
                if price is None or change is None:
                    continue
                all_stocks.append({"symbol": symbol, "price": price, "changePercent": change})
            except Exception as e:
                print(f"Error fetching data for {company.get('symbol')}: {str(e)}")
                continue
        return all_stocks

    return jsonify(_cached_market_call("market:all_stocks", _build_all_stocks))


@app.route(routes["StockPrice"])
def getStockPrice():
    rate_limited = _enforce_rate_limit("stock_price", MARKET_RATE_LIMIT_MAX_REQUESTS)
    if rate_limited:
        return rate_limited

    symbol = (request.args.get("symbol") or "").strip()
    if not symbol:
        return jsonify({"error": "Symbol not provided"}), 400

    try:
        price_data = _cached_market_call("market:price_volume", nepse.getPriceVolume)
        target = symbol.upper()
        for row in price_data or []:
            if isinstance(row, dict) and str(row.get("symbol", "")).upper() == target:
                price = _safe_float(row.get("lastTradedPrice"))
                if price is None:
                    break
                return jsonify({"symbol": target, "price": price})

        return jsonify({"error": "Stock not found"}), 404

    except Exception as e:
        print(f"Error fetching stock price for {symbol}: {str(e)}")
        return jsonify({"error": "Internal server error"}), 500


def _parse_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


@app.route("/api/ohlc/refresh", methods=["GET", "POST"])
def ohlc_refresh_now():
    if request.method != "POST":
        return jsonify({"error": "Method not allowed"}), 405
    auth_error = _require_ohlc_admin_token()
    if auth_error:
        return auth_error
    ensure_ohlc_table()
    result = refresh_daily_ohlc()
    return jsonify(result)


@app.route("/api/ohlc/snapshot", methods=["GET", "POST"])
def ohlc_snapshot():
    if request.method != "POST":
        return jsonify({"error": "Method not allowed"}), 405
    auth_error = _require_ohlc_admin_token()
    if auth_error:
        return auth_error

    today_str = date.today().isoformat()
    with _ohlc_file_lock:
        _ensure_ohlc_history_store()
        payload, _ = _load_ohlc_history()
        symbols = payload.get("symbols", {})
        if not isinstance(symbols, dict):
            symbols = {}
            payload["symbols"] = symbols

        updated_symbols = set()
        for row in nepse.getPriceVolume():
            symbol = str(row.get("symbol", "")).upper()
            if not symbol:
                continue

            open_price = _safe_float(row.get("openPrice"))
            high_price = _safe_float(row.get("highPrice"))
            low_price = _safe_float(row.get("lowPrice"))
            close_price = _safe_float(row.get("lastTradedPrice"))

            volume_value = row.get("lastTradedVolume")
            if volume_value is None:
                volume_value = row.get("totalTradeQuantity")
            volume = _safe_float(volume_value)

            if None in (open_price, high_price, low_price, close_price):
                continue

            new_entry = {
                "date": today_str,
                "open": open_price,
                "high": high_price,
                "low": low_price,
                "close": close_price,
                "volume": volume or 0.0,
            }

            candles = symbols.setdefault(symbol, [])
            if not isinstance(candles, list):
                candles = []
                symbols[symbol] = candles

            replaced = False
            for idx, candle in enumerate(candles):
                if candle.get("date") == today_str:
                    candles[idx] = new_entry
                    replaced = True
                    break
            if not replaced:
                candles.append(new_entry)

            candles.sort(key=lambda item: item.get("date") or "")
            updated_symbols.add(symbol)

        payload["updatedAt"] = datetime.utcnow().isoformat() + "Z"
        _save_ohlc_history(payload)

    return jsonify({"symbolsUpdated": len(updated_symbols), "date": today_str})


@app.route("/api/ohlc/history")
def ohlc_history():
    symbol = (request.args.get("symbol") or "").upper()
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400

    limit_param = request.args.get("limit", "90")
    try:
        limit = int(limit_param)
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400

    candles, message = _get_ohlc_candles_for_symbol(symbol)
    candles_sorted = sorted(candles, key=lambda item: item.get("date") or "")
    if limit > 0:
        candles_sorted = candles_sorted[-limit:]

    response = {"symbol": symbol, "candles": candles_sorted}
    if message and not candles_sorted:
        response["message"] = message

    return jsonify(response)


@app.route("/api/ohlc/<symbol>")
def get_ohlc_history(symbol):
    ensure_ohlc_table()

    from_param = request.args.get("from")
    to_param = request.args.get("to")
    limit_param = request.args.get("limit", "90")

    try:
        limit = int(limit_param)
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400

    from_date = _parse_date(from_param)
    to_date = _parse_date(to_param)

    if not to_date:
        to_date = date.today()
    if not from_date:
        from_date = to_date - timedelta(days=90)

    rows = _fetch_all(
        """
        SELECT trading_date,
               open_price,
               high_price,
               low_price,
               close_price,
               prev_close,
               volume,
               trade_qty,
               trade_value,
               pct_change
          FROM daily_ohlc
         WHERE symbol = %s
           AND trading_date BETWEEN %s AND %s
         ORDER BY trading_date ASC
         LIMIT %s
        """,
        (symbol.upper(), from_date, to_date, limit),
    )

    response = [
        {
            "date": row["trading_date"].isoformat(),
            "open": row["open_price"],
            "high": row["high_price"],
            "low": row["low_price"],
            "close": row["close_price"],
            "prev_close": row["prev_close"],
            "volume": row["volume"],
            "trade_qty": row["trade_qty"],
            "trade_value": row["trade_value"],
            "pct_change": row["pct_change"],
        }
        for row in rows
    ]

    return jsonify(response)


@app.route("/api/ohlc/latest/<symbol>")
def get_latest_ohlc(symbol):
    ensure_ohlc_table()

    row = _fetch_one(
        """
        SELECT trading_date,
               open_price,
               high_price,
               low_price,
               close_price,
               prev_close,
               volume,
               trade_qty,
               trade_value,
               pct_change
          FROM daily_ohlc
         WHERE symbol = %s
         ORDER BY trading_date DESC
         LIMIT 1
        """,
        (symbol.upper(),),
    )

    if not row:
        return jsonify({"error": "No data found"}), 404

    return jsonify(
        {
            "date": row["trading_date"].isoformat(),
            "open": row["open_price"],
            "high": row["high_price"],
            "low": row["low_price"],
            "close": row["close_price"],
            "prev_close": row["prev_close"],
            "volume": row["volume"],
            "trade_qty": row["trade_qty"],
            "trade_value": row["trade_value"],
            "pct_change": row["pct_change"],
        }
    )


@app.route("/api/ohlc/symbols")
def get_ohlc_symbols():
    ensure_ohlc_table()
    rows = _fetch_all(
        """
        SELECT DISTINCT symbol
          FROM daily_ohlc
         ORDER BY symbol ASC
        """
    )
    return jsonify([row["symbol"] for row in rows])


# Ensure table on startup too (safe, but ensure_ohlc_table is the real safety net)
if os.environ.get("ARTHYQ_SKIP_STARTUP_TASKS") != "1":
    try:
        init_db()
    except Exception as e:
        print("init_db failed at startup:", str(e))

    # Every Gunicorn worker imports this module. A host-wide file lock elects exactly
    # one worker as publisher; the other workers remain HTTP-only standbys.
    authoritative_price_publisher.start()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", host="0.0.0.0", port=8000)
