# To execute the code first install the required packages:
```
pip3 install -r requirements.txt
```
# Then run the main script:
```
python3 main.py
```
Make sure the data files are in the expected directory structure as described in the assignment.

The graphs will be stored as PNG files in the report directory.


# Arbitrage Study – Workflow & Design Notes

This project implements the arbitrage assignment everything is structured as a reproducible pipeline with clear stages:

1. **Discover & group raw files by ISIN and MIC**
2. **Clean QTE data and filter to continuous trading**
3. **Build a consolidated multi-venue tape per ISIN**
4. **Detect arbitrage opportunities (rising edges)**
5. **Simulate execution with microsecond latency**
6. **Aggregate results into the three deliverables**

The aim of this document is to explain **how the workflow is built** and **why certain choices were made**, to show that the assignment is correctly understood and implemented.

---

## Key Assumptions

These are the main modelling assumptions I explicitly enforce in the code:

- **Time unit**
  `epoch` is in **microseconds**. Latency is also expressed in microseconds, and execution is done at:

  ```text
  t_exec = t_signal + latency_us
  ```

  using the *first snapshot with `epoch >= t_exec`*.

- **Top-of-book only**
  I only use level 0 prices:

  ```text
  px_bid_0_MIC, qty_bid_0_MIC, px_ask_0_MIC, qty_ask_0_MIC
  ```

  This matches the assignment simplification: we ignore deeper book levels.

- **Continuous trading only**
  Quotes are kept **only** when the venue is in continuous/open status according to the STS market trading status codes for each MIC.

- **Forward-filled state but bounded by last real tick**
  Between ticks, I assume the last quote remains valid (standard `ffill`).
  However, I **stop** using a MIC after its last real tick: any forward filling beyond that last `epoch` is set back to `NaN`.
  This avoids generating arbitrage using quotes from a MIC that has actually closed or stopped trading.

- **Arbitrage definition**

  At a snapshot:

  ```python
  arbitrage_opportunity = global_max_bid > global_min_ask
  ```

  where each is computed across **all MICs** for that ISIN.

- **Rising edge / no double counting**
  A new opportunity is only counted when `arbitrage_opportunity` turns from `False` to `True`.
  This avoids counting the same window again at every microsecond while it persists.

- **Execution rule (always trade)**
  Once a new arbitrage opportunity is detected at time `t_signal`, the strategy **always trades**, even if after latency the spread has disappeared or inverted.
  Profit can therefore be:
  - positive (spread still favorable),
  - zero,
  - or negative (spread flipped).

- **Cross-venue pair used**
  At execution time, we always:
  - **buy** at the venue with the **current** global min ask (`mic_min_ask`),
  - **sell** at the venue with the **current** global max bid (`mic_max_bid`),

  based on the state of the tape at `t_exec`.

- **Trade size**

  Limited by available quantities at those two venues:

  ```python
  trade_qty = min(qty_bid_0_sell_mic, qty_ask_0_buy_mic)
  profit = spread * trade_qty
  ```

- **ISIN selection**
  ISINs that trade on **fewer than two MICs** are removed, since cross-venue arbitrage is impossible in that case.

---

## Workflow Overview

### 1. Group files by ISIN and MIC

First, I scan the data directory and organize all files into a logical structure:

- The script walks the directory tree and collects `.gz` files.
- File names are parsed to extract:
  - ISIN,
  - MIC,
  - file type (`QTE`, `STS`, `TRD`),

- I build a nested dictionary:

  ```python
  dictionary_to_fill[isin][mic][file_type] = file_path
  ```

- I **ignore** trade files (`TRD`) for this assignment (only quotes + status are needed).
- After grouping, I **drop** ISINs that have less than two MICs, since they cannot generate cross-venue arbitrage.

> Result: for each ISIN, I know exactly which QTE and STS files correspond to which MIC.

---

### 2. Cleaning the QTE data (per MIC)

