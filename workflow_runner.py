import json
import time
import os
import runpy
import glob
import sys
import subprocess
import re

# Lazy Selenium import to avoid Pylance missing-import diagnostics
def _lazy_import_selenium():
    import importlib
    global webdriver, By, Keys, Options, WebDriverWait, EC
    webdriver = importlib.import_module("selenium.webdriver")
    By = importlib.import_module("selenium.webdriver.common.by").By
    Keys = importlib.import_module("selenium.webdriver.common.keys").Keys
    Options = importlib.import_module("selenium.webdriver.chrome.options").Options
    WebDriverWait = importlib.import_module("selenium.webdriver.support.ui").WebDriverWait
    EC = importlib.import_module("selenium.webdriver.support.expected_conditions")

# Local TimeoutException used by our logic (not Selenium's)
class TimeoutException(Exception):
    pass


# ==================================================
# CONFIG
# ==================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# COMET URL mode removed; desktop app is the default
# COMET_URL is not used in desktop automation
COMET_URL = None

# Default credentials fallback (used if env not provided)
DEFAULT_GB_EMAIL = "manikumar@aitestpro.com"
DEFAULT_GB_PASSWORD = "4dxlWwEP"

PROMPT = """i am giving you a workflow with step by step instruction for the current website
try to run it and see if it is executing
if it is executing correctly just give only a success message 
otherwise correct the workflow in the same format and add the missing part
"""

# Debug logging flag (set via --debug)
DEBUG = False

# Guard to avoid repeated login attempts that may type into the prompt
LOGIN_ATTEMPTED = False

# Try to import desktop automation libs lazily
try:
    from pywinauto import Desktop
    from pywinauto.application import Application as WinApplication
    from pywinauto.keyboard import send_keys as win_send_keys
    HAVE_PYWIN = True
except Exception:
    HAVE_PYWIN = False

try:
    import pyperclip
    HAVE_PYPERCLIP = True
except Exception:
    HAVE_PYPERCLIP = False


# ==================================================
# DRIVER SETUP
# ==================================================
def setup_driver(user_data_dir: str | None = None, profile_dir: str | None = None, headless: bool = False):
    _lazy_import_selenium()
    options = Options()
    options.add_argument("--start-maximized")
    options.add_argument("--disable-notifications")
    # Use existing Chrome profile to reduce logins/human checks
    if user_data_dir:
        options.add_argument(f"--user-data-dir={user_data_dir}")
    if profile_dir:
        options.add_argument(f"--profile-directory={profile_dir}")
    if headless:
        options.add_argument("--headless=new")
    driver = webdriver.Chrome(options=options)
    return driver


# ==================================================
# LOAD WORKFLOWS (.py or .json)
# ==================================================
def _resolve_workflow_source_path(argv=None):
    """
    Find a workflows source file (.py or .json) to load workflows from.
    Priority:
      1) CLI (in order): --workflows/-w, --workflows-json/-wj, --workflows-py/-wp
      2) ENV (in order): WORKFLOWS_PATH, WORKFLOWS_JSON, WORKFLOWS_PY
      3) Auto-discover (.py and .json) in BASE_DIR
    """
    argv = argv or []

    def _abs(p: str) -> str:
        return p if os.path.isabs(p) else os.path.join(BASE_DIR, p)

    # CLI - generic
    for i, arg in enumerate(argv):
        if arg in ("--workflows", "-w"):
            if i + 1 < len(argv):
                return _abs(argv[i + 1])
        elif arg.startswith("--workflows="):
            return _abs(arg.split("=", 1)[1])

    # CLI - explicit json
    for i, arg in enumerate(argv):
        if arg in ("--workflows-json", "-wj"):
            if i + 1 < len(argv):
                return _abs(argv[i + 1])
        elif arg.startswith("--workflows-json="):
            return _abs(arg.split("=", 1)[1])

    # CLI - explicit py (back-compat)
    for i, arg in enumerate(argv):
        if arg in ("--workflows-py", "-wp"):
            if i + 1 < len(argv):
                return _abs(argv[i + 1])
        elif arg.startswith("--workflows-py="):
            return _abs(arg.split("=", 1)[1])

    # ENV
    for env_key in ("WORKFLOWS_PATH", "WORKFLOWS_JSON", "WORKFLOWS_PY"):
        val = os.environ.get(env_key)
        if val:
            return _abs(val)

    # Auto-discover (support both 'workflows' and common misspelling 'worflows')
    patterns = [
        os.path.join(BASE_DIR, "generated_workflows_v12*.py"),
        os.path.join(BASE_DIR, "generated_workflows_v12*.json"),
        os.path.join(BASE_DIR, "generated_worflows_v12*.py"),
        os.path.join(BASE_DIR, "generated_worflows_v12*.json"),
        os.path.join(BASE_DIR, "*workflows*.py"),
        os.path.join(BASE_DIR, "*workflows*.json"),
        os.path.join(BASE_DIR, "*worflows*.py"),
        os.path.join(BASE_DIR, "*worflows*.json"),
    ]
    candidates = []
    for pat in patterns:
        candidates.extend(glob.glob(pat))
    if candidates:
        # use most recent
        latest = max(candidates, key=lambda p: os.path.getmtime(p))
        return latest

    raise FileNotFoundError(
        "No workflow source file found. Provide via --workflows/--workflows-json/--workflows-py, "
        "set WORKFLOWS_PATH/WORKFLOWS_JSON/WORKFLOWS_PY, or place generated_workflows_v12.(py|json) in the project directory."
    )


