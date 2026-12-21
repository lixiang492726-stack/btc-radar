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


def _fetch_okx_funding_history(start_ms: int, end_ms: int) -> dict[str, float]:
    """OKX BTC-USDT-SWAP 历史资金费率（分页倒序拉取）。"""
    buckets: dict[str, list[float]] = {}
    after = ""
    pages = 0
    while pages < 60:
        pages += 1
        url = (
            "https://www.okx.com/api/v5/public/funding-rate-history"
            f"?instId=BTC-USDT-SWAP&limit=100"
            + (f"&after={after}" if after else "")
        )
        payload = fetch_json(url)
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        if not rows:
            break
        oldest_ts = None
        for r in rows:
            ts = int(r["fundingTime"])
            oldest_ts = ts if oldest_ts is None else min(oldest_ts, ts)
            if ts < start_ms or ts > end_ms:
                continue
            d = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            buckets.setdefault(d, []).append(float(r["fundingRate"]))
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        after = str(oldest_ts)
        time.sleep(0.12)
    return {d: round(sum(v) / len(v), 6) for d, v in buckets.items()}


def _fetch_bybit_funding_history(start_ms: int, end_ms: int) -> dict[str, float]:
    """Bybit BTCUSDT 线性合约历史资金费率。"""
    buckets: dict[str, list[float]] = {}
    cursor = start_ms
    pages = 0
    while cursor < end_ms and pages < 80:
        pages += 1
        url = (
            "https://api.bybit.com/v5/market/funding/history"
            f"?category=linear&symbol=BTCUSDT&startTime={cursor}&endTime={end_ms}&limit=200"
        )
        payload = fetch_json(url)
        result = payload.get("result", {}) if isinstance(payload, dict) else {}
        rows = result.get("list", [])
        if not rows:
            break
        timestamps = []
        for r in rows:
            ts = int(r["fundingRateTimestamp"])
            timestamps.append(ts)
            d = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            buckets.setdefault(d, []).append(float(r["fundingRate"]))
        max_ts = max(timestamps)
        if max_ts <= cursor:
            break
        cursor = max_ts + 1
        time.sleep(0.12)
    return {d: round(sum(v) / len(v), 6) for d, v in buckets.items()}


