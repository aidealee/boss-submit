"""Google Chrome Kimi WebBridge client for the local BOSS page instructions."""

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, parse_qs, parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from policy import search_city_code
from storage import StopRequested, check_stop_requested, now


_REHEARSAL_NO_NETWORK = ContextVar("boss_rehearsal_no_network", default=False)


@contextmanager
def noncontact_rehearsal():
    bound = _REHEARSAL_NO_NETWORK.set(True)
    try:
        yield
    finally:
        _REHEARSAL_NO_NETWORK.reset(bound)


ROOT = Path(__file__).resolve().parent
CHROME_EXTENSION = "fldmhceldgbpfpkbgopacenieobmligc"
ACCOUNT_EVIDENCE_NEEDED = "当前职位页未显示唯一可核实的账号标识。可展开本页的个人账号菜单后重核。"
# Evaluated in the extension's actual target browser, before any site operation.
CHROME_KIND_JS = r"""(() => {
  const ua = navigator.userAgent || "";
  const brands = (navigator.userAgentData?.brands || []).map(item => item.brand);
  if (!/\bChrome\/\d+/.test(ua) || /\b(?:Edg(?:A|iOS)?|OPR|Vivaldi|YaBrowser|SamsungBrowser)\//i.test(ua)
      || navigator.brave || brands.some(b => /Edge|Opera|Brave|Vivaldi|Yandex|Samsung/i.test(b))) return "other";
  if (brands.includes("Google Chrome")) return "chrome";
  return brands.length ? "other" : "unbranded";
})()"""
COMMANDS = {"navigate", "list_tabs", "list_browser_tabs", "attach_tab", "evaluate", "snapshot", "screenshot", "mouse_click",
            "close_tab", "finish_browser_work", "mark_tab"}
OPERATIONS = set("inspect filter_state filter_choose cards scroll restore_list locate select detail expand inspect_delivery begin send stay dismiss".split())
_NATIVE_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*~?")