def _extract_workflows_from_namespace(ns):
    """Try common variable names to find workflows in executed module namespace."""
    for key in ("workflows", "WORKFLOWS", "generated_workflows", "GENERATED_WORKFLOWS", "data", "workflow_data"):
        if key in ns:
            return ns[key]
    raise KeyError("No workflows variable found in the provided Python file.")


def _normalize_workflows(obj):
    """
    Accept list[dict] or dict[str, dict]. Ensure each entry has a workflow_id.
    Returns list[dict].
    """
    # If the root looks like a single workflow object, wrap it into a list
    if isinstance(obj, dict) and (
        ("workflow_id" in obj and "steps" in obj) or ("steps" in obj and "agentId" in obj)
    ):
        wf_id = obj.get("workflow_id") or obj.get("id") or "WF_1"
        return [{**obj, "workflow_id": wf_id}]

    if isinstance(obj, dict):
        out = []
        for k, v in obj.items():
            if isinstance(v, dict):
                if "workflow_id" not in v:
                    v = {**v, "workflow_id": k}
                out.append(v)
        return out
    elif isinstance(obj, list):
        out = []
        for idx, v in enumerate(obj):
            if isinstance(v, dict):
                if "workflow_id" not in v:
                    v = {**v, "workflow_id": v.get("id", f"WF_{idx+1}")}
                out.append(v)
        return out
    else:
        raise TypeError("Unsupported workflows structure; expected list or dict.")


def _extract_workflows_from_json_dict(d: dict):
    """Try common keys when JSON root is a dict; otherwise return the dict itself."""
    for key in ("workflows", "WORKFLOWS", "generated_workflows", "GENERATED_WORKFLOWS", "data", "workflow_data"):
        if key in d:
            return d[key]
    return d


def load_workflows(argv=None):
    src_path = _resolve_workflow_source_path(argv or [])
    if not os.path.exists(src_path):
        raise FileNotFoundError(f"Workflow file not found: {src_path}")

    ext = os.path.splitext(src_path)[1].lower()
    if ext == ".py":
        ns = runpy.run_path(src_path)
        raw = _extract_workflows_from_namespace(ns)
    elif ext == ".json":
        with open(src_path, "r", encoding="utf-8") as f:
            content = json.load(f)
        if isinstance(content, list):
            raw = content
        elif isinstance(content, dict):
            raw = _extract_workflows_from_json_dict(content)
        else:
            raise TypeError("Unsupported JSON structure; expected array or object root.")
    else:
        raise ValueError("Unsupported workflows file type; only .py and .json are supported.")

    workflows = _normalize_workflows(raw)
    print(f"📑 Workflow file: {src_path}")
    return workflows


