# app.py — Lovis Tiny Town (Neon-only, atomic invoice numbering, faster, admin bulk delete)
import os
import base64
import hashlib
import time as _time
from datetime import datetime, date, timedelta, UTC
from io import BytesIO

import streamlit as st
import pandas as pd
import plotly.express as px

from sqlalchemy import (
    create_engine, Column, Integer, String, Float, DateTime, ForeignKey, Text, func, text, select
)
from sqlalchemy.orm import sessionmaker, relationship, declarative_base
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

# Optional PDF builder
try:
    from fpdf import FPDF
    _HAS_FPDF = True
except Exception:
    _HAS_FPDF = False

# Optional passlib
try:
    from passlib.hash import bcrypt  # type: ignore
    _HAS_PASSLIB = True
except Exception:
    _HAS_PASSLIB = False

from PIL import Image

# -------------------------
# CONFIG
# -------------------------
st.set_page_config(page_title="Lovis Tiny Town — Beast", page_icon="💖", layout="wide")

# Put your Neon/Postgres URL here or in env var NEONDB_URL
NEONDB_URL = os.getenv(
    "NEONDB_URL",
    "postgresql://neondb_owner:npg_F5B6uoPtadNW@ep-restless-bar-adtfk2ah.c-2.us-east-1.aws.neon.tech/BillingSoftwares?sslmode=require&channel_binding=require"
)
if not NEONDB_URL:
    st.error("NEONDB_URL not configured. Set NEONDB_URL env var or edit the file.")
    st.stop()

LOGO_FILE = "lovis_logo.png"
CURRENCY = "₹"
AUTO_REFRESH_DEFAULT = 12

Base = declarative_base()

# -------------------------
# MODELS
# -------------------------
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String(120), unique=True, nullable=False, index=True)
    password_hash = Column(Text, nullable=False)
    role = Column(String(32), nullable=False)
    full_name = Column(String(200), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Product(Base):
    __tablename__ = "products"
    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False, index=True)
    category = Column(String(100), nullable=True)
    selling_price = Column(Float, default=0.0)
    gst_percent = Column(Float, default=0.0)
    stock = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


class Invoice(Base):
    __tablename__ = "invoices"
    id = Column(Integer, primary_key=True)
    invoice_no = Column(String(128), nullable=False, unique=True, index=True)
    customer_name = Column(String(255), nullable=True)
    customer_phone = Column(String(32), nullable=True)
    subtotal = Column(Float, default=0.0)
    total_gst = Column(Float, default=0.0)
    total = Column(Float, default=0.0)
    created_at = Column(DateTime, default=datetime.utcnow)
    items = relationship("InvoiceItem", back_populates="invoice", cascade="all, delete-orphan")


class InvoiceItem(Base):
    __tablename__ = "invoice_items"
    id = Column(Integer, primary_key=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"))
    product_id = Column(Integer, ForeignKey("products.id"), nullable=True)
    product_name = Column(String(255), nullable=False)
    quantity = Column(Integer, default=1)
    price = Column(Float, default=0.0)
    gst_percent = Column(Float, default=0.0)
    line_total = Column(Float, default=0.0)
    invoice = relationship("Invoice", back_populates="items")


class Supplier(Base):
    __tablename__ = "suppliers"
    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False)
    phone = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    id = Column(Integer, primary_key=True)
    actor = Column(String(120))
    action = Column(String(255))
    details = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


# Lightweight table to atomically allocate invoice sequence numbers per day
class InvoiceCounter(Base):
    __tablename__ = "invoice_counters"
    # date is stored as YYYYMMDD string
    date = Column(String(16), primary_key=True)
    seq = Column(Integer, nullable=False, default=0)


# -------------------------
# UTIL / UI HELPERS
# -------------------------
def try_load_logo(file_source, width=120):
    """
    Loads a logo from either a file path (str) or an in-memory object (BytesIO).
    """
    try:
        # Image.open() can handle both paths and file-like objects
        img = Image.open(file_source).convert("RGBA")

        w, h = img.size
        if w > width:
            ratio = width / float(w)
            img = img.resize((int(w * ratio), int(h * ratio)))

        buf = BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()
        return f'<img src="data:image/png;base64,{b64}" style="width:{width}px; border-radius:8px; box-shadow:0 6px 18px rgba(0,0,0,0.6)" />'
    except Exception:
        return None


def hash_password(pw: str) -> str:
    if _HAS_PASSLIB:
        return bcrypt.hash(pw)
    salt = base64.b64encode(os.urandom(8)).decode()
    digest = hashlib.sha256((salt + pw).encode("utf-8")).hexdigest()
    return f"sha256${salt}${digest}"


def verify_password(stored: str, pw: str) -> bool:
    if not stored:
        return False
    if _HAS_PASSLIB:
        try:
            return bcrypt.verify(pw, stored)
        except Exception:
            return False
    try:
        pref, salt, digest = stored.split("$", 2)
        if pref != "sha256":
            return False
        return hashlib.sha256((salt + pw).encode("utf-8")).hexdigest() == digest
    except Exception:
        return False


