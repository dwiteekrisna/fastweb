# --- START OF FILE ai_engine.py ---

import os, re, json, io, asyncio, base64, aiohttp, time
from datetime import datetime
from zoneinfo import ZoneInfo
from core.database import get_db

# DYNAMIC IMPORTS
try:
    from google import genai
    from google.genai import types
    from PIL import Image
    LIB_AVAILABLE = True
except ImportError:
    LIB_AVAILABLE = False


# ======================================================
# CUSTOM EXCEPTIONS FOR MODULAR CONTROL FLOW
# ======================================================
class FallbackRequired(Exception):
    """Triggered when safety limits or blocking occurs, requiring immediate fallback."""
    pass

class ResourceExhausted(Exception):
    """Triggered when all keys are rate limited (429) or exhausted."""
    def __init__(self, reason):
        self.reason = reason


# ======================================================
# 1. CONFIGURATION MANAGER
# ======================================================
class AIEngineConfig:
    def __init__(self):
        # Gemini Config
        self.gemini_keys = [k.strip() for k in os.getenv("GEMINI_KEYS", "").split(",") if k.strip()]
        self.gemini_model = "gemini-flash-lite-latest"
        
        # Cloudflare Config - STRICTLY USING KIMI AS REQUESTED
        self.cf_account_id = os.getenv("CF_ACCOUNT_ID")
        self.cf_token = os.getenv("CF_API_TOKEN")
        self.cf_model = os.getenv("CF_MODEL", "@cf/moonshotai/kimi-k2.5")
        
        # Database
        self.db_name = os.getenv("DB_NAME")


# ======================================================
# 2. IMAGE PROCESSOR (BUG FIXED)
# ======================================================
class ImageProcessor:
    @staticmethod
    def optimize_image_sync(image_bytes: bytes) -> bytes:
        """
        Resizes and converts images to standardized JPEG bytes.
        FIXED: PNGs with Alpha Channels (RGBA) no longer cause silent crashes.
        """
        if not LIB_AVAILABLE or not image_bytes: 
            return image_bytes
            
        try:
            img = Image.open(io.BytesIO(image_bytes))
            
            # [CRITICAL FIX] Convert transparent/alpha formats properly before JPEG save.
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
                bg = Image.new("RGB", img.size, (255, 255, 255))
                bg.paste(img, mask=img.split()[3]) 
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
                
            img.thumbnail((800, 800))
            out = io.BytesIO()
            img.save(out, format='JPEG', quality=70, optimize=True)
            return out.getvalue()
        except Exception as e:
            print(f"[IMAGE OPTIMIZATION ERROR] Falling back to raw bytes. Details: {e}")
            return image_bytes


