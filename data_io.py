"""Load the research dataset.

Daily: Coin Metrics community daily (2010 -> its last day) spliced with Binance BTCUSDT daily (gap fill).
Volume: Binance BTC volume x close, rescaled to Coin Metrics' "reported spot" scale with the median ratio
over the last `k_window` overlapping days (the scale drifts over the years, so a local ratio is used).
"""
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
D = ROOT / "data"                                   # live data, refreshed by fetch_data.py
SNAPSHOT = D / "snapshot_20261207"                  # frozen inputs of the original chat analysis


def load_daily(data_dir=D, k_window: int = 30) -> pd.DataFrame:
    data_dir = Path(data_dir)
    cm = pd.read_csv(data_dir / "coinmetrics_btc.csv",
                     usecols=["time", "PriceUSD", "volume_reported_spot_usd_1d", "CapMVRVCur"],
                     parse_dates=["time"]).set_index("time")
    cm = cm.rename(columns={"PriceUSD": "close", "volume_reported_spot_usd_1d": "volume_usd",
                            "CapMVRVCur": "mvrv"}).dropna(subset=["close"])
    b = load_binance_daily(data_dir)
    b["bvol_usd"] = b["volume"] * b["close"]
    ov = cm.join(b, how="inner", rsuffix="_b").tail(k_window)
    k = float((ov["volume_usd"] / ov["bvol_usd"]).median())        # CM-reported / Binance USD volume
    last_cm = cm.index.max()
    gap = b.loc[b.index > last_cm, ["close", "bvol_usd", "high", "low"]].copy()
    gap["volume_usd"] = gap.pop("bvol_usd") * k
    df = pd.concat([cm[["close", "volume_usd", "mvrv"]], gap], axis=0).sort_index()
    df["src"] = np.where(df.index <= last_cm, "coinmetrics", "binance")
    df.attrs["vol_scale_k"] = k
    df.attrs["splice_date"] = str(last_cm.date())
    return df


def load_binance_daily(data_dir=D) -> pd.DataFrame:
    return pd.read_csv(Path(data_dir) / "binance_1d.csv", parse_dates=["date"]).set_index("date")


def load_intraday(path, hours: int) -> pd.DataFrame:
    """Binance candles saved as time='YYYY-mm-dd HH' (UTC open time). Adds ts (open) and end (close) columns."""
    x = pd.read_csv(path)
    x["ts"] = pd.to_datetime(x["time"], format="%Y-%m-%d %H").dt.tz_localize("UTC")
    x["end"] = x["ts"] + pd.Timedelta(hours=hours)
    return x