def generate_invoice_pdf_buffer(invoice_obj, items):
    if not _HAS_FPDF:
        return None
    pdf = FPDF()
    pdf.add_page()
    pdf.set_auto_page_break(True, margin=12)
    pdf.set_font("Arial", "B", 16)
    pdf.cell(0, 8, "Lovis Tiny Town", ln=True, align="C")
    pdf.set_font("Arial", "", 10)
    pdf.cell(0, 6, f"Invoice No: {invoice_obj.invoice_no}", ln=True)
    pdf.cell(0, 6, f"Customer: {invoice_obj.customer_name or 'Walk-in'}    Phone: {invoice_obj.customer_phone or ''}", ln=True)
    pdf.cell(0, 6, f"Date: {invoice_obj.created_at.strftime('%Y-%m-%d %H:%M')}", ln=True)
    pdf.ln(4)
    pdf.set_font("Arial", "B", 11)
    pdf.cell(80, 8, "PRODUCT", border=1)
    pdf.cell(20, 8, "QTY", border=1, align="C")
    pdf.cell(30, 8, "RATE", border=1, align="R")
    pdf.cell(20, 8, "GST%", border=1, align="R")
    pdf.cell(30, 8, "SUBTOTAL", border=1, align="R")
    pdf.ln()
    pdf.set_font("Arial", "", 10)
    for it in items:
        subtotal_line = it["quantity"] * it["price"]
        pdf.cell(80, 7, str(it["product_name"])[:35], border=1)
        pdf.cell(20, 7, str(it["quantity"]), border=1, align="C")
        pdf.cell(30, 7, f"{it['price']:.2f}", border=1, align="R")
        pdf.cell(20, 7, f"{it.get('gst_percent',0):.0f}%", border=1, align="R")
        pdf.cell(30, 7, f"{subtotal_line:.2f}", border=1, align="R")
        pdf.ln()
    pdf.ln(6)
    pdf.cell(160, 6, "SUBTOTAL (Pre-GST)", align="R")
    pdf.cell(30, 6, f"{invoice_obj.subtotal:.2f}", border=1, align="R")
    pdf.ln()
    pdf.cell(160, 6, "TOTAL GST", align="R")
    pdf.cell(30, 6, f"{invoice_obj.total_gst:.2f}", border=1, align="R")
    pdf.ln()
    pdf.set_font("Arial", "B", 12)
    pdf.cell(160, 8, "GRAND TOTAL (Inc. GST)", align="R")
    pdf.cell(30, 8, f"{invoice_obj.total:.2f}", border=1, align="R")
    pdf.ln(10)
    buf = BytesIO()
    pdf.output(buf)
    buf.seek(0)
    return buf


# -------------------------
# DB SETUP
# -------------------------
def create_engine_strict(url):
    try:
        eng = create_engine(url, future=True)
        # smoke test
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        return eng
    except Exception as e:
        st.error("Unable to connect to Postgres/Neon. Check NEONDB_URL and network.\n\nError: " + str(e))
        st.stop()


engine = create_engine_strict(NEONDB_URL)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

# create tables (safe to run)
Base.metadata.create_all(bind=engine)


# -------------------------
# Atomic invoice number allocator using invoice_counters table
# -------------------------
def acquire_invoice_no(sess):
    """
    Atomically increment/return today's invoice counter.
    Uses SELECT ... FOR UPDATE to serialize increments.
    Returns string like 'LTT-YYYYMMDD-0001'.
    """
    today = datetime.now(UTC).strftime("%Y%m%d")
    # Use DB transaction context (caller should be in a session)
    # We use raw SQL locking to avoid ORM complexity.
    # Note: this should be called inside a session transaction (sess.begin())
    res = sess.execute(
        text("SELECT seq FROM invoice_counters WHERE date = :d FOR UPDATE"),
        {"d": today},
    ).fetchone()
    if res is None:
        seq = 1
        sess.execute(
            text("INSERT INTO invoice_counters(date, seq) VALUES (:d, :s)"),
            {"d": today, "s": seq},
        )
    else:
        seq = int(res[0]) + 1
        sess.execute(
            text("UPDATE invoice_counters SET seq = :s WHERE date = :d"),
            {"s": seq, "d": today},
        )
    invno = f"LTT-{today}-{seq:04d}"
    return invno


# -------------------------
# CACHED READERS (optimized)
# -------------------------
@st.cache_data(ttl=25)
def get_products_df():
    sess = SessionLocal()
    try:
        rows = sess.execute(select(Product.id, Product.name, Product.category, Product.selling_price, Product.gst_percent, Product.stock).order_by(Product.name)).all()
        recs = [{"id": r.id, "name": r.name, "category": r.category or "", "selling_price": float(r.selling_price or 0.0), "gst_percent": float(r.gst_percent or 0.0), "stock": int(r.stock or 0)} for r in rows]
        return pd.DataFrame(recs)
    finally:
        sess.close()


