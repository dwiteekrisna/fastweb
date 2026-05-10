# --- START OF FILE home.py ---
import io
try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False
    print("[WARNING] Pillow is not installed. Image compression is disabled. Run: pip install Pillow")
    
import os, uuid, traceback, time, asyncio, base64, aiohttp, threading, re
from datetime import datetime, timedelta
from core.database import get_db

# ======================================================
# DYNAMIC PATH CONFIGURATION (PORTABLE)
# ======================================================
# Finds the project root (one level up from the 'core' folder)
CORE_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(CORE_DIR)

# Dynamically sets the upload folder path
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'static', 'announcement')

# Ensure the upload directory exists on the system
if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# --- CONFIGURATION VARIABLES ---
SUMMARY_LIMIT = 10           # Strictly only 3 AI summaries allowed
SUMMARY_COOLDOWN = 60       # Manual button retry cooldown
POST_COOLDOWN = 120         # Wait 120s after posting for auto-AI to finish
# -------------------------------

try:
    from google import genai
    from google.genai import types
    AI_LIBS_AVAILABLE = True
except ImportError:
    AI_LIBS_AVAILABLE = False

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'pdf', 'docx', 'txt'}
_key_index = 0

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

# ======================================================
# AI & METADATA LOGIC
# ======================================================

def _clean_ai_text(text):
    """Program-level cleaning: No more than 2 spaces, strips markdown."""
    if not text: return ""
    text = re.sub(r' {3,}', '  ', text)
    text = re.sub(r'[*_~#>`]', '', text)
    return text.strip()

def _enforce_summary_and_eligibility(db_name):
    """Keeps summaries for Top 3 only. Permanently disqualifies 4th+ notices."""
    try:
        conn = get_db(db_name)
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT id FROM notices ORDER BY created_at DESC LIMIT %s", (SUMMARY_LIMIT,))
        top_ids = [str(r['id']) for r in cursor.fetchall()]
        if top_ids:
            ids_str = ",".join(top_ids)
            cursor.execute(f"DELETE FROM notice_summaries WHERE notice_id NOT IN ({ids_str})")
            cursor.execute(f"UPDATE notice_metadata SET is_eligible = 0 WHERE notice_id NOT IN ({ids_str})")
        conn.commit()
        conn.close()
    except: pass
        
async def _ai_logic_wrapper(notice_id, title, content, file_path, skip_enforce=False):
    db_name = os.getenv("DBs_NAME")
    
    notice_date_str = datetime.now().strftime('%Y-%m-%d')
    try:
        conn = get_db(db_name)
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT created_at FROM notices WHERE id = %s", (notice_id,))
        row = cursor.fetchone()
        if row and row['created_at']:
            notice_date_str = row['created_at'].strftime('%Y-%m-%d')
        conn.close()
    except:
        pass

    instr = (
    f"Summarize this announcement post as a short paragraph. "
    f"Include ‘Specific info: topic, date, venue, and counts (no names)’ only if all are available; otherwise omit. "
    f"if any mention images/files. Keep it brief, plain text only.\n"
    f"If any post mentions an event that is tomorrow, the day after, or yesterday mentioned then replace the deictic time expressions with exact date & time (if available). The post date is {notice_date_str}." 
    )
    prompt = f"{instr}\n\nNotice Content: {content}"
    
    img_bytes, mime = None, "image/jpeg"
    if file_path:
        clean_p = file_path.lstrip('/')
        full_path = os.path.join(BASE_DIR, clean_p)
        if os.path.exists(full_path):
            try:
                with open(full_path, 'rb') as f: img_bytes = f.read()
                if file_path.lower().endswith('.pdf'): mime = "application/pdf"
                elif file_path.lower().endswith('.png'): mime = "image/png"
            except: pass

    keys = [k.strip() for k in os.getenv("GEMINI_KEYS", "").split(",") if k.strip()]
    global _key_index

    # GEMINI PHASE
    for _ in range(len(keys)):
        current_key = keys[_key_index % len(keys)]
        _key_index += 1
        try:
            client = genai.Client(api_key=current_key)
            parts = [types.Part.from_text(text=prompt)]
            if img_bytes: parts.append(types.Part.from_bytes(data=img_bytes, mime_type=mime))
            res = await client.aio.models.generate_content(model="gemini-flash-latest", contents=[types.Content(role="user", parts=parts)])
            if res.text:
                # PASSED title TO _save_summary HERE
                _save_summary(notice_id, title, _clean_ai_text(res.text), db_name, skip_enforce=skip_enforce)
                return True, "Success"
        except: continue

    # CLOUDFLARE PHASE (Failover)
    cf_token, cf_acc, cf_model = os.getenv("CF_API_TOKEN"), os.getenv("CF_ACCOUNT_ID"), os.getenv("NCF_MODEL")
    if cf_token and cf_acc:
        try:
            url = f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/{cf_model}"
            headers = {"Authorization": f"Bearer {cf_token}"}
            cf_msg = {"role": "user", "content": [{"type": "text", "text": prompt}]}
            if img_bytes and "image" in mime:
                b64_img = base64.b64encode(img_bytes).decode()
                cf_msg["content"].append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64_img}"}})
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, json={"messages": [cf_msg]}, timeout=25) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        sum_text = data.get("result", {}).get("response")
                        if sum_text:
                            # PASSED title TO _save_summary HERE
                            _save_summary(notice_id, title, _clean_ai_text(sum_text), db_name, skip_enforce=skip_enforce)
                            return True, "Success"
        except: pass
    return False, "Failed"
    