# ==================================================
# WINDOWS: FIND AND OPEN LOCAL COMET/PERPLEXITY APP
# ==================================================
def _candidate_paths_windows():
    env = os.environ
    pats = []
    local = env.get("LOCALAPPDATA")
    pf = env.get("PROGRAMFILES")
    pfx86 = env.get("PROGRAMFILES(X86)")
    appdata = env.get("APPDATA")
    programdata = env.get("PROGRAMDATA")

    def add_if_exists(path):
        if path and os.path.exists(path):
            pats.append(path)

    # Common install dirs
    for base in filter(None, [local, pf, pfx86]):
        add_if_exists(os.path.join(base, "Programs", "Perplexity", "Perplexity.exe"))
        add_if_exists(os.path.join(base, "Programs", "Perplexity Comet", "Perplexity Comet.exe"))
        add_if_exists(os.path.join(base, "Programs", "Comet", "Comet.exe"))
        add_if_exists(os.path.join(base, "Perplexity", "Perplexity.exe"))
        add_if_exists(os.path.join(base, "Perplexity Comet", "Perplexity Comet.exe"))
        add_if_exists(os.path.join(base, "Comet", "Comet.exe"))

        # Light globbing under Programs for matching names
        for pattern in [
            os.path.join(base, "Programs", "*Perplexity*", "*.exe"),
            os.path.join(base, "Programs", "*Comet*", "*.exe"),
        ]:
            for p in glob.glob(pattern):
                add_if_exists(p)

    # Start menu shortcuts (PWA/Apps often have .lnk shortcuts)
    for base in filter(None, [appdata, programdata]):
        for pattern in [
            os.path.join(base, "Microsoft", "Windows", "Start Menu", "Programs", "**", "*Perplexity*.lnk"),
            os.path.join(base, "Microsoft", "Windows", "Start Menu", "Programs", "**", "*Comet*.lnk"),
        ]:
            for p in glob.glob(pattern, recursive=True):
                add_if_exists(p)

    return pats


def _find_comet_app_path():
    if os.name != "nt":
        return None
    cands = _candidate_paths_windows()
    if not cands:
        return None
    # Prefer paths that include Perplexity or Comet in a typical install dir
    cands.sort(key=lambda p: (".lnk" in p, -os.path.getmtime(p) if os.path.exists(p) else 0))
    return cands[0]


# ==================================================
# DESKTOP (WINDOWS) COMET APP AUTOMATION
# ==================================================
def _ensure_app_running_and_get_window(app_path: str | None = None, timeout: int = 30):
    if not HAVE_PYWIN:
        raise RuntimeError("pywinauto is required for --comet-app-run. Install with: pip install pywinauto pyperclip")

    # Launch if path provided
    if app_path:
        try:
            if os.name == "nt":
                os.startfile(app_path)  # type: ignore[attr-defined]
            else:
                subprocess.Popen([app_path])
            # Give the app a moment to start and render
            time.sleep(3)
        except Exception:
            pass

    # Find main window by title regex (check both title and element name)
    title_regex = re.compile(r"(Perplexity|Comet|Perplexity\s*AI)", re.IGNORECASE)
    end = time.time() + timeout
    last_exc = None
    while time.time() < end:
        try:
            desktop = Desktop(backend="uia")
            wins = []
            for w in desktop.windows():
                try:
                    title = (w.window_text() or "")
                    name = (getattr(w, "element_info", None).name or "")
                    probe = f"{title} {name}"
                    if title_regex.search(probe):
                        wins.append(w)
                except Exception:
                    continue
            if wins:
                w = wins[0]
                w.set_focus()
                return w
            # Try process-based and title-based attach via Application when direct scan fails
            try:
                if app_path:
                    app = WinApplication(backend="uia").connect(path=app_path)
                    w = app.top_window()
                    w.set_focus()
                    return w
            except Exception:
                pass
            try:
                app = WinApplication(backend="uia").connect(title_re=title_regex)
                w = app.top_window()
                w.set_focus()
                return w
            except Exception:
                pass
        except Exception as e:
            last_exc = e
        time.sleep(1)
    raise TimeoutException(f"Could not find Comet/Perplexity window. Last error: {last_exc}")


