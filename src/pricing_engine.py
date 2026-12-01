"""Core data-cleaning, spatial proximity, and dynamic pricing models."""

from __future__ import annotations

from pathlib import Path
import numpy as np
import pandas as pd

BASE_PRICE = 10.0
MIN_PRICE = 0.5 * BASE_PRICE
MAX_PRICE = 2.0 * BASE_PRICE

TRAFFIC_MAP = {"low": 0.0, "average": 0.5, "high": 1.0}
VEHICLE_MAP = {"cycle": 0.2, "bike": 0.5, "car": 1.0, "truck": 1.5}


def load_and_clean_data(csv_path: str | Path) -> pd.DataFrame:
    """Load parking telemetry CSV, deduplicate timestamps, and normalize features."""
    df = pd.read_csv(csv_path)
    df["Timestamp"] = pd.to_datetime(
        df["LastUpdatedDate"] + " " + df["LastUpdatedTime"],
        format="%d-%m-%Y %H:%M:%S",
    )
    df = (
        df.sort_values(["SystemCodeNumber", "Timestamp", "ID"])
        .drop_duplicates(subset=["SystemCodeNumber", "Timestamp"], keep="last")
        .reset_index(drop=True)
    )
    df["Date"] = df["Timestamp"].dt.date
    df["OccupancyRateRaw"] = df["Occupancy"] / df["Capacity"]
    df["OccupancyRate"] = np.clip(df["OccupancyRateRaw"], 0.0, 1.0)
    df["QueueNorm"] = np.clip(df["QueueLength"] / 15.0, 0.0, 1.0)
    df["TrafficScore"] = df["TrafficConditionNearby"].map(TRAFFIC_MAP).fillna(0.5)
    df["VehicleWeight"] = df["VehicleType"].map(VEHICLE_MAP).fillna(1.0)
    return df


def haversine_matrix_km(latitudes: np.ndarray, longitudes: np.ndarray) -> np.ndarray:
    """Compute pairwise great-circle distances in kilometers."""
    earth_radius_km = 6371.0
    lat_rad = np.radians(latitudes)[:, None]
    lon_rad = np.radians(longitudes)[:, None]
    dlat = lat_rad - lat_rad.T
    dlon = lon_rad - lon_rad.T
    a = (
        np.sin(dlat / 2.0) ** 2
        + np.cos(lat_rad) * np.cos(lat_rad.T) * np.sin(dlon / 2.0) ** 2
    )
    return 2.0 * earth_radius_km * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def build_distance_df(df: pd.DataFrame) -> pd.DataFrame:
    """Build a DataFrame of pairwise distances (km) indexed by SystemCodeNumber."""
    lots_meta = df.groupby("SystemCodeNumber")[["Latitude", "Longitude"]].first()
    lot_names = lots_meta.index.tolist()
    dist_km = haversine_matrix_km(
        lots_meta["Latitude"].to_numpy(),
        lots_meta["Longitude"].to_numpy(),
    )
    return pd.DataFrame(dist_km, index=lot_names, columns=lot_names)


def compute_model1_prices(
    df: pd.DataFrame,
    alpha: float = 0.80,
    base_price: float = BASE_PRICE,
    min_price: float = MIN_PRICE,
    max_price: float = MAX_PRICE,
) -> pd.Series:
    """Model 1: Daily-reset linear pricing based on occupancy rate."""
    ordered = df.sort_values(["SystemCodeNumber", "Timestamp"])
    prices = []
    prev_day_key = None
    current = base_price

    for row in ordered.itertuples(index=False):
        day_key = (row.SystemCodeNumber, row.Date)
        if day_key != prev_day_key:
            current = base_price
            prev_day_key = day_key
        else:
            current = float(np.clip(current + alpha * row.OccupancyRate, min_price, max_price))
        prices.append(round(current, 2))

    return pd.Series(prices, index=ordered.index).reindex(df.index)


def compute_model2_prices(
    df: pd.DataFrame,
    alpha: float = 1.60,
    beta: float = 0.80,
    gamma: float = 0.25,
    delta: float = 0.35,
    epsilon: float = 0.30,
    lam: float = 0.75,
    ema_eta: float = 0.45,
    base_price: float = BASE_PRICE,
    min_price: float = MIN_PRICE,
    max_price: float = MAX_PRICE,
) -> tuple[pd.DataFrame, float, float]:
    """Model 2: Tanh-normalized multi-factor demand pricing with EMA smoothing."""
    out = df.sort_values(["SystemCodeNumber", "Timestamp"]).reset_index(drop=True)
    out["RawDemand"] = (
        alpha * out["OccupancyRate"]
        + beta * out["QueueNorm"]
        - gamma * out["TrafficScore"]
        + delta * out["IsSpecialDay"]
        + epsilon * (out["VehicleWeight"] / 1.5)
    )
    d_center = float(out["RawDemand"].median())
    d_scale = float(out["RawDemand"].std() * 1.5) or 1.0
    out["NormalizedDemand"] = np.tanh((out["RawDemand"] - d_center) / d_scale)
    out["Target_Model2"] = np.clip(
        base_price * (1.0 + lam * out["NormalizedDemand"]),
        min_price,
        max_price,
    )

    smoothed = []
    prev_lot = None
    ema_price = base_price
    for row in out.itertuples(index=False):
        if row.SystemCodeNumber != prev_lot:
            ema_price = float(row.Target_Model2)
            prev_lot = row.SystemCodeNumber
        else:
            ema_price = (1.0 - ema_eta) * ema_price + ema_eta * float(row.Target_Model2)
        smoothed.append(round(float(np.clip(ema_price, min_price, max_price)), 2))

    out["Price_Model2"] = smoothed
    return out, d_center, d_scale