def _save_summary(notice_id, title, text, db_name, skip_enforce=False):
    try:
        conn = get_db(db_name)
        cursor = conn.cursor()
        
        if skip_enforce:
            # PURE UPDATE: Now includes title updates
            cursor.execute(
                "UPDATE notice_summaries SET title = %s, summary = %s WHERE notice_id = %s", 
                (title, text, notice_id)
            )
            # If for some reason the row didn't exist yet (but was eligible), create it with title
            if cursor.rowcount == 0:
                cursor.execute(
                    "INSERT INTO notice_summaries (notice_id, title, summary) VALUES (%s, %s, %s)", 
                    (notice_id, title, text)
                )
        else:
            # Standard path for NEW posts: Now inserts title and handles DUPLICATE KEY with title
            cursor.execute("""
                INSERT INTO notice_summaries (notice_id, title, summary) 
                VALUES (%s, %s, %s) 
                ON DUPLICATE KEY UPDATE title = %s, summary = %s
            """, (notice_id, title, text, title, text))
            
        conn.commit()
        conn.close()
        
        # IMPORTANT: Only run metadata/top-3 cleanup for NEW posts
        if not skip_enforce:
            _enforce_summary_and_eligibility(db_name)
    except Exception as e:
        print(f"Save Summary Error: {e}")

def _start_background_ai(notice_id, title, content, file_path, skip_enforce=False):
    def run_loop():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            # Pass skip_enforce down the chain
            loop.run_until_complete(_ai_logic_wrapper(notice_id, title, content, file_path, skip_enforce))
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending: task.cancel()
                if pending: loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except: pass
            loop.close()
    threading.Thread(target=run_loop, daemon=True).start()
    
# ======================================================
# HANDLERS
# ======================================================

