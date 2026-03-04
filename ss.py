from sqlalchemy import create_engine, text

engine = create_engine("postgresql+psycopg2://neondb_owner:npg_F5B6uoPtadNW@ep-restless-bar-adtfk2ah.c-2.us-east-1.aws.neon.tech/BillingSoftwares?sslmode=require&channel_binding=require")

with engine.connect() as conn:
    db_name = conn.execute(text("SELECT current_database();")).scalar()
    print("📘 Connected to database:", db_name)
