import numpy as np
import pandas as pd
import matplotlib.pyplot as plt

csv_path = "ema921.csv"
df = pd.read_csv(csv_path)

# Convert all non-id columns to numeric where possible
id_cols = {"ticker", "error"}
cols_to_try = [c for c in df.columns if c not in id_cols]

for c in cols_to_try:
    df[c] = pd.to_numeric(df[c], errors="coerce")

# Compute mean of every int/float column EXCEPT profit_factor
numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
numeric_cols = [c for c in numeric_cols if c != "profit_factor"]

means = df[numeric_cols].mean(skipna=True)

# Pretty print
mean_table = (
    means.to_frame(name="mean")
         .reset_index()
         .rename(columns={"index": "column"})
)

print(mean_table.to_string(index=False))


#plotting
# 2. Clean 'error' column if it exists
if "error" in df.columns:
    df["error"] = df["error"].astype(str).str.strip()
    df = df[(df["error"] == "") | (df["error"].isna()) | (df["error"] == "nan")].copy()

# 3. Convert numeric columns (coerce bad values to NaN)
numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
# Also try to convert object columns that might be numeric
for c in df.columns:
    if c not in numeric_cols and c != "ticker" and c != "error":
        df[c] = pd.to_numeric(df[c], errors="coerce")

# Re-identify numeric columns
numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()

# 4. Handle profit_factor separately (it has inf values)
# We exclude it from the "averages" list as requested, or just skip it in loop
cols_to_avg = [c for c in numeric_cols if c != "profit_factor"]

# 5. Compute mean of every int/float column (ignoring NaN/Inf)
# Note: profit_factor is inf, so its mean would be inf or nan unless handled.
# We'll just exclude it from the printed table per your request.
means = df[cols_to_avg].replace([np.inf, -np.inf], np.nan).mean(skipna=True)

# 6. Print averages
print("\n=== Averages (excluding profit_factor) ===")
print(means.to_frame(name="mean").reset_index().rename(columns={"index": "column"}).to_string(index=False))

# 7. Draw mean +/- std deviation graph for each value with respect to tickers?
# "draw a mean shadard deviation graph of each value with respect to tickers"
# usually means plotting the value per ticker, or summarizing distribution.
# Since there are 500 tickers, a bar chart of every ticker is messy.
# Instead, we will plot the distribution (Mean +/- Std Dev) across all tickers for each metric.

import os
os.makedirs("plots_stats", exist_ok=True)

stats = df[cols_to_avg].replace([np.inf, -np.inf], np.nan).agg(["mean", "std"]).T
stats["lower"] = stats["mean"] - stats["std"]
stats["upper"] = stats["mean"] + stats["std"]

# Plot 1: Summary of Mean +/- Std Dev for each metric (normalized or separate?)
# Since units differ vastly (price vs percent vs counts), we plot them separately or grouped.

for col in cols_to_avg:
    # We'll plot the values for all tickers as a scatter/line, and show mean+std lines
    plt.figure(figsize=(10, 5))
    
    # Drop NaNs for plotting
    valid_data = df[[col]].replace([np.inf, -np.inf], np.nan).dropna()
    y_values = valid_data[col].values
    x_values = range(len(y_values))
    
    mean_val = y_values.mean()
    std_val = y_values.std()
    
    plt.plot(x_values, y_values, 'o', alpha=0.5, label="Ticker Value")
    plt.axhline(mean_val, color='r', linestyle='-', linewidth=2, label=f"Mean: {mean_val:.2f}")
    plt.axhline(mean_val + std_val, color='g', linestyle='--', label=f"+1 Std Dev")
    plt.axhline(mean_val - std_val, color='g', linestyle='--', label=f"-1 Std Dev")
    
    plt.title(f"{col} across tickers")
    plt.xlabel("Ticker Index")
    plt.ylabel(col)
    plt.legend()
    plt.tight_layout()
    plt.savefig(f"plots_stats/{col}_scatter_mean_std.png")
    plt.close()

print("\nGraphs saved in 'plots_stats' folder.")