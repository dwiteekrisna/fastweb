# --- START OF FILE regs.py ---

import os
import traceback
from core.database import get_db

DBs_NAME = os.getenv("DBs_NAME")

def get_user_status(username):
    """
    Algorithm:
    1. Check if user is in main active table (users).
    2. Check if user is in pending table (waiting_users).
    """
    conn = get_db(DBs_NAME)
    if not conn: return "error"
    try:
        cursor = conn.cursor()
        # Phase 1: Check active users
        cursor.execute("SELECT 1 FROM users WHERE username = %s", (username,))
        if cursor.fetchone(): return "exists"
        
        # Phase 2: Check waiting list
        cursor.execute("SELECT 1 FROM waiting_users WHERE username = %s", (username,))
        if cursor.fetchone(): return "waiting"
        
        return "none"
    except Exception as e:
        print(f"[REGS STATUS ERROR]: {e}")
        return "error"
    finally:
        conn.close()

def process_registration(form, bcrypt):
    """
    Validation Algorithm:
    1. Check joining year threshold.
    2. Check for duplicate registrations in both tables.
    3. Hash password and move to waiting_users table.
    """
    u_name = form.get('username', '').strip().upper() # Ensure uppercase consistency
    u_pass = form.get('password')
    u_year = int(form.get('join_year', 0))
    u_branch = form.get('branch')
    full_name = form.get('name')

    # 1. Logic Check: Year threshold
    if u_year <= 2022:
        return {"status": "error", "msg": "Joining year must be 2023 or above."}
    
    # 2. Logic Check: Account status
    status = get_user_status(u_name)
    if status == "exists": return {"status": "error", "msg": "Account already exists."}
    if status == "waiting": return {"status": "error", "msg": "Registration is pending approval."}

    # 3. DB Insertion
    try:
        # Safe hashing compatible with FastAPI polyfill
        raw_hash = bcrypt.generate_password_hash(u_pass)
        hashed_pw = raw_hash.decode('utf-8') if isinstance(raw_hash, bytes) else raw_hash
        
        conn = get_db(DBs_NAME)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO waiting_users (username, password, join_year, branch, name)
            VALUES (%s, %s, %s, %s, %s)
        """, (u_name, hashed_pw, u_year, u_branch, full_name))
        conn.commit()
        conn.close()
        return {"status": "success", "msg": "Request submitted! Wait for teacher approval."}
    except Exception as e:
        print(f"[REGS SUBMIT ERROR]: {e}")
        return {"status": "error", "msg": "System error. Try again later."}
        
def fetch_waiting_list():
    """Returns all users waiting for approval."""
    conn = get_db(DBs_NAME)
    if not conn: return[]
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM waiting_users ORDER BY created_at DESC")
        res = cursor.fetchall()
        conn.close()
        return res
    except: return[]

def handle_admin_action(id, action):
    """
    Approval Algorithm:
    If 'approve': Copy from waiting_users -> users, then delete from waiting.
    If 'decline': Simply delete from waiting_users.
    """
    conn = get_db(DBs_NAME)
    try:
        cursor = conn.cursor(dictionary=True)
        if action == "approve":
            # Fetch user details from waiting list
            cursor.execute("SELECT * FROM waiting_users WHERE id = %s", (id,))
            u = cursor.fetchone()
            if u:
                # Insert into main users table as a student (is_admin = 0)
                cursor.execute("""
                    INSERT INTO users (username, password, join_year, branch, name, is_admin)
                    VALUES (%s, %s, %s, %s, %s, 0)
                """, (u['username'], u['password'], u['join_year'], u['branch'], u['name']))
        
        # In both approve/decline cases, clear the waiting entry
        cursor.execute("DELETE FROM waiting_users WHERE id = %s", (id,))
        conn.commit()
        return True
    except Exception as e:
        print(f"[REGS ADMIN ERROR]: {e}")
        return False
    finally:
        conn.close()

def process_password_change(user_id, current_p, new_p, bcrypt):
    """Processes password update with verification."""
    conn = get_db(DBs_NAME)
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT password FROM users WHERE id = %s", (user_id,))
        user = cursor.fetchone()
        
        if user and bcrypt.check_password_hash(user['password'], current_p):
            # FASTAPI COMPATIBILITY: Same safe hash handling here
            raw_new_hash = bcrypt.generate_password_hash(new_p)
            new_hash = raw_new_hash.decode('utf-8') if isinstance(raw_new_hash, bytes) else raw_new_hash
            
            cursor.execute("UPDATE users SET password = %s WHERE id = %s", (new_hash, user_id))
            conn.commit()
            conn.close()
            return {"status": "success"}
        
        conn.close()
        return {"status": "error", "msg": "Incorrect current password."}
    except Exception as e:
        print(f"[REGS ERROR] Pwd change failed: {e}")
        return {"status": "error", "msg": "Server error."}

# --- END OF FILE regs.py ---