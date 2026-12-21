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


def fetch_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_binance_1d_10y() -> dict[str, dict]:
    """分页拉取约 3650 天 BTCUSDT 日线。"""
    end_ms = int(time.time() * 1000)
    collected: list = []
    seen_opens: set[int] = set()

    while len(collected) < TARGET_DAYS + 1400:
        batch = fetch_json(
            f"https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1d&limit=1000&endTime={end_ms}"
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
    out = {}
    for k in collected[-TARGET_DAYS:]:
        d = datetime.fromtimestamp(int(k[0]) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        out[d] = {"date": d, "open_ms": int(k[0]), "close": float(k[4])}
    return out


def fetch_fg_history() -> dict[str, int]:
    # alternative.me 历史接口通常最多返回全量可用日线（limit=0 取全部）
    data = fetch_json("https://api.alternative.me/fng/?limit=0&format=json")
    out = {}
    for item in data.get("data", []):
        d = datetime.fromtimestamp(int(item["timestamp"]), tz=timezone.utc).strftime("%Y-%m-%d")
        out[d] = int(item["value"])
    return out


def fetch_funding_history(start_ms: int, end_ms: int) -> dict[str, float]:
    buckets: dict[str, list[float]] = {}
    cursor = start_ms
    while cursor < end_ms:
        url = (
            "https://fapi.binance.com/fapi/v1/fundingRate"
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
    return {d: round(sum(v) / len(v), 6) for d, v in buckets.items()}


def rolling_percentile(values: list[float | None], idx: int, window: int = 365) -> float | None:
    cur = values[idx]
    if cur is None:
        return None
    hist = [v for v in values[max(0, idx - window + 1): idx + 1] if v is not None]
    if len(hist) < 30:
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
    klines = fetch_binance_1d_10y()
    fg_map = fetch_fg_history()
    dates = sorted(klines.keys())

    start_ms = klines[dates[0]]["open_ms"]
    end_ms = klines[dates[-1]]["open_ms"] + 86_400_000
    try:
        funding_map = fetch_funding_history(start_ms, end_ms)
    except Exception as exc:
        print(f"[WARN] funding 拉取失败: {exc}")
        funding_map = {}

    snap = load_snapshot()
    snap_date = snap.get("as_of")

    closes = [klines[d]["close"] for d in dates]
    raw_funding = [funding_map.get(d) for d in dates]
    funding_7d = [rolling_mean(raw_funding, i, 7) for i in range(len(dates))]
    funding_pct_1y = [rolling_percentile(funding_7d, i, 365) for i in range(len(dates))]

    result = []
    running_peak = 0.0
    for i, d in enumerate(dates):
        c = closes[i]
        running_peak = max(running_peak, c)
        dd_from_peak = round((c / running_peak - 1.0), 4) if running_peak > 0 else 0.0

        win = closes[max(0, i - 1399): i + 1]
        dma200w = sum(win) / len(win)
        mom_30d = (c / closes[i - 30] - 1.0) if i >= 30 else None
        mom_90d = (c / closes[i - 90] - 1.0) if i >= 90 else None
        mvrv_proxy = round(math.log(max(c, 1.0) / max(dma200w, 1.0)) * 2.2 + 1.0, 3)

        row = {
            "date": d,
            "close": round(c, 2),
            "dma200w": round(dma200w, 2),
            "dd_from_peak": dd_from_peak,
            "fg": fg_map.get(d),
            "funding": raw_funding[i],
            "funding_7d": funding_7d[i],
            "funding_pct_1y": funding_pct_1y[i],
            "mom_30d": round(mom_30d, 4) if mom_30d is not None else None,
            "mom_90d": round(mom_90d, 4) if mom_90d is not None else None,
            "mvrv_proxy": mvrv_proxy,
            "mvrv_proxy_pct": None,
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

    sorted_proxies = sorted(r["mvrv_proxy"] for r in result)
    n = max(1, len(sorted_proxies))
    for r in result:
        pos = sum(1 for x in sorted_proxies if x <= r["mvrv_proxy"])
        r["mvrv_proxy_pct"] = round(pos / n, 4)

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    print(f"Saved {len(result)} days -> {OUT_PATH} ({result[0]['date']} ~ {result[-1]['date']})")


if __name__ == "__main__":
    main()