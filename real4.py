# real4.py
"""
Lovis Tiny Town — Neon-only Streamlit dashboard with Firebase Realtime DB sync
- Neon/Postgres only (no sqlite fallback)
- Firebase Realtime DB push (service account JSON required)
- Robust date handling (fixes .dt accessor errors)
- Reliable same-weekday prediction + fallbacks
- Auto-refresh (clears caches) for snappy updates
"""

import os
import time
from datetime import datetime, timedelta, date, time as dtime
from io import BytesIO

import streamlit as st
import pandas as pd
import numpy as np
import plotly.express as px

from sqlalchemy import create_engine, text, inspect
from sqlalchemy.exc import SQLAlchemyError

# Firebase Admin for Realtime Database
try:
    import firebase_admin
    from firebase_admin import credentials, db
    _HAS_FIREBASE_ADMIN = True
except Exception:
    _HAS_FIREBASE_ADMIN = False

# ---------- CONFIG ----------
st.set_page_config(page_title="Lovis Tiny Town — Fast (Neon + Firebase)", layout="wide", page_icon="💖")

# --- MUST set this env var before running (Neon/Postgres URL). Example:
# postgresql+psycopg2://user:pass@host:port/dbname?sslmode=require
NEONDB_URL = "postgresql://neondb_owner:npg_F5B6uoPtadNW@ep-restless-bar-adtfk2ah.c-2.us-east-1.aws.neon.tech/BillingSoftwares?sslmode=require&channel_binding=require"
# Path to Firebase service account JSON (or set FIREBASE_KEY_PATH env)
FIREBASE_KEY_PATH = "C:\\Users\\sibiy\OneDrive\\Desktop\\mybill\\firebase_key.json"
# Firebase Realtime DB URL (https://<project>.firebaseio.com)
FIREBASE_DB_URL = "https://console.firebase.google.com/u/0/project/billing-dashboard-33c36/database/billing-dashboard-33c36-default-rtdb/data/~2F"

LOGO = "lovis_logo.png"
CURRENCY = "₹"

# Tunables
RECENT_DAYS = 90
PREDICT_WEEKS = 12
PREDICT_MIN_SAMPLES = 6

# Cache TTLs
INVOICE_TTL = 15
PRODUCT_TTL = 30
ITEMS_TTL = 30

# ---------- HELPERS ----------
def ensure_neon_url():
    if not NEONDB_URL:
        st.error("NEONDB_URL is not set. Set the environment variable NEONDB_URL to your Postgres/Neon connection string.")
        st.stop()

@st.cache_resource
def make_engine_strict():
    ensure_neon_url()
    try:
        eng = create_engine(NEONDB_URL, pool_pre_ping=True, future=True)
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        return eng
    except Exception as e:
        st.error("Unable to connect to Neon/Postgres using NEONDB_URL. Check the URL/network.\n\n" + str(e))
        raise

def try_init_firebase():
    if not _HAS_FIREBASE_ADMIN:
        st.sidebar.warning("firebase_admin not installed. Firebase features disabled.")
        return None
    if not os.path.exists(FIREBASE_KEY_PATH):
        st.sidebar.warning("Firebase service account JSON not found at FIREBASE_KEY_PATH. Firebase disabled.")
        return None
    if not FIREBASE_DB_URL:
        st.sidebar.warning("FIREBASE_DB_URL not set. Firebase disabled.")
        return None
    try:
        # If already initialized, return existing app
        if firebase_admin._apps:
            return firebase_admin.get_app()
        cred = credentials.Certificate(FIREBASE_KEY_PATH)
        app = firebase_admin.initialize_app(cred, {"databaseURL": FIREBASE_DB_URL})
        st.sidebar.success("Firebase initialized")
        return app
    except Exception as e:
        st.sidebar.warning(f"Firebase init error: {e}")
        return None

