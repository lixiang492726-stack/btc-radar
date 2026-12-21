import json
import math
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
OUT_PATH = BASE_DIR / "data" / "history_10y.json"
SNAP_PATH = BASE_DIR / "data" / "onchain_snapshot.json"
TARGET_DAYS = 3650
MVRV_PCT_WINDOW = 1460
DEV_MA_WINDOW = 365


def fetch_json(url: str, timeout: int = 25):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _load_existing_rows() -> list[dict]:
    if not OUT_PATH.exists():
        return []
    try:
        data = json.loads(OUT_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _load_existing_klines(rows: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in rows:
        d = r.get("date")
        c = r.get("close")
        if d and c is not None:
            out[d] = {"date": d, "open_ms": 0, "close": float(c)}
    return out


def _load_existing_funding(rows: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for r in rows:
        d = r.get("date")
        f = r.get("funding")
        if d and f is not None:
            try:
                out[d] = float(f)
            except (TypeError, ValueError):
                pass
    return out


def _fetch_binance_from_host(base_url: str, target_len: int) -> dict[str, dict]:
    end_ms = int(time.time() * 1000)
    collected: list = []
    seen_opens: set[int] = set()

    while len(collected) < target_len:
        batch = fetch_json(
            f"{base_url}/api/v3/klines?symbol=BTCUSDT&interval=1d&limit=1000&endTime={end_ms}"
        )
        if not batch:
            break
        fresh = [k for k in batch if int(k[0]) not in seen_opens]
        if not fresh:
            break
        for k in fresh:
            seen_opens.add(int(k[0]))
        collected = fresh + collected
        oldest_open = int(batch[0][0])
        if oldest_open >= end_ms:
            break
        end_ms = oldest_open - 1
        time.sleep(0.12)
        if len(batch) < 1000:
            break

    collected.sort(key=lambda k: int(k[0]))
    out: dict[str, dict] = {}
    for k in collected[-TARGET_DAYS:]:
        d = datetime.fromtimestamp(int(k[0]) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        out[d] = {"date": d, "open_ms": int(k[0]), "close": float(k[4])}
    return out


def _fetch_kraken_1d_fallback() -> dict[str, dict]:
    data = fetch_json("https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=1440")
    result = data.get("result", {})
    rows = next((v for k, v in result.items() if k != "last"), [])
    out: dict[str, dict] = {}
    for r in rows[-TARGET_DAYS:]:
        ts = int(r[0])
        d = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        out[d] = {"date": d, "open_ms": ts * 1000, "close": float(r[4])}
    return out


def fetch_binance_1d_10y(existing_rows: list[dict]) -> dict[str, dict]:
    """多源拉取日线，遇 451/风控自动切镜像；全失败时回退已有 JSON。"""
    need = TARGET_DAYS + 1400
    for host in ("https://data-api.binance.vision", "https://api.binance.com"):
        try:
            out = _fetch_binance_from_host(host, need)
            if len(out) >= 365:
                print(f"[INFO] klines 成功: {host} ({len(out)} 天)")
                return out
        except Exception as exc:
            print(f"[WARN] {host} klines 拉取失败: {exc}")

    try:
        out = _fetch_kraken_1d_fallback()
        if len(out) >= 365:
            print(f"[INFO] 已切换 Kraken XBTUSD 日线兜底 ({len(out)} 天)")
            return out
    except Exception as exc:
        print(f"[WARN] Kraken klines 拉取失败: {exc}")

    cached = _load_existing_klines(existing_rows)
    if cached:
        print(f"[WARN] 所有行情源不可用，复用现有 history_10y.json 日线 ({len(cached)} 天)")
        return cached
    raise RuntimeError("所有日线数据源均不可用且无本地缓存")


def fetch_fg_history(existing_rows: list[dict]) -> dict[str, int]:
    try:
        data = fetch_json("https://api.alternative.me/fng/?limit=0&format=json")
        out: dict[str, int] = {}
        for item in data.get("data", []):
            d = datetime.fromtimestamp(int(item["timestamp"]), tz=timezone.utc).strftime("%Y-%m-%d")
            out[d] = int(item["value"])
        if out:
            return out
    except Exception as exc:
        print(f"[WARN] fg 拉取失败，尝试复用缓存: {exc}")

    fallback: dict[str, int] = {}
    for r in existing_rows:
        d = r.get("date")
        fg = r.get("fg")
        if d and fg is not None:
            try:
                fallback[d] = int(fg)
            except (TypeError, ValueError):
                pass
    return fallback


def fetch_funding_history(
    start_ms: int,
    end_ms: int,
    existing_rows: list[dict],
) -> dict[str, float]:
    """多源拉取资金费率；失败时合并已有 history_10y.json 缓存，避免永久变缺。"""
    cached = _load_existing_funding(existing_rows)
    if start_ms <= 0 or end_ms <= start_ms:
        if cached:
            print(f"[INFO] 复用缓存历史费率 ({len(cached)} 天)")
        return cached

hosts = (
        "https://fapi.binance.com",
        "https://fapi.binance.vision",
    )
