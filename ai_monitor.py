"""
AI 資源監看 v2 — 後台
PDH 讀取每程序 VRAM / 使用率；偵測 llama.cpp / Ollama / LM Studio / ComfyUI 等引擎；保留 15 分鐘歷史
"""
import argparse
import collections
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.parse
import winreg
from ctypes import POINTER, Structure, Union, byref, c_double, c_long, c_longlong, c_void_p, c_wchar_p, create_string_buffer, cast, c_ulong, c_size_t
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import psutil

HERE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))  # PyInstaller 解包目錄
NO_WINDOW = 0x08000000
APP_DATA = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "AI-Resource-Monitor")
AUDIT_FILE = os.path.join(APP_DATA, "audit.jsonl")

pdh = ctypes.WinDLL("pdh")
PDH_FMT_DOUBLE = 0x200
PDH_FMT_NOCAP100 = 0x8000
PDH_MORE_DATA = 0x800007D2

class _VAL(Union):
    _fields_ = [("longValue", c_long), ("doubleValue", c_double), ("largeValue", c_longlong),
                ("AnsiStringValue", c_wchar_p), ("WideStringValue", c_wchar_p)]

class _FMT(Structure):
    _fields_ = [("CStatus", c_ulong), ("u", _VAL)]

class _ITEM(Structure):
    _fields_ = [("szName", c_wchar_p), ("FmtValue", _FMT)]

pdh.PdhOpenQueryW.argtypes = [c_wchar_p, c_size_t, POINTER(c_void_p)]
pdh.PdhAddEnglishCounterW.argtypes = [c_void_p, c_wchar_p, c_size_t, POINTER(c_void_p)]
pdh.PdhCollectQueryData.argtypes = [c_void_p]
pdh.PdhGetFormattedCounterArrayW.argtypes = [c_void_p, c_ulong, POINTER(c_ulong), POINTER(c_ulong), c_void_p]
for _f in (pdh.PdhOpenQueryW, pdh.PdhAddEnglishCounterW, pdh.PdhCollectQueryData, pdh.PdhGetFormattedCounterArrayW):
    _f.restype = c_ulong

class Pdh:
    def __init__(self, paths):
        self.q = c_void_p()
        pdh.PdhOpenQueryW(None, 0, byref(self.q))
        self.h = {}
        for k, path in paths.items():
            h = c_void_p()
            if pdh.PdhAddEnglishCounterW(self.q, path, 0, byref(h)) == 0:
                self.h[k] = h
        pdh.PdhCollectQueryData(self.q)

    def collect(self):
        pdh.PdhCollectQueryData(self.q)

    def read(self, key):
        h = self.h.get(key)
        if not h:
            return {}
        fmt = PDH_FMT_DOUBLE | PDH_FMT_NOCAP100
        pdh.PdhCollectQueryData(self.q)
        size, cnt = c_ulong(0), c_ulong(0)
        # 第一次傳 NULL 取得所需大小；之後用同一個 size 配置緩衝再讀。
        # 不可在兩次呼叫之間重新 collect，亦不可再用 NULL 緩衝重問（會永遠回 MORE_DATA）。
        for _ in range(4):
            res = pdh.PdhGetFormattedCounterArrayW(h, fmt, byref(size), byref(cnt), None)
            if res != PDH_MORE_DATA:
                return {}
            buf = create_string_buffer(size.value + 4096)
            size = c_ulong(len(buf))
            res = pdh.PdhGetFormattedCounterArrayW(h, fmt, byref(size), byref(cnt), buf)
            if res == PDH_MORE_DATA:
                continue
            if res != 0:
                return {}
            arr = cast(buf, POINTER(_ITEM))
            out = {}
            for i in range(cnt.value):
                it = arr[i]
                if it.FmtValue.CStatus in (0, 1):
                    out[it.szName] = it.FmtValue.u.doubleValue
            return out
        return {}

RE_ENG = re.compile(r"pid_(\d+)_luid_0x([0-9a-f]+)_0x([0-9a-f]+)_phys_\d+_eng_\d+_engtype_(.+)$", re.I)
RE_PROC = re.compile(r"pid_(\d+)_luid_0x([0-9a-f]+)_0x([0-9a-f]+)_phys_\d+$", re.I)
RE_ADAPT = re.compile(r"luid_0x([0-9a-f]+)_0x([0-9a-f]+)_phys_\d+$", re.I)

def luid_of(hi, lo):
    return (int(hi, 16) << 32) | int(lo, 16)

def list_adapters():
    res = []
    base = r"SOFTWARE\Microsoft\DirectX"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as k:
            for i in range(winreg.QueryInfoKey(k)[0]):
                try:
                    with winreg.OpenKey(k, winreg.EnumKey(k, i)) as s:
                        desc = winreg.QueryValueEx(s, "Description")[0]
                        luid = winreg.QueryValueEx(s, "AdapterLuid")[0]
                        ded = winreg.QueryValueEx(s, "DedicatedVideoMemory")[0]
                        shr = winreg.QueryValueEx(s, "SharedSystemMemory")[0]
                except OSError:
                    continue
                if ded and "Basic Render" not in desc:
                    name = desc.replace("(TM)", "").replace("(R)", "").replace(" Graphics", "").strip()
                    res.append({"luid": int(luid), "name": name, "vram_total": int(ded), "shared_total": int(shr),
                                "vendor": "nvidia" if "NVIDIA" in desc.upper() else "amd" if ("AMD" in desc.upper() or "RADEON" in desc.upper()) else "intel" if "INTEL" in desc.upper() else "other"})
    except OSError:
        pass
    res.sort(key=lambda a: (a["vendor"] != "nvidia", a["luid"]))
    for i, a in enumerate(res):
        a["id"] = i
    return res

