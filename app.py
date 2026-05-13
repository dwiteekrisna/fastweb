# --- START OF FILE app.py ---

from dotenv import load_dotenv
import os

# Dynamically find the project folder for full portability
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

from fastapi import FastAPI, Request, Form, File, UploadFile, Depends, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse, FileResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
import bcrypt as raw_bcrypt
import json, traceback, asyncio, time
from urllib.parse import urlencode

# Essential Base Import
from core.database import get_db
# Import your new Async AI Engine
from core.ai_engine import get_ai_response_stream, get_engine_status

# Ensure /static/announcement folder exists
os.makedirs(os.path.join(BASE_DIR, "static", "announcement"), exist_ok=True)
# ======================================================
# FLASK BCRYPT POLYFILL (Enhanced Compatibility)
# ======================================================
class BcryptPolyfill:
    def generate_password_hash(self, password):
        return raw_bcrypt.hashpw(password.encode('utf-8'), raw_bcrypt.gensalt()).decode('utf-8')
    
    def check_password_hash(self, pw_hash, password):
        try:
            if isinstance(pw_hash, str):
                pw_hash = pw_hash.encode('utf-8')
            return raw_bcrypt.checkpw(password.encode('utf-8'), pw_hash)
        except:
            return False

bcrypt = BcryptPolyfill()
DBs_NAME = os.getenv("DBs_NAME")

# ======================================================
# FAULT TOLERANT DYNAMIC IMPORTS
# ======================================================
def safe_import(module_name, elements):
    try:
        mod = __import__(module_name, fromlist=elements)
        return mod, True
    except Exception as e:
        print(f"[CRITICAL] Module {module_name} failed: {e}")
        return None, False

auth, AUTH_READY = safe_import('core.auth',['get_current_user', 'create_user_session', 'validate_user_login', 'delete_session'])
regs, REGS_READY = safe_import('core.regs',['get_user_status', 'process_registration', 'fetch_waiting_list', 'handle_admin_action', 'process_password_change'])
home_mod, HOME_READY = safe_import('core.home',['get_home_notices', 'handle_post_notice', 'handle_edit_notice', 'handle_delete_notice', 'handle_manual_summary'])
ai_mod, AI_READY = safe_import('core.ai_engine', ['get_ai_response_stream'])
att, ATT_READY = safe_import('core.attendance',['create_subject_and_enroll', 'get_subjects_for_admin', 'mark_student_attendance', 'get_user_attendance_stats', 'get_admin_student_list', 'get_semester_rankings', 'get_all_subjects_with_counts', 'get_subjects_hierarchical', 'delete_subject', 'archive_subject', 'set_archive_status', 'get_users_for_enrollment'])

# ======================================================
# RATE LIMITING
# ======================================================
_failed_logins = {}  # {(ip, username): {'count': int, 'lock_until': float}}
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_DURATION = 300  # 5 minutes

# ======================================================
# APP INITIALIZATION
# ======================================================
app = FastAPI(title="Lacebit WebApp")

static_path = os.path.join(BASE_DIR, "static")
template_path = os.path.join(BASE_DIR, "templates")

if os.path.exists(static_path):
    app.mount("/static", StaticFiles(directory=static_path), name="static")

templates = Jinja2Templates(directory=template_path)

# --- UPDATE IN app.py ---

def render_template(request: Request, name: str, **context):
    """Mimics Flask's render_template with automatic base_url injection"""
    try:
        context["request"] = request
        
        # This converts the Starlette URL object to a clean string 
        # like 'https://yourdomain.com' and adds it to the template context
        context["base_url"] = str(request.base_url).rstrip('/')
        
        context["AI_STATUS"] = AI_READY
        context["REGS_STATUS"] = REGS_READY
        
        return templates.TemplateResponse(request=request, name=name, context=context)
    except Exception as e:
        print(f"[CRITICAL] Template Error in {name}: {e}")
        traceback.print_exc()
        return HTMLResponse(
            content="<h1>Internal Display Error</h1><p>Rendering logic failed.</p>", 
            status_code=500
        )
        
def redirect_with_params(path: str, **params):
    """Mimics Flask's redirect(url_for('route', param=value))"""
    if params:
        query = urlencode(params)
        return RedirectResponse(url=f"{path}?{query}", status_code=303)
    return RedirectResponse(url=path, status_code=303)

# ======================================================
# FILE / FORM HELPERS
# ======================================================

class DummyFile:
    def __init__(self, filename, content_type, content):
        self.filename = filename
        self.content_type = content_type
        self.content = content
    def read(self, size=-1): # Added size parameter for standard file interface
        return self.content

