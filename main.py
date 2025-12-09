import os
import pandas as pd
from typing import List
import logging
import numpy as np
import pprint
import sys
import tqdm
import seaborn as sns
import matplotlib.pyplot as plt
from concurrent.futures import ProcessPoolExecutor

logging.basicConfig(level=logging.INFO)

market_status_codes_open = {
    "AQEU": [5308427],
    "XMAD": [5832713, 5832756],
    "CEUX": [12255233],
    "TQEX": [7608181]
}

def extract_order_book_gz_files(directory: str) -> List:
    """
    List all .gz files in the given directory and its subdirectories.
    Params:
      - directory: The root directory to search.
    Returns:
        - A list of paths to .gz files.
    """
    order_book_files = []
    for root, _, files in os.walk(directory):
        for file in files:
            if file.endswith(".gz"):
                order_book_files.append(os.path.join(root, file))

    return order_book_files

def extract_info_from_file_name(file_name: str) -> dict:
    """
    Extract information from the given .gz file name.
    Params:
      - file_name: The name of the .gz file.
    Returns:
      - A dictionary with extracted information.
    """
    base_name = os.path.basename(file_name)
    parts = base_name.split('_')
    info = {
        "date": parts[1],
        "type": parts[0],
        "isin": parts[2],
        "ticker": parts[3],
        "mic": parts[4],
    }
    return info


def process_order_book_files(order_book_files: List, debug: bool = False) -> dict:
    """
    Process a list of order book files and organize them by ISIN and MIC.
    Removes ISINs that have less than two MICs.

    Params:
      - order_book_files: A list of paths to .gz files.
    Returns:
      - A dictionary organized by ISIN -> MIC -> file_type -> file_path
    """
    dictionary_to_fill = {}

    for file in order_book_files:
        info = extract_info_from_file_name(file)
        isin = info["isin"]
        file_type = info["type"]
        if file_type == "TRD":
            continue  # Skip trade files
        mic = info["mic"]
        if isin not in dictionary_to_fill:
            dictionary_to_fill[isin] = {}
        if mic not in dictionary_to_fill[isin]:
            dictionary_to_fill[isin][mic] = {}
        dictionary_to_fill[isin][mic][file_type] = file

    # Verify that every ISIN has more than one MIC if not display a warning and remove it from the dictionary
    for isin in list(dictionary_to_fill.keys()):
        if len(dictionary_to_fill[isin]) < 2:
            if debug:
                logging.warning(f"ISIN {isin} has less than two MICs. Removing from dictionary.")
            del dictionary_to_fill[isin]

    return dictionary_to_fill

def clean_vendor_magic_numbers(df: pd.DataFrame, debug: bool = False) -> pd.DataFrame:
    """
    Clean vendor-specific magic numbers from the DataFrame. When px_ask_0 has the values of:
        - 666666.666
        - 999999.999
        - 999999.989
        - 999999.988
        - 999999.979
        - 999999.123

    Params:
      - df: A pandas DataFrame to clean.
    Returns:
      - A cleaned pandas DataFrame.
    """
    magic_numbers = {666666.666, 999999.999, 999999.989, 999999.988, 999999.979, 999999.123}
    df_cleaned = df[~df["px_ask_0"].isin(magic_numbers)].copy()
    if debug:
        num_removed = len(df) - len(df_cleaned)
        logging.info(f"Removed {num_removed} rows with vendor magic numbers.")

    return df_cleaned

