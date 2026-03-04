import firebase_admin
from firebase_admin import credentials, firestore

def init_firebase():
    try:
        if not firebase_admin._apps:
            cred = credentials.Certificate("firebase_key.json")
            firebase_admin.initialize_app(cred)
        print("✅ Dummy Firebase connection simulated.")
        return "DUMMY_FIREBASE_CLIENT"
    except Exception as e:
        print(f"⚠️ Firebase connection failed: {e}")
        return None