def compute_model3_prices(
    df: pd.DataFrame,
    dist_df: pd.DataFrame | None = None,
    radius_km: float = 1.0,
    min_price: float = MIN_PRICE,
    max_price: float = MAX_PRICE,
) -> pd.DataFrame:
    """Model 3: Spatial inverse-distance competitive pricing and congestion rerouting."""
    out = df.copy()
    if dist_df is None:
        dist_df = build_distance_df(out)

    out["TimeSlot"] = out["Timestamp"].dt.round("30min")
    slot_prices = out.pivot_table(
        index="TimeSlot", columns="SystemCodeNumber", values="Price_Model2", aggfunc="last"
    )
    slot_occ = out.pivot_table(
        index="TimeSlot", columns="SystemCodeNumber", values="OccupancyRate", aggfunc="last"
    )
    price_lookup = {ts: row.dropna().to_dict() for ts, row in slot_prices.iterrows()}
    occ_lookup = {ts: row.dropna().to_dict() for ts, row in slot_occ.iterrows()}

    neighbors = {}
    for lot in dist_df.index:
        nbrs = dist_df.loc[lot]
        nbrs = nbrs[(nbrs.index != lot) & (nbrs <= radius_km)]
        neighbors[lot] = list(zip(nbrs.index.tolist(), nbrs.values.tolist()))

    comp_avgs, p3_values, reroutes = [], [], []
    for row in out.itertuples(index=False):
        lot = row.SystemCodeNumber
        ts = row.TimeSlot
        own_p = float(row.Price_Model2)
        p_dict = price_lookup.get(ts, {})
        o_dict = occ_lookup.get(ts, {})

        valid_nbrs = [
            (n_lot, d_km)
            for n_lot, d_km in neighbors.get(lot, [])
            if n_lot in p_dict and n_lot in o_dict
        ]
        if not valid_nbrs:
            comp_avgs.append(own_p)
            p3_values.append(own_p)
            reroutes.append("None")
            continue

        weights = np.array([1.0 / (d + 0.05) for _, d in valid_nbrs])
        nbr_prices = np.array([p_dict[n_lot] for n_lot, _ in valid_nbrs])
        comp_avg = float(np.sum(nbr_prices * weights) / np.sum(weights))
        comp_avgs.append(round(comp_avg, 2))

        cheaper_avail = [
            (n_lot, p_dict[n_lot], d_km)
            for n_lot, d_km in valid_nbrs
            if o_dict[n_lot] < 0.85 and p_dict[n_lot] < own_p
        ]
        if row.OccupancyRate >= 0.85 and cheaper_avail:
            best_lot, best_p, best_d_km = min(cheaper_avail, key=lambda x: x[1])
            reroutes.append(f"Reroute -> {best_lot} (${best_p:.2f}, {best_d_km * 1000:.0f}m)")
            p3 = own_p - 0.15 * max(0.0, own_p - best_p)
        elif comp_avg > own_p:
            reroutes.append("None")
            p3 = own_p + 0.25 * (comp_avg - own_p)
        else:
            reroutes.append("None")
            p3 = own_p - 0.10 * (own_p - comp_avg)

        p3_values.append(round(float(np.clip(p3, min_price, max_price)), 2))

    out["CompetitorAvgPrice"] = comp_avgs
    out["Price_Model3"] = p3_values
    out["RerouteSuggestion"] = reroutes
    return out


def compute_evaluation_metrics(
    df: pd.DataFrame, base_price: float = BASE_PRICE
) -> dict[str, float | int]:
    """Compute smoothness, elasticity, rerouting savings, and revenue proxy lift."""
    ordered = df.sort_values(["SystemCodeNumber", "Timestamp"])
    d_raw = float(ordered.groupby("SystemCodeNumber")["Target_Model2"].diff().abs().mean())
    d_m2 = float(ordered.groupby("SystemCodeNumber")["Price_Model2"].diff().abs().mean())
    d_m3 = float(ordered.groupby("SystemCodeNumber")["Price_Model3"].diff().abs().mean())

    rerouted = ordered[ordered["RerouteSuggestion"] != "None"].copy()
    if len(rerouted) > 0:
        alt_prices = rerouted["RerouteSuggestion"].str.extract(r"\(\$(\d+\.\d+),")[0].astype(float)
        avg_savings = float((rerouted["Price_Model2"] - alt_prices).mean())
    else:
        avg_savings = 0.0

    rev_static = float((ordered["Occupancy"] * base_price).sum())
    rev_m2 = float((ordered["Occupancy"] * ordered["Price_Model2"]).sum())
    rev_m3 = float((ordered["Occupancy"] * ordered["Price_Model3"]).sum())

    return {
        "rows": int(len(ordered)),
        "jitter_reduction_m2_pct": round((1.0 - d_m2 / d_raw) * 100.0, 2) if d_raw else 0.0,
        "jitter_reduction_m3_pct": round((1.0 - d_m3 / d_raw) * 100.0, 2) if d_raw else 0.0,
        "reroute_count": int(len(rerouted)),
        "avg_reroute_savings": round(avg_savings, 2),
        "revenue_lift_m2_pct": round((rev_m2 / rev_static - 1.0) * 100.0, 2) if rev_static else 0.0,
        "revenue_lift_m3_pct": round((rev_m3 / rev_static - 1.0) * 100.0, 2) if rev_static else 0.0,
    }