def clean_qte_dataframe(qte: pd.DataFrame, sts: pd.DataFrame, mic: str) -> pd.DataFrame:
    """
    Clean the QTE dataframe by keeping only rows where the market is in an 'open/continuous trading'
    state according to the STS file.

    Steps:
      1. Sort both QTE and STS by epoch.
      2. Filter STS to the given MIC (and optionally ISIN if needed).
      3. For each QTE timestamp, attach the latest known market_trading_status from STS
         at or before that time (piecewise-constant status).
      4. Keep only those QTE rows whose status is one of the 'open' codes for that MIC.
    """

    # 0) Defensive copies + sort by epoch
    qte_sorted = qte.sort_values("epoch").copy()
    sts_sorted = sts.sort_values("epoch").copy()

    # Keep only relevant columns epoch + market_trading_status
    sts_mic = sts_sorted[["epoch", "mic", "market_trading_status"]].copy()


    # 1) Align each QTE row with the latest STS status at or before its epoch
    #    direction="backward" means: for each qte.epoch, find the last sts.epoch <= qte.epoch
    qte_with_status = pd.merge_asof(
        qte_sorted,
        sts_mic,
        on="epoch",
        direction="backward"
    )


    # 2) Drop QTE rows that have no associated market status (before first STS row)
    qte_with_status = qte_with_status.dropna(subset=["market_trading_status"])

    # 3) Keep only QTE rows where market_trading_status is one of the "open" codes for this MIC
    open_codes = set(market_status_codes_open.get(mic, []))

    qte_open = qte_with_status[
        qte_with_status["market_trading_status"].isin(open_codes)
    ].copy()

    # Drop the helper column since we no longer need it
    qte_open = qte_open.drop(columns=["market_trading_status"])

    return qte_open

def build_consolidated_tape(dictionary_to_fill: dict,debug: bool = False) -> pd.DataFrame:
    """
    Build a consolidated order book DataFrame from the provided dictionary.

    Params:
      - dictionary_to_fill: A dictionary organized by MIC -> file_type -> file_path
    Returns:
      - A consolidated pandas DataFrame.
    """

    mic_dataframes = {}
    last_epoch_by_mic = {}

    for mic in dictionary_to_fill:
        if debug:
            logging.info(f"Processing MIC: {mic}")
        file_info = dictionary_to_fill[mic]
        qte_file = file_info.get("QTE")
        if qte_file:
            # 1) Read QTE file
            df_raw = pd.read_csv(qte_file, compression='gzip',sep=';')
            df_raw = df_raw[["epoch", "px_bid_0", "qty_bid_0", "px_ask_0", "qty_ask_0"]].copy()

            # 2) Read STS file and clean QTE dataframe
            sts_file = file_info.get("STS")
            if sts_file is None:
                logging.warning(f"No STS file found for MIC {mic}. Skipping cleaning step.")
                raise ValueError(f"No STS file found for MIC {mic}. Cannot proceed without STS data.")
            sts_df = pd.read_csv(sts_file, compression='gzip', sep=';')

            # Clean vendor magic numbers
            df_raw = clean_vendor_magic_numbers(df_raw, debug=False)
            # Clean QTE dataframe based on STS market status
            df_clean = clean_qte_dataframe(df_raw, sts_df, mic)

            # 3) Keep only the columns we care about from the order book
            df_book = df_clean[["epoch", "px_bid_0", "qty_bid_0", "px_ask_0", "qty_ask_0"]].copy()

            # Order + remove duplicates by epoch, keeping the last occurrence
            df_book = df_book.sort_values("epoch")
            df_book = df_book.drop_duplicates(subset="epoch", keep="last")

            # Record last epoch for this MIC
            last_epoch_by_mic[mic] = df_book["epoch"].max()

            df_book.rename(columns={
                "px_bid_0": f"px_bid_0_{mic}",
                "qty_bid_0": f"qty_bid_0_{mic}",
                "px_ask_0": f"px_ask_0_{mic}",
                "qty_ask_0": f"qty_ask_0_{mic}"
            }, inplace=True)

            mic_dataframes[mic] = df_book

    # Consolidate all MIC dataframes
    dfs = [df.set_index("epoch") for df in mic_dataframes.values()]
    tape_consolidated = pd.concat(dfs, axis=1)
    tape_consolidated = tape_consolidated.sort_index().ffill()

    # 4) Set to NaN any data beyond the last known epoch for each MIC
    for mic, last_epoch in last_epoch_by_mic.items():
        cols = [
            f"px_bid_0_{mic}",
            f"qty_bid_0_{mic}",
            f"px_ask_0_{mic}",
            f"qty_ask_0_{mic}",
        ]
        tape_consolidated.loc[tape_consolidated.index > last_epoch, cols] = np.nan

    return tape_consolidated