# ======================================================
# 3. DATABASE CONTEXT MANAGER (ISOLATED CACHING LOGIC)
# ======================================================
class DatabaseContextManager:
    def __init__(self, db_name: str, debug: bool = False):
        self.db_name = db_name
        self.debug = debug
        self.db_cache = {
            'bot_info': {'data': None, 'expiry': 0},
            'principal': {'data': None, 'expiry': 0},
            'hod': {'data': None, 'expiry': 0},
            'notices': {'data': None, 'expiry': 0},
            'fuzzy': {} 
        }

    def _log(self, message):
        if self.debug:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)

    def fetch_bot_identity(self):
        now = time.time()
        if self.db_cache['bot_info']['data'] and now < self.db_cache['bot_info']['expiry']:
            return self.db_cache['bot_info']['data']

        try:
            conn = get_db(self.db_name)
            cursor = conn.cursor(dictionary=True)
            cursor.execute("SELECT bot_name, developer, habits FROM bot_info WHERE id = 1")
            res = cursor.fetchone()
            conn.close()
            if res:
                self.db_cache['bot_info'] = {'data': res, 'expiry': now + 3600}
            return res
        except Exception as e:
            self._log(f"DB Identity Error: {e}")
            return self.db_cache['bot_info']['data']

    def fetch_principal(self, msg_l):
        if "principal" not in msg_l: return None
        now = time.time()
        if self.db_cache['principal']['data'] and now < self.db_cache['principal']['expiry']:
            return self.db_cache['principal']['data']
            
        try:
            conn = get_db(self.db_name)
            cursor = conn.cursor(dictionary=True)
            cursor.execute("SELECT name, phone FROM principal LIMIT 1")
            res = cursor.fetchone()
            conn.close()
            data = f"Principal: {res['name']} ({res['phone']})" if res else None
            self.db_cache['principal'] = {'data': data, 'expiry': now + 3600}
            return data
        except: return None

    def fetch_hod(self, msg_l):
        if "hod" not in msg_l: return None
        now = time.time()
        if self.db_cache['hod']['data'] and now < self.db_cache['hod']['expiry']:
            return self.db_cache['hod']['data']
            
        try:
            conn = get_db(self.db_name)
            cursor = conn.cursor(dictionary=True)
            cursor.execute("SELECT name, branch, phone FROM faculty WHERE designation LIKE %s", ("%HOD%",))
            rows = cursor.fetchall()
            conn.close()
            data = "\n".join([f"HOD: {r['name']} ({r['branch']}) {r['phone']}" for r in rows])
            self.db_cache['hod'] = {'data': data, 'expiry': now + 3600}
            return data
        except: return None

    def fetch_fuzzy_staff(self, msg_l):
        dept_map = {
            'CSE':['cse', 'computer', 'cse', 'comp'], 'WORKSHOP':['workshop', 'w/s'],
            'TEXTILE':['textile', 'tex'], 'ELECTRICAL':['electrical', 'ece', 'elect'],
            'MECHANICAL':['mechanical', 'mech'], 'Math & Sc.': ['math', 'science', 'physics', 'chemistry']
        }
        target_branches = [br for br, kws in dept_map.items() if any(kw in msg_l for kw in kws)]
        clean = re.sub(r'who is|tell|contact|find|faculty|staff|list|department|hod|principal|sir|maam', '', msg_l).strip()
        
        if not target_branches and len(clean) < 3: return None
        
        cache_key = f"{','.join(target_branches)}_{clean}"
        now = time.time()
        if cache_key in self.db_cache['fuzzy'] and now < self.db_cache['fuzzy'][cache_key]['expiry']:
            return self.db_cache['fuzzy'][cache_key]['data']
            
        try:
            conn = get_db(self.db_name)
            cursor = conn.cursor(dictionary=True)
            search_terms, params = [], []
            for br in target_branches: search_terms.append("branch = %s"); params.append(br)
            if len(clean) > 2: search_terms.append("name LIKE %s"); params.append(f"%{clean}%")
            where = " OR ".join(search_terms)
            results = []
            
            cursor.execute(f"SELECT name, branch, phone FROM faculty WHERE {where} LIMIT 30", params)
            for r in cursor.fetchall(): results.append(f"Faculty: {r['name']} ({r['branch']}) {r['phone']}")
            
            cursor.execute(f"SELECT name, branch, phone FROM non_teaching_staff WHERE {where} LIMIT 20", params)
            for r in cursor.fetchall(): results.append(f"Staff: {r['name']} ({r['branch']}) {r['phone']}")
            conn.close()
            
            data = "\n".join(results)
            self.db_cache['fuzzy'][cache_key] = {'data': data, 'expiry': now + 3600}
            return data
        except: return None

    # Notice keywords for fast local matching (no AI cost)
    _NOTICE_KEYWORDS = {'notice', 'notices', 'announcement', 'announcements', 'circular',
                         'update', 'updates', 'news', 'bulletin', 'noticeboard', 'notice board', 'event', 'events'}

    def _is_notice_query(self, msg_l):
        """Fast O(1) keyword check — no regex, no AI tokens spent."""
        return any(kw in msg_l for kw in self._NOTICE_KEYWORDS)

    def fetch_notices(self, msg_l):
        """Fetches top 3 notice summaries only when user asks about notices."""
        if not self._is_notice_query(msg_l):
            return None

        now = time.time()
        if self.db_cache['notices']['data'] and now < self.db_cache['notices']['expiry']:
            return self.db_cache['notices']['data']

        try:
            # Notice tables are in DBs_NAME (secureapp), not DB_NAME (college_db)
            notice_db = os.getenv("DBs_NAME", self.db_name)
            conn = get_db(notice_db)
            cursor = conn.cursor(dictionary=True)
            cursor.execute(
                "SELECT s.title, s.summary, n.created_at FROM notice_summaries s "
                "JOIN notices n ON s.notice_id = n.id "
                "WHERE n.created_at >= NOW() - INTERVAL 30 DAY "
                "ORDER BY n.created_at DESC LIMIT 3"
            )
            rows = cursor.fetchall()
            conn.close()
            if not rows:
                return None
            # Compact format: "1. Title (Date) — Summary" per notice
            lines = []
            for i, r in enumerate(rows):
                posted = r['created_at'].strftime("%d %b %Y") if r.get('created_at') else ""
                lines.append(f"{i+1}. {r['title']} (Posted: {posted}) — {r['summary']}")
            data = "NOTICE BOARD (Latest):\n" + "\n".join(lines)
            self.db_cache['notices'] = {'data': data, 'expiry': now + 300}  # 5 min cache
            return data
        except Exception as e:
            self._log(f"DB Notice Error: {e}")
            return None