NCPU = psutil.cpu_count() or 1
MIN_VRAM = 32 * 2 ** 20     # 32 MB：低於此值視為沒有佔用（程序開啟 D3D 裝置的基線約 4.5 MB）
HIST_LEN = 900              # 歷史樣本數（1 Hz → 15 分鐘）
QUANT_RE = re.compile(r"(?<![A-Za-z0-9])(I?Q\d(?:_[A-Z0-9]+)*|BF16|F16|F32|MXFP4|NVFP4|FP8)(?![A-Za-z0-9])", re.I)
HOST_RE = re.compile(r"^(python|pythonw|node|uv|java|bun|deno)[\d.]*(\.exe)?$")
MODEL_FILE_RE = re.compile(r"\.(gguf|safetensors|onnx|ckpt)\b", re.I)

# 受保護程序（小寫名稱）：系統關鍵進程，一律拒絕終止；另加 PID 0/4 與監看程式自身
PROTECTED_NAMES = {"system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
                   "services.exe", "lsass.exe", "msmpeng.exe", "explorer.exe"}

# (kind, 顯示名稱, 程序名稱正則, 命令列正則(只對 python/node 等宿主程序檢查))
ENGINES = [
    ("llama", "llama.cpp", r"^llama(-server|-cli|-router)?\.exe$|^llama-server", None),
    ("ollama", "Ollama", r"^ollama", None),
    ("lmstudio", "LM Studio", r"^(lm studio|lms|llmster)(\.exe)?$|^lm-studio", r"lm-studio|lmstudio"),
    ("koboldcpp", "KoboldCpp", r"koboldcpp", r"koboldcpp"),
    ("amdchat", "AMD AI Chat", r"amd.?(ai.?)?chat", r"amd.?(ai.?)?chat"),
    ("comfyui", "ComfyUI", r"comfyui", r"comfyui"),
    ("sdwebui", "SD WebUI", None, r"stable-diffusion-webui|sd-webui|webui\.py"),
    ("vllm", "vLLM", None, r"\bvllm\b"),
    ("tgwui", "text-generation-webui", None, r"text-generation-webui"),
]
ENGINES_C = [(k, n, re.compile(a, re.I) if a else None, re.compile(b, re.I) if b else None) for k, n, a, b in ENGINES]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_get(url, t=1.0, text=False):
    try:
        with _OPENER.open(url, timeout=t) as r:
            raw = r.read().decode("utf-8", "replace")
        return raw if text else json.loads(raw)
    except Exception:
        return None


