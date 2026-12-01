"""Unit and integration tests for the dynamic parking pricing engine."""

from pathlib import Path
import numpy as np
import pandas as pd

from src.pricing_engine import (
    MAX_PRICE,
    MIN_PRICE,
    build_distance_df,
    compute_evaluation_metrics,
    compute_model1_prices,
    compute_model2_prices,
    compute_model3_prices,
    haversine_matrix_km,
    load_and_clean_data,
)


def _sample_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ID": [1, 2, 3, 4],
            "SystemCodeNumber": ["LOT_A", "LOT_A", "LOT_B", "LOT_ISOLATED"],
            "Capacity": [100, 100, 100, 100],
            "Latitude": [26.1445, 26.1445, 26.1450, 20.0000],
            "Longitude": [91.7362, 91.7362, 91.7365, 78.0000],
            "Occupancy": [50, 95, 20, 60],
            "VehicleType": ["car", "truck", "cycle", "bike"],
            "TrafficConditionNearby": ["low", "high", "low", "average"],
            "QueueLength": [1, 10, 0, 3],
            "IsSpecialDay": [0, 1, 0, 0],
            "LastUpdatedDate": ["04-10-2016"] * 4,
            "LastUpdatedTime": ["08:00:00", "08:30:00", "08:30:00", "08:30:00"],
        }
    )


def test_haversine_matrix_properties():
    lats = np.array([26.1445, 26.1450, 20.0000])
    lons = np.array([91.7362, 91.7365, 78.0000])
    dist = haversine_matrix_km(lats, lons)

    assert dist.shape == (3, 3)
    assert np.allclose(np.diag(dist), 0.0)
    assert np.allclose(dist, dist.T)
    assert dist[0, 1] < 0.1  # nearby lots within 100m
    assert dist[0, 2] > 1500.0  # outlier > 1,500 km away


def test_cleaning_clips_over_capacity_and_deduplicates(tmp_path: Path):
    df = _sample_df()
    # Add duplicate timestamp with higher occupancy and an over-capacity reading
    dup = df.iloc[[0]].copy()
    dup["ID"] = 99
    dup["Occupancy"] = 120
    csv_path = tmp_path / "sample.csv"
    pd.concat([df, dup], ignore_index=True).to_csv(csv_path, index=False)

    cleaned = load_and_clean_data(csv_path)
    assert len(cleaned) == 4
    lot_a_first = cleaned[(cleaned["SystemCodeNumber"] == "LOT_A") & (cleaned["ID"] == 99)]
    assert len(lot_a_first) == 1
    assert lot_a_first["OccupancyRate"].iloc[0] == 1.0
    assert not cleaned[["TrafficScore", "VehicleWeight"]].isna().any().any()


def test_models_bounds_and_rerouting(tmp_path: Path):
    csv_path = tmp_path / "sample.csv"
    _sample_df().to_csv(csv_path, index=False)

    df = load_and_clean_data(csv_path)
    df["Price_Model1"] = compute_model1_prices(df)
    df, _, _ = compute_model2_prices(df)
    dist_df = build_distance_df(df)
    df = compute_model3_prices(df, dist_df=dist_df, radius_km=1.0)

    for col in ["Price_Model1", "Price_Model2", "Price_Model3"]:
        assert (df[col] >= MIN_PRICE).all()
        assert (df[col] <= MAX_PRICE).all()

    # Overburdened LOT_A at 08:30 (95% occ) should reroute to cheaper available LOT_B (20% occ)
    lot_a_peak = df[(df["SystemCodeNumber"] == "LOT_A") & (df["Occupancy"] == 95)].iloc[0]
    assert lot_a_peak["RerouteSuggestion"].startswith("Reroute -> LOT_B")

    # Isolated lot keeps its Model 2 price and emits no reroute
    isolated = df[df["SystemCodeNumber"] == "LOT_ISOLATED"].iloc[0]
    assert isolated["Price_Model3"] == isolated["Price_Model2"]
    assert isolated["RerouteSuggestion"] == "None"


def test_full_dataset_integration():
    dataset_path = Path("dataset.csv")
    assert dataset_path.exists()

    df = load_and_clean_data(dataset_path)
    df["Price_Model1"] = compute_model1_prices(df)
    df, _, _ = compute_model2_prices(df)
    df = compute_model3_prices(df)
    metrics = compute_evaluation_metrics(df)

    assert metrics["rows"] == 18282
    assert metrics["reroute_count"] == 1639
    assert metrics["jitter_reduction_m3_pct"] > 40.0
    assert metrics["revenue_lift_m3_pct"] > 0.0