async def extract_form_and_files(request: Request):
    form_data = await request.form()
    form_dict, files_dict = {}, {}
    
    # Iterate through all form items
    for key in form_data.keys():
        values = form_data.getlist(key)
        for value in values:
            # Check if the value is an UploadFile (has a filename attribute)
            if hasattr(value, "filename") and value.filename != '':
                content = await value.read()
                files_dict[key] = DummyFile(value.filename, value.content_type, content)
            else:
                # If it's a regular form field, store it in form_dict
                # We store the last value if multiple exist for title/content
                if not hasattr(value, "filename"):
                    form_dict[key] = value
                    
    return form_dict, files_dict

# ======================================================
# ROUTES
# ======================================================

@app.get('/sw.js')
async def sw(): 
    return FileResponse(os.path.join(BASE_DIR, 'sw.js'), media_type='application/javascript')

@app.get('/manifest.json')
async def manifest(): 
    return FileResponse(os.path.join(BASE_DIR, 'manifest.json'), media_type='application/json')

@app.get('/favicon.ico')
async def favicon(): 
    return FileResponse(os.path.join(BASE_DIR, 'static', 'bot.png'), media_type='image/png')

@app.get('/api/status')
async def api_status(request: Request):
    """
    Dual-purpose endpoint: 
    - Standard JSON (default)
    - SSE Stream (if Accept: text/event-stream is provided)
    """
    user = auth.get_current_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    # 1. Check if the client wants SSE
    if request.headers.get("accept") == "text/event-stream":
        async def event_generator():
            last_status = None
            try:
                # Initial send
                current_status = get_engine_status()
                yield f"data: {json.dumps(current_status)}\n\n"
                last_status = current_status
                
                counter = 0
                while True:
                    if await request.is_disconnected():
                        break
                    
                    current_status = get_engine_status()
                    if current_status != last_status:
                        yield f"data: {json.dumps(current_status)}\n\n"
                        last_status = current_status
                    
                    counter += 5
                    if counter >= 15:
                        yield ":ping\n\n"
                        counter = 0
                    await asyncio.sleep(5)
            except asyncio.CancelledError: pass
            except Exception as e: print(f"[SSE Error] {e}")

        return StreamingResponse(
            event_generator(), 
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}
        )

    # 2. Otherwise return standard JSON for the immediate initial load
    return JSONResponse(get_engine_status())

@app.get('/')
async def index(): return RedirectResponse(url='/login', status_code=303)

@app.api_route('/chat', methods=['GET', 'POST'])
async def chat(request: Request):
    user = auth.get_current_user(request)
    if not user: 
        return RedirectResponse(url=f'/login?next={request.url.path}', status_code=303)

    if request.method == 'POST':
        if not AI_READY: 
            return JSONResponse({"response": "Lacebit AI is currently offline."}, status_code=503)
        try:
            form = await request.form()
            msg = form.get('message', '').strip()
            
            try:
                hist = json.loads(form.get('history', '[]'))
            except:
                hist = []
                
            img = form.get('image')
            img_bytes, img_type = None, None
            if img and hasattr(img, 'read'):
                raw = await img.read()
                if raw:
                    img_bytes = raw
                    img_type = getattr(img, 'content_type', None) or 'image/jpeg'

            if img_bytes and not msg:
                msg = "Please analyze and describe the contents of this image in detail."
            elif not img_bytes and not msg:
                msg = "Hello!" 

            u_name = user.get('display_name') or user.get('name') or "Student"

            async def generate():
                yield b'\xe2\x80\x8b' # Initial buffer padding to bypass proxy limits
                gen = ai_mod.get_ai_response_stream(msg, hist, img_bytes, img_type, u_name)
                try:
                    async for chunk in gen:
                        if chunk: yield chunk.encode('utf-8')
                except Exception as e:
                    print(f"[STREAM ERROR] {e}")
                finally:
                    try: await gen.aclose()
                    except: pass

            headers = { 'X-Accel-Buffering': 'no', 'Cache-Control': 'no-cache', 'Expires': '0' }
            return StreamingResponse(generate(), media_type='text/plain', headers=headers)
        
        except Exception as e:
            print(f"[CHAT ROUTE ERROR] {e}")
            return Response("Server Error", status_code=500)

    return render_template(request, 'chat.html', user=user)
    