def arbitrage_opportunities(consolidated_df: pd.DataFrame) -> pd.DataFrame:
    """
    Identify arbitrage opportunities in the consolidated order book DataFrame.

    Params:
      - consolidated_df: A consolidated pandas DataFrame.
    Returns:
        - A DataFrame with identified arbitrage opportunities adding the following columns:
            - global_max_bid: The highest bid price across all MICs.
            - global_min_ask: The lowest ask price across all MICs.
            - arbitrage_opportunity: A boolean flag indicating if an arbitrage opportunity exists at that timestamp.
            - new_opportunity: A boolean flag indicating if a new arbitrage opportunity has started
    """

    df = consolidated_df.sort_index().copy()  # ensure time order, avoid side-effects

    # 1) Identify bid/ask columns
    bid_cols = [col for col in df.columns if col.startswith("px_bid_0_")]
    ask_cols = [col for col in df.columns if col.startswith("px_ask_0_")]

    # 2) Global best prices across mics
    df["global_max_bid"] = df[bid_cols].max(axis=1)
    df["global_min_ask"] = df[ask_cols].min(axis=1)

    # 3) Pointwise arbitrage flag (snapshot-level)
    df["arbitrage_opportunity"] = df["global_max_bid"] > df["global_min_ask"]

    # 4) Rising edge: True only when an opportunity *starts*
    df["arbitrage_prev"] = df["arbitrage_opportunity"].shift(1, fill_value=False)
    df["new_opportunity"] = df["arbitrage_opportunity"] & ~df["arbitrage_prev"]

    return df

def compute_arbitrage_profits(consolidated_df: pd.DataFrame, debug: bool = False) -> pd.DataFrame:
    """
    Given a consolidated order book DataFrame that already contains:
      - global_max_bid
      - global_min_ask
      - new_opportunity (rising edge indicator)

    Return a DataFrame with ONE ROW PER TRADE (i.e. per new_opportunity),
    including venues, quantities and profit.
    """

    # 0) Start from a copy and filter to rows where we actually trade
    df = consolidated_df.copy()
    trades = df[df["new_opportunity"]].copy()

    if trades.empty:
        return trades

    # 1) Identify price columns (same as before, but now only on trades subset)
    bid_cols = [c for c in trades.columns if c.startswith("px_bid_0_")]
    ask_cols = [c for c in trades.columns if c.startswith("px_ask_0_")]

    # 2) For each trade row, find MICs for best bid / best ask
    trades["mic_max_bid"] = (
        trades[bid_cols]
        .idxmax(axis=1)                            # e.g. "px_bid_0_XMAD"
        .str.replace("px_bid_0_", "", regex=False)  # -> "XMAD"
    )

    trades["mic_min_ask"] = (
        trades[ask_cols]
        .idxmin(axis=1)                            # e.g. "px_ask_0_TQEX"
        .str.replace("px_ask_0_", "", regex=False)  # -> "TQEX"
    )

    # 3) Get corresponding quantities from those MICs, find the bid/ask qty columns for the best prices
    def get_bid_qty(row):
        mic = row["mic_max_bid"]
        col = f"qty_bid_0_{mic}"
        return row.get(col, np.nan)

    def get_ask_qty(row):
        mic = row["mic_min_ask"]
        col = f"qty_ask_0_{mic}"
        return row.get(col, np.nan)

    trades["bid_qty_max"] = trades.apply(get_bid_qty, axis=1)
    trades["ask_qty_min"] = trades.apply(get_ask_qty, axis=1)


    # 4) Trade quantity and spread
    trades["trade_qty"] = trades[["bid_qty_max", "ask_qty_min"]].min(axis=1)
    trades["spread"] = trades["global_max_bid"] - trades["global_min_ask"]

    # 5) Profit per trade (for this simplified model)
    trades["profit"] = trades["spread"] * trades["trade_qty"]


    if debug:
        # 6) Summary
        total_profit = trades["profit"].sum()
        num_trades = len(trades)
        logging.info(f"Number of distinct trades: {num_trades}")
        logging.info(f"Total profit from these trades: {total_profit:.2f}")

    return trades