def _paste_text_into_window(win, text: str):
    # Try multiple strategies to focus the assistant input before pasting
    try:
        win.set_focus()
    except Exception:
        pass

    rect = None
    try:
        rect = win.rectangle()
    except Exception:
        rect = None

    # Strategy 1: target content Edit controls within the main area
    edits = _find_content_edits(win)
    if edits:
        # Prefer the lowest (often the input box)
        try:
            target = edits[-1]
            target.click_input()
        except Exception:
            try:
                target.set_focus()
            except Exception:
                pass
    else:
        # Strategy 2: click near center and near bottom area with varied offsets
        offsets = [-80, -40, 0, 40, 80]
        for off in offsets:
            try:
                if rect:
                    x = rect.left + (rect.width() // 2)
                    y = rect.top + (rect.height() // 2) + off
                    win.click_input(coords=(x, max(rect.top + 120, min(y, rect.bottom - 120))))
                    break
            except Exception:
                continue

    # Clear existing input then paste
    try:
        win_send_keys("^a{DEL}")
    except Exception:
        pass

    if HAVE_PYPERCLIP:
        pyperclip.copy(text)
        win_send_keys("^v")
    else:
        win_send_keys(text, with_spaces=True, pause=0.01)


def _press_enter(win):
    try:
        win_send_keys("{ENTER}")
    except Exception:
        pass


def _collect_window_text(win, max_nodes: int = 500) -> str:
    try:
        elems = win.descendants(control_type="Text")
        texts = []
        for e in elems[-max_nodes:]:
            try:
                t = e.window_text().strip()
                if t:
                    texts.append(t)
            except Exception:
                continue
        return "\n".join(texts[-200:])
    except Exception:
        return ""

def _wait_for_response_stable(win, baseline_text: str = "", secrets: dict | None = None,
                              timeout: int = 180, poll: float = 1.0, quiet: int = 4) -> str:
    """
    Wait until window text changes from baseline and then remains unchanged
    for a quiet period. Returns the final collected text (best effort).
    Optionally attempts site login if a login gate appears.
    """
    start = time.time()
    last_text = ""
    last_change = time.time()
    seen_new = False
    while time.time() - start < timeout:
        # Do not attempt login during response waiting to avoid unintended typing

        txt = _collect_window_text(win)
        if txt != baseline_text and txt.strip():
            seen_new = True
        if txt != last_text:
            last_text = txt
            last_change = time.time()
        # Consider stable when we saw new content and no change for quiet seconds
        if seen_new and (time.time() - last_change) >= quiet:
            return last_text
        time.sleep(poll)
    return last_text


def _click_content_area(win, offset_y: int = -100):
    try:
        rect = win.rectangle()
        x = rect.left + (rect.width() // 2)
        y = rect.top + (rect.height() // 2) + offset_y
        win.click_input(coords=(x, max(rect.top + 120, min(y, rect.bottom - 120))))
        return True
    except Exception:
        return False


def _find_content_edits(win):
    edits = []
    try:
        rect = win.rectangle()
        header_cut = rect.top + 120
        for e in win.descendants(control_type="Edit"):
            try:
                r = e.rectangle()
                if r.top >= header_cut and r.bottom <= rect.bottom - 60:
                    edits.append((r.top, e))
            except Exception:
                continue
        edits.sort(key=lambda t: t[0])
        return [e for _, e in edits]
    except Exception:
        return []


def run_workflow_app(win, workflow, secrets: dict | None = None):
    workflow_id = workflow.get("workflow_id", "UNKNOWN")
    print(f"\n▶ (App) Executing workflow_id: {workflow_id}")

    payload = dict(workflow)
    if secrets:
        payload.setdefault("secrets", {}).update(secrets)
    body = json.dumps(payload, indent=2) + "\n\n" + PROMPT

    # If login page is present, try to auto-fill before sending prompt
    _app_try_login_if_present(win, secrets)

    # Capture baseline before sending
    baseline = _collect_window_text(win)
    _paste_text_into_window(win, body)
    _press_enter(win)

    # Wait until response stabilizes (best-effort)
    all_text = _wait_for_response_stable(win, baseline_text=baseline, secrets=secrets, timeout=240, poll=1.0, quiet=5)
    status = categorize_result(all_text)
    print(f"✔ Completed workflow_id: {workflow_id} -> {status}")
    return {
        "workflow_id": workflow_id,
        "status": status,
        "result": all_text[:5000],
    }


def _app_is_groupbenefitz_login(win) -> bool:
    txt = _collect_window_text(win)
    t = txt.lower()
    return (
        ("groupbenefitz" in t) and ("admin portal" in t or "email" in t) and ("password" in t) and ("submit" in t)
    )

                

def _app_fill_groupbenefitz_login(win, email: str, password: str) -> bool:
    try:
        # Nudge focus into web content area
        _click_content_area(win, offset_y=-80)

        # Try UIA edit controls first (filter to content area, avoid address bar)
        edits = _find_content_edits(win)
        if len(edits) >= 1:
            try:
                if DEBUG:
                    print(f"🧭 (App) Content edits: {len(edits)}; using first for email, Tab for password.")
                # Prefer fields by name when available
                email_el = None
                pass_el = None
                try:
                    for ed in edits:
                        nm = ""
                        try:
                            nm = (ed.element_info.name or ed.window_text() or "").lower()
                        except Exception:
                            nm = ""
                        if (not email_el) and ("email" in nm):
                            email_el = ed
                        if (not pass_el) and ("password" in nm or "pass" in nm):
                            pass_el = ed
                except Exception:
                    pass

                if email_el is None:
                    email_el = edits[0]
                if pass_el is None:
                    # Use Tab flow to reach password
                    try:
                        email_el.click_input()
                    except Exception:
                        pass
                    try:
                        email_el.set_edit_text("")
                    except Exception:
                        pass
                    email_el.type_keys(email, with_spaces=True)
                    win_send_keys("{TAB}")
                    win_send_keys(password, with_spaces=True)
                else:
                    # Click and type directly into known fields
                    try:
                        email_el.click_input()
                    except Exception:
                        pass
                    try:
                        email_el.set_edit_text("")
                    except Exception:
                        pass
                    email_el.type_keys(email, with_spaces=True)

                    try:
                        pass_el.click_input()
                    except Exception:
                        pass
                    try:
                        pass_el.set_edit_text("")
                    except Exception:
                        pass
                    pass_el.type_keys(password, with_spaces=True)
                # Submit
                _press_enter(win)
                return True
            except Exception as e:
                if DEBUG:
                    print(f"⚠️ (App) Edit control fill failed: {e}")
                pass

        # No safe edit controls detected; avoid global keystroke fallback
        return False
    except Exception:
        return False


def _app_try_login_if_present(win, secrets: dict | None):
    global LOGIN_ATTEMPTED
    if LOGIN_ATTEMPTED:
        return False
    if not secrets:
        return False
    gb = secrets.get("groupbenefitz") or {}
    email = gb.get("email")
    password = gb.get("password")
    if not (email and password):
        return False
    if _app_is_groupbenefitz_login(win):
        print("🔐 (App) GroupBenefitz login detected, auto-filling credentials...")
        LOGIN_ATTEMPTED = True
        return _app_fill_groupbenefitz_login(win, email, password)
    return False


# ==================================================
# WAIT FOR COMET (MANUAL LOGIN)
# ==================================================
def wait_for_comet_ready(driver):
    _lazy_import_selenium()
    print("\nℹ️ If prompted, log in to Perplexity.")
    print("Ensure COMET is loaded; the script will proceed.")
    return WebDriverWait(driver, 60)


def ensure_editor_page(driver):
    _lazy_import_selenium()
    """Ensure we are on a page with the Comet editor. If the current page is a
    landing/download page without the editor, automatically navigate to /comet.
    """
    try:
        WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.XPATH, "//div[@contenteditable='true']"))
        )
        return
    except Exception:
        pass
    # Browser mode disabled; skip navigation logic
    return


# ==================================================
# FIND COMET EDITOR
# ==================================================
def find_editor(wait):
    _lazy_import_selenium()
    # Perplexity uses contenteditable divs
    return wait.until(
        EC.presence_of_element_located(
            (By.XPATH, "//div[@contenteditable='true']")
        )
    )


def _maybe_human_gate_present(driver) -> bool:
    _lazy_import_selenium()
    """Best-effort detection of common human verification/anti-bot gates."""
    try:
        # Text-based detection
        text_gate = driver.find_elements(By.XPATH, "//*[contains(translate(text(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'verify') and contains(translate(text(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'human')]")
        if text_gate:
            return True

        # Cloudflare interstitial or challenge containers
        cf_gate = driver.find_elements(By.XPATH, "//*[contains(@class,'cf-challenge') or contains(@id,'cf-challenge') or contains(.,'Just a moment')]")
        if cf_gate:
            return True

        # hCaptcha or Turnstile iframes (best effort)
        cap_ifr = driver.find_elements(By.XPATH, "//iframe[contains(@src,'hcaptcha') or contains(@src,'turnstile') or contains(@src,'challenges')]")
        if cap_ifr:
            return True

    except Exception:
        pass
    return False


def wait_through_human_check(driver, max_wait_seconds: int = 300):
    _lazy_import_selenium()
    """Wait until the Comet editor is present, prompting the user to complete any
    human verification manually. Returns when editor is detected or timeout.
    """
    start = time.monotonic()
    notified = False
    while True:
        # Editor present?
        try:
            WebDriverWait(driver, 2).until(
                EC.presence_of_element_located((By.XPATH, "//div[@contenteditable='true']"))
            )
            if not notified:
                print("✅ Editor detected. Proceeding.")
            return
        except Exception:
            pass

        # Human gate present?
        if _maybe_human_gate_present(driver):
            if not notified:
                print("\n🧩 Human verification detected.")
                print("Please complete the 'Verify you're human' check in the browser.")
                print("The script will resume automatically once the editor loads.")
                notified = True
        else:
            if not notified:
                print("⏳ Waiting for the editor or possible interstitial to pass...")
                notified = True

        if time.monotonic() - start > max_wait_seconds:
            raise TimeoutException("Timed out waiting for editor after human verification prompt.")

        time.sleep(1)


# ==================================================
# SITE-SPECIFIC LOGIN HELPERS (GroupBenefitz)
# ==================================================
def _is_groupbenefitz_login_page(driver) -> bool:
    _lazy_import_selenium()
    try:
        # Look for form markers: title/logo text + email/password placeholders
        has_brand = driver.find_elements(By.XPATH,
            "//*[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'groupbenefitz')]"
        )
        email_inp = driver.find_elements(By.XPATH,
            "//input[@type='email' or contains(@placeholder,'Email') or contains(@aria-label,'Email')]"
        )
        pass_inp = driver.find_elements(By.XPATH,
            "//input[@type='password' or contains(@placeholder,'Password') or contains(@aria-label,'Password')]"
        )
        submit_btn = driver.find_elements(By.XPATH,
            "//button[normalize-space()='Submit' or contains(@type,'submit')]"
        )
        return bool(has_brand and email_inp and pass_inp and submit_btn)
    except Exception:
        return False


def _login_groupbenefitz(driver, email: str, password: str, wait_seconds: int = 20) -> bool:
    _lazy_import_selenium()
    try:
        wait = WebDriverWait(driver, wait_seconds)
        email_el = wait.until(EC.presence_of_element_located((
            By.XPATH,
            "//input[@type='email' or contains(@placeholder,'Email') or contains(@aria-label,'Email')]"
        )))
        pass_el = wait.until(EC.presence_of_element_located((
            By.XPATH,
            "//input[@type='password' or contains(@placeholder,'Password') or contains(@aria-label,'Password')]"
        )))
        # Prefer a Submit button but fallback to any submit
        try:
            submit_el = driver.find_element(By.XPATH, "//button[normalize-space()='Submit']")
        except Exception:
            submit_el = driver.find_element(By.XPATH, "//button[@type='submit' or @role='button']")

        email_el.clear(); email_el.send_keys(email)
        pass_el.clear(); pass_el.send_keys(password)
        submit_el.click()

        # Success heuristic: login form disappears or URL changes
        try:
            WebDriverWait(driver, wait_seconds).until_not(
                EC.presence_of_element_located((By.XPATH, "//button[normalize-space()='Submit']"))
            )
        except Exception:
            pass

        # If the submit button is no longer present or we see a dashboard marker, consider success
        still_login = driver.find_elements(By.XPATH, "//button[normalize-space()='Submit']")
        return len(still_login) == 0
    except Exception:
        return False


def try_known_logins(driver, creds: dict) -> bool:
    """Attempt to login on known sites using provided credentials.
    creds: { 'groupbenefitz': { 'email': str, 'password': str } }
    Returns True if a login attempt was made (success not strictly guaranteed).
    """
    url = (driver.current_url or '').lower()
    page_txt = ''
    try:
        page_txt = driver.find_element(By.TAG_NAME, 'body').text.lower()
    except Exception:
        pass

    gb_creds = creds.get('groupbenefitz') or {}
    gb_email = gb_creds.get('email')
    gb_pass = gb_creds.get('password')
    if gb_email and gb_pass:
        if 'groupbenefitz' in url or 'groupbenefitz' in page_txt or _is_groupbenefitz_login_page(driver):
            print("🔐 Detected GroupBenefitz login page. Attempting auto-login...")
            ok = _login_groupbenefitz(driver, gb_email, gb_pass)
            print("✅ Login submitted." if ok else "⚠️ Login submission attempted; verify in browser.")
            return True
    return False


# ==================================================
# RUN SINGLE WORKFLOW
# ==================================================
def run_workflow(driver, workflow, secrets: dict | None = None):
    _lazy_import_selenium()
    workflow_id = workflow.get("workflow_id", "UNKNOWN")
    print(f"\n▶ Executing workflow_id: {workflow_id}")

    wait = WebDriverWait(driver, 40)
    editor = find_editor(wait)

    editor.click()
    editor.send_keys(Keys.CONTROL + "a")
    editor.send_keys(Keys.DELETE)

    payload = dict(workflow)
    if secrets:
        # Attach secrets under a dedicated key for the agent to consume
        payload.setdefault("secrets", {}).update(secrets)
    workflow_text = json.dumps(payload, indent=2)

    editor.send_keys(workflow_text)
    editor.send_keys("\n\n")
    editor.send_keys(PROMPT)

    # ENTER sends the prompt in Perplexity
    editor.send_keys(Keys.ENTER)

    response = wait.until(
        EC.presence_of_element_located((
            By.XPATH,
            "//div[contains(@class,'answer') or contains(@class,'response') or contains(@class,'message')]"
        ))
    )

    time.sleep(5)
    result_text = response.text.strip()

    print(f"✔ Completed workflow_id: {workflow_id}")

    status = categorize_result(result_text)
    print(f"🏁 {workflow_id}: {status.upper()}")

    return {
        "workflow_id": workflow_id,
        "status": status,
        "result": result_text,
    }


def categorize_result(text: str) -> str:
    """Heuristic success/failed classification based on response text."""
    t = (text or "").lower()
    success_markers = [
        "success", "successfully", "executed successfully", "completed successfully",
        "workflow executed", "all steps completed"
    ]
    failure_markers = [
        "fail", "failed", "error", "unable", "could not", "did not complete", "exception"
    ]
    if any(m in t for m in success_markers) and not any(m in t for m in failure_markers):
        return "success"
    if any(m in t for m in failure_markers):
        return "failed"
    # Default to failed if ambiguous
    return "failed"


# ==================================================
# MAIN (FAIL-FAST + HUMAN-IN-LOOP)
# ==================================================
def main():
    print("📂 Current directory:", BASE_DIR)

    # Optional override for COMET URL via CLI
    chrome_user_data_dir = None
    chrome_profile_dir = None
    human_timeout = 300
    headless = False
    comet_app_mode = False
    comet_app_path = None
    comet_app_run = False
    prelogin_url = None
    creds = {
        'groupbenefitz': {
            'email': os.environ.get('GB_EMAIL') or os.environ.get('GROUPBENEFITZ_EMAIL'),
            'password': os.environ.get('GB_PASSWORD') or os.environ.get('GROUPBENEFITZ_PASSWORD'),
        }
    }
    for i, arg in enumerate(sys.argv[1:]):
        # --comet-url removed; desktop app is default
        if arg == "--comet-app":
            comet_app_mode = True
            # Keep backward compat: if --comet-app is provided alone, we will just open the app and exit.
        elif arg in ("--comet-app-run", "--comet-app-automation"):
            comet_app_mode = True
            comet_app_run = True
        elif arg.startswith("--comet-app-path="):
            comet_app_mode = True
            comet_app_path = arg.split("=", 1)[1].strip().strip('"')
        elif arg in ("--comet-app-path",):
            comet_app_mode = True
            if i + 2 <= len(sys.argv[1:]):
                comet_app_path = sys.argv[1:][i + 1]
        elif arg in ("--chrome-user-data-dir", "--cudd"):
            if i + 2 <= len(sys.argv[1:]):
                chrome_user_data_dir = sys.argv[1:][i + 1]
        elif arg.startswith("--chrome-user-data-dir="):
            chrome_user_data_dir = arg.split("=", 1)[1]
        elif arg in ("--chrome-profile", "--cp"):
            if i + 2 <= len(sys.argv[1:]):
                chrome_profile_dir = sys.argv[1:][i + 1]
        elif arg.startswith("--chrome-profile="):
            chrome_profile_dir = arg.split("=", 1)[1]
        elif arg in ("--human-timeout", "--ht"):
            if i + 2 <= len(sys.argv[1:]):
                try:
                    human_timeout = int(sys.argv[1:][i + 1])
                except Exception:
                    pass
        elif arg.startswith("--human-timeout="):
            try:
                human_timeout = int(arg.split("=", 1)[1])
            except Exception:
                pass
        elif arg == "--headless":
            headless = True
        elif arg == "--debug":
            globals()["DEBUG"] = True
        elif arg in ("--prelogin-url", "--login-url"):
            if i + 2 <= len(sys.argv[1:]):
                prelogin_url = sys.argv[1:][i + 1]
        elif arg.startswith("--prelogin-url=") or arg.startswith("--login-url="):
            prelogin_url = arg.split("=", 1)[1]
        elif arg.startswith("--gb-email="):
            creds['groupbenefitz']['email'] = arg.split("=", 1)[1]
        elif arg == "--gb-email":
            if i + 2 <= len(sys.argv[1:]):
                creds['groupbenefitz']['email'] = sys.argv[1:][i + 1]
        elif arg.startswith("--gb-password="):
            creds['groupbenefitz']['password'] = arg.split("=", 1)[1]
        elif arg == "--gb-password":
            if i + 2 <= len(sys.argv[1:]):
                creds['groupbenefitz']['password'] = sys.argv[1:][i + 1]

    # Default behavior: if no explicit mode/URL, run desktop automation
    if not comet_app_mode and not comet_app_run and not COMET_URL and not prelogin_url:
        comet_app_mode = True
        comet_app_run = True
        if not comet_app_path:
            comet_app_path = _find_comet_app_path()

    # Desktop app modes
    if comet_app_mode and not comet_app_run:
        # Open and exit
        path = comet_app_path or _find_comet_app_path()
        if not path:
            print("\n❌ Could not find a local Comet/Perplexity app.")
            print("Try specifying a path explicitly with --comet-app-path \"C:\\Path\\To\\Perplexity.exe\"")
            print("Or install the app from https://www.perplexity.ai/download")
            return
        try:
            print(f"🚀 Opening Comet app: {path}")
            if os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                subprocess.Popen([path])
            return
        except Exception as e:
            print("❌ Failed to open the local app:", str(e))
            return

    if comet_app_run:
        if not HAVE_PYWIN:
            print("\n❌ Desktop automation requires pywinauto. Install: pip install pywinauto pyperclip")
            return
        path = comet_app_path or _find_comet_app_path()
        if not path:
            print("\n❌ Could not find a local Comet/Perplexity app.")
            print("Try specifying a path explicitly with --comet-app-path \"C:\\Path\\To\\Perplexity.exe\"")
            return
        print(f"🚀 Launching/attaching to Comet app: {path}")
        try:
            win = _ensure_app_running_and_get_window(path)
        except Exception as e:
            print("❌ Could not attach to Comet window:", str(e))
            return

        workflows = load_workflows(sys.argv[1:])
        print(f"📑 Loaded {len(workflows)} workflows")

        # Collect secrets payload if any from env/args (reusing earlier parsing)
        secrets_payload = {}
        gb_email = os.environ.get('GB_EMAIL') or os.environ.get('GROUPBENEFITZ_EMAIL') or DEFAULT_GB_EMAIL
        gb_pass = os.environ.get('GB_PASSWORD') or os.environ.get('GROUPBENEFITZ_PASSWORD') or DEFAULT_GB_PASSWORD
        secrets_payload['groupbenefitz'] = {'email': gb_email, 'password': gb_pass}

        results = []
        for wf in workflows:
            try:
                results.append(run_workflow_app(win, wf, secrets=secrets_payload))
                # Small delay between workflows
                time.sleep(2)
            except Exception as e:
                wid = wf.get('workflow_id', 'UNKNOWN')
                print(f"❌ Error running workflow {wid}: {e}")

        final = os.path.join(BASE_DIR, "workflow_results.json")
        with open(final, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)
        # Summary output
        succ = sum(1 for r in results if (r.get("status") or "").lower() == "success")
        fail = sum(1 for r in results if (r.get("status") or "").lower() == "failed")
        print("\n✅ All workflows processed (desktop app mode)")
        print(f"📄 Results saved: {final}")
        print(f"📊 Summary: {succ} success, {fail} failed, {len(results)} total")
        return

    # Browser mode removed; script defaults to desktop automation
    print("\nℹ️ Browser mode is disabled. Use desktop app automation.")
    return


if __name__ == "__main__":
    main()