@st.cache_data(ttl=20)
def get_invoices_df(limit=1000):
    sess = SessionLocal()
    try:
        rows = sess.execute(select(Invoice.id, Invoice.invoice_no, Invoice.customer_name, Invoice.total, Invoice.created_at).order_by(Invoice.created_at.desc()).limit(limit)).all()
        recs = [{"id": r.id, "invoice_no": r.invoice_no, "customer_name": r.customer_name, "total": float(r.total or 0.0), "created_at": r.created_at} for r in rows]
        df = pd.DataFrame(recs)
        if not df.empty:
            df["created_at"] = pd.to_datetime(df["created_at"])
        return df
    finally:
        sess.close()


# -------------------------
# Bootstrap demo users if empty
# -------------------------
def seed_demo_users():
    sess = SessionLocal()
    try:
        cnt = sess.execute(select(func.count(User.id))).scalar() or 0
        if cnt == 0:
            a = User(username="admin", password_hash=hash_password("1234"), role="admin", full_name="Admin")
            e = User(username="employee", password_hash=hash_password("1234"), role="employee", full_name="Employee")
            sess.add_all([a, e])
            sess.commit()
    except Exception:
        sess.rollback()
    finally:
        sess.close()


seed_demo_users()


# -------------------------
# UI STYLE
# -------------------------
st.markdown("""
<style>
.stApp { background: linear-gradient(180deg,#071018 0%,#08131a 100%); color:#e6eef6; }
.title { font-size:28px; color:#ffd27f; font-weight:800; margin-bottom:4px; }
.small { color:#cbdaf2; font-size:13px; }
.card { background: linear-gradient(180deg, rgba(255,255,255,0.02), rgba(255,255,255,0.01)); padding:12px; border-radius:12px; border:1px solid rgba(255,255,255,0.03); }
.kpi { font-size:20px; font-weight:700; color:#fff; }
.btn-danger { background:#e45757;color:white;padding:6px 10px;border-radius:8px;border:none; }
</style>
""", unsafe_allow_html=True)


# -------------------------
# SESSION DEFAULTS
# -------------------------
st.session_state.setdefault("logged_in", False)
st.session_state.setdefault("user_id", None)
st.session_state.setdefault("user_role", None)
st.session_state.setdefault("cart", [])
st.session_state.setdefault("last_refresh", 0)
st.session_state.setdefault("refresh_interval", AUTO_REFRESH_DEFAULT)
st.session_state.setdefault("auto_refresh", False)


# -------------------------
# LOGIN
# -------------------------
def login_box():
    col1, col2 = st.columns([1, 3])
    with col1:
        logo_html = try_load_logo(LOGO_FILE, width=110)
        if logo_html:
            st.markdown(logo_html, unsafe_allow_html=True)
    with col2:
        st.markdown("<div class='title'>Lovis Tiny Town</div><div class='small'>Admin & Employee — demo admin/1234 or employee/1234</div>", unsafe_allow_html=True)
    role = st.radio("Role", options=["admin", "employee"], index=1, horizontal=True)
    user = st.text_input("Username", key="login_user")
    pwd = st.text_input("Password", type="password", key="login_pwd")
    if st.button("Login"):
        sess = SessionLocal()
        try:
            u = sess.execute(select(User).where(func.lower(User.username) == user.strip().lower())).scalars().first()
            if u and verify_password(u.password_hash, pwd):
                st.session_state["logged_in"] = True
                st.session_state["user_id"] = u.id
                st.session_state["user_role"] = u.role
                st.success(f"Welcome {u.full_name or u.username} ({u.role})")
                st.rerun()
            # demo shortcuts
            if user.strip().lower() == "admin" and pwd == "1234":
                st.session_state["logged_in"] = True
                st.session_state["user_role"] = "admin"
                st.rerun()
            if user.strip().lower() == "employee" and pwd == "1234":
                st.session_state["logged_in"] = True
                st.session_state["user_role"] = "employee"
                st.rerun()
            st.error("Invalid credentials")
        finally:
            sess.close()


if not st.session_state["logged_in"]:
    login_box()
    st.stop()


# Topbar / logout
role = st.session_state.get("user_role", "employee")
st.sidebar.markdown(f"Role: {role.capitalize()}")
if st.sidebar.button("Logout"):
    for k in ["logged_in", "user_role", "user_id", "cart"]:
        st.session_state.pop(k, None)
    st.rerun()

# Auto-refresh controls
st.sidebar.checkbox("Auto-refresh", value=st.session_state.get("auto_refresh", False), key="auto_refresh")
st.sidebar.number_input("Refresh interval (s)", min_value=3, value=st.session_state.get("refresh_interval", AUTO_REFRESH_DEFAULT), step=1, key="refresh_interval")
if st.session_state.get("auto_refresh", False):
    now_ts = _time.time()
    last = st.session_state.get("last_refresh", 0)
    if now_ts - last > float(st.session_state.get("refresh_interval", AUTO_REFRESH_DEFAULT)):
        get_products_df.clear(); get_invoices_df.clear()
        st.session_state["last_refresh"] = now_ts
        st.rerun()