def compute_arbitrage_profits_with_latency(consolidated_df: pd.DataFrame, latency_us: int, debug: bool = False) -> pd.DataFrame:
    """
    Simulate arbitrage trades with a given latency in microseconds, using real time.

    For each new_opportunity (rising edge) at epoch = t_signal:
      - compute target execution time t_exec_target = t_signal + latency_us
      - find the first snapshot with epoch >= t_exec_target
      - ALWAYS execute buy+sell there (if there is volume), even if spread <= 0
        profit = (max_bid - min_ask) * min(bid_qty, ask_qty)

    Returns:
      DataFrame with one row per trade (per new_opportunity), including
      detection time, execution time, venues, quantities and profit (can be negative).
    """
    df = consolidated_df.sort_index().copy()

    # 1) Identify arbitrage signal times
    signals = df[df["new_opportunity"]].copy()
    if signals.empty:
        return signals

    # 2) Identify price columns
    bid_cols = [c for c in df.columns if c.startswith("px_bid_0_")]
    ask_cols = [c for c in df.columns if c.startswith("px_ask_0_")]

    # 3) Find the mic for best bid / best ask at signal time
    df["mic_max_bid"] = pd.Series(index=df.index, dtype="object")
    df["mic_min_ask"] = pd.Series(index=df.index, dtype="object")

    valid_bid_rows = df[bid_cols].notna().any(axis=1)
    df.loc[valid_bid_rows, "mic_max_bid"] = (
        df.loc[valid_bid_rows, bid_cols]
        .idxmax(axis=1)  # aquí ya no hay all-NaN
        .str.replace("px_bid_0_", "", regex=False)
    )

    valid_ask_rows = df[ask_cols].notna().any(axis=1)
    df.loc[valid_ask_rows, "mic_min_ask"] = (
        df.loc[valid_ask_rows, ask_cols]
        .idxmin(axis=1)
        .str.replace("px_ask_0_", "", regex=False)
    )


    # 4) Prepare for fast time lookups
    index_values = df.index.to_numpy()
    n = len(df)

    trades = []

    for signal_epoch in signals.index:
        #4.1 Detection time t_signal
        t_signal = int(signal_epoch)

        #4.2 Target execution time
        t_exec_target = t_signal + latency_us

        #4.3 Find first index >= t_exec_target
        pos = index_values.searchsorted(t_exec_target, side='left')
        if pos >= n:
            continue  # No data at or after t_exec_target

        exec_epoch = index_values[pos]
        row_exec = df.iloc[pos]

        # Prices at execution time
        max_bid = row_exec["global_max_bid"]
        min_ask = row_exec["global_min_ask"]
        spread = max_bid - min_ask

        buy_mic = row_exec["mic_min_ask"]
        sell_mic = row_exec["mic_max_bid"]

        # Quantities at execution time
        bid_qty_col = f"qty_bid_0_{sell_mic}"
        ask_qty_col = f"qty_ask_0_{buy_mic}"

        bid_qty = row_exec.get(bid_qty_col, np.nan)
        ask_qty = row_exec.get(ask_qty_col, np.nan)

        # How much we can trade
        trade_qty = min(bid_qty, ask_qty)

        if np.isnan(trade_qty) or trade_qty <= 0:
            trade_qty = 0.0
            profit = 0.0
        else:
            profit = spread * trade_qty

        trades.append({
            "signal_epoch": signal_epoch,
            "exec_epoch": exec_epoch,
            "latency_us": latency_us,
            "max_bid": max_bid,
            "min_ask": min_ask,
            "spread": spread,
            "trade_qty": trade_qty,
            "profit": profit,
            "buy_mic": buy_mic,
            "sell_mic": sell_mic
        })

    if not trades:
        return pd.DataFrame(columns=[
            "signal_epoch", "exec_epoch", "latency_us", "max_bid",
            "min_ask", "spread", "trade_qty", "profit", "buy_mic", "sell_mic"
        ])

    trades_df = pd.DataFrame(trades).set_index("signal_epoch").sort_index()

    if not trades_df.empty:
        total_profit = trades_df["profit"].sum()
        num_trades = len(trades_df)
        if debug:
            logging.info(f"With latency {latency_us} ms: Number of trades: {num_trades}, Total profit: {total_profit:.2f}")

    return trades_df

