"""AutoQD 签到管理平台: 调度 tasks/ 下所有签到任务并提供 Web 管理界面."""
import html
import importlib.util
import json
import os
import re
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = int(os.getenv("PORT", "8080"))
_HERE = os.path.dirname(os.path.abspath(__file__))
TASKS_DIR = os.getenv("TASKS_DIR", os.path.abspath(os.path.join(_HERE, "..", "tasks")))
DATA_DIR = os.getenv("DATA_DIR", os.path.abspath(os.path.join(_HERE, "..", "data")))
TZ = timezone(timedelta(hours=8))  # Asia/Shanghai
MAX_RECORDS = 200
DEFAULT_CONFIG = {
    "use_proxy": False,
    "enabled": True,
    "run_at": "08:30",
    "max_retries": 3,
    "retry_interval": 600,
    "settings": {},
}
SECRET_KEY_RE = re.compile(r"pass(word|wd)?|pwd|cookie|token|secret|api[_-]?key", re.I)
SETTING_TYPES = ("text", "password", "number", "email", "url")


def normalize_settings_schema(raw):
    """把任务模块声明的 SETTINGS 统一成设置项列表.

    支持两种写法:
        SETTINGS = ["account", "password"]                       # 简写
        SETTINGS = [{"key": "account", "label": "账号", "required": True}]
        SETTINGS = {"account": {"label": "账号"}}                 # 字典写法
    """
    if isinstance(raw, dict):
        entries = []
        for key, spec in raw.items():
            entry = dict(spec) if isinstance(spec, dict) else {"label": str(spec)}
            entry["key"] = key
            entries.append(entry)
    elif isinstance(raw, (list, tuple)):
        entries = list(raw)
    else:
        return []

    schema = []
    seen = set()
    for entry in entries:
        if isinstance(entry, str):
            entry = {"key": entry}
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or entry.get("name") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        kind = str(entry.get("type") or "text").lower()
        if kind not in SETTING_TYPES:
            kind = "text"
        schema.append({
            "key": key,
            "label": str(entry.get("label") or key),
            "type": kind,
            "placeholder": str(entry.get("placeholder") or ""),
            "help": str(entry.get("help") or entry.get("hint") or ""),
            "required": bool(entry.get("required")),
            "secret": bool(entry.get("secret")) or kind == "password"
            or bool(SECRET_KEY_RE.search(key)),
            "default": "" if entry.get("default") is None else str(entry.get("default")),
        })
    return schema


PROXY_FILE = os.path.join(DATA_DIR, 'global_proxy.json')
PROXY_LOCK = threading.Lock()


def global_proxy():
    try:
        with open(PROXY_FILE, encoding='utf-8') as f:
            return json.load(f)['address']
    except FileNotFoundError:
        # 首次升级沿用萌享的地址，但不让其他任务自动开启代理。
        try:
            with open(os.path.join(TASKS_DIR, 'moeshare', 'config.json'), encoding='utf-8') as f:
                old = json.load(f)['settings']['proxy'].strip()
            return old if old.lower().startswith(('http://', 'https://')) else ''
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return ''
    except (OSError, ValueError, KeyError, TypeError):
        return ''


def save_proxy(address):
    if not isinstance(address, str):
        return False, '请输入代理地址'
    address = address.strip()
    if address:
        try:
            url = urlparse(address)
            if (url.scheme not in ('http', 'https') or not url.hostname or not url.port
                    or url.path not in ('', '/') or url.params or url.query or url.fragment
                    or re.search(r'[\s\\\x00-\x1f\x7f]', address)):
                raise ValueError
        except ValueError:
            return False, '请填写 http://主机:端口 或 https://主机:端口'
    try:
        with PROXY_LOCK:
            atomic_write_json(PROXY_FILE, {'address': address})
    except OSError:
        return False, '无法写入全局代理，请检查 data 目录权限'
    return True, '全局代理已保存'


def runtime_config(task, cfg):
    if not getattr(task.module, 'SUPPORTS_PROXY', False):
        return cfg
    address = global_proxy() if cfg.get('use_proxy') else 'direct'
    if not address:
        raise ValueError('未配置全局代理，请先设置地址或取消勾选')
    return {**cfg, 'settings': {**cfg.get('settings', {}), 'proxy': address}}