# ---------- KPIs ----------
invoices_df = get_invoices_df()
products_df = get_products_df()

total_sales = invoices_df["total"].sum() if not invoices_df.empty else 0.0
today_dt = date.today()
if not invoices_df.empty and "created_at" in invoices_df.columns:
    today_sales = invoices_df.loc[invoices_df["created_at"].dt.date == today_dt, "total"].sum()
    invoices_today = invoices_df.loc[invoices_df["created_at"].dt.date == today_dt].shape[0]
else:
    today_sales = 0.0; invoices_today = 0
avg_bill = (today_sales / invoices_today) if invoices_today else 0.0

col_k1, col_k2, col_k3, col_k4, col_k5 = st.columns([2,1,1,1,1])
with col_k1:
    st.markdown(f"<div class='card'><div class='small'>Total Sales</div><div class='kpi'>{CURRENCY}{total_sales:,.2f}</div></div>", unsafe_allow_html=True)
with col_k2:
    st.markdown(f"<div class='card'><div class='small'>Today Sales</div><div class='kpi'>{CURRENCY}{today_sales:,.2f}</div></div>", unsafe_allow_html=True)
with col_k3:
    st.markdown(f"<div class='card'><div class='small'>Invoices Today</div><div class='kpi'>{invoices_today}</div></div>", unsafe_allow_html=True)
with col_k4:
    st.markdown(f"<div class='card'><div class='small'>Avg Bill</div><div class='kpi'>{CURRENCY}{avg_bill:,.2f}</div></div>", unsafe_allow_html=True)
with col_k5:
    st.markdown(f"<div class='card'><div class='small'>Products</div><div class='kpi'>{len(products_df) if not products_df.empty else 0}</div></div>", unsafe_allow_html=True)

st.markdown("---")