def get_home_notices(db_name):
    try:
        conn = get_db(db_name)
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT n.*, s.summary as ai_summary, m.is_eligible 
            FROM notices n 
            LEFT JOIN notice_summaries s ON n.id = s.notice_id 
            LEFT JOIN notice_metadata m ON n.id = m.notice_id
            ORDER BY n.created_at DESC
        """)
        notices = cursor.fetchall()
        conn.close()
        
        now = datetime.utcnow()
        for idx, n in enumerate(notices):
            eligible = (idx < SUMMARY_LIMIT) and (n.get('is_eligible') != 0)
            seconds_since_post = (now - n['created_at']).total_seconds()
            within_30_days = n['created_at'] > (now - timedelta(days=30))
            n['has_summary'] = bool(n['ai_summary'])
            n['is_locked'] = eligible and not n['has_summary'] and (seconds_since_post < POST_COOLDOWN)
            n['can_summarize'] = eligible and not n['has_summary'] and (seconds_since_post >= POST_COOLDOWN) and within_30_days
        return notices
    except: return[]

# --- UPDATE IN core/home.py ---

def handle_post_notice(db_name, user, form, files):
    title, content = form.get('title'), form.get('content')
    file = files.get('attachment')
    
    # Robust creator identification (handles both dict and object)
    if isinstance(user, dict):
        creator = user.get('display_name') or user.get('name') or "Admin"
    else:
        creator = getattr(user, 'display_name', None) or getattr(user, 'name', "Admin")

    file_url, file_type = None, None
    
    # Ensure UPLOAD_FOLDER exists right before saving
    if not os.path.exists(UPLOAD_FOLDER):
        os.makedirs(UPLOAD_FOLDER, exist_ok=True)

    if file and hasattr(file, 'filename') and file.filename != '' and allowed_file(file.filename):
        try:
            ext = file.filename.rsplit('.', 1)[1].lower()
            new_fn = f"{uuid.uuid4().hex}.{ext}"
            save_path = os.path.join(UPLOAD_FOLDER, new_fn)
            
            file_bytes = file.read()
            
            # --- IMAGE COMPRESSION LOGIC ---
            if PIL_AVAILABLE and ext in ['jpg', 'jpeg', 'png']:
                try:
                    img = Image.open(io.BytesIO(file_bytes))
                    # Prevent error when converting PNG with transparency to JPEG
                    if img.mode in ("RGBA", "P") and ext in ['jpg', 'jpeg']:
                        img = img.convert("RGB")
                    # Save with compression (quality=60 reduces size significantly without losing readability)
                    img.save(save_path, optimize=True, quality=60)
                except Exception as img_err:
                    print(f"Compression failed, saving original: {img_err}")
                    with open(save_path, "wb") as f:
                        f.write(file_bytes)
            else:
                # PDF, DOCX, TXT, or if PIL is not installed
                with open(save_path, "wb") as f:
                    f.write(file_bytes)
            # -------------------------------
                
            file_url, file_type = f"/static/announcement/{new_fn}", ext
        except Exception as e:
            print(f"File Save Error: {e}")
            return False

    try:
        conn = get_db(db_name)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO notices (title, content, file_path, file_type, created_by) VALUES (%s,%s,%s,%s,%s)", 
            (title, content, file_url, file_type, creator)
        )
        nid = cursor.lastrowid
        cursor.execute("INSERT INTO notice_metadata (notice_id, is_eligible) VALUES (%s, 1)", (nid,))
        conn.commit()
        conn.close()
        
        _enforce_summary_and_eligibility(db_name)
        # Background AI trigger
        _start_background_ai(nid, title, content, file_url)
        return True
    except Exception as e:
        print(f"Database Error: {e}")
        return False

# --- UPDATE IN core/home.py ---
def handle_edit_notice(db_name, id, form, files):
    title, content = form.get('title'), form.get('content')
    new_file = files.get('attachment')
    try:
        conn = get_db(db_name)
        cursor = conn.cursor(dictionary=True)
        
        # Fetch current path and eligibility
        cursor.execute("SELECT n.file_path, m.is_eligible FROM notices n JOIN notice_metadata m ON n.id = m.notice_id WHERE n.id = %s", (id,))
        row = cursor.fetchone()
        path = row['file_path'] if row else None
        is_eligible = row['is_eligible'] if row else 0
        
        new_file_type = None
        
        if new_file and hasattr(new_file, 'filename') and new_file.filename != '' and allowed_file(new_file.filename):
            if path:
                old_p = os.path.join(BASE_DIR, path.lstrip('/'))
                if os.path.exists(old_p): os.remove(old_p)
                
            ext = new_file.filename.rsplit('.', 1)[1].lower()
            new_fn = f"{uuid.uuid4().hex}.{ext}"
            save_path = os.path.join(UPLOAD_FOLDER, new_fn)
            
            file_bytes = new_file.read()
            
            # --- IMAGE COMPRESSION LOGIC ---
            if PIL_AVAILABLE and ext in ['jpg', 'jpeg', 'png']:
                try:
                    img = Image.open(io.BytesIO(file_bytes))
                    if img.mode in ("RGBA", "P") and ext in ['jpg', 'jpeg']:
                        img = img.convert("RGB")
                    img.save(save_path, optimize=True, quality=60)
                except Exception as img_err:
                    print(f"Compression failed, saving original: {img_err}")
                    with open(save_path, "wb") as f:
                        f.write(file_bytes)
            else:
                with open(save_path, "wb") as f:
                    f.write(file_bytes)
            # -------------------------------
            
            path = f"/static/announcement/{new_fn}"
            new_file_type = ext

        # Update Notice (Include file_type if a new file was uploaded)
        if new_file_type:
            cursor.execute(
                "UPDATE notices SET title=%s, content=%s, file_path=%s, file_type=%s WHERE id=%s", 
                (title, content, path, new_file_type, id)
            )
        else:
            cursor.execute(
                "UPDATE notices SET title=%s, content=%s, file_path=%s WHERE id=%s", 
                (title, content, path, id)
            )
            
        conn.commit()
        conn.close()

        # REGENERATE AI: Only if the notice is currently allowed to have a summary (Top 3)
        if is_eligible and is_eligible not in [0, '0', b'\x00', False]:
            _start_background_ai(id, title, content, path, skip_enforce=True)
            
        return True
    except Exception as e:
        print(f"Edit Notice Error: {e}")
        return False
        
def handle_delete_notice(db_name, id):
    try:
        conn = get_db(db_name)
        cursor = conn.cursor(dictionary=True)
        
        # 1. Find the file path associated with the notice
        cursor.execute("SELECT file_path FROM notices WHERE id = %s", (id,))
        row = cursor.fetchone()
        
        if row and row['file_path']:
            # 2. DYNAMIC PORTABLE PATH RESOLUTION
            # Strips the leading '/' from '/static/announcement/file.ext' 
            # so os.path.join can dynamically combine it with the project root (BASE_DIR)
            relative_path = row['file_path'].lstrip('/')
            absolute_path = os.path.join(BASE_DIR, relative_path)
            
            # 3. Delete the physical file if it exists
            if os.path.exists(absolute_path):
                os.remove(absolute_path)
        
        # 4. Delete the database records
        cursor.execute("DELETE FROM notices WHERE id = %s", (id,))
        
        conn.commit()
        conn.close()
        
        # 5. Maintain AI logic: Re-evaluate which notices are now in the top 3
        _enforce_summary_and_eligibility(db_name)
        return True
    except Exception as e:
        print(f"Delete Error: {e}")
        return False        
def handle_manual_summary(db_name, notice_id):
    try:
        conn = get_db(db_name)
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT n.title, n.content, n.file_path, n.created_at, m.is_eligible, m.last_ai_request 
            FROM notices n LEFT JOIN notice_metadata m ON n.id = m.notice_id WHERE n.id = %s
        """, (notice_id,))
        n = cursor.fetchone()
        if not n or n.get('is_eligible') == 0:
            conn.close()
            return {"status": "error", "msg": "Notice not eligible."}
        
        now = datetime.utcnow()
        if (now - n['created_at']).total_seconds() < POST_COOLDOWN:
            conn.close()
            return {"status": "error", "msg": "Still processing post."}
        if n['last_ai_request'] and (now - n['last_ai_request']).total_seconds() < SUMMARY_COOLDOWN:
            conn.close()
            return {"status": "error", "msg": "Cooldown active."}
            
        cursor.execute("UPDATE notice_metadata SET last_ai_request = %s WHERE notice_id = %s", (now, notice_id))
        conn.commit()
        conn.close()
        
        res_box = {}
        def _run_sync():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                res_box['result'] = loop.run_until_complete(_ai_logic_wrapper(notice_id, n['title'], n['content'], n['file_path']))
            finally: loop.close()
                
        t = threading.Thread(target=_run_sync)
        t.start()
        t.join()
        
        success, reason = res_box.get('result', (False, "Thread Execution Failed"))
        return {"status": "success"} if success else {"status": "error", "msg": "AI Failed", "reason": reason}
    except Exception as e:
        return {"status": "error", "msg": str(e)}