def log(message):
    print(f"[{datetime.now(TZ):%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def now():
    return datetime.now(TZ)


def atomic_write_json(path, data):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


class Task:
    def __init__(self, name, module):
        self.name = name
        self.module = module
        self.config_path = os.path.join(TASKS_DIR, name, "config.json")
        self.records_path = os.path.join(DATA_DIR, f"{name}_records.json")
        self.lock = threading.RLock()
        self.event = threading.Event()
        self.actions = []
        self.config = self.load_config()
        self.records = self.load_records()
        self.next_run = "未启动"
        self.running = False
        self.retired = False  # 脚本变更后会置位, 旧线程退出
        self.source_mtime = self._source_mtime()
        self.settings_schema = normalize_settings_schema(
            getattr(module, "SETTINGS", None)
        )

    def _source_mtime(self):
        try:
            return os.path.getmtime(os.path.join(TASKS_DIR, self.name, "task.py"))
        except OSError:
            return 0.0

    # ---------- 配置 ----------
    def load_config(self):
        try:
            with open(self.config_path, "r", encoding="utf-8") as file:
                data = json.load(file)
            if isinstance(data, dict):
                cfg = dict(DEFAULT_CONFIG)
                cfg.update({k: data[k] for k in DEFAULT_CONFIG if k in data})
                if not isinstance(cfg["settings"], dict):
                    cfg["settings"] = {}
                if self.name == 'moeshare' and getattr(self.module, 'SUPPORTS_PROXY', False):
                    old = str(cfg['settings'].pop('proxy', '')).strip().lower()
                    if 'use_proxy' not in data and old.startswith(('http://', 'https://')):
                        cfg['use_proxy'] = True
                        if not os.path.exists(PROXY_FILE):
                            save_proxy(global_proxy())
                return cfg
        except (OSError, ValueError):
            pass
        return dict(DEFAULT_CONFIG)

    def save_config(self, cfg):
        with self.lock:
            atomic_write_json(self.config_path, cfg)
            self.config = cfg

    def get_config(self):
        with self.lock:
            return json.loads(json.dumps(self.config))  # 深拷贝快照

    def get_settings_schema(self):
        """任务声明的设置项 (账号/密码等), 供 UI 渲染输入框"""
        with self.lock:
            return json.loads(json.dumps(self.settings_schema))

    # ---------- 动作 (run / config) ----------
    def push_action(self, action):
        with self.lock:
            self.actions.append(action)
        self.event.set()

    def take_action(self):
        with self.lock:
            action = self.actions.pop(0) if self.actions else None
            if self.actions:
                self.event.set()
            return action

    # ---------- 记录 ----------
    def load_records(self):
        try:
            with open(self.records_path, "r", encoding="utf-8") as file:
                data = json.load(file)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def add_record(self, result, attempt, manual):
        entry = {
            "time": f"{now():%Y-%m-%d %H:%M:%S}",
            "ok": bool(result.get("ok")),
            "detail": str(result.get("detail", ""))[:500],
            "attempt": attempt,
            "manual": bool(manual),
        }
        with self.lock:
            self.records.insert(0, entry)
            del self.records[MAX_RECORDS:]
            try:
                atomic_write_json(self.records_path, self.records)
            except OSError as exc:
                log(f"[{self.name}] 保存记录失败: {exc}")
        log(f"[{self.name}] {'成功' if entry['ok'] else '失败'}: {entry['detail']}")

    def snapshot_records(self, limit):
        with self.lock:
            return self.records[:limit]

    def success_today(self):
        today = f"{now():%Y-%m-%d}"
        with self.lock:
            return any(r.get("ok") and str(r.get("time", "")).startswith(today)
                       for r in self.records)


# ---------- 调度 ----------
def next_run_at(run_at):
    hour, minute = (int(part) for part in str(run_at).split(":"))
    target = now().replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now():
        target += timedelta(days=1)
    return target


def wait_with_interrupt(task, seconds):
    """等待指定秒数, 期间有新的运行/配置操作则提前返回 False"""
    for _ in range(seconds):
        if task.event.is_set():
            return False
        time.sleep(1)
    return True


def run_with_retries(task, cfg, manual=False):
    max_retries = int(cfg.get("max_retries", 3))
    interval = max(int(cfg.get("retry_interval", 600)), 1)
    attempt = 0
    label = "手动" if manual else "定时"
    while True:
        attempt += 1
        log(f"[{task.name}] {label}第 {attempt} 次尝试")
        task.running = True
        try:
            result = task.module.run(runtime_config(task, cfg))
        except ValueError as exc:
            result = {'ok': False, 'detail': str(exc)}
        except Exception as exc:  # 任务代码异常不应影响调度
            result = {"ok": False, "detail": f"任务异常: {exc}"}
        task.running = False
        if not isinstance(result, dict) or ("ok" not in result and not result.get("skip")):
            result = {"ok": False, "detail": f"任务返回无效: {result!r}"}
        if result.get("skip"):
            # 任务要求推迟执行(如站点限制两次签到间隔), 不计入重试次数
            detail = str(result.get("detail", "任务跳过"))
            try:
                wait = int(result.get("retry_after", interval))
            except (TypeError, ValueError):
                wait = interval
            wait = min(max(wait, 30), 86400)
            if manual:
                task.add_record({"ok": False, "detail": f"跳过: {detail}"}, attempt, manual)
                break
            attempt -= 1
            log(f"[{task.name}] 跳过: {detail}, {wait} 秒后重试")
            task.next_run = f"等待中, {now() + timedelta(seconds=wait):%Y-%m-%d %H:%M:%S} 重试"
            if not wait_with_interrupt(task, wait):
                log(f"[{task.name}] 跳过等待被中断")
                break
            continue
        task.add_record(result, attempt, manual)
        if result.get("ok"):
            break
        detail = str(result.get("detail", ""))
        if detail.startswith("未配置"):
            log(f"[{task.name}] 配置缺失, 不重试")
            break
        if attempt > max_retries:
            log(f"[{task.name}] 已达最大重试次数({max_retries}), 本轮放弃")
            break
        task.next_run = f"重试等待中, {interval} 秒后第 {attempt + 1} 次尝试"
        if wait_with_interrupt(task, interval):  # 新操作到来会中断重试等待
            continue
        log(f"[{task.name}] 重试等待被中断")
        break


def task_worker(task):
    log(f"[{task.name}] 任务线程启动")
    first = True
    while True:
        if task.retired:
            log(f"[{task.name}] 任务脚本已更新, 旧线程退出")
            return
        cfg = task.get_config()
        if first:
            first = False
            if cfg.get("enabled", True):
                if task.success_today():
                    log(f"[{task.name}] 启动检查: 今日已签到, 等待下次定时")
                else:
                    log(f"[{task.name}] 启动检查: 今日未签到, 立即执行")
                    run_with_retries(task, cfg)
            continue

        # 计算目标时间并等待
        if cfg.get("enabled", True):
            target = next_run_at(cfg.get("run_at", "08:30"))
            task.next_run = f"{target:%Y-%m-%d %H:%M:%S}"
        else:
            target = None
            task.next_run = "已禁用"

        action = None
        while True:
            if target is not None:
                remaining = (target - now()).total_seconds()
                if remaining <= 0:
                    break
                fired = task.event.wait(min(remaining, 30))
            else:
                fired = task.event.wait()  # 禁用时只等操作
            if fired:
                task.event.clear()
                if task.retired:
                    return
                action = task.take_action()
                if action:
                    break
        if action == "config":
            continue  # 重新读取配置，不执行旧计划
        if action == "run":
            run_with_retries(task, task.get_config(), manual=True)
            continue
        if not cfg.get("enabled", True):
            continue
        if task.success_today():
            log(f"[{task.name}] 到达定时但今日已签到, 跳过")
        else:
            run_with_retries(task, cfg)


def import_task_module(name, task_file):
    """导入 task.py; 若文件被转存成 UTF-16/带 NUL 空字节, 清理后重试, 返回 (module, 警告)"""
    try:
        spec = importlib.util.spec_from_file_location(f"autoqd_task_{name}", task_file)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, ""
    except (SyntaxError, ValueError) as exc:
        if "null bytes" not in str(exc):
            raise
        with open(task_file, "rb") as file:
            raw = file.read()
        source = raw.replace(b"\x00", b"").decode("utf-8-sig", errors="replace")
        module = types.ModuleType(f"autoqd_task_{name}")
        module.__file__ = task_file
        exec(compile(source, task_file, "exec"), module.__dict__)
        return module, "文件含 NUL 空字节(可能被记事本/微信转存成 UTF-16), 已自动清理后加载, 建议重新拉取原始文件"


def discover_tasks(skip=()):
    tasks = {}
    if not os.path.isdir(TASKS_DIR):
        return tasks
    for name in sorted(os.listdir(TASKS_DIR)):
        if name in skip:
            continue
        task_file = os.path.join(TASKS_DIR, name, "task.py")
        if not os.path.isfile(task_file):
            continue
        try:
            module, warning = import_task_module(name, task_file)
            tasks[name] = Task(name, module)
            if warning:
                log(f"加载任务 {name}: {warning}")
        except Exception as exc:
            log(f"加载任务 {name} 失败: {exc}")
    return tasks


# ---------- Web ----------
PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AutoQD 签到管理平台</title>
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 32px 16px;
    background: #f4f6fb; color: #1c2434;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
      "Microsoft YaHei", sans-serif;
  }
  .wrap { max-width: 920px; margin: 0 auto; }
  h1 { margin: 0 0 6px; font-size: 26px; letter-spacing: -.02em; }
  .sub { margin: 0 0 24px; color: #6b7485; font-size: 14px; }
  .task {
    background: #fff; border: 1px solid #e6eaf2; border-radius: 16px;
    padding: 20px; margin-bottom: 16px; box-shadow: 0 1px 2px rgba(16,24,40,.04);
  }
  .task-head { display: flex; align-items: center; gap: 10px; margin-bottom: 4px; }
  .task-head h2 { margin: 0; font-size: 17px; }
  .badge { display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; }
  .badge.ok { background: #e6f6ec; color: #067647; }
  .badge.fail { background: #feeceb; color: #b42318; }
  .badge.muted { background: #eef1f6; color: #667085; }
  .meta { color: #6b7485; font-size: 13px; margin: 4px 0 14px; line-height: 1.7; }
  .btn {
    border: 1px solid #d0d7e2; background: #fff; color: #1c2434;
    border-radius: 8px; padding: 7px 16px; font-size: 13px; cursor: pointer;
  }
  .btn:hover { background: #f4f6fb; }
  .btn.primary { background: #2563eb; border-color: #2563eb; color: #fff; }
  .btn.primary:hover { background: #1d4ed8; }
  .btn:disabled { opacity: .5; cursor: not-allowed; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 9px 10px; text-align: left; border-bottom: 1px solid #f1f4f9; }
  th { color: #7a8394; font-weight: 500; background: #fafbfd; white-space: nowrap; }
  td.detail { color: #5b6474; word-break: break-all; }
  tr:last-child td { border-bottom: 0; }
  .empty { text-align: center; color: #98a2b3; padding: 24px 0; }
  .overlay {
    display: none; position: fixed; inset: 0; background: rgba(16,24,40,.4);
    align-items: center; justify-content: center; z-index: 10; padding: 16px;
  }
  .overlay.show { display: flex; }
  .modal {
    background: #fff; border-radius: 16px; padding: 24px; width: 100%; max-width: 460px;
    max-height: 90vh; overflow-y: auto;
  }
  .modal h3 { margin: 0 0 16px; font-size: 16px; }
  .field { margin-bottom: 12px; }
  .field label { display: block; font-size: 13px; color: #475467; margin-bottom: 5px; }
  .field input, .field select {
    width: 100%; border: 1px solid #d0d7e2; border-radius: 8px;
    padding: 8px 10px; font-size: 14px; font-family: inherit;
  }
  .row2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  .check { display: flex; align-items: center; gap: 8px; font-size: 14px; margin-bottom: 14px; }
  .modal-foot { display: flex; justify-content: flex-end; gap: 10px; margin-top: 18px; }
  .hint { color: #98a2b3; font-size: 12px; margin-top: 4px; }
  .btn.mini { padding: 4px 9px; font-size: 12px; border-radius: 6px; }
  .field label code {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11px; color: #98a2b3; background: #f2f4f8;
    border-radius: 4px; padding: 1px 5px; margin-left: 6px;
  }
  .req { color: #d92d20; }
  .row-key { display: grid; grid-template-columns: 1fr 1.4fr auto; gap: 6px; align-items: center; }
  .row-key input {
    width: 100%; border: 1px solid #d0d7e2; border-radius: 8px;
    padding: 8px 10px; font-size: 13px; font-family: inherit;
  }
  .section-title {
    margin: 18px 0 10px; font-size: 13px; font-weight: 600; color: #475467;
    display: flex; align-items: center; justify-content: space-between;
  }
  .toast {
    position: fixed; left: 50%; bottom: 28px; transform: translateX(-50%);
    background: #1c2434; color: #fff; border-radius: 8px; padding: 10px 18px;
    font-size: 13px; opacity: 0; pointer-events: none; transition: opacity .3s;
  }
  .toast.show { opacity: .95; }
  body {padding:0 0 50px;background:#f3f6f7;color:#163036;--accent:#08786e;--line:#dce6e7;--muted:#5b7178;font-size:14px}
  .wrap,.bar {max-width:1140px;margin:auto;padding:0 28px}
  header {background:white;border-bottom:1px solid var(--line)}
  .bar,.tools,.title,.actions,.numbers,.brand,.heading {display:flex;align-items:center;gap:12px}
  .bar,.tools,.heading {justify-content:space-between}
  .bar {height:72px}.brand {font-size:21px;letter-spacing:-.7px}.brand span {font-size:14px;letter-spacing:0;color:var(--muted);border-left:1px solid var(--line);padding-left:14px;font-weight:500}
  svg {vertical-align:middle;flex-shrink:0}button,input {font:inherit}button {transition:background .15s,border-color .15s}
  .btn {display:inline-flex;align-items:center;justify-content:center;gap:7px;border-color:#d6e1e3;color:#304a50;font-weight:550;padding:9px 14px;white-space:nowrap}
  .btn:hover {background:#eef8f6;border-color:#96bfb9}.btn.primary {background:var(--accent);border-color:var(--accent)}.btn.primary:hover {background:#065d56}
  .hero {position:relative;overflow:hidden;background:linear-gradient(110deg,#103b40,#14685f);border-radius:20px;margin:26px 0;color:white;padding:26px 32px}
  .scene {position:absolute;bottom:0;right:0;height:100%;width:54%;pointer-events:none}
  .numbers,.hero h1,.progress,.caption {position:relative}.hero h1 {font-size:16px;font-weight:550;margin:0 0 12px}
  .numbers {gap:32px;font-variant-numeric:tabular-nums}.numbers b {font-size:27px;display:block}.numbers small,.caption {font-size:12px;color:#c3e3dd}.numbers strong {font-size:40px;line-height:1.2}.numbers em {font:500 20px system-ui;color:#b4d8d5}.numbers>div:first-child {padding-right:30px;border-right:1px solid #ffffff35}
  .progress {height:6px;background:#ffffff30;border-radius:20px;max-width:340px;margin:18px 0 10px;overflow:hidden}.progress i {display:block;height:100%;background:#94ecc3;border-radius:inherit;transition:width .3s}
  .tools {margin:22px 0 16px;flex-wrap:wrap}.tools h2 {font-size:19px;margin:0}.filters {background:#e5ecee;padding:4px;border-radius:10px;display:flex;gap:2px}
  .filters button {background:transparent;border:0;padding:7px 13px;border-radius:7px;font-size:13px;cursor:pointer;color:#4a626a}.filters button[aria-pressed=true] {background:white;color:var(--accent);font-weight:650;box-shadow:0 1px 4px #14374317}
  #search {min-width:0;width:176px;background:white;border:1px solid var(--line);border-radius:9px;padding:9px 12px;font-size:13px}
  #tasks {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px;align-items:start}
  .task {margin:0;min-width:0;padding:21px;border-color:var(--line);box-shadow:0 3px 10px #16303604}.empty {grid-column:1/-1}
  .title {min-width:0}.title h2 {font-size:17px;line-height:1.4;margin:0;overflow-wrap:anywhere}.title small {color:var(--muted);font-size:12px}.avatar {display:grid;place-items:center;width:43px;height:43px;flex:none;background:#e0f4ee;color:#057a6e;border-radius:13px;font-size:19px;font-weight:700}
  .badge {padding:4px 10px;white-space:nowrap}.badge.wait {color:#855416;background:#fff4dc}.badge.ok {color:#06705a;background:#def7ed}
  .plan {display:flex;flex-wrap:wrap;gap:8px 18px;margin:17px 0 12px;color:var(--muted);font-size:13px}.plan span {display:inline-flex;align-items:center;gap:5px}.plan .via {color:#08786e}
  details {border:1px solid #e8eeef;background:#f8fafb;border-radius:11px;margin-bottom:16px}summary {padding:12px;cursor:pointer;list-style:none}summary::-webkit-details-marker {display:none}summary small {display:flex;justify-content:space-between;font-size:12px;color:var(--muted)}summary p {margin:7px 0 0;font-size:13px;line-height:1.55;overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}details[open] p {display:block}.bad {color:#b33528}details[open] .arrow {transform:rotate(180deg)}.history {max-height:235px;overflow:auto}td {font-size:12px;vertical-align:top}td:first-child {width:68px;color:var(--muted)}
  .actions {gap:8px;justify-content:flex-end}.actions label,.check {display:flex;align-items:center;gap:6px;color:#425c62;font-size:13px;cursor:pointer}.actions label {margin-right:auto}input[type=checkbox] {accent-color:var(--accent);width:16px;height:16px;margin:0;cursor:pointer}
  .hint {color:var(--muted);line-height:1.6}.toast {z-index:30;text-align:center}.modal {max-width:515px;box-shadow:0 18px 70px #10293240}.modal h3 {font-size:19px}.overlay {backdrop-filter:blur(3px)}.field input {padding:10px}.modal-foot {position:sticky;bottom:-24px;background:white;padding:14px 0;margin-bottom:-10px;border-top:1px solid var(--line)}
  #mDiagnostic {padding:12px;background:#eef7f6;border-radius:10px;font-size:13px}#mDiagnostic .hint {display:block}#mResult {overflow-wrap:anywhere}.proxy-on {color:var(--accent)}:focus-visible {outline:3px solid #37b9a8;outline-offset:2px}
  @media(max-width:900px){#tasks{grid-template-columns:1fr}.scene{width:45%}.wrap,.bar{padding:0 17px}.hero{padding:22px}.tools{gap:10px}}
  @media(max-width:640px){.brand span,.scene,.desktop{display:none}.hero{margin:16px 0;padding:20px}.bar{height:62px}.numbers{justify-content:space-between;gap:8px}.numbers>div:first-child{padding-right:16px}.numbers strong{font-size:33px}.progress{max-width:none}.tools .heading{width:100%;flex-wrap:wrap}.filters{width:100%}.filters button{flex:1;padding:7px 3px}#search{width:48%}.task{padding:15px}.actions .btn{padding:9px 10px}.plan{gap:8px}.wrap,.bar{padding:0 12px}.modal{padding:17px}.modal-foot{bottom:-17px}.actions{flex-wrap:wrap}.tools{margin-top:18px}.bar .btn{padding:8px 10px}}
</style>
</head>
<body>
<header><div class="bar"><strong class="brand"><svg width="34" height="34" viewBox="0 0 34 34"><rect width="34" height="34" rx="10" fill="#08786e"/><path d="M8 17l6 6L26 11" stroke="#aafaDA" stroke-width="4" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>AutoQD<span>签到管理</span></strong>
<div class="actions"><button class="btn" onclick="refresh()" title="刷新任务" aria-label="刷新任务"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 11a9 9 0 1 0-2 7M21 4v7h-7"/></svg><span class="desktop">刷新</span></button><button class="btn" onclick="openProxy()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="10"/><ellipse cx="12" cy="12" rx="4" ry="10"/><path d="M2 12h20"/></svg>全局代理</button></div></div></header>
<div class="wrap">
  <section class="hero">
    <svg class="scene" viewBox="0 0 550 200" preserveAspectRatio="xMaxYMax slice" aria-hidden="true">
      <circle cx="418" cy="77" r="40" fill="#ffe6a6"/><circle cx="418" cy="77" r="54" fill="none" stroke="#fff6c4" opacity=".24"/>
      <path fill="#60ae98" d="M45 210L258 90Q284 75 313 92L396 135L531 51L560 56V210Z"/>
      <path fill="#3d9485" d="M8 210Q180 71 271 135T557 72V210Z"/><path fill="#23756c" d="M0 210Q112 79 282 164T560 99V210Z"/>
      <path fill="#105455" d="M95 210Q300 184 390 146T560 139V210Z"/>
      <path d="M303 52q8-2 13 5q4-10 15-11M336 68q5-1 8 3q2-6 9-7" fill="none" stroke="#d2f6de" stroke-width="2.5" stroke-linecap="round"/>
    </svg>
    <h1>今日签到进度</h1><div id="stats" class="numbers" aria-live="polite"></div>
    <div class="progress"><i id="progress"></i></div><div class="caption" id="now">__NOW__</div>
  </section>
  <div class="tools"><div class="heading"><h2>签到任务</h2><input type="search" id="search" aria-label="搜索任务" placeholder="搜索任务名称" oninput="render()"></div><div class="filters" id="filters"></div></div>
  <div id="tasks">加载中...</div>
</div>
<div class="overlay" id="proxyOverlay"><form class="modal" onsubmit="saveProxy(event)">
  <h3>全局代理</h3><div class="field"><label for="proxyAddress">HTTP / HTTPS 代理地址</label><input type="text" id="proxyAddress" autocomplete="off" placeholder="http://192.168.1.10:7890"></div>
  <p class="hint">在任务卡片中勾选「使用代理」后生效，未勾选的任务直连。飞牛 Docker 请填写容器可访问的局域网地址。</p><p class="hint">地址及内含的凭据将明文展示。清空地址后，已勾选的任务会暂停请求，不会自动直连。</p>
  <div class="modal-foot"><button class="btn" type="button" onclick="closeProxy()">取消</button><button class="btn primary">保存地址</button></div>
</form></div>

<div class="overlay" id="overlay">
  <div class="modal">
    <h3>编辑任务: <span id="mTitle"></span></h3>
    <div class="check"><input type="checkbox" id="mEnabled"><label for="mEnabled">启用自动签到</label></div>
    <label id="proxyCheck" class="check"><input type="checkbox" id="mProxy" onchange="resetTest()">使用全局代理</label>
    <div class="row2">
      <div class="field"><label>每日签到时刻</label><input type="time" id="mRunAt"></div>
      <div class="field"><label>失败重试次数</label><input type="number" id="mRetries" min="0" max="20"></div>
    </div>
    <div class="field"><label>重试间隔（秒）</label><input type="number" id="mInterval" min="30" max="86400"></div>
    <div class="section-title">
      <span>任务设置</span>
      <button type="button" class="btn mini" onclick="addCustomField()">+ 新增字段</button>
    </div>
    <details id="loginPanel" hidden><summary>账号密码登录 · 手动验证</summary>
      <form id="loginForm" style="padding:0 14px 14px" autocomplete="off">
        <p class="hint">先获取验证图片。仅在 HTTPS 或可信内网使用，登录成功将立即替换 Cookie 并保存代理开关，不保存密码及答案。</p>
        <div class="field"><label>登录方式<select name="lgt"><option value="0">用户名</option><option value="2">电子邮箱</option></select></label></div>
        <div class="field"><label>账号<input name="pwuser" required maxlength="60"></label></div>
        <div class="field"><label>密码<input name="pwpwd" type="password" required autocomplete="off"></label></div>
        <div class="field"><label>安全问题<select name="question" onchange="securityFields()">
          <option value="0">无安全问题</option><option value="1">我爸爸的出生地</option><option value="2">我妈妈的出生地</option><option value="3">我的小学校名</option><option value="4">我的中学校名</option><option value="5">我最喜欢的运动</option><option value="6">我最喜欢的歌曲</option><option value="7">我最喜欢的电影</option><option value="8">我最喜欢的颜色</option><option value="-1">自定义问题</option>
        </select></label></div>
        <div class="field" hidden><label>自定义问题<input name="customquest"></label></div>
        <div class="field" hidden><label>安全问题答案<input name="answer" type="password"></label></div>
        <button type="button" class="btn" id="getImage" onclick="loginStep('begin')">获取 / 刷新验证图片</button>
        <img id="loginImage" hidden style="max-width:100%;vertical-align:middle" alt="萌享验证问答">
        <div class="field"><label>验证问答<input name="qanswer" required placeholder="按图片内容填写答案，3 分钟有效"></label></div>
        <button type="submit" class="btn primary" id="loginSubmit" disabled>登录并保存会话</button>
        <p id="loginResult" role="status"></p>
      </form>
    </details>
    <div id="mSettings"></div>
    <div id="mDiagnostic" hidden>
      <button type="button" class="btn" id="mTest" onclick="testConnection()">测试连接</button>
      <span class="hint">使用当前输入，不保存、不签到；Cookie 留空沿用已保存值。</span>
      <div id="mResult" role="status" style="white-space:pre-line;line-height:1.6;margin-top:8px"></div>
    </div>
    <p class="hint">账号 / 密码等登录信息保存在 tasks/&lt;任务名&gt;/config.json；密码类字段不回显，留空表示沿用已保存的值</p>
    <div class="modal-foot">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn primary" onclick="saveConfig()">保存</button>
    </div>
  </div>
</div>
<div class="toast" id="toast"></div>

<script>
let state = null;
let editName = null;
let removedSettings = [];
let testVersion = 0;

const esc = s => String(s ?? '').replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

let filter = '全部', revision = 0;
const expanded = new Set();
const labels = {moeshare:'萌享 MoeShare',hikarinagi:'Hikarinagi',breezeblue:'BreezeBlue',sd_exacg:'EXACG 绘图'};
const byId = id => document.getElementById(id);
async function refresh() {
  const version = ++revision;
  try {
    const data = await (await fetch('/api/state')).json();
    if (version !== revision) return;
    state = data;
    byId('now').textContent = '更新于 ' + state.now + ' · 每 10 秒刷新';
    render();
  } catch (e) { byId('now').textContent = '刷新失败，正在等待重新连接'; }
}

function statusOf(t) {
  if (t.running) return '运行中';
  if (!t.enabled) return '已停用';
  if (t.success_today) return '已完成';
  return t.records[0]?.ok === false ? '异常' : '待执行';
}
function openProxy() {
  byId('proxyAddress').value = state?.proxy || '';
  byId('proxyOverlay').classList.add('show');
  byId('proxyAddress').focus();
}
function closeProxy() { byId('proxyOverlay').classList.remove('show'); }
async function postJson(path, body) {
  const res = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const data = await res.json();
  if (!res.ok) throw new Error(data.message || '保存失败');
  return data;
}
async function saveProxy(e) {
  e.preventDefault();
  try {
    await postJson('/api/proxy', {address:byId('proxyAddress').value});
    closeProxy(); toast('全局代理已保存'); await refresh();
  } catch (err) {toast(err.message);}
}
async function toggleProxy(t, el) {
  if (el.checked && !state.proxy) { el.checked=false; openProxy(); toast('请先保存全局代理地址，再勾选任务'); return; }
  el.disabled = true;
  try {
    await postJson('/api/config/'+encodeURIComponent(t.name), {use_proxy:el.checked});
    toast(el.checked ? '已启用全局代理' : '已切换为直连');
  } catch (err) { toast(err.message); }
  await refresh();
}
function render() {
  if (!state) return;
  const box = document.getElementById('tasks');
  const active = state.tasks.filter(t => t.enabled);
  const done = active.filter(t=>t.success_today).length;
  const failures = active.filter(t=>statusOf(t)==='异常').length;
  byId('stats').innerHTML = `<div><strong>${done}</strong><em> / ${active.length}</em><br><small>已完成 / 已启用</small></div><div><b>${active.length-done-failures}</b><small>待完成</small></div><div><b>${failures}</b><small>异常</small></div><div><b>${state.tasks.length-active.length}</b><small>已停用</small></div>`;
  byId('progress').style.width = (active.length ? 100*done/active.length : 0)+'%';
  const tabs = ['全部','待完成','已完成','异常','已停用'];
  byId('filters').innerHTML = tabs.map(s=>`<button aria-pressed="${filter===s}" onclick="filter='${s}';render()">${s}</button>`).join('');
  if (!state.tasks.length) { box.innerHTML = '<div class="task empty">tasks 目录下没有任务, 放入 &lt;任务名&gt;/task.py 后会自动发现</div>'; return; }
  const q = byId('search').value.trim().toLowerCase();
  const visible = state.tasks.filter(t=>((labels[t.name]||'')+' '+t.name).toLowerCase().includes(q) &&
    (filter==='全部' || (filter==='待完成' ? t.enabled && !t.success_today && statusOf(t)!=='异常' : filter===statusOf(t))));
  const colors = {moeshare:['#ffebed','#b54860'],hikarinagi:['#f0ebff','#7453b9'],breezeblue:['#e4f2ff','#216fa8']};
  box.innerHTML = visible.map((t,i) => {
    const last = t.records[0];
    const status = statusOf(t), color=colors[t.name] || ['#e0f4ee','#057a6e'];
    const title = labels[t.name] || t.name;
    const rows = t.records.map(r =>
      `<tr><td>${esc(r.time.slice(5))}</td>` +
      `<td><span class="badge ${r.ok ? 'ok' : 'fail'}">${r.ok ? '成功' : '失败'}</span></td>` +
      `<td class="detail">${esc(r.detail)}</td></tr>`).join('');
    return `<article class="task">
      <div class="heading"><div class="title"><div class="avatar" style="background:${color[0]};color:${color[1]}">${esc(title[0].toUpperCase())}</div><div><h2>${esc(title)}</h2><small>${esc(t.name)}</small></div></div>
      <span class="badge ${status==='已完成'?'ok':status==='异常'?'fail':status==='已停用'?'muted':'wait'}">${status}</span></div>
      <div class="plan"><span><svg width="15" height="15" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" fill="none"><circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/></svg>每天 ${esc(t.run_at)}</span><span>下次：${esc(t.next_run)}</span></div>
      <details ${expanded.has(t.name)?'open':''}><summary><small><span>${last?esc(last.time)+' · '+(last.ok?'成功':'失败'):'尚无运行记录'}</span><span>历史记录 <span class="arrow">⌄</span></span></small><p class="${last&&!last.ok?'bad':''}">${esc(last?.detail || '可在编辑设置中配置签到凭据')}</p></summary>
      <div class="history"><table><tbody>${rows || '<tr><td class="empty">暂无记录</td></tr>'}</tbody></table></div></details>
      <div class="actions">${t.supports_proxy?`<label><input type="checkbox" ${t.use_proxy?'checked':''}>${t.use_proxy&&!state.proxy?'代理未配置':'使用代理'}</label>`:''}
      <button class="btn edit">编辑设置</button><button class="btn primary run" ${t.running?'disabled':''}>${t.running?'运行中':'立即运行'}</button></div>
    </article>`;
  }).join('') || '<div class="task empty">没有匹配的任务，请尝试其他筛选条件</div>';
  box.querySelectorAll('article').forEach((card,i)=>{
    const t=visible[i];
    card.querySelector('.edit').onclick=()=>openModal(t.name);
    card.querySelector('.run').onclick=()=>runNow(t.name);
    const cb=card.querySelector('input');
    if (cb) cb.onchange=()=>toggleProxy(t,cb);
    card.querySelector('details').ontoggle=e=>{if (card.isConnected) e.target.open?expanded.add(t.name):expanded.delete(t.name);};
  });
}

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  setTimeout(() => el.classList.remove('show'), 2500);
}

async function runNow(name) {
  const resp = await fetch('/api/run/' + encodeURIComponent(name), {method: 'POST'});
  const data = await resp.json();
  toast(data.message || '已触发');
  setTimeout(refresh, 800);
}

function openModal(name) {
  const t = state.tasks.find(x => x.name === name);
  if (!t) return;
  editName = name;
  clearLogin();
  byId('loginPanel').hidden=!t.can_login;
  resetTest();
  document.getElementById('mDiagnostic').hidden = !t.can_diagnose;
  removedSettings = [];
  document.getElementById('mTitle').textContent = name;
  document.getElementById('mEnabled').checked = t.enabled;
  byId('proxyCheck').style.display=t.supports_proxy?'flex':'none';
  byId('mProxy').checked=t.use_proxy;
  document.getElementById('mRunAt').value = t.run_at;
  document.getElementById('mRetries').value = t.max_retries;
  document.getElementById('mInterval').value = t.retry_interval;

  const schema = t.settings_schema || [];
  const settings = t.settings || {};
  const secretSet = new Set(t.secret_set || []);
  const known = new Set(schema.map(s => s.key));
  const extras = Object.keys(settings).filter(k => !known.has(k) && String(settings[k]) !== '');
  const html = schema.map(s => schemaField(s, settings, secretSet)).join('')
    + extras.map(k => customField(k, settings[k], true)).join('');
  document.getElementById('mSettings').innerHTML = html
    || '<p class="hint">该任务未声明设置项，可点"新增字段"手动添加（例如 account / password）</p>';
  document.getElementById('overlay').classList.add('show');
}

function schemaField(s, settings, secretSet) {
  const saved = secretSet.has(s.key);
  const value = s.secret ? '' : (settings[s.key] ?? s.default ?? '');
  const type = s.secret ? 'password' : (s.type || 'text');
  const placeholder = s.placeholder
    || (s.secret ? (saved ? '已保存，留空不修改' : '未配置') : '');
  return `<div class="field">` +
    `<label>${esc(s.label || s.key)}${s.required ? ' <span class="req">*</span>' : ''}` +
    `<code>${esc(s.key)}</code></label>` +
    `<input type="${esc(type)}" data-setting="${esc(s.key)}" data-secret="${s.secret ? 1 : 0}" ` +
    `value="${esc(value)}" placeholder="${esc(placeholder)}" autocomplete="off">` +
    (s.help ? `<p class="hint">${esc(s.help)}</p>` : '') +
    `</div>`;
}

function customField(key, value, orig) {
  return `<div class="field custom" data-custom="1" data-orig="${orig ? esc(key) : ''}">` +
    `<div class="row-key">` +
    `<input type="text" data-key placeholder="字段名" value="${esc(key || '')}">` +
    `<input type="text" data-value placeholder="字段值" value="${esc(value == null ? '' : value)}">` +
    `<button type="button" class="btn mini" onclick="removeCustomField(this)">删除</button>` +
    `</div></div>`;
}

function addCustomField() {
  const box = document.getElementById('mSettings');
  const hint = box.querySelector('p.hint');
  if (hint) hint.remove();
  box.insertAdjacentHTML('beforeend', customField('', '', false));
}

function removeCustomField(btn) {
  const row = btn.closest('[data-custom]');
  const orig = row.getAttribute('data-orig');
  if (orig) removedSettings.push(orig);
  row.remove();
}

let loginToken='', loginVersion=0;
function securityFields() {
  const fields=byId('loginForm').elements;
  for(const key of ['customquest','answer']) {
    const show=key==='answer'?fields.question.value!=='0':fields.question.value==='-1';
    fields[key].closest('.field').hidden=!show;
    fields[key].disabled=!show;
    fields[key].required=show;
    if(!show) fields[key].value='';
  }
}
function clearLogin() {
  loginVersion++; loginToken='';
  byId('loginPanel').open=false;
  byId('loginForm').reset(); securityFields();
  byId('loginImage').hidden=true; byId('loginImage').removeAttribute('src');
  byId('loginSubmit').disabled=true; byId('getImage').disabled=false;
  byId('loginResult').textContent='';
}
byId('mProxy').addEventListener('change',clearLogin);
byId('loginForm').onsubmit=e=>{e.preventDefault();loginStep('finish');};
async function loginStep(step) {
  const v=++loginVersion, form=byId('loginForm'), result=byId('loginResult');
  const begin=step==='begin';
  const body=begin?{}:Object.fromEntries(new FormData(form));
  body.token=loginToken; body.use_proxy=byId('mProxy').checked;
  loginToken=''; byId('loginImage').hidden=true;
  byId('getImage').disabled=byId('loginSubmit').disabled=true;
  result.textContent=begin?'正在获取验证图片…':'正在登录并核对个人中心…';
  form.elements.qanswer.value='';
  if(!begin){form.elements.pwpwd.value='';form.elements.answer.value='';}
  try {
    const data=await postJson('/api/login/moeshare/'+step,body);
    if(v!==loginVersion)return;
    if(begin){
      loginToken=data.token; byId('loginImage').src=data.image; byId('loginImage').hidden=false;
      byId('loginSubmit').disabled=false; result.textContent='';
    }else{
      form.reset();securityFields();resetTest();
      const input=document.querySelector('#mSettings [data-setting="cookie"]');
      input.value='';input.placeholder='已保存，留空不修改';
      result.textContent=data.message; await refresh();
    }
  }catch(err){if(v===loginVersion)result.textContent=err.message;}
  finally{if(v===loginVersion)byId('getImage').disabled=false;}
}

function resetTest() {
  testVersion++;
  document.getElementById('mTest').disabled = false;
  document.getElementById('mResult').textContent = '';
}
document.getElementById('mSettings').addEventListener('input', resetTest);

async function testConnection() {
  const version = ++testVersion;
  const btn = document.getElementById('mTest');
  const result = document.getElementById('mResult');
  const settings = {};
  document.querySelectorAll('#mSettings [data-setting]').forEach(el => {
    if (el.dataset.secret !== '1' || el.value) settings[el.dataset.setting] = el.value;
  });
  btn.disabled = true;
  result.textContent = '正在从 AutoQD 容器测试连接…';
  try {
    const response = await fetch('/api/diagnose/' + encodeURIComponent(editName), {
      method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({settings,use_proxy:byId('mProxy').checked})
    });
    const data = await response.json();
    if (version === testVersion) result.textContent = data.detail || data.message || '诊断失败';
  } catch {
    if (version === testVersion) result.textContent = '无法连接 AutoQD 诊断接口，请检查平台版本及网络。';
  } finally {
    if (version === testVersion) btn.disabled = false;
  }
}

function closeModal() { clearLogin(); resetTest(); document.getElementById('overlay').classList.remove('show'); }

async function saveConfig() {
  const task = state.tasks.find(x => x.name === editName);
  const secretSet = new Set((task && task.secret_set) || []);
  const settings = {};
  document.querySelectorAll('#mSettings [data-setting]').forEach(el => {
    if (el.dataset.secret === '1' && el.value === '') return;  // 密钥留空 = 保持原值
    settings[el.dataset.setting] = el.value;
  });
  document.querySelectorAll('#mSettings [data-custom]').forEach(row => {
    const key = row.querySelector('[data-key]').value.trim();
    if (!key) return;
    const value = row.querySelector('[data-value]').value;
    if (value === '' && secretSet.has(key)) return;
    settings[key] = value;
  });
  const body = {
    enabled: document.getElementById('mEnabled').checked,
    use_proxy: byId('mProxy').checked,
    run_at: document.getElementById('mRunAt').value,
    max_retries: parseInt(document.getElementById('mRetries').value, 10),
    retry_interval: parseInt(document.getElementById('mInterval').value, 10),
    settings: settings,
    remove_settings: removedSettings
  };
  const resp = await fetch('/api/config/' + encodeURIComponent(editName), {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
  const data = await resp.json();
  if (resp.ok) { toast('已保存并生效'); closeModal(); refresh(); }
  else toast(data.message || '保存失败');
}

document.getElementById('overlay').addEventListener('click', e => {
  if (e.target === e.currentTarget) closeModal();
});
byId('proxyOverlay').onclick=e=>{if(e.target===e.currentTarget) closeProxy();};
document.addEventListener('keydown',e=>{if(e.key==='Escape'){closeModal();closeProxy();}});
refresh();
setInterval(refresh, 10000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            body = PAGE_TEMPLATE.replace("__NOW__", f"{now():%Y-%m-%d %H:%M:%S}").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/state":
            self._send_json(200, build_state())
        else:
            self.send_error(404)

    def do_POST(self):
        path = urlparse(self.path).path
        run_match = re.fullmatch(r"/api/run/([^/]+)", path)
        cfg_match = re.fullmatch(r"/api/config/([^/]+)", path)
        diag_match = re.fullmatch(r"/api/diagnose/([^/]+)", path)
        if run_match:
            task = TASKS.get(run_match.group(1))
            if not task:
                self._send_json(404, {"ok": False, "message": "任务不存在"})
                return
            task.push_action("run")
            self._send_json(200, {"ok": True, "message": "已触发, 请稍后刷新查看结果"})
        elif path in ('/api/login/moeshare/begin', '/api/login/moeshare/finish'):
            task = TASKS.get('moeshare')
            if not task or not callable(getattr(task.module, 'begin_login', None)):
                self._send_json(404, {'ok': False, 'message': '请先更新萌享任务脚本'})
                return
            try:
                length = int(self.headers.get('Content-Length', 0))
                if self.headers.get_content_type() != 'application/json' or not 0 < length <= 8192:
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict) or not isinstance(body.get('use_proxy'), bool):
                    raise ValueError
            except ValueError:
                self._send_json(400, {'ok': False, 'message': '登录请求格式错误'})
                return
            try:
                proxy = runtime_config(task, {'use_proxy':body['use_proxy'], 'settings':{}})['settings']['proxy']
                if path.endswith('/begin'):
                    result = task.module.begin_login(proxy)
                else:
                    cookie = task.module.finish_login(proxy, body)
                    with task.lock:
                        cfg = task.get_config()
                        cfg['settings']['cookie'] = cookie
                        cfg['use_proxy'] = body['use_proxy']
                        task.save_config(cfg)
                        task.push_action('config')
                    result = {'message':'登录成功，已保存会话。可点击测试连接复核。'}
            except Exception as exc:
                message = str(exc) if type(exc) is ValueError else '登录请求或会话保存失败，请检查网络和配置目录权限'
                self._send_json(400, {'ok':False,'message':message})
                return
            self._send_json(200, {'ok':True, **result})
        elif path == '/api/proxy':
            try:
                length = int(self.headers.get('Content-Length', 0))
                if self.headers.get_content_type() != 'application/json' or not 0 < length <= 4096:
                    raise ValueError
                ok, message = save_proxy(json.loads(self.rfile.read(length))['address'])
            except (ValueError, KeyError, TypeError):
                ok, message = False, '代理设置格式错误'
            self._send_json(200 if ok else 400, {'ok': ok, 'message': message})
        elif cfg_match or diag_match:
            task = TASKS.get((cfg_match or diag_match).group(1))
            if not task:
                self._send_json(404, {"ok": False, "message": "任务不存在"})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if diag_match and (self.headers.get_content_type() != 'application/json' or not 0 < length <= 65536):
                    raise ValueError
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                self._send_json(400, {"ok": False, "message": "请求体格式错误"})
                return
            if diag_match:
                diagnose = getattr(task.module, 'diagnose', None)
                values = body.get('settings', {})
                if not callable(diagnose) or not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
                    self._send_json(400, {'ok': False, 'message': '任务不支持诊断或参数有误'})
                    return
                cfg = task.get_config()
                for field in task.get_settings_schema():
                    key = field['key']
                    if key in values and (values[key] or not field['secret']):
                        cfg['settings'][key] = values[key]
                try:
                    if isinstance(body.get('use_proxy'), bool):
                        cfg['use_proxy'] = body['use_proxy']
                    result = diagnose(runtime_config(task, cfg))
                except ValueError as exc:
                    result = {'ok': False, 'detail': str(exc)}
                except Exception:
                    result = {'ok': False, 'detail': '任务诊断异常，请检查配置'}
                self._send_json(200, result)
                return
            ok, message = update_config(task, body)
            self._send_json(200 if ok else 400, {"ok": ok, "message": message})
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):
        pass  # 屏蔽访问日志


def build_state():
    data = {"now": f"{now():%Y-%m-%d %H:%M:%S}", "tasks": [], 'proxy': global_proxy()}
    with TASKS_LOCK:  # 后台扫描会新增任务, 取快照避免遍历时字典被改动
        snapshot = sorted(TASKS.values(), key=lambda t: t.name)
    for task in snapshot:
        cfg = task.get_config()
        schema = task.get_settings_schema()
        raw_settings = cfg.get("settings", {})
        secret_keys = {item["key"] for item in schema if item["secret"]}
        secret_keys |= {k for k in raw_settings if SECRET_KEY_RE.search(str(k))}
        # 密钥类字段不回显明文, 仅告知"已配置", 避免浏览器/日志泄露
        settings = {k: ("" if k in secret_keys else v) for k, v in raw_settings.items()}
        secret_set = [k for k in raw_settings if k in secret_keys and str(raw_settings[k])]
        data["tasks"].append({
            "name": task.name,
            "enabled": bool(cfg.get("enabled", True)),
            "run_at": cfg.get("run_at", "08:30"),
            "max_retries": cfg.get("max_retries", 3),
            "retry_interval": cfg.get("retry_interval", 600),
            "settings": settings,
            "secret_set": secret_set,
            "settings_schema": schema,
            "can_diagnose": callable(getattr(task.module, 'diagnose', None)),
            'can_login': task.name == 'moeshare' and callable(getattr(task.module, 'begin_login', None)),
            'supports_proxy': bool(getattr(task.module, 'SUPPORTS_PROXY', False)),
            'use_proxy': bool(cfg.get('use_proxy')),
            "next_run": task.next_run,
            "running": task.running,
            "success_today": task.success_today(),
            "records": task.snapshot_records(20),
        })
    return data


def update_config(task, body):
    cfg = task.get_config()
    if getattr(task.module, 'SUPPORTS_PROXY', False) and 'use_proxy' in body:
        if not isinstance(body['use_proxy'], bool):
            return False, '代理开关格式错误'
        if body['use_proxy'] and not global_proxy():
            return False, '请先在全局代理中保存地址'
        cfg['use_proxy'] = body['use_proxy']
    if "enabled" in body:
        cfg["enabled"] = bool(body["enabled"])
    if "run_at" in body:
        value = str(body["run_at"]).strip()
        if not re.fullmatch(r"\d{1,2}:\d{2}", value):
            return False, "签到时刻格式应为 HH:MM"
        hour, minute = (int(p) for p in value.split(":"))
        if hour > 23 or minute > 59:
            return False, "签到时刻超出范围"
        cfg["run_at"] = f"{hour:02d}:{minute:02d}"
    if "max_retries" in body:
        try:
            retries = int(body["max_retries"])
        except (TypeError, ValueError):
            return False, "重试次数必须是数字"
        if not 0 <= retries <= 20:
            return False, "重试次数应在 0-20 之间"
        cfg["max_retries"] = retries
    if "retry_interval" in body:
        try:
            interval = int(body["retry_interval"])
        except (TypeError, ValueError):
            return False, "重试间隔必须是数字"
        if not 30 <= interval <= 86400:
            return False, "重试间隔应在 30-86400 秒之间"
        cfg["retry_interval"] = interval
    if "settings" in body:
        if not isinstance(body["settings"], dict):
            return False, "settings 格式错误"
        secret_keys = {
            item["key"] for item in task.get_settings_schema() if item["secret"]
        }
        merged = dict(cfg.get("settings", {}))
        for key, value in body["settings"].items():
            key = str(key).strip()
            if not key or (key == 'proxy' and getattr(task.module, 'SUPPORTS_PROXY', False)):
                continue
            value = "" if value is None else str(value)
            is_secret = key in secret_keys or bool(SECRET_KEY_RE.search(key))
            if is_secret and value == "" and key in merged:
                continue  # 密钥不回显, 留空表示保持原值
            merged[key] = value
        for key in body.get("remove_settings") or []:
            merged.pop(str(key).strip(), None)  # 允许删除字段
        cfg["settings"] = merged
    task.save_config(cfg)
    task.push_action("config")
    log(f"[{task.name}] 配置已更新: 每天 {cfg['run_at']}, "
        f"重试 {cfg['max_retries']} 次 / {cfg['retry_interval']} 秒, "
        f"{'启用' if cfg['enabled'] else '禁用'}")
    return True, "已保存"


TASKS = {}
TASKS_LOCK = threading.RLock()
RESCAN_INTERVAL = max(int(os.getenv("RESCAN_INTERVAL", "30")), 5)  # 秒, 定期发现 tasks/ 下新增任务


def register_new_tasks():
    """扫描 tasks/ 目录, 为尚未加载的任务建线程, 返回新增任务名列表"""
    with TASKS_LOCK:
        known = set(TASKS)
    discovered = discover_tasks(skip=known)
    added = []
    with TASKS_LOCK:
        for name, task in discovered.items():
            if name not in TASKS:
                TASKS[name] = task
                added.append(task)
    for task in added:
        log(f"加载任务: {task.name}")
        threading.Thread(target=task_worker, args=(task,), daemon=True).start()
    return [task.name for task in added]


def reload_changed_tasks():
    """task.py 有改动时重载模块并重启任务线程, 免重启生效, 返回已重载任务名"""
    with TASKS_LOCK:
        current = list(TASKS.items())
    reloaded = []
    for name, task in current:
        task_file = os.path.join(TASKS_DIR, name, "task.py")
        try:
            mtime = os.path.getmtime(task_file)
        except OSError:
            continue
        if mtime <= task.source_mtime:
            continue
        if task.running:  # 正在执行, 下一轮再换, 避免打断
            continue
        try:
            module, warning = import_task_module(name, task_file)
        except Exception as exc:
            log(f"重载任务 {name} 失败: {exc}")
            continue
        new_task = Task(name, module)
        with TASKS_LOCK:
            TASKS[name] = new_task
        task.retired = True
        task.event.set()
        log(f"检测到 {name}/task.py 更新, 已重载并重启线程" + (f" ({warning})" if warning else ""))
        threading.Thread(target=task_worker, args=(new_task,), daemon=True).start()
        reloaded.append(name)
    return reloaded


def remove_missing_tasks():
    """任务目录被删除时停止并移除任务, 返回已移除任务名"""
    if not os.path.isdir(TASKS_DIR):  # 挂载目录异常时不误删
        return []
    with TASKS_LOCK:
        current = list(TASKS.items())
    removed = []
    for name, task in current:
        task_dir = os.path.join(TASKS_DIR, name)
        if os.path.isfile(os.path.join(task_dir, "task.py")):
            continue
        with TASKS_LOCK:
            TASKS.pop(name, None)
        task.retired = True
        task.event.set()
        log(f"任务目录已移除, 停止任务: {name}")
        removed.append(name)
    return removed


def rescan_worker(interval):
    """新增或更新任务后无需重启, 后台定期扫描并自动接管"""
    while True:
        time.sleep(interval)
        try:
            added = register_new_tasks()
            reloaded = reload_changed_tasks()
            removed = remove_missing_tasks()
        except Exception as exc:
            log(f"扫描任务失败: {exc}")
            continue
        if added:
            log(f"新任务已接管: {', '.join(added)}")
        if reloaded:
            log(f"任务脚本已重载: {', '.join(reloaded)}")
        if removed:
            log(f"已移除的任务: {', '.join(removed)}")


def main():
    register_new_tasks()
    threading.Thread(target=rescan_worker, args=(RESCAN_INTERVAL,), daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log(f"平台启动, 管理页面: http://0.0.0.0:{PORT} (每 {RESCAN_INTERVAL} 秒扫描新任务)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
