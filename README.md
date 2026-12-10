# Multi-Timeframe RSI & EMA Trading Bot (Browser-Based Python)

A real-time multi-timeframe trading signal engine written in **Python** and designed to run directly in the **browser**. The bot simultaneously evaluates **1-minute (`1m`)**, **5-minute (`5m`)**, and **15-minute (`15m`)** market data using **Relative Strength Index (RSI)** and **3-period / 9-period Moving Averages**, producing a scored prediction based on multi-timeframe alignment and signal quality.

> **Disclaimer:** This project is for educational, research, and analytical purposes only. Nothing in this repository constitutes financial or investment advice. Trading carries substantial risk of loss—always validate strategies with historical backtesting and paper trading before risking capital.

---

## Key Features

* **Browser-Native Python Execution:** Runs client-side in the browser (e.g., via Pyodide / PyScript / WebAssembly) without requiring a dedicated backend server for indicator computation.
* **Simultaneous Multi-Timeframe Analysis:** Tracks and evaluates `1m`, `5m`, and `15m` candles concurrently to filter out low-timeframe noise against broader short-term momentum.
* **Momentum & Trend Crossover Logic:** Combines **RSI** overbought/oversold/momentum states with fast (**3-period**) and slow (**9-period**) moving averages.
* **Signal Quality Scoring:** Aggregates timeframe confluence into a numeric **Signal Score** and directional bias (e.g., Bullish, Bearish, Neutral/No-Trade) so you can filter weak or conflicting setups.
* **Real-Time Streaming Updates:** Continuously recalculates indicators and signal scores as new market ticks and candle updates arrive.

---

## How the Signal Engine Works

### 1. Indicators per Timeframe (`1m`, `5m`, `15m`)
For each timeframe, the engine computes:
* **Fast Moving Average (`MA 3`):** Captures immediate price reaction and short-term shifts.
* **Slow Moving Average (`MA 9`):** Acts as a local dynamic trend/momentum baseline relative to `MA 3`.
* **Relative Strength Index (`RSI`):** Measures momentum strength and identifies stretched or trending conditions.

### 2. Multi-Timeframe Confluence & Scoring
Rather than treating all timeframes equally, the scoring model evaluates:
1. **Trend / Crossover Alignment:** Whether `MA 3` is above or below `MA 9` (and recent crossovers) across `1m`, `5m`, and `15m`.
2. **RSI Confirmation:** Whether RSI supports the directional bias without sitting in an unfavorable extreme against momentum.
3. **Higher-Timeframe Weighting:** Alignment on `5m` and `15m` carries higher weight than `1m` scalping noise alone.

| Signal Score Range | Quality Tier | Interpretation |
| :--- | :--- | :--- |
| **80 – 100** | **High** | Strong alignment across `1m`, `5m`, and `15m` with clear MA & RSI confirmation |
| **50 – 79** | **Moderate** | Partial timeframe agreement; watch for pullback or confirmation |
| **0 – 49** | **Low / No Trade** | Mixed or conflicting signals across timeframes; higher noise risk |



License
This project is licensed under the MIT License—see the LICENSE file for details.