# ======================================================
# 4. GEMINI PROVIDER (PRIMARY AI)
# ======================================================
class GeminiProvider:
    def __init__(self, api_keys: list, model_name: str, debug: bool = True):
        self.api_keys = api_keys
        # Explicit fallback chain models defined here
        self.primary_model = "gemini-flash-lite-latest"
        self.secondary_model = "gemini-flash-latest"
        
        self.debug = debug
        self.current_key_idx = 0
        self.clients = {}
        self.blocked_keys = {}
        self.blocked_models = {}  # Tracks 503 global model blacklists
        self.lock = asyncio.Lock()
        self.status_file = "/tmp/fastweb_ai_status.json"

    def _sync_state(self, write=False):
        now = time.time()
        try:
            if write:
                data = {}
                if os.path.exists(self.status_file):
                    with open(self.status_file, "r") as f: data = json.load(f)
                
                data["blocked_keys"] = {k: exp for k, exp in self.blocked_keys.items() if exp > now}
                data["blocked_models"] = {m: exp for m, exp in self.blocked_models.items() if exp > now}
                
                with open(self.status_file, "w") as f:
                    json.dump(data, f)
            else:
                if os.path.exists(self.status_file):
                    with open(self.status_file, "r") as f:
                        data = json.load(f)
                        for k, exp in data.get("blocked_keys", {}).items():
                            if exp > now: self.blocked_keys[k] = max(self.blocked_keys.get(k, 0), exp)
                        for m, exp in data.get("blocked_models", {}).items():
                            if exp > now: self.blocked_models[m] = max(self.blocked_models.get(m, 0), exp)
        except Exception:
            pass

    def _log(self, message):
        if self.debug:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)

    def _get_client(self, api_key):
        if api_key not in self.clients:
            self.clients[api_key] = genai.Client(api_key=api_key)
        return self.clients[api_key]

    async def _get_next_available_key(self):
        self._sync_state(write=False)
        now = time.time()
        async with self.lock:
            self.blocked_keys = {k: exp for k, exp in self.blocked_keys.items() if exp > now}
            
            for _ in range(len(self.api_keys)):
                idx = self.current_key_idx
                key = self.api_keys[idx]
                self.current_key_idx = (idx + 1) % len(self.api_keys)

                if key not in self.blocked_keys:
                    return key, idx + 1, self._get_client(key)
                
                self._log(f"SKIPPING Key {idx+1} (Blacklisted)")
            return None, None, None

    async def stream_generation(self, sys_instr: str, formatted_history: list, user_message: str, opt_image: bytes):
        for i in range(len(self.api_keys)):
            key, key_num, client = await self._get_next_available_key()
            
            if not key:
                raise FallbackRequired("All keys currently blocked.")
            
            # Loop up to 2 times for model fallback using the SAME key
            for attempt in range(2):
                now = time.time()
                # Clean expired model blacklists
                self.blocked_models = {m: exp for m, exp in self.blocked_models.items() if exp > now}

                if self.primary_model not in self.blocked_models:
                    target_model = self.primary_model
                elif self.secondary_model not in self.blocked_models:
                    target_model = self.secondary_model
                else:
                    raise FallbackRequired("All Gemini models globally blacklisted (503).")

                self._log(f"[USE] Gemini Key {key_num} | Model: {target_model}")
                try:
                    contents = formatted_history.copy()
                    new_parts = []
                    if opt_image: 
                        new_parts.append(types.Part.from_bytes(data=opt_image, mime_type="image/jpeg"))
                    
                    new_parts.append(types.Part.from_text(text=user_message))
                    contents.append(types.Content(role="user", parts=new_parts))

                    safety = [
                        types.SafetySetting(category=c, threshold="BLOCK_NONE") 
                        for c in ["HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH", "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT"]
                    ]

                    yielded = False
                    first_chunk = True
                    stream = await client.aio.models.generate_content_stream(
                        model=target_model, 
                        contents=contents, 
                        config=types.GenerateContentConfig(
                            system_instruction=sys_instr, 
                            temperature=0.7, 
                            safety_settings=safety
                        )
                    )
                    
                    async for chunk in stream:
                        if chunk.text: 
                            if first_chunk:
                                yield "\x00" # Indicator sent to frontend
                                first_chunk = False
                            yield str(chunk.text)
                            yielded = True
                    
                    if yielded: 
                        self._log(f"[SUCCESS] Gemini Key {key_num} | Model: {target_model}")
                        return 
                    else: 
                        raise Exception("SAFETY_BLOCK")

                except Exception as e:
                    err = str(e)
                    if "503" in err:
                        # Blacklist the model globally, but preserve the API key
                        self.blocked_models[target_model] = time.time() + 600
                        self._sync_state(write=True)
                        self._log(f"[BLOCK] Model {target_model} returned 503. Blacklisted globally for 10m.")
                        continue # Loops back to try secondary model on SAME key

                    elif "SAFETY" in err or "finish_reason: 3" in err:
                        self._log(f"[BLOCK] Key {key_num} safety triggered. Switching to Cloudflare.")
                        raise FallbackRequired("Safety triggered")
                    else:
                        # Standard 429, quota, or invalid key error -> Blacklist Key
                        async with self.lock: 
                            self.blocked_keys[key] = time.time() + 600
                        self._sync_state(write=True)
                        self._log(f"[FAIL] Key {key_num} | Error: {err}")
                        reason = "429" if "429" in err else "other"
                        break # Breaks the model loop, moves to NEXT key

            if i == len(self.api_keys) - 1: 
                raise ResourceExhausted(reason if 'reason' in locals() else "other")