@app.api_route('/login', methods=['GET', 'POST'])
async def login(request: Request):
    # Logic: Prioritize next_url from form body, then query params, then default
    form_data = await request.form()
    next_url = form_data.get('next') or request.query_params.get('next') or '/home'
    
    # Security: Prevent open redirects
    if not next_url.startswith('/'): next_url = '/home'

    if request.method == 'POST':
        u_name = form_data.get('username', '').strip()
        u_pass = form_data.get('password', '')
        # Get real client IP (Cloudflare or Nginx proxy)
        client_ip = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For", request.client.host).split(",")[0].strip()
        
        # Rate Limiting Check (Track IP and Username independently)
        now = time.time()
        ip_key = f"ip:{client_ip}"
        user_key = f"user:{u_name}"
        
        ip_record = _failed_logins.get(ip_key, {'count': 0, 'lock_until': 0})
        user_record = _failed_logins.get(user_key, {'count': 0, 'lock_until': 0})
        
        # Check if either IP or Username is locked
        if now < ip_record['lock_until']:
            remaining = int((ip_record['lock_until'] - now) / 60) or 1
            return redirect_with_params('/login', error=f"Too many attempts. IP locked for {remaining} minutes.", next=next_url)
            
        if now < user_record['lock_until']:
            remaining = int((user_record['lock_until'] - now) / 60) or 1
            return redirect_with_params('/login', error=f"Account locked due to too many failed attempts. Try again in {remaining} minutes.", next=next_url)
        
        user, error_msg = auth.validate_user_login(u_name, u_pass, bcrypt)
        
        if user:
            # Clear rate limit on success
            _failed_logins.pop(ip_key, None)
            _failed_logins.pop(user_key, None)
                
            sid = auth.create_user_session(user['id'], user['is_admin'], user['name'])
            if sid:
                resp = RedirectResponse(url=next_url, status_code=303)
                
                # Logic: Explicitly set cookie properties to be shared across modes
                # Max age is 7 days. path='/' is critical.
                resp.set_cookie(
                    key='session_id', 
                    value=sid, 
                    max_age=604800, 
                    expires=604800,
                    httponly=True, 
                    samesite='lax', 
                    path='/',
                    secure=True
                )
                return resp
            return redirect_with_params('/login', error="Session creation failed.", next=next_url)
        # Increment rate limit on failure
        ip_record['count'] += 1
        if ip_record['count'] >= MAX_FAILED_ATTEMPTS:
            ip_record['lock_until'] = now + LOCKOUT_DURATION
        _failed_logins[ip_key] = ip_record
        
        user_record['count'] += 1
        if user_record['count'] >= MAX_FAILED_ATTEMPTS:
            user_record['lock_until'] = now + LOCKOUT_DURATION
        _failed_logins[user_key] = user_record
        
        return redirect_with_params('/login', error=error_msg, next=next_url)

    error = request.query_params.get('error')
    return render_template(request, 'login.html', error=error, next_url=next_url)

@app.api_route('/register', methods=['GET', 'POST'])
async def register(request: Request):
    if not REGS_READY: return Response("Service offline", status_code=503)
    if request.method == 'POST':
        form = await request.form()
        reg_data = dict(form)
        if 'username' in reg_data: reg_data['username'] = str(reg_data['username']).strip().upper()
        res = regs.process_registration(reg_data, bcrypt)
        if res['status'] == "success":
            return redirect_with_params('/register', success='true', msg=res['msg'])
        else:
            return redirect_with_params('/register', error=res['msg'])

    return render_template(request, 'register.html', error=request.query_params.get('error'), success=request.query_params.get('success') == 'true', msg=request.query_params.get('msg'))
    
@app.get('/home')
async def home(request: Request):
    user = auth.get_current_user(request)
    if not user: return RedirectResponse(url=f'/login?next={request.url.path}', status_code=303)
    notices = home_mod.get_home_notices(DBs_NAME) if HOME_READY else []
    return render_template(request, 'home.html', user=user, notices=notices)

# ======================================================
# ATTENDANCE ROUTES
# ======================================================
@app.get('/attendance/search-users')
async def search_users(request: Request):
    try:
        user = auth.get_current_user(request)
        if not user or not user['is_admin']: return JSONResponse({"status": "error", "msg": "Unauthorized"}, status_code=403)
        branch, year_raw = request.query_params.get('branch'), request.query_params.get('year')
        if not branch or not year_raw: return JSONResponse({"status": "error", "msg": "Params missing"}, status_code=400)
        users = att.get_users_for_enrollment(branch, int(year_raw))
        return JSONResponse(users if users is not None else [])
    except Exception as e:
        return JSONResponse({"status": "error", "msg": "Internal Error"}, status_code=500)
        
