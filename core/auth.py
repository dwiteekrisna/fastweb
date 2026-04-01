# --- START OF FILE auth.py ---

import uuid
import os
from datetime import datetime, timedelta
# FLASK IMPORT REMOVED
from core.database import get_db

DBs_NAME = os.getenv("DBs_NAME")

def get_current_user(request):
    """
    Logic: Retrieves session from cookie and validates against DB.
    Fix: Standardized naive datetime comparison.
    """
    sid = request.cookies.get('session_id')
    if not sid: return None
    
    conn = get_db(DBs_NAME)
    if not conn: return None
    
    try:
        cursor = conn.cursor(dictionary=True)
        # 1. Fetch session
        cursor.execute("SELECT * FROM sessions WHERE session_id = %s", (sid,))
        session_record = cursor.fetchone()
        
        if not session_record:
            conn.close()
            return None
            
        # 2. Expiration Logic (Standardized to Naive Time)
        # We compare naive to naive to prevent timezone-offset mismatches 
        # that often cause immediate logout on mode-switches.
        if session_record['expires_at'] < datetime.now():
            cursor.execute("DELETE FROM sessions WHERE session_id = %s", (sid,))
            conn.commit()
            conn.close()
            return None
            
        # 3. Retrieve user data
        cursor.execute("""
            SELECT id as user_id, username, name as display_name, is_admin 
            FROM users WHERE id = %s
        """, (session_record['user_id'],))
        user = cursor.fetchone()
        conn.close()
        return user
    except Exception as e:
        print(f"[AUTH ERROR]: {e}")
        return None

def validate_user_login(username, password, bcrypt):
    """
    Algorithm:
    1. Check Active Users (users table)
    2. If not found, check Waiting List (waiting_users table)
    3. Return user object or specific error
    """
    u_name = username.strip().upper()
    conn = get_db(DBs_NAME)
    if not conn: return None, "Database Connection Error"
    
    try:
        cursor = conn.cursor(dictionary=True)
        
        # Phase 1: Check active users
        cursor.execute("SELECT * FROM users WHERE username = %s", (u_name,))
        user = cursor.fetchone()
        
        if user:
            if bcrypt.check_password_hash(user['password'], password):
                return user, None
            else:
                return None, "Invalid registration number or password."
        
        # Phase 2: Check waiting table
        cursor.execute("SELECT id FROM waiting_users WHERE username = %s", (u_name,))
        waiting = cursor.fetchone()
        
        if waiting:
            return None, "Account pending teacher approval. Please wait."
            
        return None, "Registration number not found."
    except Exception as e:
        print(f"[LOGIN VALIDATION ERROR]: {e}")
        return None, "System error during login."
    finally:
        conn.close()

def create_user_session(user_id, is_admin, name):
    """
    Logic: Clears old sessions for user and creates a new 7-day session.
    """
    sid = str(uuid.uuid4())
    # Standard local time matching the get_current_user check
    expiry = datetime.now() + timedelta(days=7)
    conn = get_db(DBs_NAME)
    try:
        cursor = conn.cursor()
        # SINGLE DEVICE ALGORITHM: Delete existing sessions
        cursor.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
        
        cursor.execute("""
            INSERT INTO sessions (user_id, session_id, is_admin, name, expires_at) 
            VALUES (%s, %s, %s, %s, %s)
        """, (user_id, sid, is_admin, name, expiry))
        conn.commit()
        conn.close()
        return sid
    except Exception as e:
        print(f"[SESSION CREATE ERROR]: {e}")
        return None
        
def delete_session(sid):
    if not sid: return
    conn = get_db(DBs_NAME)
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM sessions WHERE session_id = %s", (sid,))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[LOGOUT ERROR]: {e}")

# --- END OF FILE auth.py ---