# -------------------------
# ADMIN CONSOLE
# -------------------------
if role == "admin":
    st.header("Admin Console")
    page = st.sidebar.selectbox("Menu", ["Overview","Products","CSV Import","Invoices","Employees","Suppliers","Analytics","Audit Log","Settings"])
    if page == "Overview":
        st.subheader("30-day Sales")
        if invoices_df.empty:
            rng = pd.date_range(end=datetime.now(), periods=30)
            vals = [0]*len(rng)
            series = pd.DataFrame({"date": rng, "sales": vals})
        else:
            s = invoices_df.set_index("created_at").resample("D")["total"].sum().reset_index().tail(30)
            s.columns = ["date","sales"]
            series = s
        fig = px.area(series, x="date", y="sales", template="plotly_dark", color_discrete_sequence=["#ffd27f"])
        st.plotly_chart(fig, use_container_width=True)

    elif page == "Products":
        st.subheader("Products — Add / Edit / Delete")
        with st.form("add_prod", clear_on_submit=True):
            pn = st.text_input("Name")
            pc = st.text_input("Category")
            pp = st.number_input("Selling price", min_value=0.0, format="%.2f")
            pg = st.number_input("GST %", min_value=0.0, format="%.2f")
            ps = st.number_input("Stock", min_value=0, step=1, value=0)
            if st.form_submit_button("Add product"):
                sess = SessionLocal()
                try:
                    p = Product(name=pn.strip(), category=(pc or "").strip(), selling_price=float(pp), gst_percent=float(pg), stock=int(ps))
                    sess.add(p); sess.commit()
                    sess.add(AuditLog(actor="admin", action="add_product", details=f"{pn}")); sess.commit()
                    st.success("Product added")
                    get_products_df.clear()
                except Exception as e:
                    sess.rollback(); st.error("Add error: "+str(e))
                finally:
                    sess.close()

        st.markdown("#### Existing products (use search below)")
        st.dataframe(get_products_df(), use_container_width=True)

        st.markdown("##### Edit / Delete specific product")
        pid = st.number_input("Product ID to edit/delete (enter ID)", min_value=0, step=1)
        if st.button("Load product"):
            if pid > 0:
                sess = SessionLocal()
                try:
                    p = sess.get(Product, int(pid))
                    if not p:
                        st.warning("Not found")
                    else:
                        st.session_state["_edit_prod"] = p.id
                        st.session_state["_edit_name"] = p.name
                        st.session_state["_edit_cat"] = p.category
                        st.session_state["_edit_price"] = float(p.selling_price or 0.0)
                        st.session_state["_edit_gst"] = float(p.gst_percent or 0.0)
                        st.session_state["_edit_stock"] = int(p.stock or 0)
                        st.success("Loaded for edit")
                finally:
                    sess.close()

        if "_edit_prod" in st.session_state:
            st.markdown("### Edit product")
            en = st.text_input("Name", value=st.session_state["_edit_name"], key="e_name")
            ec = st.text_input("Category", value=st.session_state["_edit_cat"], key="e_cat")
            ep = st.number_input("Price", value=st.session_state["_edit_price"], format="%.2f", key="e_price")
            eg = st.number_input("GST %", value=st.session_state["_edit_gst"], format="%.2f", key="e_gst")
            es = st.number_input("Stock", value=st.session_state["_edit_stock"], key="e_stock")
            col1, col2 = st.columns([1,1])
            with col1:
                if st.button("Save changes"):
                    sess = SessionLocal()
                    try:
                        prod = sess.get(Product, int(st.session_state["_edit_prod"]))
                        prod.name = en.strip(); prod.category = (ec or "").strip(); prod.selling_price = float(ep); prod.gst_percent = float(eg); prod.stock = int(es)
                        sess.commit()
                        sess.add(AuditLog(actor="admin", action="edit_product", details=f"id={prod.id}")); sess.commit()
                        st.success("Saved"); get_products_df.clear()
                    except Exception as e:
                        sess.rollback(); st.error("Save error: "+str(e))
                    finally:
                        sess.close()
            with col2:
                if st.button("Delete product"):
                    sess = SessionLocal()
                    try:
                        prod = sess.get(Product, int(st.session_state["_edit_prod"]))
                        sess.delete(prod); sess.commit()
                        sess.add(AuditLog(actor="admin", action="delete_product", details=f"id={st.session_state['_edit_prod']}")); sess.commit()
                        st.success("Deleted")
                        get_products_df.clear()
                        for k in ["_edit_prod","_edit_name","_edit_cat","_edit_price","_edit_gst","_edit_stock"]:
                            st.session_state.pop(k, None)
                    except Exception as e:
                        sess.rollback(); st.error("Delete error: "+str(e))
                    finally:
                        sess.close()

        st.markdown("---")
        st.subheader("Delete ALL products (danger)")
        st.info("This will remove ALL product records and invoice_items. Type DELETEALL and click Confirm.")
        confirm_text = st.text_input("Type DELETEALL to confirm:", key="delete_all_input")
        if st.button("Confirm delete ALL products"):
            if confirm_text == "DELETEALL":
                sess = SessionLocal()
                try:
                    # fast truncate via SQL (Postgres)
                    sess.execute(text("TRUNCATE TABLE invoice_items RESTART IDENTITY CASCADE"))
                    sess.execute(text("TRUNCATE TABLE products RESTART IDENTITY CASCADE"))
                    sess.commit()
                    sess.add(AuditLog(actor="admin", action="delete_all_products", details="deleted all products")); sess.commit()
                    st.success("All products & invoice_items deleted.")
                    get_products_df.clear(); get_invoices_df.clear()
                except Exception as e:
                    sess.rollback(); st.error("Error deleting all: " + str(e))
                finally:
                    sess.close()
            else:
                st.warning("Type DELETEALL to confirm.")

    elif page == "CSV Import":
        st.subheader("Import products CSV (name,category,stock,selling_price,gst_percent)")
        uploaded = st.file_uploader("CSV file", type=["csv"])
        if uploaded:
            try:
                df = pd.read_csv(uploaded)
                st.dataframe(df.head())
                if st.button("Import now"):
                    lower_map = {c.lower(): c for c in df.columns}
                    if not {"name","selling_price","stock"}.issubset(lower_map.keys()):
                        st.error("CSV must contain at least: name,selling_price,stock (case-insensitive)")
                    else:
                        df = df.rename(columns={lower_map[k]:k for k in lower_map})
                        sess = SessionLocal()
                        imported = 0
                        try:
                            for _, r in df.iterrows():
                                p = Product(
                                    name=str(r.get("name")),
                                    category=str(r.get("category","") or ""),
                                    selling_price=float(r.get("selling_price") or 0.0),
                                    gst_percent=float(r.get("gst_percent") or 0.0),
                                    stock=int(r.get("stock") or 0)
                                )
                                sess.add(p); imported += 1
                            sess.commit()
                            sess.add(AuditLog(actor="admin", action="import_products", details=f"imported={imported}")); sess.commit()
                            st.success(f"Imported {imported} products")
                            get_products_df.clear()
                        except Exception as e:
                            sess.rollback(); st.error("Import error: "+str(e))
                        finally:
                            sess.close()
            except Exception as e:
                st.error("CSV read error: "+str(e))

    elif page == "Invoices":
        st.subheader("Invoices")
        df = get_invoices_df(limit=2000)
        if df.empty:
            st.info("No invoices yet")
        else:
            df2 = df.copy()
            df2["date"] = df2["created_at"].dt.strftime("%Y-%m-%d %H:%M")
            st.dataframe(df2[["invoice_no","customer_name","total","date"]], use_container_width=True)
            st.download_button("Export invoices CSV", data=df.to_csv(index=False).encode("utf-8"), file_name="invoices_export.csv")
            st.markdown("---")
            st.markdown("### Edit / Delete an invoice")
            inv_map = {f"{row.invoice_no} — {row.customer_name or 'Walk-in'} — {row.created_at.strftime('%Y-%m-%d %H:%M')}": int(row.id) for _, row in df.iterrows()}
            sel_label = st.selectbox("Pick invoice to edit", options=list(inv_map.keys()))
            sel_id = inv_map.get(sel_label)
            if st.button("Load invoice for edit"):
                sess = SessionLocal()
                try:
                    inv_obj = sess.get(Invoice, int(sel_id))
                    if not inv_obj:
                        st.warning("Invoice not found")
                    else:
                        st.session_state["_edit_inv_id"] = inv_obj.id
                        st.session_state["_edit_inv_no"] = inv_obj.invoice_no
                        st.session_state["_edit_cust_name"] = inv_obj.customer_name or ""
                        st.session_state["_edit_cust_phone"] = inv_obj.customer_phone or ""
                        ca = inv_obj.created_at or datetime.utcnow()
                        st.session_state["_edit_date"] = ca.date()
                        st.session_state["_edit_time"] = ca.time().replace(microsecond=0)
                        st.success(f"Loaded invoice {inv_obj.invoice_no} for edit")
                finally:
                    sess.close()

            if "_edit_inv_id" in st.session_state:
                st.markdown("#### Editing invoice: " + str(st.session_state.get("_edit_inv_no", "")))
                e_cname = st.text_input("Customer name", value=st.session_state.get("_edit_cust_name", ""), key="ie_cname")
                e_cphone = st.text_input("Customer phone", value=st.session_state.get("_edit_cust_phone", ""), key="ie_cphone")
                e_date = st.date_input("Invoice date", value=st.session_state.get("_edit_date", date.today()), key="ie_date")
                e_time = st.time_input("Invoice time", value=st.session_state.get("_edit_time", datetime.utcnow().time().replace(microsecond=0)), key="ie_time")
                col_a, col_b = st.columns([1,1])
                with col_a:
                    if st.button("Save invoice edits"):
                        sess = SessionLocal()
                        try:
                            inv_obj = sess.get(Invoice, int(st.session_state["_edit_inv_id"]))
                            if not inv_obj:
                                st.error("Invoice not found (maybe deleted?)")
                            else:
                                new_dt = datetime.combine(e_date, e_time)
                                inv_obj.customer_name = e_cname.strip() or None
                                inv_obj.customer_phone = e_cphone.strip() or None
                                inv_obj.created_at = new_dt
                                sess.commit()
                                sess.add(AuditLog(actor="admin", action="edit_invoice", details=f"id={inv_obj.id}")); sess.commit()
                                st.success("Invoice updated")
                                get_invoices_df.clear()
                        except Exception as e:
                            sess.rollback(); st.error("Save error: "+str(e))
                        finally:
                            sess.close()
                with col_b:
                    if st.button("Delete invoice (permanent)"):
                        confirm = st.checkbox("Yes, permanently delete invoice and restore stock", key="confirm_del")
                        if confirm:
                            sess = SessionLocal()
                            try:
                                inv_obj = sess.get(Invoice, int(st.session_state["_edit_inv_id"]))
                                if not inv_obj:
                                    st.error("Invoice not found")
                                else:
                                    for it in inv_obj.items:
                                        if it.product_id:
                                            p = sess.get(Product, int(it.product_id))
                                            if p:
                                                try:
                                                    p.stock = int(p.stock or 0) + int(it.quantity or 0)
                                                except Exception:
                                                    pass
                                    sess.delete(inv_obj); sess.commit()
                                    sess.add(AuditLog(actor="admin", action="delete_invoice", details=f"id={st.session_state['_edit_inv_id']}")); sess.commit()
                                    st.success("Invoice deleted and stock restored (if applicable)")
                                    for k in ["_edit_inv_id","_edit_inv_no","_edit_cust_name","_edit_cust_phone","_edit_date","_edit_time"]:
                                        st.session_state.pop(k, None)
                                    get_invoices_df.clear(); get_products_df.clear()
                            except Exception as e:
                                sess.rollback(); st.error("Delete error: "+str(e))
                            finally:
                                sess.close()

    elif page == "Employees":
        st.subheader("Employee management")
        sess = SessionLocal()
        try:
            users = sess.execute(select(User).order_by(User.id)).scalars().all()
            st.dataframe(pd.DataFrame([{"id":u.id,"username":u.username,"role":u.role,"full_name":u.full_name} for u in users]))
            with st.form("add_user"):
                un = st.text_input("username")
                fn = st.text_input("full name")
                pw = st.text_input("password")
                role_sel = st.selectbox("role", ["employee","admin"])
                if st.form_submit_button("Create user"):
                    try:
                        nu = User(username=un.strip(), password_hash=hash_password(pw), role=role_sel, full_name=fn.strip())
                        sess.add(nu); sess.commit()
                        sess.add(AuditLog(actor="admin", action="add_user", details=f"{un}")); sess.commit()
                        st.success("User created"); st.experimental_rerun()
                    except Exception as e:
                        sess.rollback(); st.error("Create error: "+str(e))
        finally:
            sess.close()

    elif page == "Suppliers":
        st.subheader("Suppliers")
        sess = SessionLocal()
        try:
            s = sess.execute(select(Supplier)).scalars().all()
            st.dataframe(pd.DataFrame([{"id":x.id,"name":x.name,"phone":x.phone} for x in s]))
            with st.form("add_sup"):
                sn = st.text_input("name"); sp = st.text_input("phone")
                if st.form_submit_button("Add supplier"):
                    try:
                        spobj = Supplier(name=sn.strip(), phone=sp.strip()); sess.add(spobj); sess.commit()
                        sess.add(AuditLog(actor="admin", action="add_supplier", details=sn)); sess.commit()
                        st.success("Added"); st.experimental_rerun()
                    except Exception as e:
                        sess.rollback(); st.error("Add error: "+str(e))
        finally:
            sess.close()

    elif page == "Analytics":
        st.subheader("Analytics")
        sess = SessionLocal()
        try:
            q = sess.execute(select(InvoiceItem.product_name, func.sum(InvoiceItem.line_total).label("revenue")).group_by(InvoiceItem.product_name).order_by(text("revenue desc")).limit(10)).all()
            top = pd.DataFrame([{"name": r.product_name, "revenue": float(r.revenue)} for r in q])
            if not top.empty:
                fig = px.bar(top, x="name", y="revenue", template="plotly_dark")
                st.plotly_chart(fig, use_container_width=True)
            else:
                st.info("No sales yet")
            df = get_invoices_df(limit=2000)
            if not df.empty:
                df2 = df.copy(); df2["week"] = df2["created_at"].dt.isocalendar().week
                weekly = df2.groupby("week")["total"].sum().reset_index().tail(12)
                fig2 = px.bar(weekly, x="week", y="total", template="plotly_dark", title="Last 12 weeks")
                st.plotly_chart(fig2, use_container_width=True)
        finally:
            sess.close()

    elif page == "Audit Log":
        st.subheader("Audit logs")
        sess = SessionLocal()
        try:
            logs = sess.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(200)).scalars().all()
            st.dataframe(pd.DataFrame([{"actor":l.actor,"action":l.action,"details":l.details,"when":l.created_at} for l in logs]))
        finally:
            sess.close()

    # In the `if role == "admin":` block, under `elif page == "Settings":`

    elif page == "Settings":
        st.subheader("Settings")
        st.markdown(f"- NEONDB: {'configured' if NEONDB_URL else 'not configured'}")
        
        # --- ADD THIS NEW SECTION ---
        st.markdown("---")
        st.subheader("Upload New Logo")
        st.info("The current logo is loaded from the file 'lovis_logo.png'. You can upload a new one here.")

        uploaded_logo = st.file_uploader("Choose a new logo image", type=["png", "jpg", "jpeg"])

        if uploaded_logo is not None:
            # Here, we pass the uploaded object directly to our improved function
            logo_html = try_load_logo(uploaded_logo, width=150)
            if logo_html:
                st.markdown("### New Logo Preview:")
                st.markdown(logo_html, unsafe_allow_html=True)
                # You could add a button here to save the uploaded file to disk
                # and replace the default 'lovis_logo.png'
        # --- END OF NEW SECTION ---