# ======================================================
# 5. CLOUDFLARE PROVIDER (SECONDARY AI)
# ======================================================
class CloudflareProvider:
    def __init__(self, account_id: str, token: str, model: str, debug: bool = True):
        self.account_id = account_id
        self.token = token
        self.model = model
        self.debug = debug

    def _log(self, message):
        if self.debug:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)

    def _mark_cf_down(self):
        try:
            status_file = "/tmp/fastweb_ai_status.json"
            data = {}
            if os.path.exists(status_file):
                with open(status_file, "r") as f: data = json.load(f)
            data["cf_blocked_until"] = time.time() + 600
            with open(status_file, "w") as f: json.dump(data, f)
        except Exception:
            pass

    async def stream_generation(self, sys_instr: str, history: list, user_message: str, opt_image: bytes):
        if not self.token: return

        self._log(f"[FALLBACK] Switching to Cloudflare model: {self.model}")
        t_fallback_start = time.time()

        url = f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/ai/run/{self.model}"
        headers = {"Authorization": f"Bearer {self.token}", "X-Skip-Model-Agreement": "true"}

        cf_msgs = [{"role": "system", "content": sys_instr}]
        
        for e in history[-4:] if history else []:
            r = "assistant" if e.get('role') == 'assistant' else 'user'
            raw_content = e.get('content', '')
            if isinstance(raw_content, list):
                text_parts = [part.get('text', '') for part in raw_content if part.get('type') == 'text']
                t = " ".join(text_parts).strip()
            else:
                t = str(raw_content).strip()
            if r == 'user' and t == user_message.strip(): continue
            if t: cf_msgs.append({"role": r, "content": t})

        if opt_image:
            b64_img = base64.b64encode(opt_image).decode("utf-8")
            user_content = [
                {"type": "text", "text": user_message},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}
            ]
        else:
            user_content = user_message

        cf_msgs.append({"role": "user", "content": user_content})
        payload = {"messages": cf_msgs, "stream": True, "max_tokens": 2048}

        if opt_image:
            payload["image"] = b64_img

        timeout = aiohttp.ClientTimeout(connect=25, sock_read=120)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(2):
                try:
                    self._log(f"[CF] Attempt {attempt + 1} — POST {url}")
                    async with session.post(url, headers=headers, json=payload) as resp:
                        self._log(f"[CF] HTTP status: {resp.status}")

                        if resp.status == 200:
                            token_count = 0
                            buffer = b""
                            first_chunk = True
                            
                            async for raw_chunk in resp.content.iter_any():
                                buffer += raw_chunk
                                
                                while b'\n' in buffer:
                                    line_bytes, buffer = buffer.split(b'\n', 1)
                                    line = line_bytes.decode('utf-8', errors='ignore').strip()
                                    
                                    if not line.startswith("data:"): continue
                                    cf_payload = line[5:].strip()
                                    
                                    if cf_payload == "[DONE]":
                                        self._log(f"[CF] Stream done. Tokens: {token_count}, Time: {time.time() - t_fallback_start:.2f}s")
                                        return
                                    try:
                                        parsed = json.loads(cf_payload)
                                        token = ""
                                        if "choices" in parsed and len(parsed["choices"]) > 0:
                                            delta = parsed["choices"][0].get("delta", {})
                                            token = delta.get("content", "")
                                        elif "response" in parsed:
                                            token = parsed["response"]
                                            
                                        if token:
                                            if first_chunk:
                                                yield "\x00" # Indicator sent to frontend
                                                first_chunk = False
                                            token_count += 1
                                            yield str(token)
                                    except json.JSONDecodeError:
                                        continue

                            self._log(f"[CF] Stream exhausted. Tokens: {token_count}, Time: {time.time() - t_fallback_start:.2f}s")
                            return

                        elif resp.status == 403:
                            self._log("[CF] 403 — Sending license agree handshake...")
                            await session.post(url, headers=headers, json={"prompt": "agree"})
                            continue
                        else:
                            body = await resp.text()
                            self._log(f"[CF ERROR] HTTP {resp.status} — {body[:200]}")
                            self._mark_cf_down()
                        break

                except asyncio.TimeoutError:
                    self._log(f"[CF ERROR] Timeout after {time.time() - t_fallback_start:.2f}s")
                    self._mark_cf_down()
                    break
                except Exception as e:
                    self._log(f"[CF ERROR] {type(e).__name__}: {e}")
                    self._mark_cf_down()
                    break
                    