def precompute_arbitrage_by_isin(
    dictionary_to_fill: dict,
    debug: bool = False
) -> dict:
    """
    Precompute consolidated tapes and arbitrage opportunities for each ISIN.

    Returns:
        dict[isin] -> arbitrage_df (output of arbitrage_opportunities)
    """
    precomputed = {}

    for isin, mic_dict in tqdm.tqdm(dictionary_to_fill.items(), desc="Precomputing Arbitrage by ISIN"):
        if debug:
            logging.info(f"[precompute] Processing ISIN: {isin}")

        consolidated_df = build_consolidated_tape(mic_dict, debug=debug)
        arbitrage_df = arbitrage_opportunities(consolidated_df)
        precomputed[isin] = arbitrage_df

    # Count how many opporunities were found in total
    total_opportunities = sum(
        arb_df["new_opportunity"].sum() for arb_df in precomputed.values()
    )
    print(f"Precomputation complete. Total arbitrage opportunities found across all ISINs: {total_opportunities}")
    return precomputed

def _total_profit_for_latency(args):
    """
    Helper for parallelization.
    args: (latency_us, precomputed_by_isin)

    Returns:
        (latency_us, total_profit)
    """
    latency_us, precomputed_by_isin = args
    total_profit = 0.0

    for _, arb_df in precomputed_by_isin.items():
        trades_df = compute_arbitrage_profits_with_latency(
            arb_df,
            latency_us=latency_us,
            debug=False
        )

        if trades_df.empty:
            continue

        total_profit += trades_df["profit"].sum()

    return latency_us, total_profit


def deliverable_1_money_table(
    precomputed_by_isin: dict,
    latencies_us: List[int],
    max_workers: int | None = None
) -> pd.DataFrame:
    """
    Deliverable 1 (versión paralela): 'Money Table'

    Paraleliza sobre las latencias usando ProcessPoolExecutor.

    precomputed_by_isin: dict[isin] -> arbitrage_df
    latencies_us: lista de latencias (en microsegundos)

    Returns:
        DataFrame indexado por latency_us con columna:
          - total_profit
    """
    # Preparamos las tareas: cada tarea lleva (latency_us, precomputed_by_isin)
    tasks = [(lat, precomputed_by_isin) for lat in latencies_us]

    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        # Usamos tqdm para ver progreso sobre las latencias
        results = list(
            tqdm.tqdm(
                executor.map(_total_profit_for_latency, tasks),
                total=len(tasks),
                desc="Computing Money Table (parallel)"
            )
        )

    # results es una lista de tuplas: (latency_us, total_profit)
    money_table = (
        pd.DataFrame(results, columns=["latency_us", "total_profit"])
        .set_index("latency_us")
        .sort_index()
    )
    return money_table