For each `(ISIN, MIC)` pair, I construct a **clean top-of-book time series**:

1. **Select required fields from QTE**

   From the QTE file I keep only:

   ```text
   epoch, px_bid_0, qty_bid_0, px_ask_0, qty_ask_0
   ```

   This is all we need for best bid/ask arbitrage.

2. **Filter out vendor “magic numbers”**

   Some ask prices are special placeholders (e.g. `666666.666`, `999999.999`, etc.).
   I drop any row where `px_ask_0` is one of those values.
   This ensures we don’t treat these as real market quotes.

3. **Restrict to continuous trading using STS**

   Using the STS file, I:

   - Sort both QTE and STS by `epoch`.
   - Via `merge_asof`, align each QTE row with the **last known** `market_trading_status` at or before that timestamp.
   - Keep only rows where `market_trading_status` is one of the **open/continuous codes** configured per MIC in `market_status_codes_open`.

4. **Prepare MIC-specific book**

   After filtering:

   - I keep `epoch`, `px_bid_0`, `qty_bid_0`, `px_ask_0`, `qty_ask_0`.
   - Sort by `epoch` and drop duplicates (keep last row per epoch).
   - Record the **last epoch** for that MIC to later disable quotes beyond that point when building the consolidated tape because when doing the ffill we don’t want to extend quotes beyond the actual trading window.
   - Finally, rename columns to embed the MIC:

     ```text
     px_bid_0_XMAD, qty_bid_0_XMAD, px_ask_0_XMAD, qty_ask_0_XMAD
     ```

> Now for each `(ISIN, MIC)` I have a clean continuous-trading series of top-of-book quotes.

---

### 3. Building the consolidated tape (per ISIN)

Next step: **merge all MIC series** for a given ISIN into a single consolidated tape.

Steps:

1. **Index by `epoch` and concatenate**

   - For each MIC of that ISIN:
     - set `epoch` as index,
     - store the per-MIC dataframe.
   - Concatenate them column-wise (`axis=1`):

     ```python
     tape_consolidated = pd.concat(dfs, axis=1)
     ```

   - This yields the **union** of all timestamps across venues.
   - A MIC with no quote at a given epoch has `NaN` in its columns.

2. **Forward-fill intra-session**

   - I sort the combined tape by `epoch`, then apply `ffill()`:

     ```python
     tape_consolidated = tape_consolidated.sort_index().ffill()
     ```

   - Interpretation:
     - Between two ticks from the same MIC, the last known quote is considered the current one.
     - This gives a consistent “state of the book” at every timestamp.

3. **Turn off MIC after last real tick**

   - For each MIC, I know its `last_epoch` from the cleaning step.
   - After `ffill`, some venues would otherwise appear to keep quoting **after** their last real tick.
   - To avoid this, for any timestamp `> last_epoch` of that MIC, I set:

     ```python
     px_bid_0_MIC, qty_bid_0_MIC, px_ask_0_MIC, qty_ask_0_MIC = NaN
     ```

   - This ensures we never use a venue’s price beyond its actual trading window.

> Result: for each ISIN, a consolidated tape giving best bid/ask and quantities across all live venues at each microsecond.

---

### 4. Detecting arbitrage opportunities

On each consolidated tape (per ISIN), I annotate arbitrage:

1. **Global best prices per timestamp**

   - Extract bid and ask columns:

     ```python
     bid_cols = [c for c in df.columns if c.startswith("px_bid_0_")]
     ask_cols = [c for c in df.columns if c.startswith("px_ask_0_")]
     ```

   - Compute:

     ```python
     df["global_max_bid"] = df[bid_cols].max(axis=1)
     df["global_min_ask"] = df[ask_cols].min(axis=1)
     ```

2. **Arbitrage flag**

   - Snapshot-level condition:

     ```python
     df["arbitrage_opportunity"] = df["global_max_bid"] > df["global_min_ask"]
     ```