# -------------------------
# EMPLOYEE POS (with atomic invoice allocation)
# -------------------------
else:
    st.header("Employee — Point of Sale")
    left, right = st.columns([2,1])
    with left:
        st.subheader("Create Invoice")
        c1, c2 = st.columns([2,1])
        cust_name = c1.text_input("Customer name")
        cust_phone = c2.text_input("Phone")

        st.markdown("Invoice date & time (UTC, editable)")
        bill_date = st.date_input("Invoice date", value=date.today(), key="bill_date")
        now_time = datetime.now(UTC).time().replace(microsecond=0)
        bill_time = st.time_input("Invoice time", value=now_time, key="bill_time")
        st.markdown("---")

        st.markdown("### Add product")
        dfp = get_products_df()
        if dfp.empty:
            st.info("No products in inventory")
            product_list = []
        else:
            show_all = st.checkbox("Show all products", value=False, help="Toggle to display the full product list")
            search = st.text_input("Search product (name)", key="prod_search")
            if not show_all and not search:
                st.info("Search for a product by name or toggle 'Show all products' to browse.")
                product_list = []
            else:
                if search:
                    product_list = dfp[dfp["name"].str.contains(search, case=False, na=False)].to_dict("records")
                else:
                    product_list = dfp.to_dict("records")

        if product_list:
            labels = [f"{p['name']} • {CURRENCY}{p['selling_price']:.2f} • GST {p['gst_percent']:.0f}% • Stock {p['stock']}" for p in product_list]
            sel = st.selectbox("Pick product", options=list(range(len(labels))), format_func=lambda i: labels[i], key="prod_pick")
            item = product_list[sel]
            qty = st.number_input("Quantity", min_value=1, max_value=max(1,int(item.get("stock",1))), value=1, key="qty")
            rate = st.number_input("Rate (override)", value=float(item.get("selling_price",0.0)), format="%.2f", key="rate")
            gst = st.number_input("GST %", min_value=0.0, max_value=100.0, value=float(item.get("gst_percent",0.0)), key="gst")
            if st.button("Add to cart"):
                cart = st.session_state.get("cart", [])
                cart.append({
                    "product_id": item.get("id"),
                    "product_name": item.get("name"),
                    "quantity": int(qty),
                    "price": float(rate),
                    "gst_percent": float(gst)
                })
                st.session_state["cart"] = cart
                st.success("Added to cart")

        st.markdown("---")
        st.subheader("Cart")
        cart = st.session_state.get("cart", [])
        if cart and len(cart) > 0:
            st.subheader("🧾 Current Cart")
            for i, it in enumerate(cart):
                col_a, col_b, col_c, col_d = st.columns([4, 1, 1, 1])
                with col_a:
                    st.write(it.get("product_name", "Unnamed Product"))
                with col_b:
                    q = st.number_input("Qty", value=int(it.get("quantity",1)), min_value=1, key=f"cart_qty_{i}", label_visibility="collapsed")
                with col_c:
                    r = st.number_input("Rate", value=float(it.get("price",0.0)), format="%.2f", key=f"cart_rate_{i}", label_visibility="collapsed")
                with col_d:
                    if st.button("🗑", key=f"rm_{i}"):
                        cart.pop(i)
                        st.session_state["cart"] = cart
                        st.rerun()
                cart[i]["quantity"] = int(q)
                cart[i]["price"] = float(r)
            st.session_state["cart"] = cart

            subtotal = sum(item["quantity"] * item["price"] for item in cart)
            total_gst = sum((item["price"] * item["quantity"]) * (item.get("gst_percent", 0) / 100) for item in cart)
            grand = subtotal + total_gst

            st.write("---")
            st.metric("Subtotal", f"{CURRENCY}{subtotal:,.2f}")
            st.metric("Total GST", f"{CURRENCY}{total_gst:,.2f}")
            st.metric("Grand Total", f"{CURRENCY}{grand:,.2f}")
            st.markdown(f"### Grand Total: {CURRENCY}{grand:,.2f}")

            if st.button("Save invoice"):
                sess = SessionLocal()
                try:
                    chosen_dt = datetime.combine(bill_date, bill_time)
                    # Allocate invoice number atomically inside a DB transaction
                    with sess.begin():
                        inv_no = acquire_invoice_no(sess)
                        inv = Invoice(invoice_no=inv_no, customer_name=cust_name or "Walk-in", customer_phone=cust_phone or "", subtotal=subtotal, total_gst=total_gst, total=grand, created_at=chosen_dt)
                        sess.add(inv)
                        # Add items and update stocks as part of the same transaction
                        for it in cart:
                            li = InvoiceItem(
                                product_id=it.get("product_id"),
                                product_name=it.get("product_name"),
                                quantity=it.get("quantity"),
                                price=it.get("price"),
                                gst_percent=it.get("gst_percent", 0.0),
                                line_total=float(it.get("quantity") * it.get("price"))
                            )
                            inv.items.append(li)
                            if it.get("product_id"):
                                p = sess.get(Product, int(it["product_id"]))
                                if p:
                                    p.stock = max(0, (int(p.stock or 0) - int(it["quantity"])))
                    # transaction committed here
                    # write audit log separately (lightweight)
                    s2 = SessionLocal()
                    try:
                        s2.add(AuditLog(actor="employee", action="create_invoice", details=f"{inv.invoice_no}"))
                        s2.commit()
                    finally:
                        s2.close()
                    st.success(f"Saved invoice {inv.invoice_no}")
                    if _HAS_FPDF:
                        items_for_pdf = [{"product_name":x.product_name,"price":x.price,"quantity":x.quantity,"gst_percent":x.gst_percent} for x in inv.items]
                        buf = generate_invoice_pdf_buffer(inv, items_for_pdf)
                        if buf:
                            st.download_button("Download Invoice PDF", data=buf, file_name=f"{inv.invoice_no}.pdf", mime="application/pdf")
                    st.session_state["cart"] = []
                    get_products_df.clear(); get_invoices_df.clear()
                except IntegrityError as ie:
                    sess.rollback()
                    st.error("Invoice save failed due to a uniqueness conflict. Please try again.")
                except Exception as e:
                    sess.rollback(); st.error("Save error: "+str(e))
                finally:
                    sess.close()
        else:
            st.info("🛒 Your cart is empty. Add products to begin billing.")
    with right:
        st.subheader("Quick insights")
        sess = SessionLocal()
        try:
            q = sess.execute(select(InvoiceItem.product_name, func.sum(InvoiceItem.quantity).label("qty")).group_by(InvoiceItem.product_name).order_by(text("qty desc")).limit(8)).all()
            top = pd.DataFrame([{"name": r.product_name, "qty": int(r.qty)} for r in q])
            if not top.empty:
                for _, r in top.iterrows():
                    st.write(f"- {r['name']} — {r['qty']}")
            else:
                st.info("No sales yet")
        except Exception:
            st.info("No sales data")
        finally:
            sess.close()

st.markdown("---")
st.markdown("<div style='text-align:center;color:#dcdcdc'>💖 Lovis Tiny Town — Beast Edition</div>", unsafe_allow_html=True)