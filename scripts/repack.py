#!/usr/bin/env python3
"""
Repack YOUR Nighty.exe, replacing the bundled `webview` package with a headless
stub and adapting the Qt bootstrap for offscreen operation. Nighty's backend
(and its native Web UI) can then start on a machine that
cannot render the desktop GUI (a headless Linux host under Wine) without touching
Nighty's license check or its protected code.

  • It does NOT crack, unlicense, or redistribute Nighty. You supply your own
    licensed Nighty.exe; this only swaps the GUI layer for a no-op stub so the
    program can run headless and serve its own Web UI.
  • The stub captures the JS-API bridge and exposes a loopback-only control
    server (default 127.0.0.1:8765) used during first-run onboarding.

IMPORTANT: run this under the Python version embedded in the source executable.
The installer detects that version and fetches a matching interpreter via uv.

Usage:
    python repack.py [SRC.exe] [OUT.exe]
    python repack.py --python-version SRC.exe
Env:
    NIGHTY_STUB_PORT   control-server port inside the stub (default 8765)
    NIGHTY_STUB_LOG    optional wine path for the stub log (e.g. Z:\\tmp\\stub.log)
"""
import struct, marshal, zlib, sys, os, errno

BIND_MOUNT_ERRNOS = (errno.EBUSY, errno.EXDEV)