def deliverable_2_decay_chart(money_table: pd.DataFrame, title: str = None) -> None:
    """
    Deliverable 2: 'Decay Chart'

    Plot a line chart of total_profit vs latency_us from the Money Table.
    """
    plt.figure(figsize=(10, 6))

    # Convert latency to milliseconds for nicer axis, if quieres:
    x_ms = money_table.index / 1000.0  # microseconds -> milliseconds

    sns.lineplot(x=x_ms, y=money_table["total_profit"], marker='o')
    plt.title("Total Arbitrage Profit vs Latency")
    plt.xlabel("Latency (ms)")
    plt.ylabel("Total Realized Profit")
    plt.grid(True)
    plt.tight_layout()
    plt.savefig("report/arbitrage_decay_chart.png")
    plt.show()

def deliverable_3_top_opportunities(
    precomputed_by_isin: dict,
    latency_us: int = 0,
    top_n: int = 5,
    debug: bool = False
) -> pd.DataFrame:
    """
    Deliverable 3: Top opportunities at a given latency (default 0 µs),
    reusing precomputed arbitrage DataFrames per ISIN.

    precomputed_by_isin: dict[isin] -> arbitrage_df (output of arbitrage_opportunities)
    """
    rows = []

    for isin, arb_df in precomputed_by_isin.items():
        if debug:
            logging.info(f"[TopOpp latency={latency_us}] Processing ISIN: {isin}")

        trades_df = compute_arbitrage_profits_with_latency(
            arb_df,
            latency_us=latency_us,
            debug=debug
        )

        if trades_df.empty:
            total_profit = 0.0
        else:
            total_profit = trades_df["profit"].sum()

        rows.append({
            "isin": isin,
            "total_profit": total_profit,
        })

    top_df = (
        pd.DataFrame(rows)
        .set_index("isin")
        .sort_values("total_profit", ascending=False)
        .head(top_n)
    )

    return top_df


def profit_per_isin_at_latency(
    precomputed_by_isin: dict,
    latency_us: int = 0,
    debug: bool = False
) -> pd.DataFrame:
    """
    Compute total profit per ISIN at a given latency (default 0 µs).

    Returns:
        DataFrame indexed by ISIN with one column:
          - total_profit
    """
    rows = []

    for isin, arb_df in precomputed_by_isin.items():
        if debug:
            logging.info(f"[ProfitDist latency={latency_us}] ISIN: {isin}")

        trades_df = compute_arbitrage_profits_with_latency(
            arb_df,
            latency_us=latency_us,
            debug=debug
        )

        if trades_df.empty:
            total_profit = 0.0
        else:
            total_profit = trades_df["profit"].sum()

        rows.append({"isin": isin, "total_profit": total_profit})

    profits_df = (
        pd.DataFrame(rows)
        .set_index("isin")
        .sort_values("total_profit", ascending=False)
    )

    return profits_df

def find_outlier_isins_IQR(
    profits_df: pd.DataFrame,
    factor: float = 1.5
) -> pd.DataFrame:
    """
    Detect outlier ISINs using the IQR rule on total_profit.

    Returns:
        Subset of profits_df containing only outlier ISINs.
    """
    x = profits_df["total_profit"]

    q1 = x.quantile(0.25)
    q3 = x.quantile(0.75)
    iqr = q3 - q1

    lower_bound = q1 - factor * iqr
    upper_bound = q3 + factor * iqr

    mask_outlier = (x < lower_bound) | (x > upper_bound)
    outliers_df = profits_df[mask_outlier].copy()

    return outliers_df