# ======================================================
# 6. CORE ENGINE ORCHESTRATOR
# ======================================================
class LacebitAIEngine:
    DEBUG_MODE = False# Set False in production

    def __init__(self):
        # Configuration setup
        self.config = AIEngineConfig()
        
        # Inject Modular Dependencies
        self.db = DatabaseContextManager(self.config.db_name, debug=self.DEBUG_MODE)
        self.gemini = GeminiProvider(self.config.gemini_keys, self.config.gemini_model, debug=self.DEBUG_MODE)
        self.cloudflare = CloudflareProvider(self.config.cf_account_id, self.config.cf_token, self.config.cf_model, debug=self.DEBUG_MODE)

        if self.DEBUG_MODE:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] LacebitAIEngine Initialized.")

    async def generate_response_stream(self, user_message, history=None, image_bytes=None, mime_type=None, user_name="Student"):
        
        # [CRITICAL FIX]: Inject default prompt so AI doesn't complain about "empty inputs"
        user_message = user_message.strip()
        if image_bytes and not user_message:
            user_message = "Please analyze and describe the contents of this image."
        elif not image_bytes and not user_message:
            user_message = "Hello!"

        # 1. PARALLEL DATA GATHERING
        msg_l = user_message.lower()
        db_tasks = [
            asyncio.to_thread(self.db.fetch_bot_identity),
            asyncio.to_thread(self.db.fetch_principal, msg_l),
            asyncio.to_thread(self.db.fetch_hod, msg_l),
            asyncio.to_thread(self.db.fetch_fuzzy_staff, msg_l),
            asyncio.to_thread(self.db.fetch_notices, msg_l)
        ]
        if image_bytes:
            db_tasks.append(asyncio.to_thread(ImageProcessor.optimize_image_sync, image_bytes))
        
        results = await asyncio.gather(*db_tasks)
        bot, principal, hod, fuzzy, notices = results[0], results[1], results[2], results[3], results[4]
        opt_image = results[5] if image_bytes else None

        u_full  = user_name if user_name else "Student"
        u_first = u_full.split()[0]

        # 2. TOKEN-EFFICIENT SYSTEM INSTRUCTION
        db_data = "\n".join(filter(None, [principal, hod, fuzzy, notices]))
        now = datetime.now(ZoneInfo("Asia/Kolkata"))
        sys_instr = (
            f"You are {bot['bot_name'] if bot else 'AI'} developed by {bot['developer'] if bot else 'Dev'}. "
            f"Style: {bot['habits'] if bot else 'concise'}. "
            f"User full name: {u_full}. Address them as: {u_first}. DATA: {db_data}. "
            f"RULES: 1. Address as {u_first}. 2. You != {u_first}. "
            f"3. If the user asks who created or developed you, you MUST explicitly tell them your developer is {bot['developer'] if bot else 'Dev'}. " # <--- ADD THIS RULE
            f"4. Format response with full Markdown: **bold**, *italic*, ***bold italic***, ~~strikethrough~~, `inline code`, ```code blocks```, > blockquotes, - bullets, 1. numbered lists, [links](url), | tables |, and headings (# H1, ## H2, ### H3). "
            f"5. Current time & date for information only when needed : {now.strftime("%Y-%m-%d %H:%M:%S")},"
            f"6. Don't give any number, name, department information, class  schedule and events which is not provided you by the database., simply tell you don't have the information."
            f"7. If NOTICE BOARD data is present in DATA, share it when user asks about notices, announcements, updates, or events. Strictly Provide information by comparing present date and time with the notice/event date and time."
        )

        # 3. HISTORY DEDUPLICATION (GEMINI FORMATTING)
        formatted_history = []
        if history:
            for e in history[-4:]:
                role, txt = ("model" if e.get('role') == "assistant" else "user"), e.get('content', '').strip()
                if role == "user" and txt == user_message: continue
                if txt: formatted_history.append(types.Content(role=role, parts=[types.Part.from_text(text=txt)]))

        failure_reason, should_fallback = "other", False

        # 4. PRIMARY EXECUTION: GEMINI
        try:
            async for chunk in self.gemini.stream_generation(sys_instr, formatted_history, user_message, opt_image):
                yield chunk
            return  # Complete success
        except FallbackRequired:
            should_fallback = True
        except ResourceExhausted as e:
            should_fallback = True
            failure_reason = e.reason

        # 5. SECONDARY EXECUTION: CLOUDFLARE FALLBACK
        if should_fallback:
            cf_yielded = False
            try:
                async for chunk in self.cloudflare.stream_generation(sys_instr, history, user_message, opt_image):
                    yield chunk
                    cf_yielded = True
                if cf_yielded:
                    return  # Complete success
            except Exception as e:
                if self.DEBUG_MODE: 
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] [CF ENGINE ERROR] {e}")

        # 6. FINAL ERROR HANDLING — prefix with \x00 so frontend transitions from 'thinking'
        if failure_reason == "429":
            yield "\x00we are facing high traffic kindly wait !! 🙏 We are facing token shortage issue"
        else:
            yield "\x00we are facing high traffic kindly retry after sometimes"