def write_output(path, payload):
    tmp_path = path + ".tmp"
    with open(tmp_path, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        os.replace(tmp_path, path)
        return "atomic"
    except OSError as exc:
        if exc.errno not in BIND_MOUNT_ERRNOS:
            raise
    with open(path, "r+b") as fh:
        fh.write(payload)
        fh.truncate(len(payload))
        fh.flush()
        os.fsync(fh.fileno())
    written = os.path.getsize(path)
    if written != len(payload):
        sys.exit("ERROR: in-place write of %s is %d bytes, expected %d — %s kept for recovery."
                 % (path, written, len(payload), tmp_path))
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    return "in-place (target is a bind mount)"


SRC = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("NIGHTY_EXE", "Nighty.exe")
OUT = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("NIGHTY_STUB", "Nighty_stub.exe")

# The stub `webview` module. Port and log path are read from the environment at
# runtime (inside wine), so nothing is hardcoded.
STUB_INIT = r'''
import sys, os, threading, time, traceback, queue, json

def _env_int(name, default, minimum=1, maximum=None):
    try:
        value = int(os.environ.get(name, str(default)))
    except Exception:
        value = default
    if minimum is not None and value < minimum:
        value = minimum
    if maximum is not None and value > maximum:
        value = maximum
    return value

def _env_float(name, default, minimum=0.01):
    try:
        value = float(os.environ.get(name, str(default)))
    except Exception:
        value = default
    return value if value >= minimum else default

_EVENTS_MAX = _env_int("NIGHTY_STUB_EVENTS_MAX", 500, 1)
_EVENTS_MAX_BYTES = _env_int("NIGHTY_STUB_EVENTS_MAX_BYTES", 1024 * 1024, 64)
_EVENT_STR_MAX = _env_int("NIGHTY_STUB_EVENT_STR_MAX", 65536, 32)
_RPC_WAIT = _env_float("NIGHTY_STUB_RPC_WAIT", 25.0)
_REQUEST_TIMEOUT = _env_float("NIGHTY_STUB_REQUEST_TIMEOUT", _RPC_WAIT + 5.0)
_MAX_REQUEST_BYTES = _env_int("NIGHTY_STUB_MAX_REQUEST_BYTES", 4 * 1024 * 1024, 1024)
_LOG_REPEAT = _env_float("NIGHTY_STUB_LOG_REPEAT", 30.0)
_TASKQ_MAX = _env_int("NIGHTY_STUB_QUEUE_MAX", 128, 1)
_TASKQ_ASYNC_LIMIT = max(0, _TASKQ_MAX - max(1, _TASKQ_MAX // 8)) if _TASKQ_MAX > 1 else 0
_CTL_MAX_CONCURRENT = _env_int("NIGHTY_STUB_MAX_CONCURRENT", 16, 1)
_CTL_SLOTS = threading.BoundedSemaphore(_CTL_MAX_CONCURRENT)
_taskq = queue.Queue(maxsize=_TASKQ_MAX)
_taskq_async_lock = threading.Lock()
_PORT = int(os.environ.get("NIGHTY_STUB_PORT", "8765"))
_LOG = os.environ.get("NIGHTY_STUB_LOG", "")
def _log(*a):
    msg = "[STUBWV] " + " ".join(str(x) for x in a)
    try: sys.stdout.write(msg + "\n"); sys.stdout.flush()
    except Exception: pass
    if _LOG:
        try:
            with open(_LOG, "a", encoding="utf-8", errors="replace") as f:
                f.write(msg + "\n")
        except Exception: pass

_log_rl_lock = threading.Lock()
_log_rl_state = {}
def _log_rl(key, *a, **kw):
    interval = kw.get("interval", _LOG_REPEAT)
    now = time.monotonic()
    with _log_rl_lock:
        st = _log_rl_state.get(key)
        if st is None:
            _log_rl_state[key] = [now, 0]
            emit = True; suppressed = 0
        elif now - st[0] >= interval:
            suppressed = st[1]; st[0] = now; st[1] = 0
            emit = True
        else:
            st[1] += 1
            emit = False; suppressed = 0
    if emit:
        if suppressed:
            _log(*a, "(suppressed %d)" % suppressed)
        else:
            _log(*a)

class WebViewException(Exception): pass
class JavascriptException(Exception): pass

token = "stub-token"
windows = []
settings = {'ALLOW_DOWNLOADS': False,'ALLOW_FILE_URLS': True,'OPEN_EXTERNAL_LINKS_IN_BROWSER': True,'OPEN_DEVTOOLS_IN_DEBUG': False,'REMOTE_DEBUGGING_PORT': None}
_JS_API = []
_events = []
_evlock = threading.Lock()
_ev_next_seq = 0
_ev_bytes = 0

def _event_size(ev):
    try:
        return len(json.dumps(ev, default=lambda o: repr(o)).encode("utf-8", "replace"))
    except Exception:
        return len(str(ev).encode("utf-8", "replace"))

def _trim_event(ev):
    changed = False
    for k, v in list(ev.items()):
        if isinstance(v, str) and len(v) > _EVENT_STR_MAX:
            ev[k] = v[:_EVENT_STR_MAX] + "...[truncated]"
            changed = True
    if changed:
        ev["_truncated"] = True
    return ev

def _emit(_t, **kw):
    global _ev_next_seq, _ev_bytes
    with _evlock:
        kw['type'] = _t
        kw = _trim_event(kw)
        # Size with the seq field included, but only advance the counter once
        # the event is actually stored. A rejected (over-budget) event must not
        # consume a seq or make latest_seq point at a phantom entry.
        kw['seq'] = _ev_next_seq
        size = _event_size(kw)
        if size > _EVENTS_MAX_BYTES:
            # A single oversized event must not empty and then exceed the ring.
            budget = max(0, _EVENTS_MAX_BYTES - 256)
            for k, v in list(kw.items()):
                if isinstance(v, str) and len(v) > 128:
                    piece = v[:max(0, budget // 2)]
                    kw[k] = piece + "...[truncated]"
                    kw["_truncated"] = True
                    budget = max(0, budget - len(kw[k]))
            size = _event_size(kw)
        if size > _EVENTS_MAX_BYTES:
            _log_rl("event-drop", "CTL event dropped (exceeds byte budget)")
            return
        _ev_next_seq += 1
        _events.append(kw)
        _ev_bytes += size
        while _events and (len(_events) > _EVENTS_MAX or _ev_bytes > _EVENTS_MAX_BYTES):
            old = _events.pop(0)
            _ev_bytes -= _event_size(old)
            if _ev_bytes < 0:
                _ev_bytes = 0

class _Event:
    def __init__(self, name): self._name=name; self._handlers=[]
    def __iadd__(self, h): self._handlers.append(h); _log("event +=", self._name, getattr(h,'__name__',h)); return self
    def __isub__(self, h):
        try: self._handlers.remove(h)
        except ValueError: pass
        return self
    def __call__(self,*a,**k): return self.fire(*a,**k)
    def set(self,*a,**k): return self.fire(*a,**k)
    def fire(self,*a,**k):
        for h in list(self._handlers):
            try: _log("FIRE", self._name, "->", getattr(h,'__name__',h)); h(*a,**k)
            except Exception: _log("handler error", self._name); traceback.print_exc()

class Events:
    def __init__(self):
        for n in ['shown','loaded','closing','closed','minimized','maximized','restored','resized','moved','before_show','before_load']:
            setattr(self, n, _Event(n))

class Window:
    def __init__(self, uid, title, url=None, html=None, js_api=None, **kw):
        self.uid=uid; self.title=title; self.real_url=url; self.html=html; self._js_api=js_api
        self.events=Events(); self.gui=None; self.shown=True; self.loaded=threading.Event(); self.closed=False
        _log("Window uid=%r title=%r url=%r html?=%s js_api=%s" % (uid,title,url,bool(html), type(js_api).__name__ if js_api else None))
        if js_api is not None:
            _JS_API.append(js_api)
            try:
                meth=[m for m in dir(js_api) if not m.startswith('_')]
                _log("js_api methods (%d): %s" % (len(meth), ", ".join(meth)))
            except Exception: pass
    def evaluate_js(self, script, callback=None,*a,**k):
        try:
            s=str(script); ss=s if len(s)<160 else s[:160]+"...(%d)"%len(s)
            _log_rl("evaluate_js:" + ss[:120], "evaluate_js:", ss.replace(chr(10)," "))
            _emit('evaluate_js', uid=self.uid, script=s)
        except Exception: pass
        if callback:
            try: callback(None)
            except Exception: pass
        return None
    def run_js(self, script,*a,**k): return self.evaluate_js(script)
    def load_url(self, url): _log_rl("load_url:" + str(url)[:160], "load_url:", url); self.real_url=url; _emit('load_url', uid=self.uid, url=url)
    def load_html(self, content, base_uri=''): _log_rl("load_html:%d" % len(content), "load_html len=%d" % len(content)); _emit('load_html', uid=self.uid, html=content)
    def get_current_url(self): return self.real_url
    def get_elements(self, selector): _log_rl("get_elements:" + str(selector)[:120], "get_elements", selector); return []
    def set_title(self, t): self.title=t
    def show(self): self.shown=True; _log("show")
    def hide(self): _log("hide")
    def on_top(self,*a,**k): pass
    def minimize(self): _log("minimize")
    def restore(self): _log("restore")
    def maximize(self): _log("maximize")
    def toggle_fullscreen(self): _log("toggle_fullscreen")
    def resize(self,*a,**k): pass
    def move(self,*a,**k): pass
    def destroy(self): _log("destroy"); self.closed=True
    def expose(self,*funcs):
        for f in funcs: _log("expose", getattr(f,'__name__',f))
    def create_file_dialog(self,*a,**k): _log("create_file_dialog"); return None
    def create_confirmation_dialog(self,*a,**k): return True
    def native(self): return None

_ctl_started = [False]
def _start_ctl():
    if _ctl_started[0]: return
    _ctl_started[0] = True
    try:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        try:
            from http.server import ThreadingHTTPServer as _SRV
        except Exception:
            from socketserver import ThreadingMixIn
            class _SRV(ThreadingMixIn, HTTPServer): daemon_threads = True
    except Exception as e:
        _log("ctl import fail", repr(e)); return
    _BoundedSrv = _SRV
    if isinstance(_SRV, type):
        class _BoundedSrv(_SRV):
            daemon_threads = True
            def process_request(self, request, client_address):
                if not _CTL_SLOTS.acquire(blocking=False):
                    _log_rl("ctl-overload", "CTL overload: rejecting connection")
                    payload = b'{"ok":false,"busy":true,"overloaded":true,"error":"stub overloaded"}'
                    try:
                        request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: " + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n" + payload)
                    except Exception:
                        pass
                    try: self.shutdown_request(request)
                    except Exception: pass
                    return
                try:
                    super().process_request(request, client_address)
                except Exception:
                    try: _CTL_SLOTS.release()
                    except Exception: pass
                    raise
            def process_request_thread(self, request, client_address):
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    try: _CTL_SLOTS.release()
                    except Exception: pass
            def handle_error(self, request, client_address):
                et = sys.exc_info()[0]
                _log_rl("ctl-client-error", "CTL connection error:", getattr(et, "__name__", repr(et)))
    class H(BaseHTTPRequestHandler):
        timeout = _REQUEST_TIMEOUT
        def log_message(self,*a): pass
        def _send(self, obj, code=200):
            b=json.dumps(obj, default=lambda o: repr(o)).encode("utf-8","replace")
            try:
                self.send_response(code); self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
            except Exception as e:
                self.close_connection = True
                _log_rl("ctl-disconnect", "CTL client disconnected:", type(e).__name__)
        def do_GET(self):
            if self.path.startswith("/api/methods"):
                apis=[{"index":i,"type":type(o).__name__,"methods":[m for m in dir(o) if not m.startswith("_")]} for i,o in enumerate(_JS_API)]
                return self._send({"apis":apis,"windows":[{"uid":w.uid,"title":w.title,"url":w.real_url} for w in windows]})
            if self.path.startswith("/bridge/events"):
                from urllib.parse import urlparse, parse_qs
                q=parse_qs(urlparse(self.path).query)
                try: since=int(q.get("since",["0"])[0])
                except Exception: since=0
                if since < 0: since = 0
                with _evlock:
                    oldest = _events[0]["seq"] if _events else _ev_next_seq
                    latest = _ev_next_seq - 1
                    total = _ev_next_seq
                    evs = [e for e in _events if e.get("seq", 0) >= since]
                wsnap = [{"uid":w.uid,"title":w.title,"url":w.real_url} for w in list(windows)]
                cur = windows[-1].real_url if windows else None
                master = None
                for w in list(windows):
                    if getattr(w, "uid", None) == "master":
                        master = w.real_url
                        break
                if not master:
                    master = cur
                return self._send({"events":evs,"total":total,"current_url":cur,
                                   "master_url":master,"oldest_seq":oldest,"latest_seq":latest,
                                   "truncated":bool(since < oldest),"windows":wsnap})
            return self._send({"hint":"POST /api/call {api,method,args}"},200)
        def do_POST(self):
            try:
                ln=int(self.headers.get("Content-Length",0) or 0)
                if ln < 0:
                    return self._send({"ok":False,"error":"bad content length"},400)
                if ln > _MAX_REQUEST_BYTES:
                    self.close_connection = True
                    return self._send({"ok":False,"error":"request body too large"},413)
                body=self.rfile.read(ln) if ln else b"{}"
                req=json.loads(body or b"{}")
            except Exception as e: return self._send({"ok":False,"error":"bad json %r"%(e,)},400)
            if not isinstance(req, dict):
                return self._send({"ok":False,"error":"bad json object"},400)
            idx=req.get("api",0); method=req.get("method"); args=req.get("args",[]) or []; kwargs=req.get("kwargs",{}) or {}
            if not isinstance(method, str) or not method or method.startswith("_"):
                return self._send({"ok":False,"error":"invalid method"},400)
            try:
                obj=_JS_API[idx]; fn=getattr(obj, method)
                if not callable(fn):
                    return self._send({"ok":False,"error":"not callable"},400)
            except Exception:
                return self._send({"ok":False,"error":"method lookup failed"},400)
            if req.get("async"):
                # Non-blocking HTTP must not mean a different asyncio owner thread.
                # Reserve queue room for synchronous RPC so an async flood cannot
                # starve interactive calls; never report started unless queued.
                try:
                    with _taskq_async_lock:
                        if _taskq.qsize() >= _TASKQ_ASYNC_LIMIT:
                            raise queue.Full
                        _taskq.put_nowait((fn, args, kwargs, {}, threading.Event()))
                except queue.Full:
                    _log_rl("ctl-overload-async", "CTL busy: async queue full for", method)
                    return self._send({"ok":False,"busy":True,"overloaded":True,"error":"stub queue busy"},503)
                return self._send({"ok":True,"started":True,"method":method})
            # dispatch onto the start() thread (single consistent event-loop, like real pywebview)
            _log("CTL call api[%d].%s (dispatch to main)" % (idx, method))
            box={}; done=threading.Event()
            try:
                _taskq.put_nowait((fn, args, kwargs, box, done))
            except queue.Full:
                _log_rl("ctl-overload-sync", "CTL busy: sync queue full for", method)
                return self._send({"ok":False,"busy":True,"overloaded":True,"error":"stub queue busy"},503)
            try:
                wait_s = float(req.get("timeout", _RPC_WAIT))
            except Exception:
                wait_s = _RPC_WAIT
            wait_s = max(0.1, min(wait_s, _RPC_WAIT))
            if done.wait(wait_s):
                if 'exc' in box:
                    _log("CTL rpc error:", repr(box['exc']), box.get('tb',''))
                    return self._send({"ok":False,"error":type(box['exc']).__name__},500)
                return self._send({"ok":True,"method":method,"result":box['result']})
            else:
                return self._send({"ok":True,"running":True,"method":method,"note":"still running on main thread"})
    def _run():
        try:
            srv=_BoundedSrv(("127.0.0.1",_PORT), H); _log("CTL server up (threaded) on 127.0.0.1:%d" % _PORT); srv.serve_forever()
        except Exception as e: _log("CTL server failed", repr(e))
    threading.Thread(target=_run, daemon=True, name="stub-ctl").start()

def create_window(title='', url=None, html=None, js_api=None, **kwargs):
    _log("create_window title=%r url=%r kwargs=%s" % (title,url,list(kwargs.keys())))
    uid='master' if not windows else 'win%d'%(len(windows)+1)
    w=Window(uid,title,url=url,html=html,js_api=js_api,**kwargs); windows.append(w)
    apii = (_JS_API.index(js_api) if js_api in _JS_API else -1)
    _emit('create_window', uid=uid, title=title, url=url, api=apii)
    if js_api is not None: _start_ctl()
    return w

def active_window(): return windows[0] if windows else None

def start(func=None, args=None, gui=None, debug=False, http_server=False, http_port=None, **kwargs):
    _log("start() gui=%r http_server=%r http_port=%r debug=%r func=%r extra=%s" % (gui,http_server,http_port,debug,getattr(func,'__name__',func),list(kwargs.keys())))
    def _ready():
        time.sleep(2)
        for w in list(windows):
            try: w.events.before_show.fire()
            except Exception: pass
            try: w.events.shown.fire()
            except Exception: pass
            try: w.events.loaded.fire()
            except Exception: pass
            try: w.loaded.set()
            except Exception: pass
        _log("fired shown+loaded for %d window(s)" % len(windows))
    threading.Thread(target=_ready, daemon=True, name="stub-ready").start()
    funcs = func if isinstance(func,(list,tuple)) else ([func] if func else [])
    for fn in funcs:
        if fn is None: continue
        def _rf(fn=fn):
            try: _log("calling start-func", getattr(fn,'__name__',fn)); fn(); _log("start-func returned")
            except Exception: _log("start-func raised"); traceback.print_exc()
        threading.Thread(target=_rf, daemon=True, name="stub-startfunc").start()
    _log("start() main dispatch loop ready (api calls run on this thread)")
    while True:
        try:
            fn, a, k, box, done = _taskq.get(timeout=2)
        except Exception:
            continue
        try:
            box['result'] = fn(*a, **k)
        except Exception as e:
            box['exc'] = e; box['tb'] = traceback.format_exc()
        try: done.set()
        except Exception: pass

def screens(): return []
'''

STUB_WINDOW = "from webview import Window, WebViewException, Events\n"
STUB_ERRORS = "class WebViewException(Exception):\n    pass\nclass JavascriptException(Exception):\n    pass\n"
STUB_GUILIB = "def initialize(*a, **k):\n    return None\nrenderer=None\n"

REPLACE_SRC = {
    'webview': STUB_INIT,
    'webview.window': STUB_WINDOW,
    'webview.errors': STUB_ERRORS,
    'webview.guilib': STUB_GUILIB,
}

def compile_blob(name, src):
    code = compile(src, '<stub:%s>' % name, 'exec')
    return zlib.compress(marshal.dumps(code), 9)

# Wine can report a cursor position outside Xvfb's single virtual monitor.
QT_SCREEN_HOOK = r'''
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QApplication
_nighty_qt_init = QApplication.__init__
def _nighty_headless_qt_init(self, argv, **kwargs):
    _nighty_qt_init(self, list(argv) + ['-platform', 'offscreen'], **kwargs)
QApplication.__init__ = _nighty_headless_qt_init
_nighty_screen_at = QGuiApplication.screenAt
_nighty_primary_screen = QGuiApplication.primaryScreen
_nighty_qt_app = None
def _nighty_headless_primary_screen():
    global _nighty_qt_app
    if QGuiApplication.instance() is None:
        _nighty_qt_app = QApplication([])
    return _nighty_primary_screen()
def _nighty_headless_screen_at(point):
    primary = _nighty_headless_primary_screen()
    return _nighty_screen_at(point) or primary
QGuiApplication.primaryScreen = staticmethod(_nighty_headless_primary_screen)
QGuiApplication.screenAt = staticmethod(_nighty_headless_screen_at)
'''

def main():
    if len(sys.argv) == 3 and sys.argv[1] == '--python-version':
        data = open(sys.argv[2], 'rb').read()
        ci = data.rfind(b'MEI\014\013\012\013\016')
        if ci < 0 or ci + 88 > len(data):
            sys.exit('ERROR: PyInstaller CArchive cookie not found or truncated.')
        version = struct.unpack_from('!I', data, ci + 20)[0]
        major, minor = divmod(version, 100 if version >= 100 else 10)
        if major != 3 or minor < 8:
            sys.exit('ERROR: unsupported embedded Python version: %s' % version)
        print('%d.%d' % (major, minor))
        return
    if not os.path.isfile(SRC):
        sys.exit("ERROR: source binary not found: %s (drop your Nighty.exe there)" % SRC)
    if os.path.abspath(OUT) == os.path.abspath(SRC):
        sys.exit("ERROR: output path must differ from the source path (%s) — refusing to overwrite your licensed binary." % SRC)
    data = open(SRC, "rb").read()
    total = len(data)
    cmagic = b'MEI\014\013\012\013\016'
    ci = data.rfind(cmagic)
    if ci < 0:
        sys.exit("ERROR: PyInstaller CArchive cookie not found — is this a Nighty one-file exe?")
    mg, lenpkg, tocpos, toclen, pyvers = struct.unpack("!8sIIII", data[ci:ci+24])
    pylib_field = data[ci+24:ci+24+64]
    ps = (ci + 88) - lenpkg
    toc = data[ps+tocpos:ps+tocpos+toclen]
    ENTRY = struct.Struct("!IIIIBc")
    entries = []
    off = 0
    while off < len(toc):
        elen, epos, dlen, ulen, cflag, tc = ENTRY.unpack_from(toc, off)
        if elen < ENTRY.size or off + elen > len(toc):
            sys.exit("ERROR: corrupt CArchive TOC entry at offset %d (elen=%d) — is this a Nighty one-file exe?" % (off, elen))
        name = toc[off+ENTRY.size:off+elen].rstrip(b'\0').decode('utf-8','replace')
        entries.append([name, tc, cflag, epos, dlen, ulen])
        off += elen
    pyz = next((e for e in entries if e[1] == b'z'), None)
    if pyz is None:
        sys.exit("ERROR: no PYZ entry found in the CArchive — is this a Nighty one-file exe?")
    expected = divmod(pyvers, 100 if pyvers >= 100 else 10)
    if sys.version_info[:2] != expected:
        sys.exit('ERROR: repack requires Python %d.%d to match the executable; got %d.%d.'
                 % (expected + sys.version_info[:2]))
    praw = data[ps+pyz[3]:ps+pyz[3]+pyz[4]]
    assert praw[:4] == b'PYZ\0'
    pymagic = praw[4:8]
    ztocpos = struct.unpack("!i", praw[8:12])[0]
    ztoc = marshal.loads(praw[ztocpos:])

    DATA_START = 12
    newdata = bytearray()
    newztoc = []
    replaced = []
    for name, meta in ztoc:
        tcz, o, l = meta
        if name in REPLACE_SRC:
            blob = compile_blob(name, REPLACE_SRC[name])
            replaced.append((name, l, len(blob)))
        else:
            blob = praw[o:o+l]
        noff = DATA_START + len(newdata)
        newdata += blob
        newztoc.append((name, (tcz, noff, len(blob))))
    ztocpos2 = DATA_START + len(newdata)
    newpyz = b'PYZ\0' + pymagic + struct.pack("!i", ztocpos2) + bytes(newdata) + marshal.dumps(newztoc)
    print("replaced PYZ entries:", replaced)
    print("PYZ size old=%d new=%d" % (len(praw), len(newpyz)))

    newpkg = bytearray()
    newentries = []
    for name, tc, cflag, epos, dlen, ulen in entries:
        if tc == b'z':
            blob = newpyz; dlen2 = len(newpyz); ulen2 = len(newpyz); cflag2 = 0
        elif tc == b's' and name == 'pyi_rth_pyqt6':
            original = data[ps+epos:ps+epos+dlen]
            original = zlib.decompress(original) if cflag else original
            wrapper = 'import marshal\nexec(marshal.loads(%r))\n%s' % (original, QT_SCREEN_HOOK)
            raw = marshal.dumps(compile(wrapper, '<headless-qt-screen>', 'exec'))
            blob = zlib.compress(raw, 9) if cflag else raw
            dlen2 = len(blob); ulen2 = len(raw); cflag2 = cflag
        else:
            blob = data[ps+epos:ps+epos+dlen]; dlen2 = dlen; ulen2 = ulen; cflag2 = cflag
        npos = len(newpkg)
        newpkg += blob
        newentries.append((npos, dlen2, ulen2, cflag2, tc, name))
    new_tocpos = len(newpkg)
    tocbuf = bytearray()
    for npos, dlen2, ulen2, cflag2, tc, name in newentries:
        nb = name.encode('utf-8')
        base = ENTRY.size + len(nb) + 1
        elen = ((base + 15) // 16) * 16
        namefield = nb + b'\0' * (elen - ENTRY.size - len(nb))
        tocbuf += ENTRY.pack(elen, npos, dlen2, ulen2, cflag2, tc) + namefield
    toclen2 = len(tocbuf)
    lenpkg2 = new_tocpos + toclen2 + 88
    cookie = struct.pack("!8sIIII", cmagic, lenpkg2, new_tocpos, toclen2, pyvers) + pylib_field
    assert len(cookie) == 88
    newpkg += tocbuf + cookie
    out = data[:ps] + bytes(newpkg)
    missing = sorted(set(REPLACE_SRC) - {n for n, _, _ in replaced})
    if missing:
        sys.exit("ERROR: no PYZ entry matched %s — refusing to write a stub that still needs a GUI." % missing)
    how = write_output(OUT, out)
    print("wrote %s : %d bytes (orig %d, %s)" % (OUT, len(out), total, how))

if __name__ == "__main__":
    main()