3. **Rising edge (first time an opportunity appears)**

   To avoid double counting:

   ```python
   df["arbitrage_prev"] = df["arbitrage_opportunity"].shift(1, fill_value=False)
   df["new_opportunity"] = df["arbitrage_opportunity"] & ~df["arbitrage_prev"]
   ```

   - `new_opportunity` is `True` only when an arbitrage starts (i.e. the rising edge).

> This gives us, per ISIN, all potential trades: each `new_opportunity` row is a *decision point* where the strategy decides to attempt an arbitrage.

---

### 5. Simulating execution with latency

Core idea: **we see the opportunity at `t_signal` but we only hit the book at `t_signal + latency_us`**, using real timestamps.

For each ISIN and each `latency_us` value:

1. **Signal times**

   - We only consider rows where `new_opportunity == True` as trade signals.

2. **Execution time**

   For each signal at `signal_epoch`:

   ```python
   t_signal = signal_epoch
   t_exec_target = t_signal + latency_us
   ```

   Then:

   - Find the first index position `pos` where:

     ```python
     epoch[pos] >= t_exec_target
     ```

   - If no such position exists (end of dataset), we skip this trade.

3. **State of the book at execution**

   - At `exec_epoch = epoch[pos]`, we read:

     ```python
     max_bid = global_max_bid(exec_epoch)
     min_ask = global_min_ask(exec_epoch)
     spread = max_bid - min_ask
     ```

   - We also determine which venues provide these prices at execution:

     ```python
     mic_max_bid  -> where we SELL
     mic_min_ask  -> where we BUY
     ```

4. **Quantities and trade size**

   - At `exec_epoch`, we get:

     ```python
     bid_qty = qty_bid_0_{mic_max_bid}
     ask_qty = qty_ask_0_{mic_min_ask}
     trade_qty = min(bid_qty, ask_qty)
     ```

   - If `trade_qty <= 0` or NaN, the trade is effectively not possible and contributes 0 profit.

5. **Profit (can be negative)**

   - Profit per opportunity:

     ```python
     profit = spread * trade_qty
     ```

   - Because we **always trade** once a signal appears, even if the market has moved, the spread at execution can be:
     - positive → profitable trade,
     - zero → flat,
     - negative → loss.

6. **Aggregation**

   - For each ISIN and latency:
     - sum all profits over all signals.
   - For the Money Table (deliverable 1), I sum profits across **all ISINs** at each latency.

---


## Deliverables

### Deliverable 1 – Money Table

**Definition:**
Total realized profit across all processed ISINs for each latency value.

Implementation:

- For each `latency_us` in the list:
  - For each ISIN:
    - reuse `precomputed_by_isin[isin]`,
    - compute trades with that latency,
    - sum their `profit`.
  - Aggregate profit across all ISINs.

Example result:

```text
=== Deliverable 1: Money Table (Total Realized Profit by Latency) ===
            total_profit
latency_us
0              3221.4244
100            1867.0444
500            1641.5994
1000           1295.4564
2000            722.8554
3000             81.7764
4000           -268.6506
5000           -965.7178
10000         -2724.3268
15000         -3633.7384
20000         -3176.7341
30000         -4910.1183
50000         -6130.9423
100000        -7277.6228
```
A total of 1992 arbitrage opportunities were found across all ISINs.

**Interpretation:**

- With **0 latency**, the strategy could theoretically capture ~3,221 euros of profit (ignoring fees).
- As latency increases, profit decays quickly; around a few milliseconds it crosses into negative territory.
- This matches the economic intuition that **latency severely reduces the ability to capture micro-arbitrage**.

---

### Deliverable 2 – Decay Chart

I plot the Money Table as:

- X-axis: latency (converted to milliseconds for readability),
- Y-axis: total realized profit.

This visually shows:

- a high peak at 0 ms,
- a steep decline as latency increases,
- and negative territory beyond a few ms.

Image: ![Decay Chart](report/arbitrage_decay_chart.png)

