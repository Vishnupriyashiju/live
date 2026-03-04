import firebase_admin
from firebase_admin import credentials, db
from sqlalchemy import create_engine, text
import datetime

# --- Connect to Firebase ---
cred = credentials.Certificate("firebase_key.json")  # your key file
firebase_admin.initialize_app(cred, {
    "databaseURL": "https://your-project-id.firebaseio.com/"
})

# --- Connect to Neon PostgreSQL ---
engine = create_engine("postgresql://neondb_owner:npg_F5B6uoPtadNW@ep-restless-bar-adtfk2ah.c-2.us-east-1.aws.neon.tech/BillingSoftwares?sslmode=require")

# --- Fetch Daily Sales Summary ---
with engine.connect() as conn:
    today = datetime.date.today()
    query = text("""
        SELECT SUM(total_amount) AS total_sales
        FROM bills
        WHERE DATE(bill_date) = :today
    """)
    result = conn.execute(query, {"today": today}).fetchone()
    total_sales = result.total_sales or 0

# --- Push to Firebase ---
ref = db.reference(f"sales/{today}")
ref.set({
    "total_sales": total_sales,
    "timestamp": datetime.datetime.now().isoformat(),
    "source": "NeonDB"
})

print(f"✅ Synced today's sales ({total_sales}) to Firebase.")