# ======================================================
# 7. GLOBAL WRAPPER (FOR FASTAPI)
# ======================================================
ai_engine = LacebitAIEngine()

def get_engine_status() -> dict:
    """
    Returns real-time status of the AI engine based on blacklisted keys/models.
    Used by /api/status endpoint to drive the chat page status indicator.
    """
    now = time.time()
    g = ai_engine.gemini
    g._sync_state(write=False)
    
    total_keys = len(g.api_keys)
    blocked_keys = sum(1 for k in g.api_keys if g.blocked_keys.get(k, 0) > now)
    blocked_models = {m for m, exp in g.blocked_models.items() if exp > now}

    blocked_ratio = blocked_keys / total_keys if total_keys > 0 else 1.0

    primary_down   = g.primary_model in blocked_models
    secondary_down = g.secondary_model in blocked_models
    both_models_down = primary_down and secondary_down
    all_keys_down = blocked_ratio >= 1.0

    cf_configured = bool(ai_engine.config.cf_account_id and ai_engine.config.cf_token)
    
    cf_blocked_until = 0
    try:
        if os.path.exists("/tmp/fastweb_ai_status.json"):
            with open("/tmp/fastweb_ai_status.json", "r") as f:
                cf_blocked_until = json.load(f).get("cf_blocked_until", 0)
    except: pass
    
    cf_online = cf_configured and (cf_blocked_until <= now)

    gemini_keys_down = (blocked_ratio >= 1.0)
    gemini_two_models_down = (primary_down and secondary_down)
    gemini_one_model_down = (primary_down or secondary_down) and not gemini_two_models_down
    
    gemini_completely_down = gemini_keys_down or gemini_two_models_down

    # 4. If gemini and secondary model down -> Temporarily Unavailable
    if gemini_completely_down and not cf_online:
        return {"status": "unavailable", "label": "Temporarily Unavailable", "dot": "🚫", "color": ""}
    
    # 3. If all gemini api keys or 2 gemini models blacklisted -> Heavy traffic
    elif gemini_completely_down:
        return {"status": "heavy", "label": "Heavy Traffic", "dot": "red", "color": "#e74c3c"}
        
    # 2. If 65% gemini api keys blacklisted or gemini one model blacklisted -> Crowded
    elif blocked_ratio >= 0.65 or gemini_one_model_down:
        return {"status": "crowded", "label": "Crowded", "dot": "yellow", "color": "#f39c12"}
        
    # 1. Ideal case -> Online
    else:
        return {"status": "online", "label": "Online", "dot": "green", "color": ""}


async def get_ai_response_stream(user_msg, history=None, img_bytes=None, mime_type=None, user_name="Student"):
    gen = ai_engine.generate_response_stream(user_msg, history, img_bytes, mime_type, user_name)
    try:
        async for chunk in gen:
            yield chunk
    except GeneratorExit:
        pass
    finally:
        await gen.aclose()

# --- END OF FILE ai_engine.py ---