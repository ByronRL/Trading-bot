import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

APP_TITLE = "Forex Signal Analyzer V4.1"
APP_DIR = Path(__file__).resolve().parent
# Keep the V3 database filename so the existing analysis history can be migrated in place.
DB_PATH = APP_DIR / "signals_v3.db"
FETCH_SCRIPT = APP_DIR / "fetch_dukascopy.js"

PAIRS = [
    "EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "AUD/USD", "USD/CAD", "NZD/USD",
    "EUR/GBP", "EUR/JPY", "EUR/CHF", "EUR/AUD", "EUR/CAD", "EUR/NZD",
    "GBP/JPY", "GBP/CHF", "GBP/AUD", "GBP/CAD", "GBP/NZD",
    "AUD/JPY", "AUD/NZD", "AUD/CAD", "AUD/CHF", "NZD/JPY", "NZD/CAD",
    "CAD/JPY", "CHF/JPY",
]
INTERVALS = {"1 minuto": ("m1", 1), "5 minutos": ("m5", 5), "15 minutos": ("m15", 15)}
CANDLES_TO_FETCH = 260
CHECK_INTERVAL_SECONDS = 60
EVALUATION_GRACE_SECONDS = 20
MISSING_DATA_GRACE_MINUTES = 3


def utc_now():
    return datetime.now(timezone.utc)