def plot_profit_distribution_with_outliers(
    profits_df: pd.DataFrame,
    outliers_df: pd.DataFrame
) -> None:
    """
    Plot distribution of per-ISIN total profit at 0 latency and
    highlight outlier ISINs.

    profits_df: index = ISIN, column 'total_profit'
    outliers_df: subset of profits_df with outliers
    """
    # --- 1) Histogram (distribution) ---
    plt.figure(figsize=(10, 5))
    sns.histplot(profits_df["total_profit"], kde=True)
    plt.title("Distribution of Total Profit per ISIN (0 µs latency)")
    plt.xlabel("Total Profit per ISIN")
    plt.ylabel("Number of ISINs")
    plt.grid(True, alpha=0.3)
    plt.tight_layout()
    plt.savefig("report/profit_distribution_hist_0us.png")


    # --- 2) Scatter with outliers highlighted ---
    plt.figure(figsize=(12, 4))

    # Small vertical jitter so points don't sit exactly on y=0
    n = len(profits_df)
    jitter = np.random.uniform(-0.05, 0.05, size=n)

    # All ISINs in light color
    plt.scatter(profits_df["total_profit"], jitter,
                alpha=0.5, label="ISINs")

    # Outliers in red, with labels
    if not outliers_df.empty:
        out_jitter = np.random.uniform(-0.05, 0.05, size=len(outliers_df))
        plt.scatter(outliers_df["total_profit"], out_jitter,
                    color="red", label="Outliers")

        for (isin, row), y in zip(outliers_df.iterrows(), out_jitter):
            x = row["total_profit"]
            plt.text(x, y + 0.02, isin,
                     fontsize=7, rotation=45, ha="left", va="bottom")

    plt.title("Total Profit per ISIN at 0 µs latency (outliers highlighted)")
    plt.xlabel("Total Profit per ISIN")
    plt.yticks([])  # y-axis not meaningful here
    plt.grid(True, axis="x", alpha=0.3)
    plt.legend()
    plt.tight_layout()
    plt.savefig("report/profit_distribution_outliers_0us.png")
    plt.show()




if __name__ == "__main__":
    DATA = "DATA_BIG"
    # DATA = "DATA_SMALL"  # Para pruebas rápidas
    debug = False

    # 1) Cargar ficheros y construir el diccionario ISIN -> MIC -> tipo -> path
    order_book_files = extract_order_book_gz_files(DATA)
    dictionary_to_fill = process_order_book_files(order_book_files, debug=debug)

    # 2) Precomputar tapes + arbitraje por ISIN (solo una vez)
    precomputed_by_isin = precompute_arbitrage_by_isin(dictionary_to_fill, debug=debug)

    # Latencias en microsegundos que quieres evaluar
    latencies_us = [0, 100, 500, 1000, 2000, 3000, 4000,
                    5000, 10000, 15000, 20000, 30000, 50000, 100000]

    money_table = deliverable_1_money_table(precomputed_by_isin, latencies_us, max_workers=max(1, int(os.cpu_count() * 0.8)))

    print("\n=== Deliverable 1: Money Table (Total Realized Profit by Latency) ===")
    print(money_table)

    # === Deliverable 2: Decay Chart ===
    print("\n=== Deliverable 2: Decay Chart ===")
    deliverable_2_decay_chart(money_table)

    # === Deliverable 3: Top 5 ISINs at 0 latency ===
    print("\n=== Deliverable 3: Top 5 ISINs at 0 latency ===")
    top5_df = deliverable_3_top_opportunities(
        precomputed_by_isin=precomputed_by_isin,
        latency_us=0,
        top_n=5,
        debug=debug
    )
    print(top5_df)

    # === Additional tasks to find outliers and plot distribution ===
    print("\n=== Additional Analysis: Outlier Detection and Profit Distribution ===")
    profits_0_latency = profit_per_isin_at_latency(
        precomputed_by_isin=precomputed_by_isin,
        latency_us=0,
        debug=debug
    )

    # Find outliers
    outliers_df = find_outlier_isins_IQR(profits_0_latency)
    print("\nOutlier ISINs (IQR rule) at 0 latency:")
    print(outliers_df)

    # Plot distribution + outliers
    plot_profit_distribution_with_outliers(profits_0_latency, outliers_df)