In theory we expect latency to hurt an arbitrageur, and indeed the global trend of the curve is clearly decreasing: as latency increases, total realized profit deteriorates and eventually turns negative.

However for some latency values we actually see a small improvement relative to a slightly lower latency. This is not a bug, but a consequence of how the simulation is defined:

- Execution is always done at the first available snapshot with epoch ≥ t_signal + latency.
- Market quotes are highly discrete and noisy at the microsecond level; bid/ask and quantities can change multiple times during the lifetime of an “opportunity”.
- We force the strategy to always trade once a signal is detected, even if by the time we reach the book the spread has collapsed or turned negative.

As a result, increasing latency can sometimes:
- Avoid particularly bad executions (the quote disappears and the trade is skipped),
- Or accidentally hit the book at a slightly more favorable point (e.g. after a brief mean-reversion), leading to a local improvement in realized PnL.

These local irregularities are sample-specific microstructure noise, not a structural advantage to being slower. What matters is the overall pattern: low latency captures most of the cross-venue arbitrage, while beyond a few milliseconds the opportunities are mostly gone or reversed and the strategy becomes loss-making.

---

### Deliverable 3 – Top Opportunities at 0 Latency

For `latency_us = 0`, I compute:

- total profit per ISIN,
- rank ISINs by that profit,
- return the top N.

Example output (top 5):

```text
=== Deliverable 3: Top 5 ISINs at 0 latency ===
              total_profit
isin
ES0177542018       795.571
ES0113211835       396.570
ES0105066007       363.020
ES0105065009       347.895
ES0113900J37       215.194
```

For **ES0177542018 (IAG)** , the high arbitrage profit at 0 latency fits well with the news around the event date. In the days before 7 November, some market commentary (for example, an article on 6 November) stressed that expectations for IAG’s Q3 results were very high, after several quarters of strong performance. A few days later, on 10 November, another article noted that weaker-than-expected leisure demand led to a fall in the share price after the results were released.

For **ES0113211835 (BBVA)**, there is a clear corporate event that can justify the strong arbitrage result at 0 latency. On 7 November, BBVA paid the largest interim dividend in its history: €0.32 gross per share in cash, about 10% more than the previous year, with a total payout of roughly €1.8 billion to shareholders. On days like this there is usually a lot of trading, because many investors adjust or rebalance their positions around the dividend, some investors buy for yield, others sell after receiving the payment, and the stock tends to be very active.

For **ES0105066007 (Cellnex)**, the large arbitrage profit at 0 latency can be related to important corporate news published on 6 November. Cellnex reported losses of around €263 million between January and September, which sounds negative at first glance. At the same time, the company also communicated positive aspects: strong operating and cash flow figures, confirmation of guidance for the full year, and a large shareholder remuneration plan of about €1 billion through dividends and share buybacks. This mix of negative and positive signals can easily lead to a lot of trading and different opinions in the market.

For **ES0105065009 (Talgo)**, there was a very specific and “eventful” situation. The stock was suspended from trading for a while and later came back to the market with a strong jump in price. The CNMV halted trading around 11:40 while it requested and received relevant information. During the suspension, the market learned that a consortium led by Sidenor had bought almost 30% of the company at €4.25 per share, above the previous market price. When Talgo started trading again (around 12:40), the share price jumped more than 11% and moved close to that new reference level. This kind of trading halt followed by a sharp repricing usually brings a lot of volume and volatility when the stock reopens.

All these cases have something in common: they are news or event days (earnings, dividend payment, big shareholder remuneration plan, trading suspension plus block purchase) that naturally generate heavy trading, rapid price moves and sometimes very different reactions across venues and investors. In such environments, prices on the various MICs do not always adjust at exactly the same time, and for short periods you can observe one venue with a higher bid while another still shows a lower ask. That is exactly the type of situation my simple arbitrage model is trying to capture, so it is quite reasonable that these ISINs show a high concentration of arbitrage opportunities on 7 November.


---