def iso_utc(value):
    if isinstance(value, pd.Timestamp):
        value = value.to_pydatetime()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS analyses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                primary_interval TEXT NOT NULL,
                expiry TEXT NOT NULL,
                signal TEXT NOT NULL,
                score REAL NOT NULL,
                rationale TEXT NOT NULL
            )
        """)
        existing = {row[1] for row in conn.execute("PRAGMA table_info(analyses)").fetchall()}
        additions = {
            "entry_at": "TEXT",
            "entry_price": "REAL",
            "expiry_at": "TEXT",
            "exit_price": "REAL",
            "outcome": "TEXT",
            "evaluated_at": "TEXT",
            "last_checked_at": "TEXT",
            "evaluation_note": "TEXT",
        }
        for name, sql_type in additions.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE analyses ADD COLUMN {name} {sql_type}")
        conn.commit()


def save_analysis(symbol, interval, signal, score, rationale, entry_at=None, entry_price=None):
    now = utc_now()
    interval_minutes = INTERVALS[interval][1]
    expiry_at = entry_at + timedelta(minutes=interval_minutes) if entry_at else None
    initial_note = (
        "Esperando el cierre de la vela seleccionada para comparar apertura y cierre BID."
        if signal in ("CALL", "PUT") else "SIN ENTRADA: no se crea una operación para evaluar."
    )
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO analyses
               (created_at, symbol, primary_interval, expiry, signal, score, rationale,
                entry_at, entry_price, expiry_at, outcome, evaluation_note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                iso_utc(now), symbol, interval, interval, signal, float(score), rationale,
                iso_utc(entry_at) if entry_at else None,
                float(entry_price) if entry_price is not None else None,
                iso_utc(expiry_at) if expiry_at else None,
                "PENDIENTE" if signal in ("CALL", "PUT") else "NO OPERATIVA",
                initial_note,
            ),
        )
        conn.commit()


def load_history(limit=150):
    with sqlite3.connect(DB_PATH) as conn:
        return pd.read_sql_query(
            """SELECT created_at, symbol, primary_interval, signal, score,
                      entry_price, entry_at, expiry_at, exit_price, outcome, evaluation_note
               FROM analyses ORDER BY id DESC LIMIT ?""",
            conn, params=(limit,)
        )


def load_pending():
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            """SELECT id, symbol, primary_interval, signal, entry_at, entry_price, expiry_at, last_checked_at
               FROM analyses WHERE outcome = 'PENDIENTE' ORDER BY id ASC"""
        ).fetchall()


def update_pending(row_id, *, entry_price=None, exit_price=None, outcome=None, evaluated_at=None,
                   last_checked_at=None, note=None):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """UPDATE analyses
               SET entry_price = COALESCE(?, entry_price),
                   exit_price = COALESCE(?, exit_price),
                   outcome = COALESCE(?, outcome),
                   evaluated_at = COALESCE(?, evaluated_at),
                   last_checked_at = COALESCE(?, last_checked_at),
                   evaluation_note = COALESCE(?, evaluation_note)
               WHERE id = ?""",
            (entry_price, exit_price, outcome, evaluated_at, last_checked_at, note, row_id),
        )
        conn.commit()


def run_node(args, timeout=120):
    try:
        result = subprocess.run(
            ["node", str(FETCH_SCRIPT), *[str(arg) for arg in args]],
            cwd=str(APP_DIR), capture_output=True, text=True, timeout=timeout, check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("No se encontró Node.js. Comprueba la instalación con: node --version") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Dukascopy tardó demasiado en responder. Intenta nuevamente en un momento.") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "Error sin detalle.").strip()
        raise RuntimeError(f"Dukascopy: {detail[-1000:]}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Dukascopy devolvió una respuesta que no es JSON válido.") from exc


def fetch_candles(symbol, interval, outputsize=CANDLES_TO_FETCH, price_type="bid"):
    timeframe, interval_minutes = INTERVALS[interval]
    instrument = symbol.replace("/", "").lower()
    payload = run_node(["latest", instrument, timeframe, int(outputsize), price_type])
    if not isinstance(payload, list) or not payload:
        raise RuntimeError("Dukascopy no devolvió velas para este instrumento y temporalidad.")

    df = pd.DataFrame(payload)
    required = ["timestamp", "open", "high", "low", "close"]
    if any(col not in df.columns for col in required):
        raise RuntimeError("La respuesta de Dukascopy no contiene todos los campos OHLC esperados.")

    df["datetime"] = pd.to_datetime(pd.to_numeric(df["timestamp"], errors="coerce"), unit="ms", utc=True, errors="coerce")
    for col in ["open", "high", "low", "close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["datetime", "open", "high", "low", "close"])
    df = df.sort_values("datetime").drop_duplicates("datetime").set_index("datetime")

    now = pd.Timestamp.now(tz="UTC")
    closed_before = now - pd.Timedelta(minutes=interval_minutes)
    df = df[df.index <= closed_before]
    if len(df) < 60:
        raise RuntimeError(f"Dukascopy devolvió solo {len(df)} velas cerradas. Se necesitan al menos 60.")

    latest_close = df.index[-1] + pd.Timedelta(minutes=interval_minutes)
    age_minutes = (now - latest_close).total_seconds() / 60
    if age_minutes > max(10, interval_minutes * 3):
        raise RuntimeError(
            "Los datos recibidos parecen desactualizados: la última vela cerrada es "
            f"{latest_close.strftime('%Y-%m-%d %H:%M UTC')}. No se generará una señal con datos antiguos."
        )
    df.attrs["last_candle_close_utc"] = latest_close.isoformat()
    df.attrs["price_type"] = price_type.upper()
    return df


def fetch_expiry_candle(symbol, interval, candle_start):
    """Return the BID open and close for the exact evaluation candle."""
    timeframe, interval_minutes = INTERVALS[interval]
    candle_end = candle_start + timedelta(minutes=interval_minutes)
    instrument = symbol.replace("/", "").lower()
    payload = run_node([
        "expiry", instrument, timeframe, iso_utc(candle_start),
        iso_utc(candle_end + timedelta(seconds=1)), "bid"
    ], timeout=120)
    if not isinstance(payload, list) or not payload:
        return None
    candles = pd.DataFrame(payload)
    required = ["timestamp", "open", "close"]
    if any(col not in candles.columns for col in required):
        raise RuntimeError("La respuesta histórica no contiene timestamp, open y close.")
    for col in required:
        candles[col] = pd.to_numeric(candles[col], errors="coerce")
    target_ms = int(candle_start.timestamp() * 1000)
    exact = candles[(candles["timestamp"] - target_ms).abs() <= 1000].dropna(subset=["open", "close"])
    if exact.empty:
        return None
    row = exact.iloc[0]
    return {"open": float(row["open"]), "close": float(row["close"])}


def select_evaluation_candle(now, interval):
    """Before half-time choose the current candle; at/after half choose the next."""
    minutes = INTERVALS[interval][1]
    seconds = minutes * 60
    epoch = now.timestamp()
    current_start_epoch = int(epoch // seconds) * seconds
    elapsed = epoch - current_start_epoch
    if elapsed >= seconds / 2:
        current_start_epoch += seconds
    return datetime.fromtimestamp(current_start_epoch, tz=timezone.utc)


def evaluate_pending_signals():
    now = utc_now()
    pending = load_pending()
    for row in pending:
        row_id, symbol, interval, signal, entry_at_text, entry_price, expiry_at_text, last_checked_text = row
        entry_at = datetime.fromisoformat(entry_at_text)
        expiry_at = datetime.fromisoformat(expiry_at_text)
        if now < expiry_at + timedelta(seconds=EVALUATION_GRACE_SECONDS):
            continue
        if last_checked_text:
            last_checked = datetime.fromisoformat(last_checked_text)
            if now - last_checked < timedelta(seconds=CHECK_INTERVAL_SECONDS):
                continue

        try:
            candle = fetch_expiry_candle(symbol, interval, entry_at)
            checked_at = iso_utc(now)
            if candle is None:
                if now > expiry_at + timedelta(minutes=MISSING_DATA_GRACE_MINUTES):
                    update_pending(
                        row_id, outcome="SIN DATOS", evaluated_at=checked_at,
                        last_checked_at=checked_at,
                        note="No se encontró la vela exacta del vencimiento en Dukascopy; no se inventó un resultado."
                    )
                else:
                    update_pending(
                        row_id, last_checked_at=checked_at,
                        note="La vela de vencimiento todavía no aparece en Dukascopy; se volverá a consultar."
                    )
                continue

            # New V4.1 signals have no entry_price until evaluation: use the selected
            # candle's own BID open versus its BID close. Older V4.0 pending rows keep
            # their already-recorded reference entry price for backward compatibility.
            reference_open = candle["open"] if entry_price is None else float(entry_price)
            exit_price = candle["close"]
            if signal == "CALL":
                outcome = "ACIERTO" if exit_price > reference_open else "FALLO" if exit_price < reference_open else "EMPATE"
            else:
                outcome = "ACIERTO" if exit_price < reference_open else "FALLO" if exit_price > reference_open else "EMPATE"
            update_pending(
                row_id, entry_price=reference_open, exit_price=exit_price, outcome=outcome,
                evaluated_at=checked_at, last_checked_at=checked_at,
                note=f"Comparación BID de la vela seleccionada: apertura {reference_open:.6f} frente a cierre {exit_price:.6f}."
            )
        except Exception as exc:
            # Keep it pending after network/provider errors; try again on a later refresh.
            update_pending(
                row_id, last_checked_at=iso_utc(now),
                note=f"No se pudo consultar el vencimiento; se reintentará. Detalle: {str(exc)[:300]}"
            )


def add_indicators(df):
    out = df.copy()
    out["ema20"] = out["close"].ewm(span=20, adjust=False).mean()
    out["ema50"] = out["close"].ewm(span=50, adjust=False).mean()
    delta = out["close"].diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    out["rsi"] = 100 - (100 / (1 + rs))
    ema12 = out["close"].ewm(span=12, adjust=False).mean()
    ema26 = out["close"].ewm(span=26, adjust=False).mean()
    out["macd"] = ema12 - ema26
    out["macd_signal"] = out["macd"].ewm(span=9, adjust=False).mean()
    out["macd_hist"] = out["macd"] - out["macd_signal"]
    prev_close = out["close"].shift(1)
    tr = pd.concat([
        out["high"] - out["low"],
        (out["high"] - prev_close).abs(),
        (out["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    out["atr"] = tr.ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    return out.dropna()


def score_timeframe(df):
    x = add_indicators(df)
    last = x.iloc[-1]
    prev = x.iloc[-2]
    bull = 0
    bear = 0
    notes = []
    if last["ema20"] > last["ema50"]:
        bull += 1
        notes.append("EMA20 por encima de EMA50")
    elif last["ema20"] < last["ema50"]:
        bear += 1
        notes.append("EMA20 por debajo de EMA50")
    if last["close"] > last["ema20"]:
        bull += 1
        notes.append("Precio sobre EMA20")
    elif last["close"] < last["ema20"]:
        bear += 1
        notes.append("Precio bajo EMA20")
    if last["macd_hist"] > 0 and last["macd_hist"] >= prev["macd_hist"]:
        bull += 1
        notes.append("MACD positivo y fortaleciéndose")
    elif last["macd_hist"] < 0 and last["macd_hist"] <= prev["macd_hist"]:
        bear += 1
        notes.append("MACD negativo y fortaleciéndose")
    if 50 < last["rsi"] < 68:
        bull += 1
        notes.append(f"RSI con impulso alcista ({last['rsi']:.1f})")
    elif 32 < last["rsi"] < 50:
        bear += 1
        notes.append(f"RSI con impulso bajista ({last['rsi']:.1f})")
    elif last["rsi"] >= 70 or last["rsi"] <= 30:
        notes.append(f"RSI en zona extrema ({last['rsi']:.1f}); posible agotamiento")
    candle_range = last["high"] - last["low"]
    if last["atr"] > 0 and candle_range > 2.2 * last["atr"]:
        notes.append("Vela excepcionalmente amplia: se evita perseguir el movimiento")
        return {"bull": bull, "bear": bear, "direction": "NEUTRAL", "notes": notes,
                "rsi": last["rsi"], "atr": last["atr"], "close": last["close"], "df": x, "blocked": True}
    direction = "BULL" if bull > bear else "BEAR" if bear > bull else "NEUTRAL"
    return {"bull": bull, "bear": bear, "direction": direction, "notes": notes,
            "rsi": last["rsi"], "atr": last["atr"], "close": last["close"], "df": x, "blocked": False}


def make_decision(results, primary):
    p = results[primary]
    direction = p["direction"]
    primary_strength = max(p["bull"], p["bear"])
    primary_score = round(primary_strength / 4 * 100, 1)
    if direction == "NEUTRAL" or p["blocked"]:
        return "SIN ENTRADA", primary_score, "0/3 alineadas", "La temporalidad principal no presenta una dirección suficientemente clara."
    aligned = sum(1 for label in INTERVALS if not results[label]["blocked"] and results[label]["direction"] == direction)
    confirmation = f"{aligned}/3 alineadas con {direction}"
    if aligned != 3:
        return "SIN ENTRADA", primary_score, confirmation, (
            "Las tres temporalidades no están alineadas. Se evita generar una señal cuando alguna contradice a la principal."
        )
    if primary_strength < 3 or any(
        max(results[label]["bull"], results[label]["bear"]) < 2
        for label in INTERVALS if label != primary
    ):
        return "SIN ENTRADA", primary_score, confirmation, (
            "Las tres temporalidades coinciden, pero la fuerza técnica no alcanza el umbral selectivo inicial."
        )
    signal = "CALL" if direction == "BULL" else "PUT"
    return signal, primary_score, confirmation, "Las tres temporalidades muestran dirección concordante y superan el umbral selectivo inicial."


def chart_for(df, title):
    fig = go.Figure()
    fig.add_trace(go.Candlestick(
        x=df.index, open=df["open"], high=df["high"], low=df["low"], close=df["close"],
        name="Velas Dukascopy (BID)"
    ))
    fig.add_trace(go.Scatter(x=df.index, y=df["ema20"], name="EMA 20", line={"width": 1.4}))
    fig.add_trace(go.Scatter(x=df.index, y=df["ema50"], name="EMA 50", line={"width": 1.4}))
    fig.update_layout(title=title, height=470, xaxis_rangeslider_visible=False,
                      margin={"l": 10, "r": 10, "t": 45, "b": 10},
                      legend={"orientation": "h", "y": 1.02, "x": 0})
    return fig


def render_tracking_panel():
    evaluate_pending_signals()
    pending = load_pending()
    history = load_history(300)
    st.subheader("Seguimiento automático de señales")
    if pending:
        pending_view = pd.DataFrame(pending, columns=[
            "ID", "Par", "Temporalidad", "Señal", "Apertura de vela UTC", "Apertura BID", "Cierre esperado UTC", "Última consulta"
        ])
        st.info(f"Hay {len(pending)} señal(es) pendiente(s). La app consulta Dukascopy automáticamente cada 15 segundos mientras esta página está abierta.")
        st.dataframe(pending_view[["Par", "Temporalidad", "Señal", "Apertura de vela UTC", "Apertura BID", "Cierre esperado UTC"]],
                     use_container_width=True, hide_index=True)
    else:
        st.caption("No hay señales CALL/PUT pendientes de evaluación.")

    evaluated = history[history["outcome"].isin(["ACIERTO", "FALLO", "EMPATE"])].copy() if not history.empty else pd.DataFrame()
    if not evaluated.empty:
        wins = int((evaluated["outcome"] == "ACIERTO").sum())
        losses = int((evaluated["outcome"] == "FALLO").sum())
        ties = int((evaluated["outcome"] == "EMPATE").sum())
        decided = wins + losses
        hit_rate = (wins / decided * 100) if decided else 0.0
    else:
        wins = losses = ties = 0
        hit_rate = 0.0
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Aciertos", wins)
    c2.metric("Fallos", losses)
    c3.metric("Empates", ties)
    c4.metric("Acierto %", f"{hit_rate:.1f}%" if wins + losses else "—")
    st.caption("El porcentaje excluye empates, señales pendientes, SIN ENTRADA y registros antiguos de V3 sin datos de vencimiento.")


st.set_page_config(page_title=APP_TITLE, page_icon="📈", layout="wide")
init_db()
st.title("📈 Forex Signal Analyzer V4.1")
st.caption("Analizador manual de Forex real · Datos Dukascopy · Sin OTC · Sin ejecución automática")

with st.sidebar:
    st.header("Configuración")
    symbol = st.selectbox("Par de divisas", PAIRS, index=0)
    primary_label = st.selectbox("Temporalidad principal", list(INTERVALS.keys()), index=0)
    st.markdown("---")
    st.caption("Proveedor: Dukascopy · Velas BID")
    st.info(f"Vencimiento configurado: **{primary_label}**")
    analyze = st.button("🔎 ANALIZAR MERCADO", type="primary", use_container_width=True)

st.markdown(
    "**Confirmación multi-timeframe:** se consultan 1, 5 y 15 minutos. "
    "La temporalidad elegida es la principal; las otras dos actúan como confirmación."
)
st.info(
    "V4.1 conserva la estrategia de V3.0 y añade evaluación automática al vencimiento. "
    "Las operaciones se comparan con precios BID de Dukascopy; no son precios garantizados de ejecución en otra plataforma."
)

if analyze:
    try:
        with st.spinner("Consultando velas recientes de Dukascopy y calculando indicadores..."):
            raw = {}
            results = {}
            for label in INTERVALS:
                raw[label] = fetch_candles(symbol, label, price_type="bid")
                results[label] = score_timeframe(raw[label])
            signal, score, confirmation, explanation = make_decision(results, primary_label)
            rationale = explanation + " | Confirmación: " + confirmation + " | " + " / ".join(
                f"{k}: {v['direction']} (alcista {v['bull']}, bajista {v['bear']})" for k, v in results.items()
            )
            evaluation_candle_start = select_evaluation_candle(utc_now(), primary_label)
            save_analysis(
                symbol, primary_label, signal, score, rationale,
                entry_at=evaluation_candle_start if signal in ("CALL", "PUT") else None,
                entry_price=None,
            )

        st.subheader(f"Resultado: {symbol}")
        col1, col2, col3 = st.columns(3)
        col1.metric("Señal", signal)
        col2.metric("Puntuación principal", f"{score}/100")
        col3.metric("Vencimiento sugerido", primary_label)
        if signal == "CALL":
            st.markdown('<div style="background:#176b38;color:white;padding:16px 20px;border-radius:10px;font-size:24px;font-weight:700;text-align:center">CALL</div>', unsafe_allow_html=True)
        elif signal == "PUT":
            st.markdown('<div style="background:#a52727;color:white;padding:16px 20px;border-radius:10px;font-size:24px;font-weight:700;text-align:center">PUT</div>', unsafe_allow_html=True)
        else:
            st.markdown('<div style="background:#5b6470;color:white;padding:16px 20px;border-radius:10px;font-size:24px;font-weight:700;text-align:center">SIN ENTRADA</div>', unsafe_allow_html=True)
        st.metric("Confirmación multitemporal", confirmation)
        st.write(explanation)
        st.caption("La puntuación técnica mide confluencia, no probabilidad de ganar ni tasa de acierto.")

        if signal in ("CALL", "PUT"):
            interval_minutes = INTERVALS[primary_label][1]
            expiry_at = evaluation_candle_start + timedelta(minutes=interval_minutes)
            half_seconds = interval_minutes * 30
            st.success(
                f"Señal guardada. Vela de evaluación seleccionada: abre {iso_utc(evaluation_candle_start)} "
                f"y cierra {iso_utc(expiry_at)}. Al cierre se compararán su apertura BID y su cierre BID."
            )
            st.caption(
                f"Regla de selección: antes de la mitad de la vela ({half_seconds} segundos para esta temporalidad) "
                "se usa la vela actual; en la mitad o después se usa la siguiente. "
                "La apertura BID se obtiene de Dukascopy al evaluar la vela ya cerrada; no es un precio garantizado de ejecución en Exnova/Stockity."
            )
        else:
            st.info("SIN ENTRADA no se registra como operación ni cuenta para las estadísticas.")

        st.subheader("Confirmación por temporalidad")
        cols = st.columns(3)
        for col, label in zip(cols, INTERVALS):
            r = results[label]
            with col:
                st.markdown(f"**{label}**")
                st.metric("Dirección", r["direction"])
                st.write(f"Alcista: {r['bull']}/4 · Bajista: {r['bear']}/4")
                st.write(f"RSI: {r['rsi']:.1f}")
                st.write(f"Precio BID: {r['close']:.5f}")
                st.caption("Última vela cerrada: " + raw[label].attrs["last_candle_close_utc"].replace("T", " ").replace("+00:00", " UTC"))
                for note in r["notes"]:
                    st.caption("• " + note)
        st.subheader(f"Gráfico principal · {primary_label}")
        st.plotly_chart(chart_for(results[primary_label]["df"].tail(100), f"{symbol} · {primary_label} · Dukascopy BID"), use_container_width=True)
    except Exception as exc:
        st.error(f"No se pudo completar el análisis: {exc}")

st.markdown("---")

# Streamlit fragments refresh the tracking panel periodically while the app is open.
@st.fragment(run_every="15s")
def tracking_fragment():
    render_tracking_panel()

tracking_fragment()

st.markdown("---")
st.subheader("Historial de análisis")
history = load_history()
if history.empty:
    st.caption("Todavía no hay análisis guardados. Pulsa ANALIZAR MERCADO para comenzar.")
else:
    display = history.copy()
    display = display.rename(columns={
        "created_at": "Análisis UTC", "symbol": "Par", "primary_interval": "Temporalidad",
        "signal": "Señal", "score": "Puntuación", "entry_price": "Entrada BID",
        "entry_at": "Hora entrada ref. UTC", "expiry_at": "Vencimiento UTC",
        "exit_price": "Cierre BID", "outcome": "Resultado", "evaluation_note": "Detalle",
    })
    st.dataframe(display, use_container_width=True, hide_index=True)

st.caption(
    "Aviso: los resultados son una evaluación histórica con velas BID de Dukascopy. Pueden diferir de los precios "
    "de ejecución de Exness, Exnova o Stockity. La estrategia no está validada y estas estadísticas no garantizan rentabilidad."
)