def protected_reason(pid, name=None):
    """受保護程序檢查：回傳拒绝原因字串；可以終止則回傳 None。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return "無效的 PID"
    if pid in (0, 4):
        return f"系統核心程序（PID {pid}）不可終止"
    if pid == os.getpid():
        return "不可終止監看程式自身"
    if name is None:
        try:
            name = psutil.Process(pid).name()
        except Exception:
            return None
    if (name or "").lower() in PROTECTED_NAMES:
        return f"受保護的系統程序（{name}）不可終止"
    return None


_VER_CACHE = {}


def file_version_info(path):
    """從 exe 讀公司/描述（pywin32，可選依賴；失敗回空 dict）。"""
    if not path:
        return {}
    if path in _VER_CACHE:
        return _VER_CACHE[path]
    out = {}
    try:
        import win32api
        tr = win32api.GetFileVersionInfo(path, r"\VarFileInfo\Translation")
        if tr:
            blk = "\\StringFileInfo\\%04x%04x\\" % (tr[0][0], tr[0][1])
            for src, dst in (("CompanyName", "company"), ("FileDescription", "description")):
                try:
                    v = win32api.GetFileVersionInfo(path, blk + src)
                    if v:
                        out[dst] = v
                except Exception:
                    pass
    except Exception:
        pass
    _VER_CACHE[path] = out
    if len(_VER_CACHE) > 500:   # 防止快無限制增長
        _VER_CACHE.pop(next(iter(_VER_CACHE)))
    return out


def parse_cmd_model(cmd):
    """從 llama.cpp 命令列取出 (alias, model 參考)。"""
    alias = ref = None
    for i, a in enumerate(cmd):
        nxt = cmd[i + 1] if i + 1 < len(cmd) else None
        if a in ("--alias", "-a") and nxt:
            alias = nxt
        elif a in ("-hf", "--hf-repo", "-hfr") and nxt:
            ref = nxt
        elif a in ("-m", "--model") and nxt:
            ref = nxt
    return alias, ref


def find_quant(*texts):
    for t in texts:
        if t:
            m = QUANT_RE.findall(os.path.basename(str(t)).replace(".gguf", ""))
            if m:
                return m[-1].upper()
    return None


class Collector:
    def __init__(self):
        self.adapters = list_adapters()
        self.by_luid = {a["luid"]: a for a in self.adapters}
        self.pdh = Pdh({
            "eng": r"\GPU Engine(*)\Utilization Percentage",
            "pmem": r"\GPU Process Memory(*)\Dedicated Usage",
            "pshr": r"\GPU Process Memory(*)\Shared Usage",
            "amem": r"\GPU Adapter Memory(*)\Dedicated Usage",
            "ashr": r"\GPU Adapter Memory(*)\Shared Usage",
        })
        self.lock = threading.Lock()
        self.snapshot = {"ts": 0, "gpus": [], "engines": [], "idle": [], "others": [], "system": {}, "events": []}
        self.procs = {}          # pid -> psutil.Process（AI 程序，保持物件以取得 CPU%）
        self.other_procs = {}
        self.cls = {}            # pid -> (create_time, (kind, name) | None)
        self.cmds = {}           # pid -> cmdline
        self.ports = {}
        self.probe = {}
        self.files = {}
        self.kind_models = {}
        self.smi = {}
        self.ai_pids = {}        # pid -> (kind, engine name)
        self._gpu_pids = set()
        self.boot = psutil.boot_time()
        self.hist = collections.deque(maxlen=HIST_LEN)
        self.labels = {}
        self.peak = {}
        self.events = collections.deque(maxlen=40)
        self.prev_state = {}
        self.sample_no = 0
        self.control_queue = collections.deque(maxlen=20)   # 控制動作佇列
        self.audit = collections.deque(maxlen=50)            # 操作審計日誌
        self.proc_table = {"ts": 0, "rows": [], "totals": {}, "error": None}  # 程序表（UI「程序」section）
        self._pobjs = {}          # pid -> (Process, name, create_time)：程序表增量掃描用
        self._exe_cache = {}      # pid -> exe 路徑（或 None）
        psutil.cpu_percent(None)
        for fn in (self._smi_loop, self._scan_loop, self._probe_loop, self._loop, self._proc_table_loop):
            threading.Thread(target=fn, daemon=True).start()

    # ── nvidia-smi：溫度 / 功耗 / 時脈 / 風扇 ──
    def _smi_loop(self):
        q = "name,temperature.gpu,power.draw,power.limit,clocks.gr,clocks.max.gr,clocks.mem,fan.speed,utilization.gpu"
        f = lambda s: None if s in ("", "[N/A]", "N/A") else float(s)
        while True:
            try:
                out = subprocess.run(["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits"],
                                     capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW).stdout
                rows = []
                for line in out.strip().splitlines():
                    p = [x.strip() for x in line.split(",")]
                    rows.append({"name": p[0], "temp": f(p[1]), "power": f(p[2]), "power_limit": f(p[3]), "clock": f(p[4]),
                                 "clock_max": f(p[5]), "clock_mem": f(p[6]), "fan": f(p[7]), "util": f(p[8])})
                self.smi = {"rows": rows}
            except Exception:
                self.smi = {}
            time.sleep(2)

    # ── 找出 AI 程序（獨立執行緒，不拖慢 1 Hz 取樣）──
    def _classify(self, name, cmd_fn):
        n = name.lower()
        for kind, disp, nre, _ in ENGINES_C:
            if nre and nre.search(n):
                return kind, disp
        if HOST_RE.match(n):
            cmd = " ".join(cmd_fn())
            for kind, disp, _, cre in ENGINES_C:
                if cre and cre.search(cmd):
                    return kind, disp
            if MODEL_FILE_RE.search(cmd):
                return "generic", "AI 程式"
        return None

    def _scan_loop(self):
        while True:
            try:
                self._scan_ai()
            except Exception as e:
                self.snapshot["scan_error"] = repr(e)
            time.sleep(3)

    def _scan_ai(self):
        found, seen = {}, set()
        for p in psutil.process_iter(["pid", "name", "create_time"]):
            pid = p.info["pid"]
            seen.add(pid)
            ct = p.info["create_time"]
            c = self.cls.get(pid)
            if c is None or c[0] != ct:
                def cmd_fn(p=p, pid=pid):
                    try:
                        self.cmds[pid] = p.cmdline()
                    except Exception:
                        self.cmds[pid] = []
                    return self.cmds[pid]
                res = self._classify(p.info["name"] or "", cmd_fn)
                if res and pid not in self.cmds:
                    cmd_fn()
                c = self.cls[pid] = (ct, res)
            if c[1]:
                found[pid] = c[1]
                if pid not in self.procs:
                    self.procs[pid] = p
                    try:
                        p.cpu_percent(None)
                    except Exception:
                        pass
        for d in (self.cls, self.cmds, self.procs):
            for k in [k for k in d if k not in seen]:
                d.pop(k, None)
        self.ai_pids = found
        try:
            ports = {}
            for c in psutil.net_connections(kind="tcp"):
                if c.status == "LISTEN" and c.pid in found and c.laddr.ip in ("127.0.0.1", "0.0.0.0", "::", "::1"):
                    ports.setdefault(c.pid, set()).add(c.laddr.port)
            self.ports = {k: sorted(v) for k, v in ports.items()}
        except Exception:
            pass

    # ── 程序表掃描（UI「程序」section 用，2 秒一輪增量掃描）──
    def _proc_table_loop(self):
        while True:
            try:
                self._scan_proc_table()
            except Exception as e:
                t = dict(self.proc_table)
                t["error"] = repr(e)
                self.proc_table = t
            time.sleep(2)

    @staticmethod
    def _mk_pent(p):
        try:
            name = p.name()
        except Exception:
            name = f"pid {p.pid}"
        try:
            ct = p.create_time()
        except Exception:
            ct = 0
        return (p, name, ct)

    def _exe_of(self, pid, p):
        """exe 路徑（每個 pid 只試一次；無權限/已結束 → None）。"""
        c = self._exe_cache
        if pid not in c:
            try:
                c[pid] = p.exe()
            except Exception:
                c[pid] = None
        return c[pid]

    def _scan_proc_table(self):
        rows, seen, objs = [], set(), self._pobjs
        for p in psutil.process_iter():          # 不帶 attrs：先拿 pid，減少开销
            pid = p.pid
            seen.add(pid)
            ent = objs.get(pid)
            if ent is None:
                ent = self._mk_pent(p)
                objs[pid] = ent
            p, name, ct = ent
            try:
                mi = p.memory_info()
                cpu = p.cpu_percent(None)
                st = p.status()
            except psutil.Error:
                ent = self._mk_pent(p)           # pid 重用 / 物件失效：重建
                objs[pid] = ent
                p, name, ct = ent
                try:
                    mi = p.memory_info()
                    cpu = p.cpu_percent(None)
                    st = p.status()
                except Exception:
                    continue
            prot = protected_reason(pid, name)
            rows.append({"pid": pid, "name": name,
                         "private_bytes": int(mi.private), "ws_bytes": int(mi.rss),
                         "cpu_percent": round(cpu, 1), "status": st,
                         "create_time": ct, "path": self._exe_of(pid, p),
                         "protected": prot is not None, "protect_reason": prot or ""})
        for k in [k for k in objs if k not in seen]:
            objs.pop(k, None)
            self._exe_cache.pop(k, None)
        rows.sort(key=lambda r: -r["private_bytes"])
        self.proc_table = {"ts": time.time(), "rows": rows,
                           "totals": {"count": len(rows),
                                      "private": sum(r["private_bytes"] for r in rows),
                                      "ws": sum(r["ws_bytes"] for r in rows)},
                           "error": None}

    def get_processes(self):
        return self.proc_table

    def process_detail(self, pid):
        """單一程序詳情（UI 展開行用）：路徑、公司/描述、父 PID、控制代碼、記憶體分解。"""
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return {"ok": False, "error": "無效的 PID"}
        try:
            p = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return {"ok": False, "error": "進程已不存在"}
        except psutil.AccessDenied:
            return {"ok": False, "error": "無權限讀取此進程"}
        except Exception as e:
            return {"ok": False, "error": repr(e)}
        d = {"ok": True, "pid": pid}
        try:
            d["name"] = p.name()
        except Exception:
            d["name"] = f"pid {pid}"
        d["protected"] = protected_reason(pid, d.get("name"))
        for attr, key in (("ppid", "ppid"), ("num_handles", "handles"), ("num_threads", "threads")):
            try:
                d[key] = getattr(p, attr)()
            except Exception:
                d[key] = None
        try:
            d["path"] = p.exe()
        except Exception:
            d["path"] = None
        try:
            d["cmdline"] = " ".join(p.cmdline())[:400]
        except Exception:
            d["cmdline"] = None
        try:
            d["username"] = p.username()
        except Exception:
            d["username"] = None
        try:
            m = p.memory_full_info()
            d["memory"] = {"rss": int(m.rss), "private": int(m.private), "vms": int(m.vms),
                           "uss": int(getattr(m, "uss", 0) or 0),
                           "pagefile": int(getattr(m, "pagefile", 0) or 0),
                           "peak_wset": int(getattr(m, "peak_wset", 0) or 0)}
        except Exception:
            d["memory"] = None
        if d.get("path"):
            d.update(file_version_info(d["path"]))
        return d

    # ── 探測各引擎的 HTTP API ──
    def _probe_one(self, pid, kind, ports):
        r = {}
        if kind == "llama":
            for port in ports[:5]:
                base = f"http://127.0.0.1:{port}"
                md = http_get(base + "/v1/models")
                if isinstance(md, dict) and md.get("data"):
                    ms = md["data"]
                    if any(isinstance(m, dict) and "status" in m for m in ms):
                        r = {"port": port, "role": "router", "models_total": len(ms),
                             "loaded": [m.get("id") for m in ms if (m.get("status") or {}).get("value") in ("loaded", "loading")]}
                        break
                pr = http_get(base + "/props")
                if isinstance(pr, dict) and (pr.get("model_path") or pr.get("model_alias") or pr.get("total_slots")):
                    r = {"port": port, "role": "worker", "model_path": pr.get("model_path"), "alias": pr.get("model_alias"),
                         "slots": pr.get("total_slots"),
                         "n_ctx": (pr.get("default_generation_settings") or {}).get("n_ctx")}
                    sl = http_get(base + "/slots")
                    if isinstance(sl, list):
                        r["busy"] = sum(1 for s in sl if s.get("is_processing"))
                    mt = http_get(base + "/metrics", 1.0, True)
                    if mt:
                        for key, name in (("tps", "predicted_tokens_seconds"), ("pps", "prompt_tokens_seconds")):
                            m = re.search(r"llamacpp:%s\s+([0-9.eE+-]+)" % name, mt)
                            if m:
                                r[key] = float(m.group(1))
                    break
        elif kind == "ollama":
            for port in ports:
                d = http_get(f"http://127.0.0.1:{port}/api/ps")
                if isinstance(d, dict) and "models" in d:
                    r = {"port": port, "api_models": [{"name": m.get("name"), "size": m.get("size"), "size_vram": m.get("size_vram")} for m in d["models"]]}
                    break
        elif kind == "lmstudio":
            for port in ports:
                d = http_get(f"http://127.0.0.1:{port}/api/v0/models")
                if isinstance(d, dict) and "data" in d:
                    r = {"port": port, "api_models": [{"name": m.get("id")} for m in d["data"] if m.get("state") == "loaded"]}
                    break
        elif kind == "comfyui":
            for port in ports:
                d = http_get(f"http://127.0.0.1:{port}/queue")
                if isinstance(d, dict):
                    r = {"port": port, "queue_running": len(d.get("queue_running", [])), "queue_pending": len(d.get("queue_pending", []))}
                    break
        if not r and ports:
            r = {"port": ports[0]}
        return pid, r

    def _probe_loop(self):
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(6)
        n = 0
        while True:
            try:
                jobs = [pool.submit(self._probe_one, pid, k, self.ports.get(pid, []))
                        for pid, (k, _) in list(self.ai_pids.items()) if self.ports.get(pid)]
                res = dict(j.result(timeout=15) for j in jobs)
                km = {}
                for pid, r in res.items():
                    if r.get("api_models") is not None:
                        km.setdefault(self.ai_pids.get(pid, ("",))[0], []).extend(x["name"] for x in r["api_models"] if x.get("name"))
                self.kind_models = km
                self.probe = res
                if n % 3 == 0:        # 沒有 API 的引擎：從記憶體映射 / 開啟檔案猜模型檔
                    files = {}
                    for pid, (k, _) in list(self.ai_pids.items()):
                        if k in ("llama", "ollama") or pid not in self.procs:
                            continue
                        if not any(r["vram"] >= MIN_VRAM for r in self._proc_gpu_cache.get(pid, [])):
                            continue
                        try:
                            p, fl = self.procs[pid], set()
                            for mm in p.memory_maps(grouped=True):
                                if MODEL_FILE_RE.search(mm.path):
                                    fl.add(os.path.basename(mm.path))
                            for of in p.open_files():
                                if MODEL_FILE_RE.search(of.path):
                                    fl.add(os.path.basename(of.path))
                            files[pid] = sorted(fl)[:6]
                        except Exception:
                            pass
                    self.files = files
                n += 1
            except Exception:
                pass
            time.sleep(2)

    _proc_gpu_cache = {}

    # ── 1 Hz 取樣 ──
    def _loop(self):
        while True:
            t0 = time.time()
            try:
                self._tick()
                self.snapshot.pop("error", None)
            except Exception as e:
                self.snapshot["error"] = repr(e)
            time.sleep(max(0.05, 1.0 - (time.time() - t0)))

    def _tick(self):
        self.pdh.collect()
        eng = self.pdh.read("eng")
        pmem, pshr = self.pdh.read("pmem"), self.pdh.read("pshr")
        amem, ashr = self.pdh.read("amem"), self.pdh.read("ashr")

        util_pe, util_proc, mem_proc = {}, {}, {}
        for k, v in eng.items():
            m = RE_ENG.match(k)
            if not m:
                continue
            pid, luid, et = int(m.group(1)), luid_of(m.group(2), m.group(3)), m.group(4)
            util_pe.setdefault(luid, {}).setdefault(et, 0.0)
            util_pe[luid][et] += v
            util_proc.setdefault((pid, luid), {}).setdefault(et, 0.0)
            util_proc[(pid, luid)][et] += v
        for idx, src in ((0, pmem), (1, pshr)):
            for k, v in src.items():
                m = RE_PROC.match(k)
                if m:
                    mem_proc.setdefault(int(m.group(1)), {}).setdefault(luid_of(m.group(2), m.group(3)), [0, 0])[idx] += v
        a_ded, a_shr = {}, {}
        for src, dst in ((amem, a_ded), (ashr, a_shr)):
            for k, v in src.items():
                m = RE_ADAPT.match(k)
                if m:
                    dst[luid_of(m.group(1), m.group(2))] = v
        self._gpu_pids = set(mem_proc)

        smi_rows = (self.smi or {}).get("rows", [])
        nv_i, gpus = 0, []
        for a in self.adapters:
            ets = util_pe.get(a["luid"], {})
            util = min(100.0, max(ets.values())) if ets else 0.0
            g = {"id": a["id"], "luid": a["luid"], "name": a["name"], "vendor": a["vendor"],
                 "vram_total": a["vram_total"], "vram_used": a_ded.get(a["luid"], 0.0),
                 "shared_total": a["shared_total"], "shared_used": a_shr.get(a["luid"], 0.0),
                 "util": util, "engines": {k: round(min(v, 100.0), 1) for k, v in ets.items() if v > 0.05}}
            if a["vendor"] == "nvidia" and nv_i < len(smi_rows):
                s = smi_rows[nv_i]
                nv_i += 1
                g.update({k: s.get(k) for k in ("temp", "power", "power_limit", "clock", "clock_max", "clock_mem", "fan")})
                if s.get("util") is not None:
                    g["util"] = s["util"]
            pk = self.peak.setdefault(a["id"], {"util": 0, "vram": 0, "temp": 0, "power": 0})
            pk["util"] = max(pk["util"], g["util"] or 0)
            pk["vram"] = max(pk["vram"], g["vram_used"] or 0)
            pk["temp"] = max(pk["temp"], g.get("temp") or 0)
            pk["power"] = max(pk["power"], g.get("power") or 0)
            g["peak"] = dict(pk)
            gpus.append(g)

        def proc_gpu(pid):
            out = []
            for luid, (d, s) in mem_proc.get(pid, {}).items():
                a = self.by_luid.get(luid)
                if not a or (d < 2 ** 20 and s < 2 ** 20):
                    continue
                ets = util_proc.get((pid, luid), {})
                out.append({"gpu": a["id"], "vram": d, "shared": s,
                            "util": round(min(100.0, max(ets.values())) if ets else 0.0, 1)})
            return sorted(out, key=lambda x: -x["vram"])

        self._proc_gpu_cache = {pid: proc_gpu(pid) for pid in self.ai_pids}
        engines, idle = [], {}
        for pid, (kind, disp) in list(self.ai_pids.items()):
            p = self.procs.get(pid)
            if not p:
                continue
            pr = self.probe.get(pid, {})
            cmd = self.cmds.get(pid, [])
            gp = self._proc_gpu_cache.get(pid, [])
            role = pr.get("role")
            if kind == "llama" and not role and parse_cmd_model(cmd)[1]:
                role = "worker"
            if not any(r["vram"] >= MIN_VRAM for r in gp):
                # 沒佔用顯存：路由器 / 閒置或休眠中的引擎
                key = (disp, role or "")
                it = idle.setdefault(key, {"engine": disp, "kind": kind, "role": role, "count": 0, "ports": [], "loaded": [], "models_total": None})
                it["count"] += 1
                if pr.get("port"):
                    it["ports"].append(pr["port"])
                it["loaded"] += [x for x in (pr.get("loaded") or []) if x]
                if kind == "llama" and role == "worker":
                    al, rf = parse_cmd_model(cmd)
                    it["loaded"].append(pr.get("alias") or al or rf or "?")
                if pr.get("models_total") is not None:
                    it["models_total"] = pr["models_total"]
                continue
            alias, ref = parse_cmd_model(cmd) if kind == "llama" else (None, None)
            model = ctx = quant = fname = None
            if kind == "llama":
                model = pr.get("alias") or alias or (ref and os.path.basename(ref))
                fname = os.path.basename(pr["model_path"]) if pr.get("model_path") else (ref and os.path.basename(ref))
                ctx = pr.get("n_ctx")
                quant = find_quant(ref, fname, model)
            elif pr.get("api_models"):
                model = ", ".join(x["name"] for x in pr["api_models"] if x.get("name"))
            elif self.kind_models.get(kind):
                model = ", ".join(dict.fromkeys(self.kind_models[kind]))
            fl = self.files.get(pid) or []
            if not model and fl:
                model = fl[0] if len(fl) == 1 else f"{fl[0]} +{len(fl) - 1}"
            if not quant:
                quant = find_quant(model, fl[0] if fl else None)
            try:
                cpu = p.cpu_percent(None) / NCPU
                rss = p.memory_info().rss
                started = p.create_time()
            except Exception:
                cpu, rss, started = 0, 0, time.time()
            gutil = max([r["util"] for r in gp] or [0])
            state = "run" if (pr.get("busy") or gutil > 8 or pr.get("queue_running")) else "idle"
            e = {"pid": pid, "engine": disp, "kind": kind, "role": role, "model": model, "quant": quant, "ctx": ctx,
                 "port": pr.get("port"), "gpu": gp, "cpu": round(cpu, 1), "rss": rss, "started": started, "state": state,
                 "slots": pr.get("slots"), "busy": pr.get("busy"), "tps": pr.get("tps"), "pps": pr.get("pps"),
                 "file": fname, "queue_running": pr.get("queue_running"), "queue_pending": pr.get("queue_pending"),
                 "files": fl, "cmd": " ".join(cmd)[:300]}
            engines.append(e)
            self.labels[pid] = f"{disp} · {model}" if model else disp
        engines.sort(key=lambda e: -max([r["vram"] for r in e["gpu"]] or [0]))

        # 引擎活動記錄
        cur = {e["pid"]: (e["engine"], e["model"], e["state"]) for e in engines}
        now = time.time()
        for pid, v in cur.items():
            old = self.prev_state.get(pid)
            lab = f"{v[0]} · {v[1]}" if v[1] else v[0]
            if old is None:
                if self.sample_no > 2:
                    self.events.append({"t": now, "k": "start", "msg": f"{lab} 開始佔用 GPU"})
            elif old[1] != v[1] and v[1]:
                self.events.append({"t": now, "k": "model", "msg": f"{v[0]} 載入模型：{v[1]}"})
            elif old[2] != v[2]:
                self.events.append({"t": now, "k": "run" if v[2] == "run" else "idle", "msg": f"{lab} {'開始運算' if v[2] == 'run' else '回到待命'}"})
        for pid, old in self.prev_state.items():
            if pid not in cur:
                self.events.append({"t": now, "k": "stop", "msg": f"{old[0]}{' · ' + old[1] if old[1] else ''} 已釋放 GPU"})
        self.prev_state = cur

        # 其他佔用 GPU 的程式（依程式名稱合併）
        ai_set = set(self.ai_pids)
        for pid in [k for k in self.other_procs if k not in mem_proc or k in ai_set]:
            self.other_procs.pop(pid, None)
        others = {}
        for pid, per in mem_proc.items():
            if pid in ai_set:
                continue
            op = self.other_procs.get(pid)
            if op is None:
                try:
                    op = self.other_procs[pid] = psutil.Process(pid)
                except Exception:
                    continue
            try:
                name = op.name()
            except Exception:
                name = f"pid {pid}"
            o = others.setdefault(name, {"name": name, "count": 0, "gpu": {}})
            o["count"] += 1
            for luid, (d, s) in per.items():
                a = self.by_luid.get(luid)
                if a:
                    g = o["gpu"].setdefault(a["id"], {"gpu": a["id"], "vram": 0.0, "shared": 0.0, "util": 0.0})
                    g["vram"] += d
                    g["shared"] += s
                    ets = util_proc.get((pid, luid), {})
                    if ets:
                        g["util"] += min(100.0, max(ets.values()))
        others_l = [{"name": o["name"], "count": o["count"], "gpu": list(o["gpu"].values())} for o in others.values()]
        others_l.sort(key=lambda o: -sum(g["vram"] for g in o["gpu"]))

        vm = psutil.virtual_memory()
        cpu = psutil.cpu_percent(None)
        sample = {"t": round(now, 1), "cpu": cpu, "ram": vm.used,
                  "g": [[round(g["util"] or 0, 1), g["vram_used"], g["shared_used"], g.get("temp"), g.get("power")] for g in gpus],
                  "s": {str(g["id"]): {str(e["pid"]): r["vram"] for e in engines for r in e["gpu"] if r["gpu"] == g["id"]} for g in gpus}}
        self.hist.append(sample)
        if len(self.labels) > 200:
            live = {k for s in self.hist for d in s["s"].values() for k in map(int, d)}
            self.labels = {k: v for k, v in self.labels.items() if k in live or k in cur}
        self.sample_no += 1

        snap = {"ts": now, "gpus": gpus, "engines": engines, "idle": sorted(idle.values(), key=lambda x: x["engine"]),
                "others": others_l[:40], "sample": sample, "labels": {str(k): v for k, v in self.labels.items() if k in cur},
                "events": list(self.events)[-30:],
                "system": {"cpu": cpu, "cpu_count": NCPU, "ram_used": vm.used, "ram_total": vm.total,
                           "uptime": now - self.boot, "host": os.environ.get("COMPUTERNAME", "")}}
        with self.lock:
            self.snapshot = snap

    def get(self):
        with self.lock:
            return self.snapshot

    def history(self, n=HIST_LEN):
        return {"samples": list(self.hist)[-n:], "labels": {str(k): v for k, v in self.labels.items()},
                "gpus": [{"id": a["id"], "name": a["name"]} for a in self.adapters]}

    # ── 控制系統 ──

    def _engines(self):
        """目前偵測到的所有 AI 引擎（含待命，但仍佔用 VRAM 的）。只有呢啲 PID 可被終止。"""
        return {e["pid"]: e for e in self.get().get("engines", [])}

    @staticmethod
    def _vram(e):
        return sum(g.get("vram", 0) for g in e.get("gpu", []))

    def get_actions(self):
        """列出可用控制動作（給 AI 使用）"""
        return {
            "actions": [
                {"name": "list_engines", "description": "列出所有 AI 引擎（含待命但佔用 VRAM 者）及各自 VRAM", "params": []},
                {"name": "get_stats", "description": "系統摘要：GPU VRAM、引擎、CPU、記憶體", "params": []},
                {"name": "kill", "description": "終止指定 AI 引擎（連子進程）。pid 必須屬於已偵測引擎", "params": ["pid"]},
                {"name": "kill_all", "description": "終止所有 AI 引擎進程（危險）", "params": ["confirm"]},
                {"name": "comfyui_queue", "description": "查 ComfyUI 佇列狀態", "params": []},
                {"name": "comfyui_clear", "description": "清空 ComfyUI 佇列並中斷目前任務", "params": []},
            ],
            "engines_count": len(self._engines()),
        }

    def list_engines(self):
        snap = self.get()
        return {"engines": snap.get("engines", []), "idle": snap.get("idle", []), "gpus": snap.get("gpus", [])}

    @staticmethod
    def _kill_tree(pid):
        p = psutil.Process(int(pid))
        procs = p.children(recursive=True) + [p]
        for x in procs:
            try:
                x.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(procs, timeout=3)
        return len(procs)

    def _comfy_port(self):
        for e in self.get().get("engines", []):
            if e.get("kind") == "comfyui" and e.get("port"):
                return e["port"]
        return None

    @staticmethod
    def _comfy_post(port, path, payload=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="POST",
                                     data=json.dumps(payload or {}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3) as r:
            r.read()

    def _run_action(self, body, ent):
        action = ent["action"]
        engines = self._engines()
        if action == "list_engines":
            ent["ok"] = True
            ent["result"] = [{"pid": pid, "engine": e["engine"], "state": e.get("state"),
                              "model": e.get("file") or e.get("model"), "vram": self._vram(e)}
                             for pid, e in engines.items()]
        elif action == "get_stats":
            snap = self.get()
            ent["ok"] = True
            ent["result"] = {"gpus": [{"id": g.get("id"), "name": g.get("name")} for g in snap.get("gpus", [])],
                             "engines": [{"pid": pid, "engine": e["engine"], "state": e.get("state"), "vram": self._vram(e)}
                                         for pid, e in engines.items()],
                             "cpu": snap.get("system", {}).get("cpu"),
                             "ram_used": snap.get("system", {}).get("ram_used"),
                             "ram_total": snap.get("system", {}).get("ram_total")}
        elif action == "kill":
            try:
                pid = int(body.get("pid"))
            except (TypeError, ValueError):
                ent["result"] = "缺少或無效的 pid"
                return
            e = engines.get(pid)
            try:
                proc = psutil.Process(pid)
                ent["name"] = proc.name()
            except psutil.NoSuchProcess:
                ent["result"] = f"進程不存在: PID {pid}"
                return
            except Exception:
                proc, ent["name"] = None, f"pid {pid}"
            ent["requester"] = str(body.get("requester") or "ui")[:60]
            prot = protected_reason(pid, ent.get("name"))
            if prot:
                ent["result"] = f"拒絕終止：{prot}"
                return
            if e:
                try:
                    n = self._kill_tree(pid)
                    ent["ok"] = True
                    ent["result"] = f"已終止 {e['engine']} (PID {pid})，共 {n} 個進程，釋放約 {self._vram(e) / 2**30:.1f} GB VRAM"
                except psutil.NoSuchProcess:
                    ent["result"] = f"進程不存在: PID {pid}"
            else:
                # 一般程序：先禮後兵（terminate → 等 2 秒 → kill）
                if proc is None:
                    try:
                        proc = psutil.Process(pid)
                    except Exception:
                        ent["result"] = f"無法讀取或終止 PID {pid}"
                        return
                try:
                    proc.terminate()
                    gone = psutil.wait_procs([proc], timeout=2)
                    if proc.is_running():
                        proc.kill()
                        psutil.wait_procs([proc], timeout=2)
                    ent["ok"] = True
                    ent["result"] = f"已終止 {ent.get('name', '')} (PID {pid})"
                except psutil.NoSuchProcess:
                    ent["result"] = f"進程不存在: PID {pid}"
                except psutil.AccessDenied:
                    ent["result"] = f"無權限終止 PID {pid}（需要管理員權限）"
        elif action == "kill_all":
            if body.get("confirm") is not True:
                ent["result"] = "需要 confirm=true"
                return
            done, failed = [], []
            for pid, e in engines.items():
                try:
                    self._kill_tree(pid)
                    done.append(f"{e['engine']}({pid})")
                except Exception:
                    failed.append(pid)
            ent["ok"] = not failed
            ent["result"] = f"已終止 {len(done)} 個引擎: {', '.join(done)}" + (f"；失敗 {failed}" if failed else "")
        elif action == "comfyui_queue":
            port = self._comfy_port()
            if not port:
                ent["result"] = "未找到 ComfyUI"
                return
            d = http_get(f"http://127.0.0.1:{port}/queue")
            if isinstance(d, dict):
                ent["ok"] = True
                ent["result"] = {"running": len(d.get("queue_running", [])), "pending": len(d.get("queue_pending", []))}
            else:
                ent["result"] = "ComfyUI 無回應"
        elif action == "comfyui_clear":
            port = self._comfy_port()
            if not port:
                ent["result"] = "未找到 ComfyUI"
                return
            self._comfy_post(port, "/queue", {"clear": True})
            self._comfy_post(port, "/interrupt")
            ent["ok"] = True
            ent["result"] = "ComfyUI 佇列已清空並中斷目前任務"
        else:
            ent["result"] = f"未知動作: {action}"

    def execute_action(self, body):
        """執行控制動作；所有結果（含失敗）都寫入審計日誌（記憶體 + 檔案）"""
        ent = {"ts": time.time(), "action": str(body.get("action", "")),
               "params": {k: v for k, v in body.items() if k != "action"}, "result": None, "ok": False}
        try:
            self._run_action(body, ent)
        except Exception as ex:
            ent["ok"] = False
            ent["result"] = f"錯誤: {ex}"
        self.audit.append(ent)
        if ent["action"] not in ("list_engines", "get_stats", "comfyui_queue"):
            try:
                os.makedirs(os.path.dirname(AUDIT_FILE), exist_ok=True)
                with open(AUDIT_FILE, "a", encoding="utf-8") as f:
                    f.write(json.dumps(ent, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return ent


class Handler(BaseHTTPRequestHandler):
    collector = None
    last_hit = [0.0]
    ever = [False]

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._guard():
            return
        path = self.path.split("?")[0]
        if path == "/api/stats":
            Handler.last_hit[0] = time.time()
            Handler.ever[0] = True
            self._send(200, json.dumps(self.collector.get()).encode(), "application/json; charset=utf-8")
        elif path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/history":
            Handler.last_hit[0] = time.time()
            self._send(200, json.dumps(self.collector.history()).encode(), "application/json; charset=utf-8")
        elif path == "/api/ping":
            Handler.last_hit[0] = time.time()
            self._send(200, b"ai-monitor", "text/plain")
        elif path == "/api/control/actions":
            self._send(200, json.dumps(self.collector.get_actions()).encode(), "application/json; charset=utf-8")
        elif path == "/api/control/engines":
            self._send(200, json.dumps(self.collector.list_engines()).encode(), "application/json; charset=utf-8")
        elif path == "/api/control/processes":
            Handler.last_hit[0] = time.time()
            self._send(200, json.dumps(self.collector.get_processes()).encode(), "application/json; charset=utf-8")
        elif path == "/api/control/process_detail":
            Handler.last_hit[0] = time.time()
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self._send(200, json.dumps(self.collector.process_detail((qs.get("pid") or [""])[0])).encode(),
                       "application/json; charset=utf-8")
        elif path == "/api/control/audit":
            Handler.last_hit[0] = time.time()
            self._send(200, json.dumps(list(reversed(self.collector.audit))[-50:]).encode(), "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def _guard(self, post=False):
        """擋 DNS rebinding / 跨站請求：Host、Origin、Content-Type 都要符合"""
        port = self.server.server_address[1]
        ok_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host", "") not in ok_hosts:
            self._send(403, b"forbidden host", "text/plain")
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{h}" for h in ok_hosts}:
            self._send(403, b"forbidden origin", "text/plain")
            return False
        if post and not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            self._send(415, b"application/json required", "text/plain")
            return False
        return True

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > 65536:
                raise ValueError
            body = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(body, dict):
                raise ValueError
            return body
        except Exception:
            self._send(400, json.dumps({"ok": False, "error": "invalid JSON"}).encode(), "application/json; charset=utf-8")
            return None

    def do_POST(self):
        if not self._guard(post=True):
            return
        path = self.path.split("?")[0]
        if path in ("/api/control/execute", "/api/control/kill"):
            Handler.last_hit[0] = time.time()
            body = self._read_json()
            if body is None:
                return
            if path.endswith("/kill"):
                body["action"] = "kill"   # 舊版端點
            result = self.collector.execute_action(body)
            self._send(200, json.dumps(result).encode(), "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

def find_browser():
    cands = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
             r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"]
    return next((c for c in cands if os.path.exists(c)), None)

def open_window(url):
    b = find_browser()
    if b:
        subprocess.Popen([b, f"--app={url}", f"--user-data-dir={os.path.join(APP_DATA, 'app-profile')}",
                          "--window-size=1320,880", "--window-position=80,40", "--no-first-run",
                          "--no-default-browser-check", "--disable-features=Translate"], creationflags=NO_WINDOW)
    else:
        import webbrowser
        webbrowser.open(url)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-window", action="store_true", help="不自動開視窗")
    ap.add_argument("--keep", action="store_true", help="關閉視窗後伺服器繼續運行")
    a = ap.parse_args()
    url = f"http://127.0.0.1:{a.port}/"
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    except OSError:
        if not a.no_window:
            open_window(url)
        return
    Handler.collector = Collector()
    if not a.no_window:
        open_window(url)
    start = time.time()

    def watchdog():
        while True:
            time.sleep(3)
            if a.keep:
                continue
            now = time.time()
            idle = now - (Handler.last_hit[0] or start)
            if idle > (45 if Handler.ever[0] else 60):
                os._exit(0)
    threading.Thread(target=watchdog, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
