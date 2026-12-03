"""Reproduce the two RMSE comparisons from the synthetic, fixed-lead wind case."""

import csv
import math
from pathlib import Path


def rmse(errors):
    return math.sqrt(sum(error * error for error in errors) / len(errors))


def main():
    control = {}
    trial = {}
    seen = set()
    path = Path(__file__).with_name("synthetic_wind.csv")
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            key = (row["station"], row["valid_utc"])
            if key in seen:
                raise ValueError(f"Duplicate station and valid time: {key}")
            seen.add(key)
            if row["observed_mps"]:
                observed = float(row["observed_mps"])
                for field, errors in [("control_mps", control), ("trial_mps", trial)]:
                    if row[field]:
                        errors[key] = float(row[field]) - observed

    paired = sorted(control.keys() & trial.keys())
    if not paired:
        raise ValueError("No common station and valid time with observations")
    print("Forecast lead: 12 h; RMSE in m/s")
    print(f"Available: control n={len(control)}, RMSE={rmse(control.values()):.2f}; "
          f"trial n={len(trial)}, RMSE={rmse(trial.values()):.2f}")
    print(f"Paired: n={len(paired)}, control RMSE={rmse([control[k] for k in paired]):.2f}, "
          f"trial RMSE={rmse([trial[k] for k in paired]):.2f}")
    for station, valid in paired:
        print(f"  paired: {station} {valid}")
    for station, valid in sorted(control.keys() ^ trial.keys()):
        available = "control" if (station, valid) in control else "trial"
        print(f"  {available} only: {station} {valid}")


if __name__ == "__main__":
    main()