class BrowserError(RuntimeError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


class MissingCardError(BrowserError):
    """The original ID is absent in this window; restoring its original position may locate it."""

    position = None
    mounted_ids = frozenset()
    absent = "原岗位 ID 已离开当前列表"
    namesake = "原岗位 ID 已离开列表，当前同名卡片不能替代原岗位"

    @classmethod
    def from_rows(cls, job, rows):
        if job.get("title") and any(display_name_key(row["title"]) == display_name_key(job["title"]) for row in rows):
            return cls("job_identity_unverified", cls.namesake)
        return cls("stale_job", cls.absent)

    def covers(self, job):
        return self.position is not None and self.position == job.get("source_position")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def display_name_key(value):
    """Ignore layout spacing around Han characters, retaining boundaries between Latin words."""
    if not isinstance(value, str):
        return value
    return re.sub(r"(?<=[\u3400-\u9fff]) | (?=[\u3400-\u9fff])", "", " ".join(value.split()))


REVIEW_FIELDS = ("salary", "city", "location", "industry", "stage", "scale", "degree", "experience")


def _review_fields(detail, jd_text):
    return (detail.get("jobId"), detail.get("account_name"), jd_text,
            display_name_key(detail.get("company")), display_name_key(detail.get("job_title")),
            *(detail.get(field) for field in REVIEW_FIELDS))


def _review_body(detail):
    """Older snapshots can include the verified recruiter's presence inside the description."""
    body = detail.get("jd_text")
    byline = (detail.get("boss_name") or "").split("\n")
    company = detail.get("company")
    if (body and len(byline) == 2 and byline[0] and company and
            re.fullmatch(r"在线|刚刚活跃|今日活跃|本周活跃|本月活跃|\d+天内活跃", byline[1])):
        footer = f'\n{detail["boss_name"]}\n{company} · '
        if body.count(footer) == 1:
            return body.replace(footer, f"\n{byline[0]}\n{company} · ")
    return body


def same_reviewed_job(prior, current):
    """Compare the job and decision inputs across two independently verified sources."""
    return _review_fields(prior, _review_body(prior)) == _review_fields(current, _review_body(current))


def review_fingerprint(detail):
    # Rejected jobs have no candidate snapshot. Preserve the same comparison contract
    # without retaining a second full copy of every rejected job description.
    data = json.dumps(_review_fields(detail, detail.get("jd_text")), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def approved_detail_matches(prior, current):
    return (all(not prior.get(field) or prior[field] == current.get(field) for field in ("source_url", "source_tab_id"))
            and same_reviewed_job(prior, current))


def search_url(plan, profile, keyword):
    """Build an explicitly scoped keyword search; an unrestricted run sends no city parameter."""
    code = search_city_code(profile)
    url = plan["urls"]["search"].format(keyword=quote(str(keyword), safe=""), city=quote(code, safe=""))
    if code:
        return url
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "city"]
    return parts._replace(query=urlencode(query)).geturl()


def load_local_plan():
    try:
        plan = json.loads((ROOT / "plan.json").read_text(encoding="utf-8-sig"))
        if (plan["schema_version"] != 1 or not plan["plan_version"] or plan["runtime"] != "page-ops.js"
                or set(plan["operations"]) != OPERATIONS):
            raise ValueError("版本、运行文件或本地操作清单无效")
        runtime_file = (ROOT / plan["runtime"]).resolve()
        if runtime_file.parent != ROOT:
            raise ValueError("本地指令文件超出技能目录")
        runtime = runtime_file.read_text(encoding="utf-8-sig")
        urls = plan["urls"]
        if urls["host"] != "www.zhipin.com" or set(urls["paths"]) != {"/web/geek/job", "/web/geek/jobs"}:
            raise ValueError("职位页面域名或路径无效")
        if urls["search_alias_path"] != "/web/geek/job":
            raise ValueError("搜索页别名配置无效")
        for key,path in (("recommend","/web/geek/jobs"),("search","/web/geek/job")):
            parsed = urlsplit(urls[key])
            if parsed.scheme!="https" or parsed.netloc != urls["host"] or parsed.path!=path:
                raise ValueError("无效的职位列表入口："+key)
        if any(x not in urls["search"] for x in ("{keyword}","{city}")):
            raise ValueError("搜索入口缺少关键词或城市占位符")
        for key in ("verification_paths","login_paths","tracking_query_keys"):
            if not urls[key] or not all(isinstance(x,str) and x for x in urls[key]):
                raise ValueError("本地网址规则缺失："+key)
        if set(urls["tracking_query_keys"]) & {"query","city"}:
            raise ValueError("落点核验必须保留关键词和城市条件")
        for key in ("selectors","words"):
            obj = plan[key]
            used = re.findall(r"\b"+("s" if key=="selectors" else "w")+r"\.([a-z_]+)\b",runtime)
            for name in set(used):
                val = obj[name]
                valid = (isinstance(val,str) and val.strip()) if key=="selectors" else (
                    isinstance(val,list) and val and all(isinstance(x,str) and x for x in val))
                if not valid:
                    raise ValueError(f"本地页面数据缺失：{key}.{name}")
        for key in ("batch_size","max_scrolls_per_batch","max_total_scrolls","stable_threshold","render_wait_seconds",
                    "page_ready_seconds","locate_wait_seconds","panel_wait_seconds","panel_poll_seconds",
                    "delivery_wait_seconds","delivery_poll_seconds","max_popup_layers","landing_poll_seconds"):
            if not isinstance(plan["timing"][key], (int,float)) or not 0 < plan["timing"][key] < 86400:
                raise ValueError("时序参数无效："+key)
        for key, default in (("read_attempts",3),("check_every_scrolls",2)):
            if type(plan["timing"].setdefault(key,default)) is not int or not 1 <= plan["timing"][key] <= 10:
                raise ValueError("次数参数无效："+key)
        if type(plan["timing"]["landing_checks"]) is not int or not 1 <= plan["timing"]["landing_checks"] <= 10:
            raise ValueError("列表落点检查次数无效")
        if not (0 < plan["limits"]["warning"] <= plan["limits"]["fatal"]):
            raise ValueError("沟通限额参数无效")
        if not isinstance(plan["salary_decrypt"]["start_codepoint"],int) or plan["salary_decrypt"]["digits"]!="0123456789":
            raise ValueError("薪资显示字符表无效")
        return plan,runtime
    except (KeyError,TypeError,ValueError,OSError) as err:
        raise BrowserError("plan_invalid","本地指令包无法使用："+str(err)) from err


def _chrome_peer(port):
    """Check for a connected Chrome process; the daemon reports the active extension."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                  ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    netstat = Path(os.environ["SystemRoot"]) / "System32" / "netstat.exe"
    table = subprocess.check_output([str(netstat), "-ano", "-p", "tcp"], timeout=8,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
    chrome_seen = False
    for line in table.decode("ascii", errors="ignore").splitlines():
        fields = line.split()
        if (len(fields) != 5 or fields[2] != f"127.0.0.1:{port}" or fields[3] != "ESTABLISHED"
                or not fields[4].isdigit()):
            continue
        pid = int(fields[4])
        if pid == os.getpid():
            continue
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            continue
        try:
            image = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(image))
            if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length)):
                continue
            name = Path(image.value).name.lower()
            if name == "chrome.exe":
                chrome_seen = True
            elif name in {"msedge.exe", "brave.exe", "opera.exe", "vivaldi.exe", "chromium.exe", "firefox.exe"}:
                # Open connections from two browsers cannot identify the active extension.
                return False
        finally:
            kernel.CloseHandle(handle)
    return chrome_seen


def list_page_key(url, config, *, account_page=False):
    """Compare list addresses and strip tracking values before persisting them."""
    parts = urlsplit(str(url or ""))
    path = parts.path.rstrip("/")
    plain_account_page = account_page and path in {"", "/gongsi"}
    if parts.scheme != "https" or parts.netloc != config["host"] or not (path in config["paths"] or plain_account_page):
        return ""
    ignored = set(config["tracking_query_keys"])
    relevant = sorted((k,v) for k,v in parse_qsl(parts.query,keep_blank_values=True) if k not in ignored)
    if not plain_account_page and any(k in {"query","city"} and v for k,v in relevant):
        path = config["search_alias_path"]
    return urlunsplit(("https",config["host"],path or "/",urlencode(relevant),""))


class Browser:
    def __init__(self, tab_id=None, session="boss-submit", daemon_url=None, expected_url=None):
        self.tab_id = tab_id
        self.created_tab_id = None
        self.borrowed_tab = None
        self.expected_user = ""
        self.page_filters = []
        self.pending_filter_page = None
        self.retain_source_tabs = False
        self.allow_unloaded_search = False
        self.allow_unloaded_recommendation = False
        self.work_id = None
        self.session = session if session.startswith("boss-submit") else f"boss-submit-{session}"
        self.http = build_opener(ProxyHandler({}), _NoRedirect())
        default = os.environ.get("KIMI_WEBBRIDGE_URL", "http://127.0.0.1:10086")
        self.explicit_endpoint = bool(daemon_url or os.getenv("KIMI_WEBBRIDGE_URL"))
        self._set_endpoint(daemon_url or default)
        self.plan, self.runtime = load_local_plan()
        self.expected_url = self._page_key(expected_url) if expected_url else None
        if expected_url and not self.expected_url:
            raise BrowserError("wrong_landing","已保存的目标页不属于 BOSS 职位列表，请恢复任务")
        self.timing = self.plan["timing"]
        self.listing_can_consume_keep = False
        self.identified = False
        self.identity_source = None
        self.identity_tab = None

    def _page_key(self, url, *, account_page=False):
        return list_page_key(url, self.plan["urls"], account_page=account_page)

    def _set_endpoint(self, address):
        parts = urlsplit(address)
        if (parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.username or parts.password
                or parts.path not in ("", "/") or parts.query or parts.fragment or not parts.port):
            raise BrowserError("bridge_error", "WebBridge 地址必须为 http://127.0.0.1:端口")
        self.port = parts.port
        self.endpoint = f"http://127.0.0.1:{parts.port}"

    def _request(self, route, payload=None, timeout=44):
        if _REHEARSAL_NO_NETWORK.get():
            raise BrowserError("rehearsal_no_browser", "非接触演练不连接 Chrome Kimi WebBridge。")
        stop = getattr(self, "discovery_stop", None)
        if getattr(self, "review_tab", None) is not None and stop is not None:
            # Identity checks and retried commands also cross the private tab lease.
            try:
                if stop.is_set():
                    raise BrowserError("lane_cancelled", "分身页面操作已暂停。")
            except (OSError, ValueError) as exc:
                raise BrowserError("lane_cancelled", str(exc)) from exc
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(self.endpoint + route, data=data, headers={"Content-Type":"application/json"})
        with self.http.open(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def _recover_endpoint(self):
        if os.name != "nt":
            raise BrowserError("bridge_error", "无法访问 WebBridge。请检查宿主服务以及当前环境可达的 KIMI_WEBBRIDGE_URL 回环地址")
        binary = Path.home() / ".kimi-webbridge" / "bin" / "kimi-webbridge.exe"
        if not binary.is_file():
            raise BrowserError("bridge_error", "找不到 WebBridge 本地服务，请先在 Chrome 中配置 Kimi 扩展与本机服务")
        for verb in ("status", "start"):
            result = subprocess.run([str(binary), verb], capture_output=True, timeout=12,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            text = result.stdout.decode("utf-8", "replace")
            try:
                info = json.loads(text)
            except ValueError:
                info = {}
            if not self.explicit_endpoint:
                if type(info.get("port")) is int:
                    self._set_endpoint(f"http://127.0.0.1:{info['port']}")
                else:
                    address = re.search(r"127\.0\.0\.1:(\d+)", str(info.get("addr", text)))
                    if address:
                        self._set_endpoint(f"http://127.0.0.1:{address[1]}")
            if verb == "start":
                # Give an already installed local service time to bind the socket.
                for _ in range(10):
                    try:
                        return self._request("/status", timeout=2)
                    except URLError:
                        time.sleep(.2)
            elif info.get("running"):
                try:
                    return self._request("/status", timeout=3)
                except URLError:
                    continue
        raise BrowserError("bridge_error", "现有的 WebBridge 本地服务未能启动，请查看其状态")

    def _check_extension(self, info):
        if info.get("extension_connected") is not True or info.get("extension_id") != CHROME_EXTENSION:
            raise BrowserError("bridge_error", "请在 Google Chrome 的 Kimi 扩展中连接此 WebBridge 本机服务")
        if not info.get("tab_id_arg"):
            raise BrowserError("bridge_error", "当前连接不支持指定标签页，无法确保所有操作在求职专用页内执行")
        self.lifecycle = info.get("capabilities", {}).get("tab_lifecycle") == 1
        # This build does not expose a dependable before-close retention check.
        self.listing_can_consume_keep = info.get("extension_version") == "2.0.43"
        # These builds omit "keep" only for unmarked tabs. Recheck the version
        # after reconnects before interpreting missing markers as disposable.
        self.known_keep_metadata = self.lifecycle and info.get("extension_version") in {"2.0.37", "2.0.40"}

    def _native_witness(self):
        try:
            return _chrome_peer(self.port)
        except (OSError, KeyError, AttributeError, subprocess.SubprocessError):
            return False

    def _identity_command(self, action, args):
        # Borrowing in a separate session leaves the business session's tab and workId intact.
        reply = self._request("/command", {"session": "boss-submit-chrome-identity", "action": action, "args": args})
        return (reply.get("data") or {}) if reply.get("ok") else {}

    def _tab_brand(self, tab_id):
        result = self._identity_command("evaluate", {"tabId": tab_id, "code": CHROME_KIND_JS})
        return result.get("value")

    def _confirm_browser(self):
        # Cache only the tab address. Read brand evidence again after each reconnect or new command.
        worker_tab = getattr(self, "review_tab", None)
        excluded = getattr(self,"never_probe_tabs",())
        cached_tab = self.identity_tab if self.identity_tab not in excluded and not self.listing_can_consume_keep else None
        if self.tab_id in excluded or worker_tab in excluded:
            raise BrowserError("wrong_landing","待核保留标签不能用于浏览器识别或读岗。")
        if worker_tab is not None or self.tab_id is not None:
            # An existing session-bound tab can witness its own browser without
            # an extra list/attach on a second session. A child never probes another tab.
            try:
                reply = self._request("/command", {"session": self.session, "action": "evaluate",
                                      "args": {"tabId": worker_tab if worker_tab is not None else self.tab_id, "code": CHROME_KIND_JS}})
            except HTTPError as exc:
                # A coordinator can recover a missing tab via the existing Chrome
                # witness checks. Workers cannot use another tab as a witness.
                if worker_tab is not None or exc.code != 502:
                    raise
                try:
                    issue = json.loads(exc.read(4096)).get("error", {})
                except (ValueError, OSError, AttributeError):
                    issue = {}
                missing = f'session "{self.session}" has no tab {self.tab_id} — call list_tabs to see its tabs'
                if not isinstance(issue, dict) or issue.get("code") != "tool_error" or issue.get("message") != missing:
                    raise
                # This only resets the browser witness. The saved page, account
                # and platform checks still govern source recovery.
                reply = {}
            brand = (reply.get("data") or {}).get("value") if reply.get("ok") else None
        else:
            brand = self._tab_brand(cached_tab) if cached_tab is not None else None
        if (worker_tab is None and brand not in ("chrome", "other")
                and not self.listing_can_consume_keep):
            # Never borrow an unrelated website for browser identification.
            # On builds that can consume retention, use only the existing
            # Windows peer check below when the bound tab supplied no brand.
            unbranded_tab = (self.tab_id if self.tab_id is not None else cached_tab) if brand == "unbranded" else None
            self.identity_tab = None
            tabs = self._identity_command("list_browser_tabs", {}).get("tabs", [])
            candidates = [t for t in tabs if type(t.get("tabId")) is int and
                          t["tabId"] not in excluded and self._page_key(t.get("url")) and not t.get("keep")]
            candidates.sort(key=lambda t: not t.get("active"))
            for tab in candidates:
                tid = tab["tabId"]
                if tid == unbranded_tab:
                    continue
                if self._identity_command("attach_tab", {"tabId": tid}).get("tabId") != tid:
                    continue
                brand = self._tab_brand(tid)
                if brand in ("chrome", "other"):
                    self.identity_tab = tid
                    break
        if brand == "chrome":
            self.identity_source = "webbridge_page"
        elif brand in (None, "unbranded") and self._native_witness():
            self.identity_source = "windows_peer"
        else:
            self.identity_source = None
            if brand == "other":
                raise BrowserError("bridge_error", "WebBridge 当前连接的浏览器不是 Google Chrome，请检查扩展所连接的浏览器")
            raise BrowserError("bridge_error", "无法核实 Google Chrome 身份。请在连接扩展的 Chrome 中打开 BOSS 直聘 HTTPS 职位页后重试")

    def _command_identity(self, action, passive):
        # Ordinary brand checks can attach/evaluate a page and consume its handoff.
        # An inventory must never change the state it is trying to observe.
        if (passive or getattr(self, "host_identity_only", False)
                or self.listing_can_consume_keep and action in {"list_tabs", "list_browser_tabs", "finish_browser_work"}):
            if not self._native_witness():
                raise BrowserError("bridge_error", "无法在不触碰页面的情况下核实 Chrome，原页和断点保留。")
            self.identity_source = "windows_peer"
        else:
            self._confirm_browser()

    def check(self, *, action=None, passive=False):
        try:
            try:
                info = self._request("/status", timeout=3)
            except URLError as err:
                if isinstance(err, HTTPError):
                    raise
                info = self._recover_endpoint()
            self._check_extension(info)
            self._command_identity(action, passive)
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            raise BrowserError("bridge_error", f"无法识别 Chrome 的 WebBridge 服务：{err}") from err
        self.identified = True
        result = {key:info.get(key) for key in ("version","extension_version","extension_id","port",
                                                 "extension_connected","capabilities","tab_id_arg")}
        return dict(result, chrome_identity=self.identity_source)

    def _command(self, action, args=None, *, read_only=False, page_guarded=False, before_dispatch=None, passive=False):
        if passive and action not in {"list_tabs", "list_browser_tabs"} and not (
                before_dispatch and (action == "finish_browser_work" and set(args or {}) == {"workId"}
                    and args["workId"] or action == "mark_tab" and set(args or {}) == {"tabId", "keep"}
                    and type(args["tabId"]) is int and args["tabId"] > 0 and args["keep"] == "handoff")):
            raise ValueError("无页面探测模式仅允许读清单、带前置核验的原生交接保留或工作段收尾。")
        # An already submitted greeting still needs its receipt and durable outcome.
        if not getattr(self, "attempted", False):
            check_stop_requested()
        if action not in COMMANDS:
            raise BrowserError("bridge_error", "未支持的 WebBridge 指令")
        worker_tab = getattr(self, "review_tab", None)
        if worker_tab is not None and action not in {"list_tabs", "list_browser_tabs"}:
            if action != "evaluate" or not page_guarded or (args or {}).get("tabId") != worker_tab:
                raise BrowserError("wrong_landing", "分身只能在其登记的标签内执行读岗指令")
        freshly_checked = not self.identified
        if freshly_checked:
            if passive or action in {"list_tabs", "list_browser_tabs", "finish_browser_work"}:
                self.check(action=action, passive=passive)
            else:
                self.check()
        attempts = self.timing["read_attempts"] if read_only or action in {"list_tabs","list_browser_tabs","snapshot"} else 1
        for attempt in range(attempts):
            cancel = getattr(self, "discovery_stop", None)
            if cancel is not None and cancel.is_set():
                raise BrowserError("lane_cancelled", "协调器已暂停本轮页面采集")
            try:
                # check() just established both witnesses for this very command.
                # Every retry and subsequent command takes fresh evidence.
                if not freshly_checked or attempt:
                    self._check_extension(self._request("/status", timeout=3))
                    if not (action == "evaluate" and page_guarded):
                        self._command_identity(action, passive)
                if before_dispatch:
                    before_dispatch()
                response = self._request("/command", {"session":self.session,"action":action,"args":args or {}})
                error = response.get("error") or {}
                temporary = isinstance(error,dict) and error.get("code") in {"timeout","command_timeout","transport_error"}
                if not response.get("ok") and temporary and attempt+1 < attempts:
                    time.sleep(self.timing["panel_poll_seconds"])
                    continue
                break
            except StopRequested:
                raise
            except (OSError, ValueError, subprocess.SubprocessError) as err:
                if attempt+1 == attempts or isinstance(err, HTTPError) and err.code < 500:
                    raise BrowserError("bridge_error", f"WebBridge {action} 通信中断：{err}") from err
                time.sleep(self.timing["panel_poll_seconds"])
        if not response.get("ok"):
            issue = response.get("error") or {}
            exc = BrowserError("bridge_error", f"{action}：{issue.get('message', issue)}")
            exc.bridge_action, exc.bridge_code = action, issue.get("code")
            raise exc
        result = response["data"]
        if result.get("workId"):
            self.work_id = result["workId"]
        return result

    def _observe(self, name, arg):
        if getattr(self, "review_tab", None) is not None and name not in {
                "inspect", "cards", "scroll", "restore_list", "locate", "select", "detail", "expand"}:
            raise BrowserError("wrong_landing", "此页面操作不在分身的读岗范围内")
        if name not in self.plan["operations"] or self.tab_id is None:
            raise BrowserError("bridge_error", "缺少专用标签页或本地指令")
        parameters = dict(arg or {})
        # This flag is issued only inside the owned-tab transaction, never by an input card.
        parameters.pop("savedDetailUrl", None)
        active_detail = getattr(self, "_active_saved_url", None)
        if active_detail:
            parameters["savedDetailUrl"] = active_detail
        if name == "cards" and getattr(self, "card_screening", False):
            parameters["cardEvidence"] = True
        configuring = name in {"filter_state", "filter_choose"}
        if self.expected_url and not configuring:
            parameters["expectedUrl"] = self.expected_url
        if self.page_filters and not configuring and not active_detail:
            parameters["boundFilters"] = self.page_filters
        if self.expected_user:
            parameters["expectedUser"] = self.expected_user
        if not self.identified:
            self.check()
        native = self.identity_source == "windows_peer" and self._native_witness()
        inputs = ",".join(json.dumps(item, ensure_ascii=False) for item in (self.plan, name, parameters))
        code = f"{self.runtime}({inputs}, {CHROME_KIND_JS}, {json.dumps(native)})"
        guard = getattr(self, "before_contact_mutation", None) if name in {"begin", "send"} else None
        def checked_contact():
            try:
                guard()
            except (StopRequested, BrowserError):
                if name == "begin":
                    self.attempted = False  # This request did not reach the bridge.
                raise
        result = self._command("evaluate", {"tabId":self.tab_id,"code":code},
                               read_only=name in {"inspect","filter_state","cards","detail","inspect_delivery"},
                               page_guarded=True, **({"before_dispatch":checked_contact} if guard else {})).get("value")
        if not isinstance(result, dict):
            raise BrowserError("bridge_error", f"本地指令 {name} 返回格式异常")
        if result.get("error"):
            raise BrowserError(result["error"], result.get("detail") or name)
        return result

    def _op(self, name, arg=None):
        if name in {"scroll", "restore_list", "select", "filter_choose"}:
            before_page_action = getattr(self, "before_discovery_action", None)
            if before_page_action:
                before_page_action()
        result = self._observe(name,arg)
        advisory = result.get("quota_advisory")
        if advisory and name != "dismiss":
            self._delivery_event("quota_observed", {"label":advisory.get("label")})
        predelivery = getattr(self, "predelivery_quota_guard", None)
        in_delivery = getattr(self, "_delivery_ack_quota", False)
        if (advisory and name != "dismiss" and
                (in_delivery or predelivery and predelivery(advisory))):
            # First observation performed none of the requested original action.
            # The click is single, bound to this observed advisory and target tab;
            # the original operation cannot proceed unless the advisory disappears.
            if (self.borrowed_tab is not None or not self.expected_user
                    or not (self.expected_url or getattr(self, "_active_saved_url", None))):
                raise BrowserError("comm_limit", "提示页未登记为本次已核账号的专用页，未点击。")
            owned = self._owned_tab()
            if not owned or owned.get("borrowed") is not False or owned.get("keep"):
                raise BrowserError("comm_limit", "提示页非可核实的原任务页或已保留，未点击。")
            if not in_delivery and not predelivery(advisory):
                raise BrowserError("comm_limit", "原已审任务页或暂停状态已变化，未点击提醒。")
            observed_at = now()
            ack = self._observe("dismiss", {**(arg or {}), "quotaAdvisoryOnly":True, "quotaAdvisory":advisory})
            if not ack.get("quota_acknowledged"):
                raise BrowserError("comm_limit", "未确认可安全关闭的沟通次数提醒，未继续。")
            if observe_usage := getattr(self,"verified_daily_usage",None):
                observe_usage(advisory,observed_at)
            self._delivery_event("quota_acknowledged", {"label":advisory.get("label")})
            result = self._observe(name,arg)
            if (not in_delivery and not (result.get("quota_advisory") or result.get("quota_notice") or result.get("weak"))
                    and (observed := getattr(self,"after_predelivery_quota",None))):
                observed(advisory)
        if result.get("quota_advisory"):
            raise BrowserError("comm_limit", "沟通次数提醒仍可见，未重复点击。")
        if not (result.get("weak") or result.get("quota_notice")):
            return result
        # The page guard returns before any action. A persistent notice is left
        # open and the only verification before a blocked command is a read.
        time.sleep(self.timing["panel_poll_seconds"])
        def check_notice(page):
            if page.get("quota_advisory"):
                raise BrowserError("comm_limit", "沟通次数提醒需在已核实的原任务页确认。")
            if page.get("quota_notice"):
                raise BrowserError("comm_limit",page["quota_notice"])
            if page.get("weak"):
                raise BrowserError("risk_control","平台持续提示："+page["weak"])
        if getattr(self, "_active_saved_url", None):
            observed = self._observe("detail", arg)
        else:
            observed = (self._observe("filter_state", arg) if name in {"filter_state", "filter_choose"}
                    else self._observe("inspect", arg if name == "inspect" else {}))
        check_notice(observed)
        if name in {"inspect", "filter_state"}:
            return observed
        result = self._observe(name,arg)
        check_notice(result)
        return result

    def _owned_tab(self, tidy=False):
        if not self.tab_id:
            raise BrowserError("stale_page", "缺少本次任务专用标签页，请恢复或重新初始化")
        result = self._command("list_tabs")
        tabs = result.get("tabs", [])
        for tab in tabs:
            if tab.get("tabId") == self.tab_id and (tab.get("borrowed") is False or self.borrowed_tab == self.tab_id):
                if tidy and self.borrowed_tab is None and not self.retain_source_tabs:
                    self._tidy_extra_tabs(tabs)
                return tab
        raise BrowserError("stale_page", "原专用标签页已关闭或不再属于本次 WebBridge 会话")

    def _restore_owned_tab(self, destination):
        # A previous navigate may have created a tab before its reply was saved.
        # Prefer a waiting handoff/login over opening a second tab around it.
        tabs = [tab for tab in self._command("list_tabs").get("tabs", [])
                if tab.get("borrowed") is False and type(tab.get("tabId")) is int and
                tab.get("keep") != "deliverable"]
        owned = []
        for tab in tabs:
            parts = urlsplit(tab.get("url") or "")
            host = parts.hostname or ""
            if host != "zhipin.com" and not host.endswith(".zhipin.com"):
                continue
            key = self._page_key(tab["url"])
            if tab.get("keep") == "handoff" or not key:
                self.tab_id = tab["tabId"]
                return
            if not self.known_keep_metadata and "keep" not in tab:
                # This version has not established what an omitted marker means.
                # Leave that tab untouched, but check it for a pending login or
                # challenge before allowing another working page to open.
                self.tab_id = tab["tabId"]
                page = self._op("inspect")
                if not page["user"] or not (page["rows"] or page["empty"]):
                    raise BrowserError("stale_page", "原会话页仍未就绪，请在 Chrome 中核对该页后继续")
                self.tab_id = None
                continue
            owned.append((key,tab["tabId"]))
        if owned:
            wanted = self.expected_url or self._page_key(destination)
            self.tab_id = next((tid for key,tid in owned if key==wanted),owned[0][1])

    def _tidy_extra_tabs(self, tabs):
        # Only close unused list pages positively owned by this isolated session.
        # An active page or a marked handoff may be in the user's hands.
        if not self.known_keep_metadata:
            return
        for tab in tabs:
            tid = tab.get("tabId")
            if (not isinstance(tid,int) or tid==self.tab_id or tab.get("borrowed") is not False
                    or tab.get("active") is not False or tab.get("keep") or not self._page_key(tab.get("url"))):
                continue
            # Legacy close_tab operates on the session cursor. Select the exact
            # tab without focusing it and also pass its ID to target-aware daemons.
            try:
                selected = self._command("attach_tab",{"tabId":tid})
                if (selected.get("tabId") != tid or selected.get("borrowed") is not False
                        or not self._page_key(selected.get("url"))):
                    continue
                current = self._command("list_tabs").get("tabs",[])
                removable = next((row for row in current if row.get("tabId")==tid),{})
                if (not self.known_keep_metadata or removable.get("active") is not False or removable.get("borrowed") is not False
                        or removable.get("keep") or not self._page_key(removable.get("url"))):
                    continue
                reply = self._command("close_tab",{"tabId":tid})
                if not reply.get("success"):
                    raise BrowserError("bridge_error","无法关闭本次会话的闲置职位列表标签页")
            finally:
                selected = self._command("attach_tab",{"tabId":self.tab_id})
                if selected.get("tabId") != self.tab_id or selected.get("borrowed") is not False:
                    raise BrowserError("stale_page","清理闲置页面后无法确认原专用标签页")

    def _verified_page(self, *, require_cards=False, allow_empty=False, search_shell=False):
        tab = self._owned_tab()
        checks = self.timing["landing_checks"] if require_cards else 1
        for attempt in range(checks):
            page = self._op("inspect")
            if self.expected_user and not page["user"]:
                if attempt + 1 < checks:
                    time.sleep(self.timing["landing_poll_seconds"])
                    continue
                raise BrowserError("account_unverified", ACCOUNT_EVIDENCE_NEEDED)
            if not require_cards or page["rows"] or (allow_empty and page["empty"]):
                self._owned_tab(tidy=True)
                return {**tab,**page,"workId":self.work_id}
            if attempt+1 < checks:
                time.sleep(self.timing["landing_poll_seconds"])
        if search_shell and self.allow_unloaded_search:
            # Only source discovery can bind a blank shell. The caller validates
            # its account, route and selected filters before parking the source.
            self._owned_tab(tidy=True)
            return {**tab, **page, "workId": self.work_id, "list_unloaded": True}
        raise BrowserError("empty_list","已定位到目标页，但连续检查仍未找到岗位卡片，无法继续当前步骤")

    def close_idle_source(self, source, account, *, release_current=False, account_witness=None):
        """Release an idle tab by its binding and verify disappearance from the whole browser."""
        tid = source["tab_id"]
        url = self._page_key(source["url"])
        if (not self.tab_id or type(tid) is not int or (tid == self.tab_id and not release_current) or not url
                or not account or self.expected_user != account or self.session != source["session"]):
            return False

        def disposable(tab):
            return (tab.get("tabId") == tid and tab.get("borrowed") is False
                    and tab.get("active") is False
                    and (self.known_keep_metadata or "keep" in tab) and not tab.get("keep")
                    and self._page_key(tab.get("url")) == url)

        def still_idle():
            rows = self._command("list_browser_tabs", passive=True).get("tabs", [])
            return (any(row.get("tabId") == tid and row.get("active") is False
                        and self._page_key(row.get("url")) == url for row in rows)
                    and any(disposable(tab) for tab in self._command("list_tabs", passive=True).get("tabs", [])))

        owned = self._command("list_tabs").get("tabs")
        if not isinstance(owned, list):
            raise BrowserError("bridge_error", "无法核实本会话的标签列表。")
        if self.listing_can_consume_keep and any(tab.get("tabId") == tid for tab in owned):
            # Neither an apparently blank keep nor another inspect is proof at close time.
            return False
        if not any(disposable(tab) for tab in owned):
            if source.get("created_in_round") and all(tab.get("tabId") != tid for tab in owned):
                # A previous close may have succeeded just before checkpointing.
                visible = self._command("list_browser_tabs").get("tabs")
                return isinstance(visible, list) and all(tab.get("tabId") != tid for tab in visible)
            return False
        current = (self.tab_id, self.borrowed_tab, self.expected_url, self.page_filters)
        try:
            attached = self._command("attach_tab", {"tabId": tid})
            if (attached.get("tabId") != tid or attached.get("borrowed") is not False or
                    self._page_key(attached.get("url")) != url):
                return False
            self.tab_id, self.borrowed_tab, self.expected_url = tid, None, url
            self.page_filters = source.get("applied_filters") or []
            try:
                page = self._op("inspect")
            except BrowserError as exc:
                if exc.code in {"wrong_landing", "page_filter_unverified"}:
                    return False  # The old list has changed since its original review.
                raise
            if (not page.get("user") and account_witness and account_witness.get("session") == self.session
                    and account_witness.get("tab_id") != tid and self._page_key(account_witness.get("url"))):
                # An exact, freshly-created list can fail to expose its account.
                # A bound peer may witness disposal only. Read it by ID without
                # attaching it or moving the WebBridge cursor off the tab to close.
                self.tab_id = account_witness["tab_id"]
                self.expected_url = self._page_key(account_witness["url"])
                self.page_filters = []
                try:
                    observed = self._op("inspect", {"identityOnly": True})
                    if self._page_key(observed.get("target_url")) != self.expected_url:
                        return False
                    self._check_bound_account(observed.get("user"))
                except BrowserError as exc:
                    if not getattr(exc, "incident_tab", None):
                        exc.incident_tab = self.tab_id
                    raise
                finally:
                    self.tab_id, self.expected_url = tid, url
            else:
                self._check_bound_account(page.get("user"))
            if self._page_key(page.get("target_url")) != url or not still_idle():
                return False
            # attach_tab selects the legacy cursor; the ID also targets newer daemons.
            closed = self._command("close_tab", {"tabId": tid})
            rows = self._command("list_browser_tabs").get("tabs")
            return (closed.get("success") is True and closed.get("closed") is True and isinstance(rows, list)
                    and all(tab.get("tabId") != tid for tab in rows))
        except BrowserError as exc:
            if exc.code != "bridge_error":
                raise
            # A user can close the idle tab between enumeration and attach.
            # Ignore only confirmed disappearance; extension/transport errors
            # or a tab transferred out of this session still need attention.
            for command in ("list_tabs", "list_browser_tabs"):
                rows = self._command(command).get("tabs")
                if (not isinstance(rows, list) or not any(row.get("tabId") == current[0] for row in rows)
                        or any(row.get("tabId") == tid for row in rows)):
                    raise
            return False
        finally:
            self.tab_id, self.borrowed_tab, self.expected_url, self.page_filters = current
            if self.tab_id != tid:
                selected = self._command("attach_tab", {"tabId": self.tab_id})
                if selected.get("tabId") != self.tab_id or self._page_key(selected.get("url")) != self.expected_url:
                    raise BrowserError("stale_page", "收起旧页后无法核实当前来源标签和地址。")

    def resume(self):
        page = self._verified_page()
        self.expected_url = page["target_url"]
        return page

    def recover_list_tab(self, tab_id, source_url, *, pending_filters=None, keyword=None, create_tab=None):
        """Recover a lost session binding without navigating any surviving tab."""
        url = self._page_key(source_url)
        if type(tab_id) is not int or tab_id <= 0 or not url:
            raise BrowserError("wrong_landing", "断点缺少可核实的原标签或列表地址")
        owned = self._command("list_tabs").get("tabs")
        visible = self._command("list_browser_tabs").get("tabs")
        if not isinstance(owned, list) or not isinstance(visible, list):
            raise BrowserError("bridge_error", "无法确认原标签是否已关闭")
        boss = [t for t in visible if (urlsplit(t.get("url") or "").hostname or "").split(".")[-2:] == ["zhipin", "com"]]
        active = [t for t in boss if t.get("active")]
        self._check_challenge_urls(active + owned)
        matches = [t for t in visible if t.get("tabId") == tab_id]
        session_tab = next((t for t in owned if t.get("tabId") == tab_id), None)
        if session_tab and (not matches or session_tab.get("borrowed") is not True):
            raise BrowserError("stale_page", "原标签仍登记在本会话，须先核对其当前状态")
        if matches:
            self._check_challenge_urls(matches)
            live = self._page_key(matches[0].get("url"))
            if len(matches) != 1 or not live:
                raise BrowserError("wrong_landing", "离开原会话的标签仍存在，现场并非登记的原列表")
            if live != url:
                if not pending_filters:
                    raise BrowserError("wrong_landing", "原标签仍存在，其地址与已登记的列表不同")
                # Only preflight the route here. restore_filters must still prove
                # the city from the live UI, the account and every selected facet.
                live_city = parse_qs(urlsplit(live).query).get("city", [None])[0]
                delta = self._filter_route(live, url, keyword, explicit_city=live_city)
                if not delta <= {item.get("query_key") for item in pending_filters}:
                    raise BrowserError("wrong_landing", "原标签的网址有本轮筛选以外的变化")
        # A challenge or account switch in the foreground or a retained handoff
        # must be observed before creating any new list in this session.
        for tab in {t["tabId"]: t for t in active + [t for t in owned if t.get("keep") == "handoff"]}.values():
            if self._page_key(tab.get("url")):
                self.tab_id, self.expected_url, self.page_filters = tab["tabId"], self._page_key(tab["url"]), []
                selected = self._command("attach_tab", {"tabId": self.tab_id})
                if selected.get("tabId") != self.tab_id or self._page_key(selected.get("url")) != self.expected_url:
                    raise BrowserError("wrong_landing", "恢复前核对的现场页面已改变")
                page = self._op("inspect")
                if self.expected_user:
                    self._check_bound_account(page.get("user"))
        self.expected_url, self.page_filters, self.pending_filter_page = url, [], None
        if matches:
            tab = self._command("attach_tab", {"tabId": tab_id})
            if tab.get("tabId") != tab_id or self._page_key(tab.get("url")) != live:
                raise BrowserError("wrong_landing", "恢复原标签归属时登记地址已变化")
            self.tab_id = self.borrowed_tab = tab_id
            self.created_tab_id = None
        else:
            allocate = create_tab or getattr(self, "allocate_list_tab", None)
            if create_tab:
                tab = create_tab(url)
            elif allocate:
                tab = allocate(url, missing=tab_id)
            else:
                tab = self._command("navigate", {"url": url, "newTab": True, "group_title": "boss-submit 求职"})
            tid = tab.get("tabId")
            existing = {t.get("tabId") for t in owned + visible}
            if (type(tid) is not int or tid <= 0 or tid == tab_id or
                    tid in existing and not (allocate and tab.get("resumed_allocation") is True)):
                raise BrowserError("stale_page", "重开登记来源时未获得可确认的新标签")
            self.tab_id = self.created_tab_id = tid
            self.borrowed_tab = None

    def attach_current(self):
        """Borrow the foreground BOSS list, or the only matching list across windows."""
        tabs = self._command("list_browser_tabs").get("tabs", [])
        active_boss = [t for t in tabs if t.get("active") and
                       (urlsplit(t.get("url") or "").hostname or "").split(".")[-2:] == ["zhipin","com"]]
        candidates = active_boss or [t for t in tabs if self._page_key(t.get("url"))]
        if len(candidates) != 1:
            raise BrowserError("stale_page","请将一个 BOSS 职位列表置于 Chrome 前台后重试")
        tid = candidates[0]["tabId"]
        result = self._command("attach_tab", {"tabId":tid})
        if result.get("tabId") != tid:
            raise BrowserError("stale_page","WebBridge 未能绑定所选职位标签页")
        self.tab_id = tid
        self.borrowed_tab = tid
        return self.resume()

    def verify_current_account(self, *, incident_tab_ids=()):
        """Read live safety and identity evidence without adopting a different discovery source."""
        visible = self._command("list_browser_tabs").get("tabs")
        owned = self._command("list_tabs").get("tabs")
        if not isinstance(visible, list) or not isinstance(owned, list):
            raise BrowserError("bridge_error", "WebBridge 未返回可核实的现有标签列表")
        boss = [tab for tab in visible if
                (urlsplit(tab.get("url") or "").hostname or "").split(".")[-2:] == ["zhipin", "com"]]
        self._check_challenge_urls(boss)
        retained = set(incident_tab_ids)
        retained.update(tab.get("tabId") for tab in owned if tab.get("keep") == "handoff")
        previous = [tab for tab in boss if tab.get("tabId") in retained]
        active = [tab for tab in boss if tab.get("active")]
        candidates = active or previous or [tab for tab in boss if self._page_key(tab.get("url"), account_page=True)]
        if not candidates or (not active and len(candidates) != 1):
            raise BrowserError("stale_page", "原异常标签无法单独确认。请将该账号的 BOSS 职位列表、公司列表或首页置于前台再重验。")
        current = candidates[0]
        # Chrome can expose one active tab per window. Every foreground witness must agree.
        required_ids = {tab["tabId"] for tab in candidates}
        tabs = {t["tabId"]: t for t in [*previous, *candidates]}
        saved = self.tab_id, self.expected_url, self.page_filters, self.work_id
        expected = self.expected_user
        try:
            for tid, tab in tabs.items():
                address = self._page_key(tab.get("url"), account_page=True)
                if not address:
                    raise BrowserError("wrong_landing", "平台验证涉及的现有页面尚未回到可核实账号的 BOSS 页面。")
                selected = self._command("attach_tab", {"tabId": tid})
                if selected.get("tabId") != tid or self._page_key(selected.get("url"), account_page=True) != address:
                    raise BrowserError("stale_page", "当前平台状态核验期间，标签或列表地址发生变化。")
                self.tab_id, self.expected_url, self.page_filters = tid, address, []
                page = self._op("inspect", {"identityOnly": True})
                if self._page_key(page.get("target_url"), account_page=True) != address:
                    raise BrowserError("wrong_landing", "当前账号与限制证据并非来自所选的原页面。")
                user = page.get("user")
                if not user:
                    if tid not in required_ids:
                        # The old page was checked for a remaining challenge. Only the selected
                        # current page supplies the replacement account evidence.
                        continue
                    raise BrowserError("account_unverified", "当前 BOSS 页面缺少可核实的账号标识。")
                if expected and user != expected:
                    raise BrowserError("account_mismatch", "当前职位列表与待核验账号不一致。")
                expected = user
                if tid == current["tabId"]:
                    observed = dict(page, tabId=tid)
            return observed
        finally:
            self.tab_id, self.expected_url, self.page_filters, self.work_id = saved

    def attach_source(self, source_url, source_tab_id=None):
        """Bind the recorded BOSS list without navigating or using foreground focus as evidence."""
        expected = self._page_key(source_url)
        if (source_url is not None and not expected) or (source_tab_id is not None and
                (not expected or type(source_tab_id) is not int or source_tab_id <= 0)):
            raise BrowserError("wrong_landing", "审批中的来源不是有效的 BOSS 列表地址或标签编号")
        tabs = self._navigation_tabs(all_boss=True)
        if source_tab_id is not None:
            tabs = [tab for tab in tabs if tab.get("tabId") == source_tab_id]
            self._check_challenge_urls(tabs)
        matches = [tab for tab in tabs if self._page_key(tab.get("url")) and
                   (not expected or self._page_key(tab["url"]) == expected)]
        if len(matches) != 1:
            if not expected:
                raise BrowserError("wrong_landing", "审批缺少来源地址，无法确认唯一的 BOSS 职位列表；请重新读取该岗位")
            detail = "有多个相同来源的列表，需在原标签重新读取并审批" if matches else "审批的原列表已关闭或筛选条件已改变"
            raise BrowserError("wrong_landing", detail)
        tid = matches[0]["tabId"]
        expected = self._page_key(matches[0]["url"])
        selected = self._command("attach_tab", {"tabId": tid})
        if selected.get("tabId") != tid or self._page_key(selected.get("url")) != expected:
            raise BrowserError("wrong_landing", "绑定时原列表或标签编号发生变化")
        self.tab_id = self.borrowed_tab = tid
        self.expected_url = expected
        return self.resume()

    def diagnostics(self, *, screenshot=None, snapshot=False):
        self._owned_tab()
        selected = self._command("attach_tab", {"tabId":self.tab_id})
        if selected.get("tabId") != self.tab_id:
            raise BrowserError("stale_page","无法确认待诊断的职位页")
        result = {}
        if snapshot:
            result["snapshot"] = self._command("snapshot",{"tabId":self.tab_id,"format":"aria","max_chars":60000})
        if screenshot:
            result["screenshot"] = self._command("screenshot",{"tabId":self.tab_id,"format":"png","path":str(screenshot)})
        return result

    def check_profile(self, page, profile, *, search=False):
        user = str(page.get("user") or "").strip()
        expected = str(profile.get("user_name") or "").strip()
        if not user:
            raise BrowserError("account_unverified", ACCOUNT_EVIDENCE_NEEDED)
        if (self.expected_user and user != self.expected_user) or (expected and user != expected):
            raise BrowserError("account_mismatch","Chrome 中登录的 BOSS 账号与当前任务的账号不匹配")
        self.expected_user = user
        # A recommendation label describes the user's current BOSS intent. Only a
        # requested search filter can be compared to the list URL. Work locations
        # are evaluated separately for each card and JD.
        code = search_city_code(profile) if search else ""
        current = str(page.get("city_code") or "")
        if code and code != current:
            raise BrowserError("city_mismatch","当前搜索页的城市编码与本轮指定的搜索城市不一致")
        page["city_verified"] = bool(code and current == code)
        return page

    def _filter_checkpoint(self, base, filters, city_transition=None):
        marker = {"tabId": self.tab_id, "borrowed": self.borrowed_tab == self.tab_id, "base_url": base,
                  "applied_filters": [dict(item) for item in filters]}
        if self.created_tab_id == self.tab_id:
            marker["created"] = True
        if self.expected_user:
            marker["account_name"] = self.expected_user
        if city_transition:
            marker["city_transition"] = dict(city_transition)
        if self.pending_filter_page != marker:
            self.pending_filter_page = marker
            callback = getattr(self, "on_filter_pending", None)
            if callback:
                callback(marker)

    def _filter_route(self, actual, base, keyword, *, explicit_city=None):
        canonical = self._page_key(actual)
        if not canonical or not base:
            raise BrowserError("wrong_landing", "无法核实筛选中的职位列表地址")
        parts = urlsplit(canonical)
        params = parse_qs(parts.query, keep_blank_values=True)
        original = urlsplit(base)
        previous = parse_qs(original.query, keep_blank_values=True)
        city_added = (keyword is not None and explicit_city and "city" not in previous
                      and params.get("city") == [explicit_city])
        if (parts.path != original.path or params.get("query") != previous.get("query")
                or (keyword is not None and params.get("query") != [keyword])
                or (keyword is None and urlsplit(actual).path.rstrip("/") != urlsplit(self.plan["urls"]["recommend"]).path)
                or (params.get("city") != previous.get("city") and not city_added)):
            raise BrowserError("wrong_landing", "筛选操作中的页面类型、关键词或城市与本轮入口不符")
        return {key for key in set(params) | set(previous) if params.get(key) != previous.get(key)
                and not (key == "city" and city_added)}

    def restore_filters(self, profile, keyword, page_filters, *, source_url=None):
        """Configure the registered tab under a scoped URL allowance, then pin its final URL."""
        base = self._page_key(source_url or self.expected_url)
        if not base or not page_filters:
            raise BrowserError("page_filter_unverified", "缺少可核实的来源或本轮筛选要求")
        filters = [dict(item) for item in page_filters]
        base_params = parse_qs(urlsplit(base).query, keep_blank_values=True)
        self._owned_tab()
        self.page_filters = []
        saved = self.pending_filter_page or {}
        if saved and (saved.get("tabId") != self.tab_id or saved.get("base_url") != base
                      or saved.get("account_name") and self.expected_user and saved["account_name"] != self.expected_user):
            raise BrowserError("wrong_landing", "待筛选标签、来源地址或账号与断点不符")
        transition = None
        registered = (saved.get("tabId") == self.tab_id and saved.get("base_url") == base and bool(self.expected_user)
                      and saved.get("account_name") == self.expected_user and saved.get("applied_filters") == filters)
        if registered:
            transition = saved.get("city_transition")
        self._filter_checkpoint(base, filters, transition)
        reserved = {"query", "city", *(key.casefold() for key in self.plan["urls"]["tracking_query_keys"])}

        def allowed_key(key):
            return isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", key) and key.casefold() not in reserved

        if any("query_key" in spec and not allowed_key(spec["query_key"]) for spec in filters):
            raise ValueError("筛选字段不能替换关键词、城市、跟踪字段或无效参数名")
        deadline = time.monotonic() + self.timing["page_ready_seconds"]
        actions = set()
        last_click = None
        stable_url = None
        while True:
            page = self._op("filter_state", {"filters": filters, "filterBase": base})
            if not page.get("user"):
                if time.monotonic() >= deadline:
                    raise BrowserError("account_unverified", ACCOUNT_EVIDENCE_NEEDED)
                time.sleep(self.timing["panel_poll_seconds"])
                continue
            self.check_profile(page, profile, search=keyword is not None)
            states = page["states"]
            if len(states) != len(filters):
                raise BrowserError("page_filter_unverified", "筛选控件回报不完整")
            context = page.get("filter_context") or {}
            city_witness = (bool(keyword) and context.get("keyword") == keyword and bool(context.get("city_name"))
                            and re.fullmatch(r"[0-9]+", str(context.get("city_code") or "")))
            explicit_city = None
            live_params = parse_qs(urlsplit(page["url"]).query, keep_blank_values=True)
            if isinstance(transition, dict) and transition.get("observed") and "city" not in live_params:
                raise BrowserError("wrong_landing", "已核实的搜索城市从筛选网址消失")
            if last_click and self._page_key(page["url"]) != last_click[1]:
                index, before = last_click
                if states[index]["state"] in {"available", "closed", "panel_closed", "missing"}:
                    # A SPA can change the URL before replacing the controls. Only
                    # wait for the exact click's field and independently observed city.
                    city = (context["city_code"] if city_witness and transition
                            and transition.get("acted") and transition.get("context") == context else None)
                    delta = self._filter_route(page["url"], before, keyword, explicit_city=city)
                    field = filters[index].get("query_key") or states[index].get("key")
                    if len(delta) > 1 or (field and delta - {field}):
                        raise BrowserError("wrong_landing", "等待筛选跳转时发现其他查询字段发生变化")
                    if time.monotonic() >= deadline:
                        raise BrowserError("page_filter_unverified", f"筛选跳转后未能确认 {filters[index]['group']} / "
                                          f"{filters[index]['value']} ({states[index]['state']})")
                    time.sleep(self.timing["panel_poll_seconds"])
                    continue
            # A WebBridge operator can complete a pending selection without a
            # filter_choose receipt. The saved tab/account and selected controls,
            # search input and city model independently corroborate the live URL.
            observed_facet = any(live_params.get(key) != base_params.get(key) for spec, state in zip(filters, states)
                                 if (key := spec.get("query_key") or state.get("key")) and allowed_key(key))
            owned_landing = (self.created_tab_id == self.tab_id and self.borrowed_tab != self.tab_id
                             and not saved and not actions)
            if (((registered or owned_landing) and observed_facet or transition and transition.get("context") == context)
                    and city_witness and "city" in live_params
                    and all(state.get("state") == "selected" for state in states)
                    and (not transition or transition.get("context") == context)):
                explicit_city = context["city_code"]
            if "city" in live_params and city_witness and isinstance(transition, dict) and transition.get("acted") is True:
                index = transition.get("index")
                if (type(index) is int and 0 <= index < len(filters) and transition.get("context") == context
                        and transition.get("group") == filters[index]["group"] and transition.get("value") == filters[index]["value"]
                        and states[index].get("state") == "selected"):
                    # The skill's own click also provides a before/after witness.
                    before = self._page_key(transition.get("before"))
                    if before and "city" not in parse_qs(urlsplit(before).query, keep_blank_values=True):
                        before_delta = self._filter_route(before, base, keyword)
                        if before_delta <= {spec.get("query_key") for spec in filters}:
                            explicit_city = context["city_code"]
            changed = self._filter_route(page["url"], base, keyword, explicit_city=explicit_city)
            for spec, state in zip(filters, states):
                key = state.get("key")
                if key and allowed_key(key):
                    if spec.get("query_key") and spec["query_key"] != key:
                        raise BrowserError("page_filter_unverified", "界面筛选字段与本轮输入不一致")
                    spec["query_key"] = key
            unexpected = changed - {spec.get("query_key") for spec in filters}
            if unexpected:
                # Without a declared/observable key, learn only a single URL delta
                # immediately following our click on the exact selected option.
                if last_click is None or len(unexpected) != 1:
                    raise BrowserError("wrong_landing", "筛选网址有未核实的变化。请核对原列表和选项，使用可观察的筛选控件或提供已核实的 query_key。")
                index, before = last_click
                delta = self._filter_route(page["url"], before, keyword, explicit_city=explicit_city)
                inferred = next(iter(unexpected))
                if delta != unexpected or not allowed_key(inferred) or filters[index].get("query_key"):
                    raise BrowserError("wrong_landing", "筛选动作不能解释当前网址变化")
                if states[index].get("state") != "selected":
                    raise BrowserError("page_filter_unverified", "网址已变化，但无法确认目标选项已选中")
                filters[index]["query_key"] = inferred
            if explicit_city:
                transition = dict(transition or {}, context=context, observed=True)
            elif city_witness and not transition and "city" not in live_params:
                transition = {"context": context}
            self._filter_checkpoint(base, filters, transition)
            current = self._page_key(page["target_url"])
            pending = next((i for i, state in enumerate(states)
                            if state["state"] in {"available", "closed", "panel_closed"}), None)
            if pending is None:
                pending = next((i for i, state in enumerate(states)
                                if state["state"] not in {"selected","unapplied"}), None)
            if pending is None:
                pending = next((i for i, state in enumerate(states) if state["state"] == "unapplied"), None)
            if pending is None:
                if stable_url == current:
                    break
                stable_url = current
            else:
                stable_url = None
                action = states[pending]["state"]
                token = (pending, action)
                if action in {"panel_closed","closed","available","unapplied"} and token not in actions:
                    request = {"source_url": current, "filters": filters,
                               "index": pending, "action": action, "filterBase": base}
                    record_city = (city_witness and action in {"available","unapplied"}
                                   and "city" not in parse_qs(urlsplit(current).query, keep_blank_values=True))
                    if record_city:
                        request["filterContext"] = context
                        transition = {"index": pending, "group": filters[pending]["group"], "value": filters[pending]["value"],
                                      "before": current, "context": context, "acted": False}
                        self._filter_checkpoint(base, filters, transition)
                    result = self._op("filter_choose", request)
                    if action == "closed" and result.get("pointer"):
                        # Native pointer input opens the hover-only menu. The next
                        # observation must still find the requested visible option.
                        self._command("mouse_click", {"tabId": self.tab_id, "selector": result["pointer"],
                                                      "focus_emulation": True})
                        result = {"acted": True}
                    if result.get("acted"):
                        if record_city:
                            transition = dict(transition, acted=True)
                            self._filter_checkpoint(base, filters, transition)
                        actions.add(token)
                        if action == "available":
                            # Selection can close the menu. Allow reopening it once to verify.
                            actions.discard((pending, "closed"))
                            actions.discard((pending, "panel_closed"))
                        last_click = (pending, current) if action in {"available","unapplied"} else None
            if time.monotonic() >= deadline:
                missing = [f"{spec['group']} / {spec['value']} ({state['state']})" for spec, state in zip(filters, states)
                           if state["state"] != "selected"]
                note = ("筛选分组另有本轮未要求的选项，请在原标签核实并取消多选项后恢复。"
                        if any(s["state"] == "extra_selected" for s in states) else "请在原标签核实筛选条件后恢复。")
                route = "搜索页" if keyword is not None else "推荐页"
                raise BrowserError("page_filter_unverified", route + "：" + note + ("、".join(missing) or "等待最终地址稳定。"))
            time.sleep(self.timing["panel_poll_seconds"])
        self.expected_url = current
        self.page_filters = filters
        discovery_shell = keyword is not None or self.allow_unloaded_recommendation
        page = self._verified_page(require_cards=True, allow_empty=True, search_shell=discovery_shell)
        self.check_profile(page, profile, search=keyword is not None)
        self.pending_filter_page = None
        return dict(page, applied_filters=filters, borrowed=self.borrowed_tab == self.tab_id)

    def return_to_source(self, profile, keyword, source_url, source_tab_id, page_filters=None, *, known_url=None):
        """Revisit only the registered tab/URL of a previously reviewed candidate."""
        source = self._page_key(source_url)
        if not source or type(source_tab_id) is not int or source_tab_id <= 0 or not self.expected_user:
            raise BrowserError("wrong_landing", "回访岗位缺少原列表、标签编号或已核实的账号")
        tabs = self._navigation_tabs(all_boss=True)
        visit_lookup = getattr(self, "saved_visit", None)
        if self.tab_id is not None and self.tab_id != source_tab_id:
            prior = visit_lookup(self.tab_id) if visit_lookup else None
            prior_tab = next((tab for tab in tabs if tab.get("tabId") == self.tab_id), None)
            if prior and prior_tab is None:
                # The old page has disappeared. Its saved job/receipt remains in the
                # checkpoint. The independent destination must still verify its own account.
                self.tab_id = self.borrowed_tab = self.expected_url = None
            elif prior and not self._page_key(prior_tab.get("url")):
                self._verify_saved_visit(prior, self.tab_id)
            else:
                previous = self._verified_page()
                self._check_bound_account(previous.get("user"))
        matches = [tab for tab in tabs if tab.get("tabId") == source_tab_id]
        if len(matches) != 1:
            raise BrowserError("stale_page", "岗位原标签页已关闭，无法核实原来源")
        self._check_challenge_urls(matches)
        live = self._page_key(matches[0].get("url"))
        visit = visit_lookup(source_tab_id) if visit_lookup else None
        if not live:
            if not visit or visit["job"].get("source_url") != source or visit.get("account") != self.expected_user:
                raise BrowserError("wrong_landing", "岗位原标签已离开职位列表")
            if visit["pending_receipt"]:
                raise BrowserError("stale_job", "归档岗位的发送回执尚待核对，保留此页现场。")
            self._verify_saved_visit(visit, source_tab_id)
            if self._command("navigate", {"tabId": source_tab_id, "url": source}).get("tabId") != source_tab_id:
                raise BrowserError("stale_page", "归档岗位未回到登记的任务标签。")
            return self._verify_returned_list(profile, keyword, source, page_filters, visit)
        can_restore = False
        if live != source and page_filters:
            try:
                delta = self._filter_route(matches[0]["url"], source, keyword)
                can_restore = delta <= {f.get("query_key") for f in page_filters}
            except BrowserError:
                pass
        navigate_back = live != source and not can_restore
        if navigate_back and live != self._page_key(known_url or (
                self.expected_url if self.tab_id == source_tab_id else None)):
            raise BrowserError("wrong_landing", "原标签的现场地址与本轮登记的页面均不符")
        selected = self._command("attach_tab", {"tabId": source_tab_id})
        if selected.get("tabId") != source_tab_id or self._page_key(selected.get("url")) != live:
            raise BrowserError("wrong_landing", "回访岗位时原标签或其来源发生变化")
        self.tab_id = source_tab_id
        self.borrowed_tab = None if selected.get("borrowed") is False else source_tab_id
        self.page_filters = []
        self.expected_url = live
        if navigate_back:
            if self.borrowed_tab is not None:
                raise BrowserError("wrong_landing", "借用的原标签已切换到其他列表")
            self._check_bound_account(self._verified_page().get("user"))
            info = self._command("navigate", {"tabId": source_tab_id, "url": source})
            if info.get("tabId") != source_tab_id:
                raise BrowserError("stale_page", "回访原列表时标签编号发生变化")
        return self._verify_returned_list(profile, keyword, source, page_filters, visit)

    def _verify_returned_list(self, profile, keyword, source, page_filters, visit):
        self.expected_url = source
        if page_filters:
            page = self.restore_filters(profile, keyword, page_filters, source_url=source)
        else:
            page = self._verified_page(require_cards=True, allow_empty=True, search_shell=keyword is not None)
            self.check_profile(page, profile, search=keyword is not None)
        if self._page_key(page.get("target_url")) != source:
            raise BrowserError("wrong_landing", "原岗位的最终列表筛选条件未能复原")
        if visit and not visit["pending_receipt"]:
            self._check_bound_account(page.get("user"))
            self.checkpoint_saved_visit(visit["job"], False)
        return dict(page, borrowed=self.borrowed_tab == self.tab_id)

    def _verify_saved_visit(self, visit, tid):
        job = visit["job"]
        link = self.saved_detail_url(job)
        if (not link or link != job.get("recheck_detail_url") or tid != job.get("source_tab_id")
                or visit.get("account") != self.expected_user):
            raise BrowserError("job_identity_unverified", "归档详情断点与来源不符。")
        attached = self._command("attach_tab", {"tabId": tid})
        if attached.get("tabId") != tid or attached.get("borrowed") is not False or attached.get("url") != link:
            raise BrowserError("wrong_landing", "现场标签、所有权或详情网址与已登记岗位不符。")
        self.tab_id, self.borrowed_tab, self.expected_url = tid, None, job["source_url"]
        self._active_saved_url = link
        try:
            fresh = self._op("detail", job)
        finally:
            self._active_saved_url = None
        self._check_bound_account(fresh.get("account_name"))
        if (fresh.get("ready") is not True or fresh.get("jobId") != job["jobId"] or fresh.get("detail_url") != link
                or fresh.get("identity_basis") != "saved_link_id_title_company"):
            raise BrowserError("job_identity_unverified", "现场详情未能确认原岗位 ID、名称和公司，保留原页。")

    def open(self, profile, keyword=None, *, prefer_current=True, page_filters=None):
        urls = self.plan["urls"]
        url = urls["recommend"] if keyword is None else search_url(self.plan, profile, keyword)
        recovering_allocation = getattr(self, "pending_list_allocation", False)
        prefer_recommendation = keyword is None and prefer_current and not recovering_allocation
        if self.tab_id is None and not recovering_allocation:
            self._restore_owned_tab(url)
        page = None
        if self.tab_id is not None:
            if prefer_recommendation and page_filters:
                original = self._owned_tab()
                if self._is_recommendation(original.get("url"), page_filters):
                    self._navigation_tabs()
                    return self.restore_filters(profile, None, page_filters,
                                                source_url=self.expected_url or original["url"])
            # Leaving a source needs account, route and platform checks. Its old
            # selected controls are required again only if that source is read.
            bound_filters = self.page_filters
            bound_url = self.expected_url
            if bound_url and bound_filters:
                original = self._owned_tab()
                self._check_challenge_urls([original])
                current = self._page_key(original.get("url"))
                if current != bound_url:
                    old_keyword = parse_qs(urlsplit(bound_url).query).get("query", [None])[0]
                    delta = self._filter_route(original.get("url"), bound_url, old_keyword)
                    if not delta <= {f.get("query_key") for f in bound_filters}:
                        raise BrowserError("wrong_landing", "离开来源前发现未经本轮登记的地址变化")
                    self.expected_url = current
            self.page_filters = []
            try:
                page = self._verified_page()
            finally:
                self.page_filters = bound_filters
                self.expected_url = bound_url
            if prefer_recommendation and self._is_recommendation(page["url"]) and not (page["rows"] or page["empty"]):
                page = self._verified_page(require_cards=True, allow_empty=True)
            self.check_profile(page, profile)
        tabs = self._navigation_tabs()
        if prefer_recommendation:
            previous = self.tab_id
            self._attach_recommendation(tabs, page_filters)
            if self.tab_id != previous:
                # The outgoing search tab was verified above. This recommendation
                # tab must establish its own filters before it becomes a source.
                self.page_filters = []
                page = self._verified_page(require_cards=not page_filters, allow_empty=True)
                self.check_profile(page, profile)
            if page and self._is_recommendation(page["url"], page_filters):
                if page_filters:
                    return self.restore_filters(profile, None, page_filters, source_url=page["target_url"])
                self.expected_url = page["target_url"]
                self.page_filters = []
                return {**page, "borrowed": self.borrowed_tab == self.tab_id}
        if self.tab_id is not None and self.borrowed_tab != self.tab_id and not self.retain_source_tabs:
            args = {"tabId":self.tab_id,"url":url}
        else:
            args = {"url":url,"newTab":True,"group_title":"boss-submit 求职"}
        if args.get("newTab") and getattr(self, "allocate_list_tab", None):
            info = self.allocate_list_tab(url)
        else:
            info = self._command("navigate", args)
        if not args.get("newTab") and info.get("tabId") != self.tab_id:
            raise BrowserError("stale_page", "导航返回了与原任务不同的标签页")
        self.tab_id = info["tabId"]
        self.page_filters = []
        if args.get("newTab"):
            self.borrowed_tab = None
            self.created_tab_id = self.tab_id
        if page_filters:
            return self.restore_filters(profile, keyword, page_filters, source_url=url)
        # Use the previous binding up to navigation, and the requested new one
        # thereafter. Never silently adopt an unexpected landing after redirect.
        self.expected_url = self._page_key(url)
        deadline = time.monotonic() + self.timing["page_ready_seconds"]
        while True:
            page = self._op("inspect")
            ready = page["rows"] or page["empty"]
            if ready and page["user"]:
                break
            if time.monotonic() >= deadline:
                if not ready and keyword is not None and self.allow_unloaded_search and page["user"]:
                    page["list_unloaded"] = True
                    break
                if ready or not page["user"]:
                    raise BrowserError("account_unverified", ACCOUNT_EVIDENCE_NEEDED)
                raise BrowserError("selector_broken", "页面未显示职位列表或无结果提示。"+page["diagnostic"][:160])
            time.sleep(self.timing["panel_poll_seconds"])
        self.check_profile(page, profile, search=keyword is not None)
        self._owned_tab(tidy=True)
        return {**info, **page, "workId":self.work_id}

    def _is_recommendation(self, url, page_filters=None):
        parts = urlsplit(url or "")
        configured = urlsplit(self.plan["urls"]["recommend"])
        if not self._page_key(url) or parts.path.rstrip("/") != configured.path.rstrip("/"):
            return False
        params = parse_qs(parts.query, keep_blank_values=True)
        required = parse_qs(configured.query, keep_blank_values=True)
        if any(params.get("query", [])) and "query" not in required:
            return False
        ignored = set(self.plan["urls"]["tracking_query_keys"])
        ignored.update(f["query_key"] for f in page_filters or [] if "query_key" in f
                       and f["query_key"] not in {"query", "city"})
        return all(sorted(params.get(key, [])) == sorted(values)
                   for key, values in required.items() if key not in ignored)

    def _check_challenge_urls(self, tabs):
        for tab in tabs:
            parts = urlsplit(tab.get("url") or "")
            path = parts.path.lower()
            if any(p in path for p in self.plan["urls"]["verification_paths"]):
                exc = BrowserError("risk_control", "当前 BOSS 页面要求平台验证，请先人工处理")
            elif parts.hostname in ("login.zhipin.com", "passport.zhipin.com") or any(p in path for p in self.plan["urls"]["login_paths"]):
                exc = BrowserError("auth_fail", "当前 BOSS 页面需要登录，请先人工处理")
            else:
                continue
            exc.incident_tab = tab.get("tabId")
            if type(exc.incident_tab) is int and (callback := getattr(self, "on_challenge_tab", None)):
                callback(exc.incident_tab)
            raise exc

    def _navigation_tabs(self, *, all_boss=False):
        """Observe foreground BOSS verification/login before selecting a working list."""
        tabs = self._command("list_browser_tabs").get("tabs", [])
        boss = [tab for tab in tabs if (urlsplit(tab.get("url") or "").hostname or "").split(".")[-2:] == ["zhipin", "com"]]
        active = [tab for tab in boss if tab.get("active")]
        if not active and len(boss) == 1 and boss[0].get("active") is None:
            active = boss
        self._check_challenge_urls(active)
        return boss if all_boss else (active or boss)

    def _attach_recommendation(self, tabs, page_filters=None):
        candidates = [tab for tab in tabs if self._is_recommendation(tab.get("url"), page_filters)]
        if len(candidates) > 1:
            if not any(tab.get("active") for tab in candidates) and any(tab["tabId"] == self.tab_id for tab in candidates):
                return
            raise BrowserError("stale_page", "有多个 BOSS 推荐页，请选中本轮已设置求职意向及筛选条件的列表")
        if candidates:
            tid = candidates[0]["tabId"]
            original = self._page_key(candidates[0]["url"])
            if tid == self.tab_id:
                if self.expected_url and self.expected_url != original:
                    raise BrowserError("wrong_landing", "已绑定的职位列表在读取期间更改了筛选条件")
                return
            selected = self._command("attach_tab", {"tabId": tid})
            if selected.get("tabId") != tid or self._page_key(selected.get("url")) != original:
                raise BrowserError("stale_page", "所选推荐页在绑定时已变化，请重新核对")
            self.tab_id = tid
            self.borrowed_tab = None if selected.get("borrowed") is False else tid
            self.expected_url = original

    def surface(self, focus=None):
        """One guarded DOM observation establishes list readiness and returns its current cards."""
        self._owned_tab()
        request = {"focusId": str(focus["jobId"]), "focusTitle": focus.get("title")} if focus and focus.get("jobId") else {}
        for attempt in range(self.timing["landing_checks"]):
            try:
                observation = self._op("cards", request)
                if self.expected_user or getattr(self, "card_screening", False):
                    self._check_bound_account(observation.get("account_name"))
            except BrowserError as exc:
                if exc.code != "account_unverified" or attempt + 1 == self.timing["landing_checks"]:
                    raise
            else:
                if observation.get("total_rows") or observation["jobs"] or observation.get("unidentified") or observation.get("empty"):
                    self._owned_tab(tidy=True)
                    mounted = observation.get("mounted_ids")
                    if (focus and mounted and not observation.get("unidentified") and self.expected_user and self.expected_url
                            and self._page_key(observation.get("source_url")) == self.expected_url
                            and focus["jobId"] not in mounted):
                        exc = MissingCardError.from_rows(focus, observation["jobs"])
                        exc.position = observation.get("position")
                        exc.mounted_ids = frozenset(mounted)
                        raise exc
                    return [dict(card, source_tab_id=self.tab_id) for card in observation["jobs"]]
            if attempt + 1 < self.timing["landing_checks"]:
                time.sleep(self.timing["landing_poll_seconds"])
        raise BrowserError("empty_list", "已定位到目标页，但连续检查仍未找到岗位卡片，无法继续当前步骤")

    def list_page(self):
        return self._verified_page(require_cards=True,allow_empty=True)

    def align_card(self, job, *, allow_rebind=True):
        """Recover a moved card's position while retaining its original job ID."""
        rows = self.surface(focus=job)
        same_id = [row for row in rows if job.get("jobId") and str(row["jobId"]) == str(job["jobId"])]
        if not same_id:
            raise MissingCardError.from_rows(job, rows)
        if len({(display_name_key(row.get("title")), display_name_key(row.get("company"))) for row in same_id}) > 1:
            raise BrowserError("job_identity_unverified","同一岗位 ID 在当前列表对应多条相互冲突的卡片")
        match = next((r for r in same_id if r["page_order"]==job.get("page_order")),same_id[0])
        if job.get("source_url") and self._page_key(job["source_url"]) != match.get("source_url"):
            raise BrowserError("wrong_landing","当前岗位卡的来源与登记的职位页不一致")
        if any(job.get(k) and display_name_key(job[k]) != display_name_key(match.get(k)) for k in ("title", "company")):
            raise BrowserError("job_identity_unverified","该 ID 的职位或公司与登记的卡片不一致")
        aligned = {**job, **match, "page_index":match["page_order"]+1}
        if getattr(self, "card_screening", False):
            aligned["card_evidence"] = {
                k: v for k, v in match.get("card_evidence", {}).items()
                if all(row.get("card_evidence", {}).get(k) == v for row in same_id)}
        return aligned

    def _check_bound_account(self, actual):
        if not actual or not self.expected_user:
            raise BrowserError("account_unverified", "缺少已绑定的登录账号，无法核实当前职位页")
        if actual != self.expected_user:
            raise BrowserError("account_mismatch", "当前职位页账号与本轮已绑定账号不一致")

    def collect(self, seen_ids, batch_state, *, loaded_only=False):
        """Return every distinct newly visible job before scrolling can recycle its card."""
        self._owned_tab()
        seen = set(map(str, seen_ids))
        state = dict(batch_state)
        known_unknowns = set(state.get("unidentified_keys", []))
        unidentified = []
        total = int(state.get("total_scrolls", 0))
        timing = self.timing
        last_window = None
        stable = 0
        empty_reads = 0
        verified_end = verified_empty = False
        frontier = state.get("review_position")
        while True:
            obs = self._op("cards")
            self._check_bound_account(obs.get("account_name"))
            source = self._page_key(obs.get("source_url"))
            if not source or source != self._page_key(self.expected_url):
                raise BrowserError("wrong_landing", "采集窗口与本轮绑定的职位列表不一致")
            pending = {}
            changed = {}
            for card in obs["jobs"]:
                key = str(card["jobId"])
                if key not in seen and key not in pending:
                    pending[key] = dict(card, source_tab_id=self.tab_id, source_position=obs["position"])
                elif key in seen:
                    prior = getattr(self, "card_exclusions", {}).get(key)
                    watching = getattr(self, "changed_waiting_card", None)
                    if ((watching and watching(card)) or
                        (prior and ("degree" in prior["evidence"] or "experience" in prior["evidence"]
                                   or card.get("card_evidence", {}).get("company") != prior["company"]
                                   or any(display_name_key(card.get(k)) != display_name_key(prior[k]) for k in ("title", "company"))
                                   or any(card.get("card_evidence", {}).get(k) != v for k, v in prior["evidence"].items())))):
                        changed[key] = dict(card, source_tab_id=self.tab_id, source_position=obs["position"])
            # These keys identify repeated observations only; they are never used to select or contact jobs.
            occurrences = {}
            for item in obs.get("unidentified", []):
                fingerprint = hashlib.sha256(json.dumps(item, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                ordinal = occurrences.get(fingerprint, 0)
                occurrences[fingerprint] = ordinal + 1
                key = f"{fingerprint}:{ordinal}"
                if key not in known_unknowns:
                    known_unknowns.add(key)
                    unidentified.append(dict(item, observation_key=key, source_tab_id=self.tab_id))
            has_rows = bool(obs["jobs"] or obs.get("unidentified"))
            verified_end = bool(obs.get("list_end_verified") and obs.get("at_end"))
            verified_empty = bool(obs.get("list_empty_verified") and not has_rows)
            if not has_rows and not verified_end and not verified_empty:
                empty_reads += 1
                if empty_reads >= timing["landing_checks"]:
                    raise BrowserError("empty_list", "当前列表连续读取均无岗位卡或无结果提示")
                time.sleep(timing["landing_poll_seconds"])
                continue
            empty_reads = 0
            if loaded_only:
                break
            window = (obs["position"], tuple(str(row["jobId"]) for row in obs["jobs"]))
            # Opening a recycled card for final review can move the list backwards.
            # Review anything new there first, then continue from the saved collection cursor.
            if frontier is not None and obs["position"] != frontier:
                if pending or changed:
                    reason = ""
                    break
                self._op("restore_list", {"source_url": source, "position": frontier})
                time.sleep(timing["render_wait_seconds"])
                frontier = None
                continue
            frontier = None
            state["review_position"] = obs["position"]
            stable = stable + 1 if window == last_window else 0
            last_window = window
            reason = ("页面明确显示无结果" if verified_empty else
                      (obs.get("end") or "列表已显示结束标记") if verified_end else
                      "达到单页滚动上限" if has_rows and total - state.get("scroll_budget_start", 0) >= timing["max_total_scrolls"] else
                      "连续滚动没有新增" if has_rows and stable >= timing["stable_threshold"] else "")
            if pending or changed or reason:
                break
            self._op("scroll")
            total += 1
            time.sleep(timing["scroll_wait_seconds"])
        if not loaded_only:
            state.update(total_scrolls=total, stable=stable, sample_count=len(obs["jobs"]),
                         exhausted=bool(reason), exhaust_reason=reason or "")
            state["exhaust_verified"] = bool(reason and (verified_end or verified_empty))
        state.update(remaining=obs.get("remaining"), used=obs.get("used"), unidentified_keys=sorted(known_unknowns))
        if obs.get("virtual"):
            state["virtualized"] = True
        jobs = list(pending.values())
        return {"jobs": jobs, "new_jobs": jobs, "changed_cards": list(changed.values()), "unidentified": unidentified, "state": state}

    def _wait_detail(self, job, *, expanded=False):
        deadline = time.monotonic()+self.timing["panel_wait_seconds"]
        empty_streak = 0
        while True:
            detail = self._op("detail",job)
            if detail.get("ready") and not (expanded and (detail.get("has_more") or detail.get("jd_clipped"))):
                return detail
            if (not expanded and detail.get("ready") is False and detail.get("unfilled_detail") is True
                    and detail.get("jd_section_found") is False and detail.get("identity_unverified") is False
                    and type(detail.get("dialog")) is int and detail["dialog"] == 0):
                empty_streak += 1
            else:
                empty_streak = 0
            if time.monotonic()>=deadline:
                if detail.get("identity_unverified"):
                    raise BrowserError("job_identity_unverified","现有面板证据无法在同名或相互冲突的卡片之间确认当前岗位")
                error = BrowserError("incomplete_jd", "未能在已核验的岗位面板中读取完整展开的 JD")
                if empty_streak >= 2 and self.work_id:
                    error = BrowserError("incomplete_jd", "已核实来源，但职位详情区仍未加载正文")
                    error.detail_load_evidence = self.work_id
                raise error
            time.sleep(self.timing["panel_poll_seconds"])

    def _open_detail(self, job):
        # align_card verified this list. Both subsequent DOM operations check
        # the current account, URL, filters and ID on the assigned tab again.
        located = self._op("locate",job)
        if located.get("moved") is not False:
            time.sleep(self.timing["locate_wait_seconds"])
        before = self._op("select",job)
        arg = dict(job, before=before)
        detail = self._wait_detail(arg)
        if detail.get("has_more"):
            expansion = self._op("expand", dict(arg, expectedJD=detail["jd_text"]))
            if expansion.get("identity_unverified"):
                raise BrowserError("job_identity_unverified","展开详情前已不能核实原岗位")
            detail = self._wait_detail(arg, expanded=True)
        elif detail.get("jd_clipped"):
            detail = self._wait_detail(arg, expanded=True)
        return dict(detail, source_tab_id=self.tab_id)

    @staticmethod
    def saved_detail_url(job):
        """Only a canonical job ID witnessed in the saved card's own link is reusable."""
        href, key = job.get("href"), job.get("jobId")
        if (not isinstance(href, str) or not href or not isinstance(key, str)
                or not (_NATIVE_JOB_ID.fullmatch(key) or re.fullmatch(r"[_-][A-Za-z0-9_-]*", key))):
            return ""
        try:
            url = urlsplit(urljoin("https://www.zhipin.com", href))
        except ValueError:
            return ""
        if url.scheme != "https" or url.netloc != "www.zhipin.com" or url.path != f"/job_detail/{key}.html":
            return ""
        return urlunsplit((url.scheme, url.netloc, url.path, "", ""))

    @staticmethod
    def can_route_job_id(job):
        key = job.get("jobId")
        # Keep the opaque suffix, and accept it only for the same job's
        # canonical native card link, never from a rewritten command or URL.
        return bool(isinstance(key, str) and _NATIVE_JOB_ID.fullmatch(key)
                    and (not key.endswith("~") or Browser.saved_detail_url(job)))

    def read_saved_detail(self, job):
        return self._visit_saved_detail(job)

    def _visit_saved_detail(self, job, approved=None):
        link = self.saved_detail_url(job)
        if not link or link != job.get("recheck_detail_url"):
            raise BrowserError("job_identity_unverified", "归档卡片的详情链接与岗位 ID 不符")
        tid = self.tab_id
        if (not tid or tid != getattr(self, "saved_detail_owned_tab", None) or self.borrowed_tab == tid
                or getattr(self, "review_tab", None) is not None):
            raise BrowserError("stale_job", "需要本轮可复用的自建标签才能复核归档详情")
        if not self.expected_user or tid != job.get("source_tab_id") or not self.expected_url or (
                self._page_key(self.expected_url) != self._page_key(job.get("source_url"))):
            raise BrowserError("wrong_landing", "复核岗位未绑定本轮同账号、同来源的列表")
        list_page = self._verified_page()
        self._check_bound_account(list_page.get("user"))
        selected = self._command("attach_tab", {"tabId":tid})
        original = selected.get("url")
        if selected.get("tabId") != tid or selected.get("borrowed") is not False or (
                self._page_key(original) != self._page_key(self.expected_url)):
            raise BrowserError("stale_job", "原标签的所有权或列表地址已经变化")
        checkpoint = getattr(self, "checkpoint_saved_visit", None)
        if checkpoint:
            checkpoint(job, True)
        trip = self._command("navigate", {"tabId":tid,"url":link})
        if trip.get("tabId") != tid:
            raise BrowserError("stale_page", "归档详情未在指定的本轮标签打开")
        self._active_saved_url = link
        result = None
        keep = False
        try:
            # navigate acknowledges the tab before the new document's header mounts.
            deadline = time.monotonic() + self.timing["page_ready_seconds"]
            while True:
                try:
                    current_detail = self._wait_detail(job)
                    break
                except BrowserError as exc:
                    if exc.code != "account_unverified" or time.monotonic() >= deadline:
                        raise
                    time.sleep(self.timing["panel_poll_seconds"])
            if current_detail.get("has_more"):
                self._op("expand", job)
            if current_detail.get("has_more") or current_detail.get("jd_clipped"):
                current_detail = self._wait_detail(job, expanded=True)
            self._check_bound_account(current_detail.get("account_name"))
            if (current_detail.get("jobId") != job["jobId"] or current_detail.get("detail_url") != link or
                    current_detail.get("identity_basis") != "saved_link_id_title_company"):
                raise BrowserError("job_identity_unverified", "归档岗位的链接、标题、雇主与详情身份未能对应")
            if (current_detail.get("jd_section_found") is not True or current_detail.get("has_more") is not False
                    or current_detail.get("jd_clipped") is not False or not current_detail.get("jd_text") or not current_detail.get("full_text")):
                raise BrowserError("incomplete_jd", "归档岗位的职位描述未读全")
            if approved is None:
                result = dict(current_detail, source_tab_id=tid)
            else:
                result = self._deliver(job, approved)
                keep = result.get("status") == "unknown" or bool(result.get("popup_cleanup_error"))
            return result
        except BrowserError as exc:
            keep = getattr(self, "attempted", False) or exc.code in {"account_unverified","account_mismatch","auth_fail","risk_control",
                                                 "comm_limit","daily_limit","wrong_landing","bridge_error","stale_page"}
            raise
        finally:
            self._active_saved_url = None
            if not keep:
                # A click may have landed on a challenge, another page, or a user-changed tab.
                # Never navigate away from it, or discard a confirmed receipt on a cleanup failure.
                try:
                    current = self._command("attach_tab", {"tabId":tid})
                    if (current.get("tabId") != tid or current.get("borrowed") is not False or
                            self.saved_detail_url(dict(job, href=current.get("url"))) != link):
                        raise BrowserError("stale_page", "详情页已变化，保留现场供重新核验")
                    if self._command("navigate", {"tabId":tid, "url":original}).get("tabId") != tid:
                        raise BrowserError("stale_page", "未返回原任务列表")
                    if self.page_filters:
                        keyword = parse_qs(urlsplit(original).query).get("query", [None])[0]
                        restored = self.restore_filters({"user_name":self.expected_user}, keyword, self.page_filters,
                                                        source_url=original)
                        if self._page_key(restored["target_url"]) != self._page_key(job["source_url"]):
                            raise BrowserError("wrong_landing", "恢复筛选后的列表与归档复核见证不同")
                    else:
                        self._check_bound_account(self._verified_page(require_cards=True, allow_empty=True).get("user"))
                    if checkpoint:
                        checkpoint(job, False)
                except BrowserError as cleanup:
                    if approved is not None and result is not None:
                        result["source_restore_error"] = {"code":cleanup.code, "detail":str(cleanup)}
                    else:
                        raise

    def read_complete(self, job):
        """Re-locate this ID in its original list, open it and require an identified, fully expanded JD."""
        if job.get("recheck_detail_url"):
            return self.read_saved_detail(job)
        source = self._page_key(job.get("source_url"))
        if (not source or source != self._page_key(self.expected_url) or
                job.get("source_tab_id") != self.tab_id):
            raise BrowserError("wrong_landing", "待读岗位与本轮已绑定的来源列表或标签不一致")
        try:
            try:
                aligned = self.align_card(job)
            except MissingCardError as exc:
                if job.get("source_position") is None or exc.covers(job):
                    raise
                self._op("restore_list", {"position": job["source_position"], "source_url": source})
                time.sleep(self.timing["render_wait_seconds"])
                aligned = self.align_card(job)
            detail = self._open_detail(aligned)
        except BrowserError as exc:
            if exc.code != "empty_list":
                raise
            page = self._verified_page()
            self._check_bound_account(page.get("user"))
            if page.get("tabId") != job["source_tab_id"] or self._page_key(page.get("target_url")) != source:
                raise BrowserError("wrong_landing", "岗位列表清空后无法核实原标签和来源") from exc
            raise BrowserError("incomplete_jd", "已复核原标签、来源和账号，但列表已无可核实的岗位卡") from exc
        self._check_bound_account(detail.get("account_name"))
        if self._page_key(detail.get("source_url")) != source or detail.get("source_tab_id") != self.tab_id:
            raise BrowserError("wrong_landing", "本次读取返回了不同来源的职位详情")
        if detail.get("jobId") != job.get("jobId") or not detail.get("identity_basis"):
            raise BrowserError("job_identity_unverified", "岗位 ID 与详情面板缺少一致的绑定证据")
        if (detail.get("ready") is not True or detail.get("has_more") is not False or
                detail.get("jd_section_found") is not True or detail.get("jd_clipped") is not False or
                not str(detail.get("jd_text") or "").strip() or not str(detail.get("full_text") or "").strip()):
            raise BrowserError("incomplete_jd", "未读到已展开、可定位至岗位描述区的完整 JD 正文")
        return detail

    def read_sample(self, profile, keyword=None):
        """Verify one visible card through the normal JD reader in an isolated session."""
        try:
            page = self.open(profile, keyword, prefer_current=False)
            self.expected_user = page["user"]
            cards = self._op("cards")["jobs"]
            if not cards:
                raise BrowserError("empty_list", "Chrome 中的目标页没有可核验的岗位卡片")
            card = cards[0]
            detail = self.read_complete(dict(card, source_url=page["target_url"], source_tab_id=self.tab_id))
            jd_text = (detail.get("jd_text") or "").strip()
            panel_text = (detail.get("full_text") or "").strip()
            if (not detail.get("ready") or detail.get("has_more") is not False or not detail.get("identity_basis")
                    or detail.get("jobId") != card["jobId"] or not jd_text or not panel_text):
                raise BrowserError("stale_job", "无法将该卡片与含岗位正文的详情面板对应")
        except BrowserError as exc:
            if self.tab_id and exc.code in {"risk_control", "auth_fail", "account_mismatch", "comm_limit", "daily_limit"}:
                try:
                    self.finish(handoff=True)
                except BrowserError:
                    pass  # Preserve the original stop reason and leave the tab open.
            raise
        summary = {"browser": "Chrome", "visible_cards": len(cards), "title": detail["job_title"],
                   "identity_basis": detail["identity_basis"], "jd_fully_visible": not detail["has_more"], "jd_chars": len(jd_text),
                   "panel_chars": len(panel_text)}
        try:
            cleanup = self.finish()
        except BrowserError:
            cleanup = {"success": False, "retained": True}
        summary["closed_tabs"] = cleanup.get("closed", 0)
        summary["retained_tab"] = bool(cleanup.get("retained") or cleanup.get("remainingTabIds") or cleanup.get("failedTabs"))
        if not cleanup.get("success") or cleanup.get("failedTabs"):
            summary["cleanup_note"] = "岗位已核验，WebBridge 仍有未收起的任务页"
        return summary

    def _delivery_event(self, stage, details, *, receipt=None):
        record = getattr(self, "record_delivery_event", None)
        if record:
            record(stage, details, receipt=receipt)

    def acknowledge_quota_advisory(self, label):
        """Inspect and (only if requested) dismiss the exact current soft prompt."""
        tab = self._owned_tab()
        if (not tab or tab.get("borrowed") is not False or tab.get("keep")
                or not self.expected_user or not self.expected_url):
            raise BrowserError("account_unverified","当前页不是同账号已核实且未受保留限制的原任务页。")
        args = {"identityOnly":True}
        first = self._observe("inspect", args)
        observed_at = now()
        advisory = first.get("quota_advisory")
        if first.get("weak"):
            raise BrowserError("risk_control", "平台提示：" + first["weak"])
        if first.get("quota_notice"):
            raise BrowserError("comm_limit", first["quota_notice"])
        if not advisory:
            return {"quota_acknowledged":False,"reason":"no_visible_soft_advisory"}
        if advisory.get("label") != label:
            return {"quota_acknowledged":False,"reason":"button_label_does_not_match"}
        if (advisory.get("used"),advisory.get("remaining")) != (120,30):
            return {"quota_acknowledged":False,"reason":"soft_counts_do_not_match"}
        response = self._observe("dismiss", {"quotaAdvisoryOnly":True,"quotaAdvisory":advisory})
        if response.get("quota_acknowledged") is not True:
            return {"quota_acknowledged":False,"reason":"prompt_changed_before_ack"}
        after = self._observe("inspect", args)
        if after.get("weak"):
            raise BrowserError("risk_control","平台提示："+after["weak"])
        if after.get("quota_advisory") or after.get("quota_notice"):
            raise BrowserError("comm_limit","当前提醒仍在，未重复点击。")
        self._check_bound_account(after.get("user"))
        if after.get("user") != self.expected_user:
            raise BrowserError("account_unverified","点击后未确认回到原账号的任务页面。")
        if observe_usage := getattr(self,"verified_daily_usage",None):
            observe_usage(advisory,observed_at)
        return {"quota_acknowledged":True,"label":label}

    def deliver(self, job, jd):
        self.attempted = False
        # Only the authenticated sender's original delivery operation may
        # dismiss this advisory. Read-only and worker operations cannot click.
        self._delivery_ack_quota = getattr(self, "review_tab", None) is None
        try:
            if job.get("recheck_detail_url"):
                if jd.get("detail_url") != self.saved_detail_url(job) or jd.get("identity_basis") != "saved_link_id_title_company":
                    raise BrowserError("job_identity_unverified", "发送前需要归档岗位当前独立详情的审批")
                return self._visit_saved_detail(job, jd)
            return self._deliver(job, jd)
        except BrowserError as err:
            err.attempted = self.attempted
            raise
        finally:
            self._delivery_ack_quota = False

    def _quiet_timeout_scope(self, job, outcome, *, initial_open):
        """A final guarded observation plus native ownership, not a receipt."""
        if (not initial_open or outcome.get("quiet_bound_delivery_page") is not True
                or not self.expected_user or not self.expected_url or not self.work_id
                or self.borrowed_tab is not None or getattr(self, "_active_saved_url", None)):
            return None
        work = self.work_id
        inventory = self._command("list_tabs")
        matches = [t for t in inventory.get("tabs", ()) if t.get("tabId") == self.tab_id]
        if (inventory.get("workId") != work or len(matches) != 1 or matches[0].get("borrowed") is not False
                or matches[0].get("keep") or self._page_key(matches[0].get("url")) != self.expected_url):
            return None
        return {"jobId":job["jobId"], "source_tab_id":self.tab_id, "source_url":self.expected_url,
                "account_name":self.expected_user, "bridge_session":self.session, "work_id":work}

    def _deliver(self, job, jd):
        if not getattr(self, "_active_saved_url", None):
            self._verified_page(require_cards=True)
        if not jd.get("jd_text") or str(job["jobId"]) != str(jd.get("jobId")):
            raise BrowserError("stale_job","投递决策与已读岗位详情不对应")
        if jd.get("source_url") and self.expected_url and self._page_key(jd["source_url"]) != self._page_key(self.expected_url):
            raise BrowserError("wrong_landing","当前页面与作出决策时记录的职位列表不同")
        if (jd.get("ready") is not True or jd.get("jd_section_found") is not True or
                jd.get("jd_clipped") is not False or jd.get("has_more") is not False or not jd.get("identity_basis")):
            raise BrowserError("incomplete_jd", "发送前缺少原审批岗位的完整详情证据")
        arg = dict(job, expectedJD=_review_body(jd), expectedUser=jd.get("account_name",""))
        arg.pop("receiptTarget", None)
        # Use the decoded salary on both sides, including when the page uses its icon font.
        fields = {k: jd[k] for k in ("job_title", "company", *REVIEW_FIELDS) if k in jd and k != "salary"}
        if jd.get("salary_decrypted") or jd.get("salary"):
            fields["salary_decrypted"] = jd.get("salary_decrypted") or jd["salary"]
        arg["approvedFields"] = {**fields, **jd.get("immediate_fields", {})}
        latest = self._op("detail", arg)
        if latest.get("ready"):
            self._check_bound_account(latest.get("account_name"))
        if (latest.get("jd_section_found") is not True or
                latest.get("jd_clipped") is not False or latest.get("has_more") is not False):
            raise BrowserError("incomplete_jd", "沟通前岗位描述已无法核实为完整展开的正文")
        if not latest.get("ready") or _review_body(latest) != arg["expectedJD"]:
            raise BrowserError("stale_job","决策后页面或岗位详情已变化，不能递交")
        start = self._op("inspect_delivery",arg)
        if not start.get("verified"):
            raise BrowserError("job_identity_unverified","当前详情已无法归属至已审核的岗位")
        if start.get("unavailable"):
            return {"status": "skip", "detail": start["unavailable"]}
        self._delivery_event("before_begin", start.get("delivery_observation") or {})
        for _ in range(self.timing["max_popup_layers"]):
            if not start.get("dialog"):
                break
            if not self._op("dismiss",arg).get("clicked"):
                raise BrowserError("selector_broken","有未识别的弹层遮挡投递，已暂停")
            time.sleep(self.timing["delivery_poll_seconds"])
            start = self._op("inspect_delivery",arg)
            if not start.get("verified"):
                raise BrowserError("job_identity_unverified","关闭提示后无法确认原岗位详情")
        if start.get("proof"):
            raise BrowserError("selector_broken","现场仍有旧的送达提示，无法归属于当前岗位")
        if start.get("unavailable"):
            return {"status": "skip", "detail": start["unavailable"]}
        # Older fixtures/adapters may only provide the exact visible button label.
        # A structured ambiguous/missing reading is never overridden by that label.
        label = start.get("button")
        contact_state = start.get("contact_state")
        if contact_state is None:
            if label in self.plan["words"]["contacted"]:
                contact_state = "contacted"
            elif label in {*self.plan["words"]["start"], "立刻沟通", "立即沟通"}:
                contact_state = "open"
        if contact_state == "contacted":
            return {"status": "skip", "evidence_kind": "preexisting_contact", "detail": "该岗位已沟通过"}
        if contact_state != "open":
            raise BrowserError("contact_state_unverified", "当前岗位沟通按钮缺失、不可用或卡片与详情状态冲突，未发送。")
        initial_open = (start.get("contact_state") == "open" and not start.get("dialog")
                        and not start.get("draft") and not start.get("failure")
                        and not start.get("ambiguous_receipt"))
        before_contact = getattr(self, "before_contact", None)
        if before_contact:
            before_contact()
        self.attempted = True
        try:
            action = self._op("begin",arg)
        except BrowserError as err:
            if err.code != "bridge_error":
                self.attempted = False
            raise
        if action.get("skipped"):
            self.attempted = False
            if action.get("preexisting_contact") or action.get("detail") in self.plan["words"]["contacted"]:
                return {"status": "skip", "evidence_kind": "preexisting_contact", "detail": action["detail"]}
            return {"status":"skip","detail":action["detail"]}
        if not action.get("clicked"):
            self.attempted = False
            raise BrowserError("stale_job","点击前的岗位身份核验未通过")
        arg["receiptTarget"] = action.get("receiptTarget")
        self._delivery_event("begin_acknowledged", {"recipient_bound":bool(arg["receiptTarget"])})
        sent = False
        clicked_send = False
        weak_receipt = None
        deadline = time.monotonic()+self.timing["delivery_wait_seconds"]
        while True:
            try:
                outcome = self._op("inspect_delivery",arg)
            except BrowserError as exc:
                if (clicked_send or weak_receipt) and exc.code in {"stale_job","job_identity_unverified"}:
                    outcome = {"remaining":None,"used":None}
                    break
                raise
            self._delivery_event("after_begin", {**(outcome.get("delivery_observation") or {}),
                                                  "panel_verified":bool(outcome.get("verified"))})
            if not outcome.get("verified") and (clicked_send or weak_receipt):
                break
            if not outcome.get("verified"):
                return {"status":"unknown","detail":"点击后岗位面板变化，无法归属送达证据"}
            if outcome.get("ambiguous_receipt"):
                return {"status":"unknown","evidence_kind":"multiple_receipt_surfaces",
                        "detail":"已点击本岗位，但出现多个彼此独立的送达提示，无法唯一归属、保留待核"}
            if outcome.get("failure"):
                if outcome.get("delivery_notice"):
                    return {"status":"unknown","evidence_kind":"conflicting_notices",
                            "detail":"已点击本岗位，但同时显示送达和失败提示，保留待核、不重发"}
                return {"status":"failed","detail":outcome["failure"]}
            if outcome.get("unavailable") and not (outcome.get("delivery_notice") and
                    outcome.get("receipt_binding") == "begin_bound_greeting" and arg["receiptTarget"]):
                return {"status":"unknown","evidence_kind":"post_click_unavailable",
                        "detail":"已点击本岗位，但随后岗位不可用且无独立送达回执，保留待核、不重发"}
            if outcome.get("delivery_notice"):
                evidence = outcome.get("snippet") or outcome["delivery_notice"]
                receipt = {"status":"success", "detail":evidence, "evidence":evidence, "evidence_kind":"delivery_notice",
                           "remaining":outcome["remaining"], "used":outcome["used"]}
                if (outcome.get("receipt_binding") in {"begin_bound_greeting","begin_bound_same_panel_notice"}
                        and arg["receiptTarget"]):
                    # Do not journal arbitrary surrounding popup text. The exact
                    # accepted native notice belongs to this operation.
                    proof = outcome["delivery_notice"]
                    self._delivery_event("bound_delivery_observed", {},receipt={**receipt,"detail":proof,"evidence":proof})
                # A later platform or page error must not erase an observed receipt.
                try:
                    if outcome.get("stay"):
                        self._op("stay", arg)
                    elif outcome.get("dialog"):
                        self._op("dismiss", arg)
                except BrowserError as exc:
                    receipt["popup_cleanup_error"] = {"code":exc.code, "detail":str(exc)}
                return receipt
            evidence = outcome.get("snippet")
            kind = "contextual_notice"
            if (outcome.get("contact_state") == "contacted" or
                    outcome.get("contact_state") is None and outcome["button"] in self.plan["words"]["contacted"]):
                kind = "contact_transition"
                evidence = "目标岗位沟通状态变为已沟通；没有独立送达回执"
            elif outcome.get("stay") and not evidence:
                kind = "stay_dialog"
                evidence = "当前岗位出现“留在此页”提示，尚无消息已发送回执"
            if evidence:
                weak_receipt = {"status":"unknown","detail":evidence,"evidence":evidence,"evidence_kind":kind,
                                "remaining":outcome["remaining"],"used":outcome["used"]}
            if outcome["draft"] and not sent and weak_receipt is None:
                if before_contact:
                    before_contact()
                submit = self._op("send",arg)
                sent = bool(submit.get("clicked"))
                clicked_send = sent and bool(submit.get("explicit_send"))
                self._delivery_event("confirmation_action", {"click_acknowledged":sent,
                      "explicit_control":clicked_send, "bound_submit_action": bool(
                          clicked_send and arg["receiptTarget"] and submit.get("bound_submit_action") is True)})
                if sent:
                    deadline = time.monotonic()+self.timing["delivery_wait_seconds"]
            if time.monotonic()>=deadline:
                break
            time.sleep(self.timing["delivery_poll_seconds"])
        quiet = self._quiet_timeout_scope(job, outcome, initial_open=initial_open)
        health = {"verified_timeout_scope":quiet} if quiet else {}
        if weak_receipt is not None:
            # A message notice can follow the button change in this same dialog.
            # Release a recognized acknowledgement only after its observation window.
            if outcome.get("verified") and outcome.get("stay"):
                self._op("stay",arg)
            elif outcome.get("verified") and outcome.get("dialog") and outcome.get("proof"):
                self._op("dismiss",arg)
            return {**weak_receipt,**health}
        if clicked_send:
            evidence = "已点击当前岗位招呼弹窗的发送按钮，观察期间未出现失败提示或独立送达回执"
            return {"status":"unknown","detail":evidence,"evidence":evidence,"evidence_kind":"send_button",
                    "remaining":outcome["remaining"],"used":outcome["used"],**health}
        self._delivery_event("observation_ended_without_receipt", {})
        return {"status":"unknown","detail":"页面未提供可归属的送达证据，已保留记录防止重复联系",**health}

    def finish(self, work_id=None, handoff=False):
        if not self.identified:
            self.check()
        if not self.lifecycle or not self.tab_id or self.borrowed_tab == self.tab_id:
            return {"success":True,"closed":0,"retained":bool(self.tab_id)}
        self._owned_tab()
        if handoff:
            return self._command("mark_tab",{"tabId":self.tab_id,"keep":"handoff"})
        selected = self.work_id or work_id
        if not selected:
            raise BrowserError("bridge_error","缺少工作段编号，已保留页面")
        return self._command("finish_browser_work",{"workId":selected})