@app.get('/attendance/search-subjects')
async def search_subjects(request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return JSONResponse({"status": "error"}, status_code=403)
    results = att.get_subjects_for_admin(request.query_params.get('branch'), int(request.query_params.get('year')), request.query_params.get('semester'), user['user_id'], (user['username'] == 'admin'))
    return JSONResponse({"status": "success", "subjects": results})
    
@app.api_route('/attendance/create-subject', methods=['GET', 'POST'])
async def create_subject_page(request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return RedirectResponse(url=f'/login?next={request.url.path}', status_code=303)
    if request.method == 'POST':
        form = await request.form()
        if att.create_subject_and_enroll(user['user_id'], form.get('subject_name'), form.get('branch'), form.get('join_year'), form.get('semester'), form.getlist('student_ids')):
            return JSONResponse({"status": "success"})
        return JSONResponse({"status": "error"}, status_code=500)
    subjects = att.get_all_subjects_with_counts(user['user_id'], (user['username'] == 'admin'))
    return render_template(request, 'create_subject.html', user=user, subjects=subjects)

@app.api_route('/attendance/mark', methods=['GET', 'POST'])
async def att_mark_route(request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return RedirectResponse(url=f'/login?next={request.url.path}', status_code=303)
    if request.method == 'POST':
        form = await request.form()
        subj_id = form.get('subject_id')
        conn = get_db(DBs_NAME); cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM attendance_enrollments WHERE subject_id = %s", (subj_id,))
        all_eligible = [str(r[0]) for r in cursor.fetchall()]; conn.close()
        att.mark_student_attendance(subj_id, form.get('date'), form.getlist('student_ids'), all_eligible)
        return JSONResponse({"status": "success"})
    subjects_json = att.get_subjects_hierarchical(user['user_id'], (user['username'] == 'admin'))
    return render_template(request, 'mark_attendance.html', user=user, subjects_json=subjects_json)

@app.post('/attendance/delete-subject/{subject_id}')
async def delete_subject_route(subject_id: int, request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return JSONResponse({"status": "error"}, status_code=403)
    if att.delete_subject(subject_id, user['user_id'], (user['username'] == 'admin')):
        return JSONResponse({"status": "success"})
    return JSONResponse({"status": "error", "msg": "Hard block: Archive first or check owner."}, status_code=403)
    
@app.post('/attendance/archive-subject/{subject_id}')
async def att_archive_subject(subject_id: int, request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return JSONResponse({"status": "error"}, status_code=403)
    if att.archive_subject(subject_id, user['user_id'], (user['username'] == 'admin')):
        return JSONResponse({"status": "success"})
    return JSONResponse({"status": "error"}, status_code=500)

@app.post('/attendance/toggle-archive/{subject_id}')
async def att_toggle_archive(subject_id: int, request: Request, status: int = Form(...)):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return JSONResponse({"status": "error"}, status_code=403)
    if att.set_archive_status(subject_id, status, user['user_id'], (user['username'] == 'admin')):
        return JSONResponse({"status": "success"})
    return JSONResponse({"status": "error"}, status_code=500)    
    
@app.get('/attendance/students')
async def get_enrolled_students(request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return JSONResponse({"status": "error"}, status_code=403)
    subj_id = request.query_params.get('subject_id')
    if not subj_id: return JSONResponse({"status": "success", "students":[]})
    conn = get_db(DBs_NAME); cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT u.id, u.name as display_name, u.username FROM users u JOIN attendance_enrollments e ON u.id = e.user_id WHERE e.subject_id = %s", (subj_id,))
    students = cursor.fetchall(); conn.close()
    return JSONResponse({"status": "success", "students": students})

@app.get('/attendance')
async def att_my_stats(request: Request):
    user = auth.get_current_user(request)
    if not user: return RedirectResponse(url=f'/login?next={request.url.path}', status_code=303)
    stats = att.get_user_attendance_stats(user['user_id'])
    return render_template(request, 'user_attendance.html', stats=stats, user=user)

@app.get('/attendance/rank')
async def att_rank_view(request: Request):
    user = auth.get_current_user(request)
    if not user: return JSONResponse({"status": "error"}, status_code=401)
    conn = get_db(DBs_NAME); cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT branch, join_year FROM users WHERE id = %s", (user['user_id'],))
    db_u = cursor.fetchone(); conn.close()
    if not db_u: return JSONResponse({"status": "error"}, status_code=404)
    rankings = att.get_semester_rankings(db_u['branch'], db_u['join_year'], request.query_params.get('semester'))
    return JSONResponse({"status": "success", "students": rankings})

@app.get('/attendance/subject-rank/{subject_id}')
async def att_subject_rank(subject_id: int, request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return JSONResponse({"status": "error"}, status_code=401)
    conn = get_db(DBs_NAME); cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT u.id, u.name as display_name, u.username,
            (SELECT COUNT(*) FROM attendance_sessions s WHERE s.subject_id = %s) as total_classes,
            (SELECT COUNT(*) FROM attendance_records r JOIN attendance_sessions s2 ON r.session_id = s2.id
             WHERE s2.subject_id = %s AND r.user_id = u.id AND r.is_present = 1) as attended_classes
        FROM users u JOIN attendance_enrollments e ON u.id = e.user_id WHERE e.subject_id = %s
    """, (subject_id, subject_id, subject_id))
    students = cursor.fetchall(); conn.close()
    for s in students: s['overall_perc'] = round((s['attended_classes'] / s['total_classes'] * 100), 1) if s['total_classes'] > 0 else 0
    students.sort(key=lambda x: (-x['overall_perc'], x['display_name']))
    return JSONResponse({"status": "success", "students": students})

@app.post('/post-notice')
async def post_notice(request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return RedirectResponse(url='/login', status_code=303)
    f, fl = await extract_form_and_files(request)
    home_mod.handle_post_notice(DBs_NAME, user, f, fl)
    return RedirectResponse(url='/home', status_code=303)

# --- UPDATE IN app.py ---

@app.post('/edit-notice/{id}')
async def edit_notice(id: int, request: Request):
    user = auth.get_current_user(request)
    # Support both object and dictionary for the user session
    is_admin = user.get('is_admin') if isinstance(user, dict) else getattr(user, 'is_admin', False)
    
    if not user or not is_admin: 
        return RedirectResponse(url='/login', status_code=303)
        
    f, fl = await extract_form_and_files(request)
    
    # Call the logic handler
    home_mod.handle_edit_notice(DBs_NAME, id, f, fl)
    
    return RedirectResponse(url='/home', status_code=303)
 
@app.post('/delete-notice/{id}')
async def delete_notice(id: int, request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return RedirectResponse(url='/login', status_code=303)
    home_mod.handle_delete_notice(DBs_NAME, id)
    return RedirectResponse(url='/home', status_code=303)

@app.post('/ai-summary/{id}')
async def ai_summary(id: int, request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return JSONResponse({"status": "error"}, status_code=401)
    return JSONResponse(home_mod.handle_manual_summary(DBs_NAME, id))

@app.get('/check-summary/{id}')
async def check_summary(id: int, request: Request):
    user = auth.get_current_user(request)
    if not user: return JSONResponse({"status": "error", "msg": "Unauthorized"}, status_code=401)
    
    conn = get_db(DBs_NAME); cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT summary FROM notice_summaries WHERE notice_id = %s", (id,))
    res = cursor.fetchone(); conn.close()
    return JSONResponse({"has_summary": bool(res), "summary": res['summary'] if res else ""})

@app.get('/waiting')
async def waiting(request: Request):
    user = auth.get_current_user(request)
    if not user or not user['is_admin']: return RedirectResponse(url=f'/login?next={request.url.path}', status_code=303)
    return render_template(request, 'waiting.html', user=user, pending=regs.fetch_waiting_list())

@app.post('/approve-user/{id}')
async def approve(id: int, request: Request):
    user = auth.get_current_user(request)
    if user and user['is_admin']: regs.handle_admin_action(id, "approve")
    return RedirectResponse(url='/waiting', status_code=303)

@app.post('/decline-user/{id}')
async def decline(id: int, request: Request):
    user = auth.get_current_user(request)
    if user and user['is_admin']: regs.handle_admin_action(id, "decline")
    return RedirectResponse(url='/waiting', status_code=303)

@app.post('/change-password')
async def change_pass(request: Request, current_password: str = Form(""), new_password: str = Form("")):
    user = auth.get_current_user(request)
    if not user: return JSONResponse({"error": "Unauthorized"}, status_code=401)
    res = regs.process_password_change(user['user_id'], current_password, new_password, bcrypt)
    return JSONResponse(res, status_code=(200 if res['status'] == "success" else 400))

@app.get('/logout')
async def logout(request: Request):
    sid = request.cookies.get('session_id')
    if sid: auth.delete_session(sid)
    resp = RedirectResponse(url='/login', status_code=303)
    resp.delete_cookie('session_id', path='/')
    return resp
    
if __name__ == '__main__':
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=5000, reload=True)

# --- END OF FILE app.py ---