def fetch_funding_history(
    start_ms: int,
    end_ms: int,
    existing_rows: list[dict],
) -> dict[str, float]:
    """多源拉取资金费率（Binance -> OKX -> Bybit），失败时合并旧缓存。"""
    cached = _load_existing_funding(existing_rows)
    merged = dict(cached)

    if start_ms > 0 and end_ms > start_ms:
        for host in ("https://fapi.binance.com", "https://fapi.binance.vision"):
            buckets: dict[str, list[float]] = {}
            cursor = start_ms
            try:
                while cursor < end_ms:
                    url = (
                        f"{host}/fapi/v1/fundingRate"
                        f"?symbol=BTCUSDT&startTime={cursor}&endTime={end_ms}&limit=1000"
                    )
                    rows = fetch_json(url)
                    if not rows:
                        break
                    for r in rows:
                        d = datetime.fromtimestamp(int(r["fundingTime"]) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
                        buckets.setdefault(d, []).append(float(r["fundingRate"]))
                    last_ts = int(rows[-1]["fundingTime"])
                    if last_ts <= cursor:
                        break
                    cursor = last_ts + 1
                    time.sleep(0.12)
                if buckets:
                    for d, v in buckets.items():
                        merged[d] = round(sum(v) / len(v), 6)
                    print(f"[INFO] funding 成功: {host} (累计 {len(merged)} 天)")
                    return merged
            except Exception as exc:
                print(f"[WARN] {host} funding 拉取失败: {exc}")

        for name, fn in (("OKX", _fetch_okx_funding_history), ("Bybit", _fetch_bybit_funding_history)):
            try:
                rates = fn(start_ms, end_ms)
                if rates:
                    merged.update(rates)
                    print(f"[INFO] funding 切换 {name} 成功 (累计 {len(merged)} 天)")
                    return merged
            except Exception as exc:
                print(f"[WARN] {name} funding 拉取失败: {exc}")

    if merged:
        print(f"[WARN] 复用历史费率缓存 ({len(merged)} 天)")
        return merged
    print("[WARN] 所有费率源均不可用，funding 暂为空")
    return {}


def rolling_percentile(
    values: list[float | None],
    idx: int,
    window: int = 365,
    min_periods: int = 30,
) -> float | None:
    cur = values[idx]
    if cur is None:
        return None
    hist = [v for v in values[max(0, idx - window + 1): idx + 1] if v is not None]
    if len(hist) < min_periods:
        return None
    le = sum(1 for v in hist if v <= cur)
    return round(le / len(hist), 4)


def rolling_mean(values: list[float | None], idx: int, window: int = 7) -> float | None:
    hist = [v for v in values[max(0, idx - window + 1): idx + 1] if v is not None]
    if not hist:
        return None
    return round(sum(hist) / len(hist), 6)


def load_snapshot() -> dict:
    if not SNAP_PATH.exists():
        return {}
    try:
        return json.loads(SNAP_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def main() -> None:
    existing_rows = _load_existing_rows()
    klines = fetch_binance_1d_10y(existing_rows)
    fg_map = fetch_fg_history(existing_rows)
    dates = sorted(klines.keys())

    valid_open_ms = [klines[d]["open_ms"] for d in dates if klines[d]["open_ms"] > 0]
    start_ms = min(valid_open_ms) if valid_open_ms else 0
    end_ms = (max(valid_open_ms) + 86_400_000) if valid_open_ms else 0
    funding_map = fetch_funding_history(start_ms, end_ms, existing_rows)

    snap = load_snapshot()
    snap_date = snap.get("as_of")

    closes = [klines[d]["close"] for d in dates]
    raw_funding = [funding_map.get(d) for d in dates]
    funding_7d = [rolling_mean(raw_funding, i, 7) for i in range(len(dates))]
    funding_pct_1y = [rolling_percentile(funding_7d, i, 365) for i in range(len(dates))]

    result: list[dict] = []
    mvrv_proxies: list[float | None] = []
    mvrv_devs_365d: list[float | None] = []
    running_peak = 0.0

    for i, d in enumerate(dates):
        c = closes[i]
        running_peak = max(running_peak, c)
        dd_from_peak = round((c / running_peak - 1.0), 4) if running_peak > 0 else 0.0

        win_200w = closes[max(0, i - 1399): i + 1]
        dma200w = sum(win_200w) / len(win_200w)

        win_365d = closes[max(0, i - DEV_MA_WINDOW + 1): i + 1]
        dma365 = sum(win_365d) / len(win_365d)
        mvrv_dev_365d = round(c / max(dma365, 1.0), 4) if len(win_365d) >= 60 else None
        mvrv_devs_365d.append(mvrv_dev_365d)

        mom_30d = (c / closes[i - 30] - 1.0) if i >= 30 else None
        mom_90d = (c / closes[i - 90] - 1.0) if i >= 90 else None

        mvrv_proxy = round(math.log(max(c, 1.0) / max(dma200w, 1.0)) * 2.2 + 1.0, 3)
        mvrv_proxies.append(mvrv_proxy)

        row = {
            "date": d,
            "close": round(c, 2),
            "dma200w": round(dma200w, 2),
            "dma365": round(dma365, 2),
            "dd_from_peak": dd_from_peak,
            "fg": fg_map.get(d),
            "funding": raw_funding[i],
            "funding_7d": funding_7d[i],
            "funding_pct_1y": funding_pct_1y[i],
            "mom_30d": round(mom_30d, 4) if mom_30d is not None else None,
            "mom_90d": round(mom_90d, 4) if mom_90d is not None else None,
            "mvrv_proxy": mvrv_proxy,
            "mvrv_proxy_pct": None,
            "mvrv_dev_365d": mvrv_dev_365d,
            "mvrv_dev_365d_pct": None,
            "valuation_top_signal": False,
            "top_signal_reason": None,
            "mvrv_z": None,
            "lth_trend_30d_pct": None,
            "miner_recovering": None,
            "retail_mania_flag": None,
            "is_real_snapshot": False,
        }

        if snap_date == d:
            row["mvrv_z"] = snap.get("mvrv_z")
            row["lth_trend_30d_pct"] = snap.get("lth_trend_30d_pct")
            row["miner_recovering"] = snap.get("miner_capitulation_recovering")
            row["retail_mania_flag"] = snap.get("retail_mania_flag")
            row["is_real_snapshot"] = True

        result.append(row)

    for i, r in enumerate(result):
        proxy_pct = rolling_percentile(mvrv_proxies, i, window=MVRV_PCT_WINDOW, min_periods=30)
        dev_pct = rolling_percentile(mvrv_devs_365d, i, window=MVRV_PCT_WINDOW, min_periods=30)
        r["mvrv_proxy_pct"] = proxy_pct
        r["mvrv_dev_365d_pct"] = dev_pct

        dev_val = r["mvrv_dev_365d"]
        fg_val = r["fg"]
        mom30 = r["mom_30d"]
        mom90 = r["mom_90d"]
        near_peak = (r["dd_from_peak"] is None) or (r["dd_from_peak"] >= -0.20)

        hit_dev_pct = dev_pct is not None and dev_pct >= 0.92 and near_peak
        hit_proxy_pct = proxy_pct is not None and proxy_pct >= 0.94 and near_peak
        hit_dev_abs = dev_val is not None and dev_val >= 1.95
        hit_overheat_combo = (
            near_peak
            and (dev_val is not None and dev_val >= 1.70)
            and (fg_val is not None and fg_val >= 78)
            and ((mom30 is not None and mom30 >= 0.25) or (mom90 is not None and mom90 >= 0.55))
        )

        reasons = []
        if hit_dev_pct:
            reasons.append("dev365_pct>=0.92")
        if hit_proxy_pct:
            reasons.append("proxy_pct>=0.94")
        if hit_dev_abs:
            reasons.append("dev365>=1.95")
        if hit_overheat_combo:
            reasons.append("overheat_combo")

        r["valuation_top_signal"] = bool(reasons)
        r["top_signal_reason"] = "+".join(reasons) if reasons else None

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")

    funding_valid = sum(1 for r in result if r["funding"] is not None)
    hit_2021 = sum(1 for r in result if r["date"].startswith("2021-") and r["valuation_top_signal"])
    check_2023 = next((r["valuation_top_signal"] for r in result if r["date"] == "2023-11-07"), None)
    print(
        f"Saved {len(result)} days -> {OUT_PATH} "
        f"({result[0]['date']} ~ {result[-1]['date']}), "
        f"funding_days={funding_valid}, 2021_top_hits={hit_2021}, 2023-11-07_top={check_2023}"
    )


if __name__ == "__main__":
    main()