def try_load_logo(path, width=120):
    try:
        from PIL import Image
        import base64
    except Exception:
        return None
    if not os.path.exists(path):
        return None
    try:
        img = Image.open(path).convert("RGBA")
        w,h = img.size
        if w > width:
            img = img.resize((width, int(h * width / w)), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()
        return f'<img src="data:image/png;base64,{b64}" style="width:{width}px; border-radius:8px;" />'
    except Exception:
        return None

def table_has_columns(engine, table_name, candidates):
    try:
        insp = inspect(engine)
        cols = [c["name"] for c in insp.get_columns(table_name)]
        return [c for c in candidates if c in cols]
    except Exception:
        return []

# ---------- DB readers (cached) ----------
@st.cache_data(ttl=INVOICE_TTL)
def load_invoices( days_back=RECENT_DAYS, limit=20000):
    cols = ["id","date","customer_name","total"]
    if engine is None:
        return pd.DataFrame(columns=cols)
    try:
        date_candidates = ["created_at","date","bill_date"]
        total_candidates = ["total","total_amount","total_price","amount"]
        available_dates = table_has_columns(engine, "invoices", date_candidates)
        available_totals = table_has_columns(engine, "invoices", total_candidates)
        if not available_dates:
            st.sidebar.error("No date-like column found on invoices table. Expected one of: " + ",".join(date_candidates))
            return pd.DataFrame(columns=cols)
        date_col = available_dates[0]
        total_col = available_totals[0] if available_totals else None
        since = datetime.utcnow() - timedelta(days=days_back)
        if total_col:
            q = text(f"""
                SELECT id, {date_col} AS date, COALESCE(customer_name,'') AS customer_name, COALESCE({total_col},0) AS total
                FROM invoices
                WHERE {date_col} >= :since
                ORDER BY {date_col} DESC
                LIMIT :lim
            """)
        else:
            q = text(f"""
                SELECT id, {date_col} AS date, COALESCE(customer_name,'') AS customer_name, 0 AS total
                FROM invoices
                WHERE {date_col} >= :since
                ORDER BY {date_col} DESC
                LIMIT :lim
            """)
        df = pd.read_sql(q, engine, params={"since": since, "lim": limit})
        # ensure 'date' is datetimelike (fixes .dt errors)
        if "date" in df.columns:
            df["date"] = pd.to_datetime(df["date"], errors="coerce", utc=False)
        if "total" in df.columns:
            df["total"] = pd.to_numeric(df["total"], errors="coerce").fillna(0.0)
        df = df.dropna(subset=["date"])
        df = df.sort_values("date").reset_index(drop=True)
        return df[cols]
    except Exception as e:
        st.sidebar.error("load_invoices error: " + str(e))
        return pd.DataFrame(columns=cols)

@st.cache_data(ttl=PRODUCT_TTL)
def load_products( limit=5000):
    cols = ["id","name","category","stock","selling_price","gst_percent"]
    if engine is None:
        return pd.DataFrame(columns=cols)
    try:
        q = text(f"""
            SELECT id, COALESCE(name,'') AS name, COALESCE(category,'') AS category,
                   COALESCE(stock,0) AS stock, COALESCE(selling_price,0) AS selling_price,
                   COALESCE(gst_percent,0) AS gst_percent
            FROM products
            ORDER BY id DESC
            LIMIT :lim
        """)
        df = pd.read_sql(q, engine, params={"lim": limit})
        for c in cols:
            if c not in df.columns:
                df[c] = 0 if c in ("stock","selling_price","gst_percent") else ""
        return df[cols]
    except Exception as e:
        st.sidebar.error("load_products error: " + str(e))
        return pd.DataFrame(columns=cols)

@st.cache_data(ttl=ITEMS_TTL)
def load_invoice_items(limit=200000):
    cols = ["invoice_id","product_id","product_name","quantity","price","gst_percent","line_total"]
    if engine is None:
        return pd.DataFrame(columns=cols)
    try:
        q = text(f"""
            SELECT invoice_id, product_id, COALESCE(product_name,'') AS product_name,
                   COALESCE(quantity,0) AS quantity, COALESCE(price,0) AS price,
                   COALESCE(gst_percent,0) AS gst_percent,
                   COALESCE(line_total, COALESCE(quantity,0)*COALESCE(price,0), 0) AS line_total
            FROM invoice_items
            LIMIT :lim
        """)
        df = pd.read_sql(q, engine, params={"lim": limit})
        for c in cols:
            if c not in df.columns:
                df[c] = 0 if c in ("quantity","price","gst_percent","line_total") else ""
        return df[cols]
    except Exception as e:
        st.sidebar.error("load_invoice_items error: " + str(e))
        return pd.DataFrame(columns=cols)

# ---------- Prediction logic ----------
def series_last_n_days(df, n=30):
    if df.empty:
        idx = pd.date_range(end=datetime.utcnow().date(), periods=n)
        return pd.DataFrame({"date": idx, "sales": [0]*n})
    s = df.set_index("date").resample("D")["total"].sum()
    idx = pd.date_range(end=datetime.utcnow().date(), periods=n)
    s = s.reindex(idx, fill_value=0).reset_index()
    s.columns = ["date","sales"]
    return s

def predict_today(df, weeks=PREDICT_WEEKS, min_samples=PREDICT_MIN_SAMPLES):
    """
    Return:
      - full_pred = predicted total for today (float)
      - running_proj = projection of current-day running total -> predicted end-of-day total (float)
      - meta dict with n, mean, std, method, ci, samples
    Strategy:
      - Build daily totals series
      - If we have at least min_samples same-weekday totals (from past weeks weeks), use mean
      - Fallback to same-weekday aggregated mean across history (weekly sums)
      - Final fallback: recent 30-day daily mean
      - Additionally, if we have partial data for today (invoices so far), scale up using fraction-of-day approach:
        predicted_total = observed_so_far + (predicted_end - predicted_by_time) handled by simple linear scaling based on elapsed business-hours (09:00-21:00 by default)
    """
    meta = {"n":0, "mean":0.0, "std":0.0, "ci":None, "method":None, "samples":[]}
    if df.empty:
        return 0.0, 0.0, meta

    # ensure date index is datetimelike
    if not pd.api.types.is_datetime64_any_dtype(df["date"]):
        try:
            df["date"] = pd.to_datetime(df["date"], errors="coerce")
        except Exception:
            pass
    df = df.dropna(subset=["date"]).copy()
    today = datetime.utcnow().date()

    # Build daily aggregated series (no timezone adjustments; uses whatever dates are present)
    daily = df.set_index("date").resample("D")["total"].sum()
    daily = daily.sort_index()

    # 1) collect same-weekday totals for the past weeks weeks (only if data exists on those days)
    vals = []
    samples = []
    for w in range(1, weeks+1):
        day = today - timedelta(weeks=w)
        if day in daily.index.date if hasattr(daily.index, "date") else False:
            # this check is awkward; better: filter daily index by date equality
            day_total = daily[daily.index.date == day].sum()
            vals.append(float(day_total))
            samples.append({"date": day, "value": float(day_total)})
        else:
            # day may not be present in index -> that means 0 or missing; we only include if present
            if (daily.index.date == day).any():
                day_total = daily[daily.index.date == day].sum()
                vals.append(float(day_total))
                samples.append({"date": day, "value": float(day_total)})
            # else skip
    n = len(vals)
    if n >= min_samples:
        mean = float(np.mean(vals))
        std = float(np.std(vals, ddof=0)) if n>1 else 0.0
        ci_half = 1.96 * (std / np.sqrt(n)) if n>0 else 0.0
        meta.update({"n":n,"mean":mean,"std":std,"ci":(max(0,mean-ci_half), mean+ci_half), "method":"same-weekday-samples", "samples": samples})
        base_pred = max(0.0, mean)
    else:
        # fallback: aggregate same weekday across entire history (sum per week then average)
        try:
            dfc = df.copy()
            dfc["weekday"] = dfc["date"].dt.weekday
            wd = today.weekday()
            same = dfc[dfc["weekday"]==wd]
            if not same.empty:
                agg = same.resample("W", on="date")["total"].sum().dropna()
                if len(agg) > 0:
                    mean = float(agg.mean())
                    std = float(agg.std(ddof=0)) if len(agg)>1 else 0.0
                    ci_half = 1.96 * (std / np.sqrt(len(agg))) if len(agg)>0 else 0.0
                    meta.update({"n":len(agg),"mean":mean,"std":std,"ci":(max(0,mean-ci_half), mean+ci_half), "method":"weekday-aggregate", "samples": []})
                    base_pred = max(0.0, mean)
                else:
                    base_pred = None
            else:
                base_pred = None
        except Exception:
            base_pred = None

        if base_pred is None:
            # final fallback: recent 30-day mean
            recent = daily.tail(30)
            if not recent.empty:
                mean = float(recent.mean())
                std = float(recent.std(ddof=0)) if len(recent)>1 else 0.0
                ci_half = 1.96 * (std / np.sqrt(len(recent))) if len(recent) > 0 else 0.0
                meta.update({"n":len(recent),"mean":mean,"std":std,"ci":(max(0,mean-ci_half), mean+ci_half), "method":"recent-mean", "samples":[]})
                base_pred = max(0.0, mean)
            else:
                base_pred = 0.0

    # Now compute running projection if there are invoices today already
    # Observed so far today:
    today_rows = df[df["date"].dt.date == today]
    observed_so_far = float(today_rows["total"].sum()) if not today_rows.empty else 0.0

    # Approach: if no observed data, full_pred = base_pred, running_proj = base_pred
    if observed_so_far <= 0.0:
        full_pred = float(base_pred)
        running_proj = full_pred
        return full_pred, running_proj, meta

    # If observed data exists, we'll use a time-based scaling:
    # Estimate fraction of business day elapsed and scale.
    # Business hours default: 09:00 - 21:00 UTC (12 hours). You can change if needed.
    business_start = dtime(hour=9, minute=0)
    business_end = dtime(hour=21, minute=0)
    now_utc = datetime.utcnow()
    start_dt = datetime.combine(now_utc.date(), business_start)
    end_dt = datetime.combine(now_utc.date(), business_end)
    total_business_seconds = max(1.0, (end_dt - start_dt).total_seconds())
    elapsed_seconds = (now_utc - start_dt).total_seconds()
    frac = np.clip(elapsed_seconds / total_business_seconds, 0.01, 0.99)

    # Simple linear scaling: predicted_end = observed_so_far / frac
    try:
        predicted_end_from_obs = observed_so_far / frac
    except Exception:
        predicted_end_from_obs = base_pred

    # Combine model (base_pred) and time-scaled projection by weighted average
    # Weight more to observed projection when many invoices exist today
    invoices_count_today = len(today_rows)
    weight_obs = np.clip(invoices_count_today / 50.0, 0.1, 0.9)  # adjust sensitivity
    combined_pred = (weight_obs * predicted_end_from_obs) + ((1-weight_obs) * base_pred)

    # Final: clamp non-negative
    full_pred = max(0.0, float(combined_pred))
    running_proj = full_pred
    # add runtime details
    meta.update({"observed_so_far": observed_so_far, "invoices_today": invoices_count_today, "frac_of_business_day": float(frac)})
    return full_pred, running_proj, meta

def stock_health_label(products_df):
    if products_df.empty:
        return pd.DataFrame(columns=["name","stock","status"])
    df = products_df.copy()
    df["status"] = df["stock"].apply(lambda s: "low" if s < 8 else ("ok" if s < 50 else "healthy"))
    return df.sort_values("stock")

# ---------- Firebase helpers ----------
def push_invoice_to_firebase(app, invoice_dict):
    if app is None or not _HAS_FIREBASE_ADMIN:
        return False, "Firebase not configured"
    try:
        ref = db.reference("/invoices", app=app)
        key = ref.push(invoice_dict)
        return True, key.key
    except Exception as e:
        return False, str(e)

# ---------- UI ----------
st.title("Lovis Tiny Town — Fast (Neon + Firebase)")
logo_html = try_load_logo(LOGO)
if logo_html:
    st.markdown(logo_html, unsafe_allow_html=True)

# login (demo)
if "logged_in" not in st.session_state:
    st.session_state["logged_in"] = False
if not st.session_state["logged_in"]:
    st.info("Demo login: admin / 1234  (no external auth in lite mode)")
    role = st.radio("Role", ["Admin","Employee"], index=1, horizontal=True)
    user = st.text_input("Username")
    pwd = st.text_input("Password", type="password")
    if st.button("Login"):
        if (user.strip().lower() == "admin" and pwd.strip() == "1234") or (user.strip().lower() == "employee" and pwd.strip() == "1234"):
            st.session_state["logged_in"] = True
            st.session_state["user_role"] = "admin" if user.strip().lower()=="admin" else "employee"
            st.rerun()
        else:
            st.error("Invalid demo credentials")
    st.stop()

# connect Neon
engine = None
try:
    engine = make_engine_strict()
    st.sidebar.success("Connected to Neon/Postgres")
except Exception as e:
    st.sidebar.error("Neon connection failed. See message above.")
    st.stop()

# init firebase (best-effort)
firebase_app = try_init_firebase()

# Controls: auto-refresh
col1, col2, col3 = st.columns([2,2,1])
with col1:
    auto_refresh = st.checkbox("Auto-refresh (clears cache)", value=False, key="auto_refresh")
with col2:
    refresh_interval = st.number_input("Refresh interval (s)", min_value=5, value=12, step=1, key="refresh_interval")
with col3:
    if st.button("Refresh now"):
        load_invoices.clear(); load_products.clear(); load_invoice_items.clear()
        st.rerun()

# automatic refresh loop (non-blocking)
if st.session_state.get("auto_refresh", False):
    now_ts = time.time()
    last = st.session_state.get("last_refresh_ts", 0)
    if now_ts - last > st.session_state.get("refresh_interval", refresh_interval):
        st.session_state["last_refresh_ts"] = now_ts
        load_invoices.clear(); load_products.clear(); load_invoice_items.clear()
        st.rerun()

# load data
# load data
invoices_df = load_invoices()
products_df = load_products()
invoice_items_df = load_invoice_items()
# KPIs and prediction
today_total, today_count = (0.0, 0)
if not invoices_df.empty:
    # ensure date column is datetimelike (in case cache invalidation or odd types)
    if not pd.api.types.is_datetime64_any_dtype(invoices_df["date"]):
        invoices_df["date"] = pd.to_datetime(invoices_df["date"], errors="coerce")
    invoices_df = invoices_df.dropna(subset=["date"]).reset_index(drop=True)
    today_total = float(invoices_df[invoices_df["date"].dt.date == datetime.utcnow().date()]["total"].sum())
    today_count = int(len(invoices_df[invoices_df["date"].dt.date == datetime.utcnow().date()]))
series_30 = series_last_n_days(invoices_df, n=30)
full_pred, running_proj, pred_meta = predict_today(invoices_df, weeks=PREDICT_WEEKS, min_samples=PREDICT_MIN_SAMPLES)

# compute historical same-weekday stats for display
hist_vals = []
if not invoices_df.empty:
    for w in range(1, PREDICT_WEEKS+1):
        d = (datetime.utcnow().date() - timedelta(weeks=w))
        rows = invoices_df[invoices_df["date"].dt.date == d]
        if len(rows) > 0:
            hist_vals.append(float(rows["total"].sum()))
if len(hist_vals) >= 2:
    hmean = float(np.mean(hist_vals))
    hstd = float(np.std(hist_vals, ddof=0))
else:
    hmean = float(series_30["sales"].mean()) if not series_30.empty else 0.0
    hstd = float(series_30["sales"].std(ddof=0)) if len(series_30) > 1 else 0.0

def sales_health(today_sales, hist_mean, hist_std):
    if hist_std == 0:
        return "Unknown"
    z = (today_sales - hist_mean) / (hist_std + 1e-9)
    if z >= 0.5:
        return "Good"
    if z <= -0.5:
        return "Poor"
    return "Normal"

health = sales_health(today_total, hmean, hstd)

# KPI row
k1,k2,k3,k4,k5 = st.columns([1.6,1,1,1,1])
k1.metric("Total Sales (recent window)", f"{CURRENCY}{invoices_df['total'].sum():,.2f}")
k2.metric("Today sales", f"{CURRENCY}{today_total:,.2f}")
k3.metric("Invoices today", f"{today_count}")
k4.metric("Predicted (today)", f"{CURRENCY}{full_pred:,.2f}")
k5.metric("Health", health)

st.divider()

# Layout: charts + side
left, right = st.columns([3,1])
with left:
    st.subheader("Daily Sales — Last 30 days")
    fig = px.area(series_30, x="date", y="sales", template="plotly_dark", color_discrete_sequence=["#ffd27f"])
    fig.update_layout(margin=dict(t=10,b=10))
    st.plotly_chart(fig, use_container_width=True)

    st.subheader("Top products by revenue (recent items)")
    if not invoice_items_df.empty and not products_df.empty:
        merged = invoice_items_df.merge(products_df, left_on="product_id", right_on="id", how="left", suffixes=("_item","_prod"))
        merged["revenue"] = merged["quantity"] * merged["price"]
        merged["label"] = merged["product_name"].where(merged["product_name"]!="", merged["name"])
        top = merged.groupby("label")["revenue"].sum().reset_index().sort_values("revenue", ascending=False).head(10)
        if not top.empty:
            fig2 = px.bar(top, x="label", y="revenue", template="plotly_dark")
            st.plotly_chart(fig2, use_container_width=True)
        else:
            st.info("No product sales data available.")
    else:
        st.info("Invoice items or products not available in DB.")

with right:
    st.subheader("Stock snapshot")
    sh = stock_health_label(products_df)
    if not sh.empty:
        st.dataframe(sh.head(12), use_container_width=True)
    else:
        st.info("No product records.")

    st.markdown("### Quick insights")
    st.write(f"- Predicted today: {CURRENCY}{full_pred:,.2f}  (method: {pred_meta.get('method','-')})")
    st.write(f"- Observed today so far: {CURRENCY}{pred_meta.get('observed_so_far',0):,.2f}")
    st.write(f"- Historical mean (same weekday): {CURRENCY}{hmean:,.2f}")
    st.write(f"- Historical std: {CURRENCY}{hstd:,.2f}")
    st.write(f"- Samples used: {pred_meta.get('n',0)}")
    if pred_meta.get("ci"):
        low,high = pred_meta["ci"]
        st.write(f"- 95% CI: {CURRENCY}{low:,.2f} — {CURRENCY}{high:,.2f}")
    st.write(f"- Health: {health}")

st.divider()

# Recent invoices list + export
st.subheader("Recent invoices")
if not invoices_df.empty:
    tail = invoices_df.sort_values("date", ascending=False).head(30)
    tail_disp = tail.copy()
    tail_disp["date"] = tail_disp["date"].dt.strftime("%Y-%m-%d %H:%M")
    st.dataframe(tail_disp[["id","date","customer_name","total"]], use_container_width=True)
    st.download_button("Export invoices CSV", data=tail.to_csv(index=False).encode("utf-8"), file_name="invoices_recent.csv")
else:
    st.info("No invoices found in DB.")

st.divider()

# POS for employee
if st.session_state.get("user_role","employee") == "employee":
    st.subheader("Point of Sale — Create quick invoice")
    c1,c2 = st.columns([2,1])
    cust = c1.text_input("Customer name")
    phone = c2.text_input("Phone")

    st.markdown("Add product")
    if products_df.empty:
        st.info("No products available")
    else:
        prod_search = st.text_input("Search product", key="pos_search")
        if prod_search:
            choices = products_df[products_df["name"].str.contains(prod_search, case=False, na=False)].to_dict("records")
        else:
            choices = products_df.to_dict("records")
        if choices:
            select_idx = st.selectbox("Pick product", options=list(range(len(choices))),
                                      format_func=lambda i: f'{choices[i]["name"]} • {CURRENCY}{choices[i]["selling_price"]:.2f} • stock {choices[i]["stock"]}')
            item = choices[select_idx]
            qty = st.number_input("Quantity", min_value=1, max_value=max(1,int(item.get("stock",1))), value=1, key="pos_qty")
            rate = st.number_input("Rate override", value=float(item.get("selling_price",0)), format="%.2f", key="pos_rate")
            gst_val = float(item.get("gst_percent",0) or 0.0)
            if st.button("Add to cart", key="pos_add"):
                cart = st.session_state.get("cart", [])
                cart.append({"product_id": item["id"], "product_name": item["name"], "quantity": int(qty), "price": float(rate), "gst_percent": gst_val})
                st.session_state["cart"] = cart
                st.success("Added to cart")
        else:
            st.info("No matching products")

    st.markdown("### Cart")
    cart = st.session_state.get("cart", [])
    if cart:
        for idx, it in enumerate(cart):
            cols = st.columns([3,1,1,1])
            cols[0].write(it["product_name"])
            q = cols[1].number_input(f"Qty_{idx}", value=int(it["quantity"]), min_value=1, key=f"cart_qty_{idx}")
            r = cols[2].number_input(f"Rate_{idx}", value=float(it["price"]), format="%.2f", key=f"cart_rate_{idx}")
            if cols[3].button("Remove", key=f"cart_rm_{idx}"):
                cart.pop(idx)
                st.session_state["cart"] = cart
                st.experimental_rerun()
            cart[idx]["quantity"] = int(q)
            cart[idx]["price"] = float(r)
        st.session_state["cart"] = cart

        subtotal = sum([it["quantity"] * it["price"] for it in cart])
        total_gst = sum([(it["price"]*it["quantity"]) * (it.get("gst_percent",0)/100.0) for it in cart])
        grand = subtotal + total_gst
        st.write(f"Subtotal: {CURRENCY}{subtotal:,.2f}")
        st.write(f"GST: {CURRENCY}{total_gst:,.2f}")
        st.write(f"Grand total: {CURRENCY}{grand:,.2f}")

        if st.button("Save invoice to DB"):
            try:
                now = datetime.utcnow()
                invno = f"LTT-{now.strftime('%Y%m%d%H%M%S')}"
                # insert invoice and items atomically
                with engine.begin() as conn:
                    ins_inv = text("""
                        INSERT INTO invoices (invoice_no, customer_name, customer_phone, total, created_at)
                        VALUES (:invno, :cn, :cp, :total, :created)
                        RETURNING id
                    """)
                    # Using RETURNING for Postgres/Neon
                    res = conn.execute(ins_inv, {"invno": invno, "cn": cust or "Walk-in", "cp": phone or "", "total": float(grand), "created": now})
                    try:
                        new_id = int(res.scalar())
                    except Exception:
                        r = res.fetchone()
                        new_id = int(r[0]) if r else None

                    for it in cart:
                        conn.execute(text("""
                            INSERT INTO invoice_items (invoice_id, product_id, product_name, quantity, price, gst_percent, line_total)
                            VALUES (:inv, :pid, :pname, :qty, :price, :gst, :lt)
                        """), {"inv": new_id, "pid": it.get("product_id"), "pname": it.get("product_name"),
                               "qty": int(it["quantity"]), "price": float(it["price"]), "gst": float(it.get("gst_percent",0)),
                               "lt": float(it["quantity"]*it["price"])})
                        # decrement stock if possible (best-effort)
                        try:
                            conn.execute(text("UPDATE products SET stock = GREATEST(0, stock - :qty) WHERE id = :pid"),
                                         {"qty": int(it["quantity"]), "pid": it.get("product_id")})
                        except Exception:
                            pass

                st.success(f"Saved invoice {invno}")
                # push to firebase if configured
                if firebase_app:
                    invoice_dict = {"invoice_no": invno, "customer_name": cust or "Walk-in", "total": float(grand), "created_at": now.isoformat()}
                    ok, resp = push_invoice_to_firebase(firebase_app, invoice_dict)
                    if ok:
                        st.info(f"Pushed invoice to Firebase (key: {resp})")
                    else:
                        st.warning(f"Failed to push to Firebase: {resp}")
                # clear caches + cart
                st.session_state["cart"] = []
                load_invoices.clear(); load_invoice_items.clear(); load_products.clear()
                st.experimental_rerun()
            except Exception as e:
                st.error("Save failed: " + str(e))
    else:
        st.info("Cart empty")

st.caption("Neon-only + Firebase Realtime DB sync. Set NEONDB_URL and FIREBASE_KEY_PATH / FIREBASE_DB_URL before running.")