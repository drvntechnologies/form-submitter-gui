#!/usr/bin/env python3
"""
Form Submitter GUI (DRVN) - liquid glass desktop interface for form_submitter.py.

Starts a small local web server (127.0.0.1 only) and opens the interface in a
native window (pywebview: WKWebView on macOS). If pywebview is unavailable it
falls back to a Chrome/Edge "app" window, then to the default browser.

The GUI runs the unchanged form_submitter.py as a subprocess, so the command
line keeps working exactly as before. Dry run is always ON when the app opens.

Captchas are never solved automatically (no solver services).
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    import yaml
    import form_submitter as fs
except ImportError as e:  # pragma: no cover
    print(f"Missing dependency ({e}). Run ./setup.sh first.")
    sys.exit(1)

GUI_DIR = HERE / "gui"
CONFIG_PATH = HERE / "config.yaml"
GUI_RUNS = HERE / "results" / "gui_runs"
UPLOADS = HERE / "inputs"

SENDER_KEYS = ["first_name", "last_name", "full_name", "email", "phone", "company",
               "website", "address", "city", "state", "zip"]


# ---------------------------------------------------------------------------
# config.yaml editing that keeps comments
# ---------------------------------------------------------------------------
def _yaml_scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps("" if v is None else str(v), ensure_ascii=False)


def _split_comment(rest: str) -> str:
    """Return the trailing '  # comment' of a YAML value, if any."""
    in_q = None
    for i, ch in enumerate(rest):
        if in_q:
            if ch == in_q:
                in_q = None
        elif ch in "\"'":
            in_q = ch
        elif ch == "#" and i > 0 and rest[i - 1] in " \t":
            j = i
            while j > 0 and rest[j - 1] in " \t":
                j -= 1
            return rest[j:]
    return ""


def update_config_text(text: str, updates: dict, sender: dict | None = None) -> str:
    lines = text.splitlines()
    done = set()
    out = []
    in_sender = False
    sender = dict(sender or {})
    sender_done = set()
    sender_indent = "  "
    sender_end_idx = None
    last_sender_line = None
    for idx, line in enumerate(lines):
        if line is None:
            continue
        # commented-out "# proxy_file: proxies.txt": turn it into the real key when a value is given
        m_c = re.match(r"^#\s*(proxy_file)\s*:(.*)$", line)
        if m_c and "proxy_file" in updates and "proxy_file" not in done and updates["proxy_file"] not in (None, ""):
            out.append("proxy_file: " + _yaml_scalar(updates["proxy_file"]))
            done.add("proxy_file")
            continue
        m_top = re.match(r"^([A-Za-z_][\w]*)\s*:(.*)$", line)
        if m_top:
            key = m_top.group(1)
            if in_sender:
                in_sender = False
                sender_end_idx = len(out)
            in_sender = key == "sender"
            if key in updates and key not in done:
                comment = _split_comment(m_top.group(2))
                val = updates[key]
                if isinstance(val, list):
                    c = ("  " + comment.strip()) if comment.strip() else ""
                    if not val:
                        out.append(f"{key}: []{c}")
                    else:
                        out.append(f"{key}:{c}")
                        out.extend(f"  - {_yaml_scalar(x)}" for x in val)
                    done.add(key)
                    # drop an old block list ("- item" lines) that belonged to this key
                    for k in range(idx + 1, len(lines)):
                        nxt = lines[k]
                        if nxt is None:
                            continue
                        if nxt.lstrip().startswith("- ") or (nxt.startswith((" ", "\t")) and nxt.strip()):
                            lines[k] = None
                        else:
                            break
                    continue
                if key in ("subject",) or not isinstance(val, str) or "\n" not in val:
                    out.append(f"{key}: {_yaml_scalar(val)}" + (("  " + comment.strip()) if comment.strip() else ""))
                else:
                    out.append(f"{key}: |" + (("  " + comment.strip()) if comment.strip() else ""))
                    out.extend(("  " + l) if l else "" for l in val.split("\n"))
                done.add(key)
                # skip old block scalar body
                if m_top.group(2).strip().startswith(("|", ">")):
                    lines_skip = idx
                    # mark following indented lines for removal
                    for k in range(idx + 1, len(lines)):
                        if lines[k].strip() == "" or lines[k].startswith((" ", "\t")):
                            lines[k] = None
                        else:
                            break
                continue
        elif in_sender:
            m_s = re.match(r"^(\s+)([A-Za-z_][\w]*)\s*:(.*)$", line)
            if m_s:
                sender_indent = m_s.group(1)
                last_sender_line = len(out)
                k = m_s.group(2)
                if k in sender:
                    comment = _split_comment(m_s.group(3))
                    out.append(f"{sender_indent}{k}: {_yaml_scalar(sender[k])}" + (("  " + comment.strip()) if comment.strip() else ""))
                    sender_done.add(k)
                    last_sender_line = len(out) - 1
                    continue
        if line is None:
            continue
        out.append(line)
    if in_sender:
        sender_end_idx = len(out)
    missing_sender = [k for k in sender if k not in sender_done]
    if missing_sender:
        if sender_end_idx is None:
            out.append("sender:")
            sender_end_idx = len(out)
        # insert right after the last sender key
        pos = (last_sender_line + 1) if last_sender_line is not None else sender_end_idx
        for k in missing_sender:
            out.insert(pos, f"{sender_indent}{k}: {_yaml_scalar(sender[k])}")
            pos += 1
    for key, val in updates.items():
        if key in done:
            continue
        if isinstance(val, list):
            if not val:
                out.append(f"{key}: []")
            else:
                out.append(f"{key}:")
                out.extend(f"  - {_yaml_scalar(x)}" for x in val)
        elif isinstance(val, str) and "\n" in val:
            out.append(f"{key}: |")
            out.extend(("  " + l) if l else "" for l in val.split("\n"))
        else:
            out.append(f"{key}: {_yaml_scalar(val)}")
    return "\n".join(out) + "\n"


def save_config(updates: dict, sender: dict | None = None) -> None:
    text = CONFIG_PATH.read_text(encoding="utf-8") if CONFIG_PATH.exists() else ""
    new = update_config_text(text, updates, sender)
    yaml.safe_load(new)  # validate before writing
    tmp = CONFIG_PATH.with_suffix(".yaml.tmp")
    tmp.write_text(new, encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    # verify values round-trip
    check = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    for k, v in updates.items():
        got = check.get(k)
        if isinstance(v, list):
            if [str(x) for x in (got or [])] != [str(x) for x in v]:
                raise ValueError(f"could not save {k}")
        elif isinstance(v, bool):
            if bool(got) != v:
                raise ValueError(f"could not save {k}")
        elif isinstance(v, (int, float)):
            if got is None or float(got) != float(v):
                raise ValueError(f"could not save {k}")
        elif isinstance(v, str) and (got or "").rstrip("\n") != v.rstrip("\n"):
            raise ValueError(f"could not save {k}")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def resolve(p: str) -> Path:
    pp = Path(str(p)).expanduser()
    return pp if pp.is_absolute() else HERE / pp


def read_csv_rows(path: Path) -> tuple[list[str], list[dict]]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        cols = [c for c in (reader.fieldnames or []) if c]
        rows = [{(k.strip() if k else k): (v or "").strip() for k, v in r.items() if k} for r in reader]
    return cols, rows


def url_column_for(cols: list[str], cfg: dict) -> str | None:
    lower = {c.lower().strip(): c for c in cols}
    for cand in [cfg.get("url_column", "website")] + list(cfg.get("fallback_url_columns") or fs.DEFAULTS["fallback_url_columns"]):
        if cand and cand.lower() in lower:
            return lower[cand.lower()]
    return None


def open_path(path: Path) -> str:
    if not path.exists():
        return f"Not found yet: {path}"
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        elif os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return ""
    except Exception as e:
        return str(e)


def read_results_header(path: Path) -> list[str]:
    with open(path, newline="", encoding="utf-8") as f:
        return next(csv.reader(f), [])


def read_results(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except Exception:
        return []


# ---------------------------------------------------------------------------
# run manager
# ---------------------------------------------------------------------------
SPEED_KEYS = {  # key: (label, minimum, integer?)
    "concurrency": ("Sites at the same time", 1, True),
    "delay_min": ("Shortest delay between sites", 0, False),
    "delay_max": ("Longest delay between sites", 0, False),
    "page_timeout": ("Page load timeout", 1, False),
    "success_wait": ("Confirmation wait", 0, False),
}


def _proxy_file_count(pf) -> int | None:
    if not pf:
        return None
    try:
        path = resolve(str(pf))
        return len(fs.read_proxy_file(path)) if path.exists() else -1
    except Exception:
        return -1


def _num(v):
    f = float(v)
    return int(f) if f.is_integer() else f


def coerce_extra(body: dict) -> tuple[dict, str]:
    """Validate proxies / proxy file / speed settings coming from the GUI."""
    up: dict = {}
    if "proxies" in body:
        raw = body["proxies"]
        if isinstance(raw, str):
            raw = raw.splitlines()
        proxies = []
        for x in raw or []:
            x = str(x).strip()
            if x and not x.startswith("#"):
                proxies.append(x)
        for x in proxies:
            try:
                fs.parse_proxy(x)
            except Exception:
                return {}, f"Can't read proxy: {x}"
        up["proxies"] = proxies
    if "proxy_file" in body:
        pf = str(body.get("proxy_file") or "").strip()
        if pf:
            path = resolve(pf)
            if not path.is_file():
                return {}, f"Proxy file not found: {pf}"
            for x in fs.read_proxy_file(path):
                try:
                    fs.parse_proxy(x)
                except Exception:
                    return {}, f"Can't read proxy in file: {x}"
            try:
                pf = str(path.relative_to(HERE))
            except ValueError:
                pf = str(path)
        up["proxy_file"] = pf
    for k, (label, lo, is_int) in SPEED_KEYS.items():
        if k in body and body[k] not in (None, ""):
            try:
                v = _num(body[k])
            except (TypeError, ValueError):
                return {}, f"{label} must be a number."
            if v < lo:
                return {}, f"{label} must be at least {lo}."
            if is_int and not isinstance(v, int):
                return {}, f"{label} must be a whole number."
            up[k] = v
    if "block_resources" in body:
        up["block_resources"] = bool(body["block_resources"])
    cfg = fs.load_config(CONFIG_PATH)
    dmin = up.get("delay_min", cfg.get("delay_min", 0))
    dmax = up.get("delay_max", cfg.get("delay_max", 0))
    try:
        if float(dmin) > float(dmax):
            return {}, "Shortest delay can't be larger than the longest delay."
    except (TypeError, ValueError):
        pass
    return up, ""


class Runner:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.log: list[str] = []
        self.state = "idle"       # idle | running | stopping | finished | stopped | failed
        self.mode = "dry"
        self.started_at = None
        self.ended_at = None
        self.exit_code = None
        self.sites: list[dict] = []   # planned sites in order
        self.current = None
        self.total = 0
        self.summary = {}
        self.results_path = HERE / "results" / "results.csv"
        self.captcha_path = HERE / "results" / "captcha_sites.csv"
        self.shots_dir = HERE / "screenshots"
        self.run_results: Path | None = None
        self.pitch_info = ""
        self.input_csv = ""
        self.plan_info = {}

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, opts: dict) -> str:
        with self.lock:
            if self.running:
                return "A run is already going."
            cfg = fs.load_config(CONFIG_PATH)
            input_csv = resolve(opts.get("input_csv") or cfg["input_csv"])
            if not input_csv.exists():
                return f"Input CSV not found: {input_csv}"
            live = bool(opts.get("live"))
            GUI_RUNS.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            run_cfg_path = GUI_RUNS / f"config_{stamp}.yaml"
            base_text = CONFIG_PATH.read_text(encoding="utf-8") if CONFIG_PATH.exists() else ""
            updates = {
                "input_csv": str(input_csv),
                "dry_run": not live,
                "pitch_column": opts.get("pitch_column", cfg.get("pitch_column", "auto")),
                "captcha_mode": opts.get("captcha_mode") or cfg.get("captcha_mode", "skip"),
                "resume": bool(opts.get("resume", True)),
            }
            if opts.get("limit") not in (None, "", 0, "0"):
                updates["max_sites"] = int(opts["limit"])
            else:
                updates["max_sites"] = 0
            run_cfg_path.write_text(update_config_text(base_text, updates), encoding="utf-8")
            rcfg = fs.load_config(run_cfg_path)
            self.results_path = resolve(rcfg["results_csv"])
            self.captcha_path = resolve(rcfg["captcha_sites_csv"])
            self.shots_dir = resolve(rcfg["screenshot_dir"])
            self.plan_info = plan_sites(input_csv, rcfg, self.results_path)
            self.sites = [dict(s, status="queued", detail="", screenshot="", pitch_source="") for s in self.plan_info["todo"]]
            self.total = len(self.sites)
            self.current = None
            self.log = []
            self.summary = {}
            self.pitch_info = ""
            self.mode = "live" if live else "dry"
            self.state = "running"
            self.started_at = time.time()
            self.ended_at = None
            self.exit_code = None
            self.input_csv = str(input_csv)
            before = self.results_path.stat().st_size if self.results_path.exists() else 0
            self._results_before = before
            cmd = [sys.executable, "-u", str(HERE / "form_submitter.py"), "--config", str(run_cfg_path),
                   "--input", str(input_csv), "--live" if live else "--dry-run"]
            if updates["captcha_mode"] == "manual":
                cmd += ["--captcha-mode", "manual"]
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            self.proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, bufsize=1, env=env, start_new_session=True)
            threading.Thread(target=self._reader, daemon=True).start()
            return ""

    def _reader(self):
        proc = self.proc
        assert proc and proc.stdout
        for line in proc.stdout:
            self._handle(line.rstrip("\n"))
        code = proc.wait()
        self.exit_code = code
        self.ended_at = time.time()
        if self.state == "stopping":
            self.state = "stopped"
            for s in self.sites:
                if s["status"] in ("queued", "working"):
                    s["status"] = "not_run"
        elif code == 0:
            self.state = "finished"
            for s in self.sites:
                if s["status"] in ("queued", "working"):
                    s["status"] = "not_run"
        else:
            self.state = "failed"
        self._sync_results()

    def _handle(self, line: str):
        self.log.append(line)
        if len(self.log) > 3000:
            del self.log[:1000]
        body = re.sub(r"^\[\d\d:\d\d:\d\d\]\s*", "", line)
        m = re.match(r"^\((\d+)/(\d+)\)\s+(.+?)\s+\.\.\.$", body)
        if m:
            i = int(m.group(1)) - 1
            if 0 <= i < len(self.sites):
                self.sites[i]["status"] = "working"
                self.current = i
            return
        m = re.match(r"^\s*->\s+(?:(\S+?):\s+)?(\w+)\s*(?:\|\s*(.*))?$", body)
        if m:
            dom, status, rest = m.group(1), m.group(2), m.group(3) or ""
            idx = None
            if dom:
                idx = next((k for k, s in enumerate(self.sites) if s["domain"] == dom and s["status"] in ("queued", "working", "captcha_waiting")), None)
            elif self.current is not None:
                idx = self.current
            if idx is not None:
                self.sites[idx]["status"] = status
                self.sites[idx]["detail"] = rest
            self._sync_results()
            return
        if "captcha found, saved for manual solving at the end" in body and self.current is not None:
            self.sites[self.current]["status"] = "captcha_waiting"
            return
        if body.startswith("Pitch:") or body.startswith("Subject:"):
            self.pitch_info = (self.pitch_info + " " + body).strip()
        if body.startswith("Done. "):
            for part in body[6:].split(", "):
                if ":" in part:
                    k, v = part.rsplit(":", 1)
                    try:
                        self.summary[k.strip()] = int(v)
                    except ValueError:
                        pass

    def _sync_results(self):
        rows = read_results(self.results_path)
        by_url = {}
        for r in rows:
            by_url[r.get("url", "")] = r
        # Rows written by THIS run. With concurrency > 1 the "-> status" log lines carry no
        # site name, so log-based status can land on the wrong row; the results CSV is exact.
        run_rows = {}
        before = getattr(self, "_results_before", None)
        if before is not None and self.results_path.exists():
            try:
                with open(self.results_path, "rb") as f:
                    f.seek(before)
                    chunk = f.read().decode("utf-8", "replace")
                import io as _io
                if before == 0:
                    new_rows = list(csv.DictReader(_io.StringIO(chunk)))
                else:
                    hdr = read_results_header(self.results_path)
                    new_rows = list(csv.DictReader(_io.StringIO(chunk), fieldnames=hdr))
                for r in new_rows:
                    if r.get("url"):
                        run_rows[r["url"]] = r
            except Exception:
                run_rows = {}
        for s in self.sites:
            r = by_url.get(s["url"])
            if r and s["status"] not in ("queued",):
                s["screenshot"] = r.get("screenshot", "")
                s["contact_page_url"] = r.get("contact_page_url", "")
                s["fields_filled"] = r.get("fields_filled", "")
                mv = r.get("message_variant", "")
                s["pitch_source"] = "CSV pitch" if mv == "csv" else ("default" if mv != "" else "")
                if r.get("error") and not s.get("error"):
                    s["error"] = r.get("error", "")
                s["error"] = r.get("error", "")
                if s["status"] in ("working",) and self.state not in ("running", "stopping"):
                    s["status"] = r.get("status", s["status"])
            rr = run_rows.get(s["url"])
            if rr and rr.get("status"):
                s["status"] = rr["status"]

    def stop(self) -> str:
        with self.lock:
            if not self.running:
                return "Nothing is running."
            self.state = "stopping"
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGINT)
            except Exception:
                try:
                    self.proc.send_signal(signal.SIGINT)
                except Exception as e:
                    return str(e)
            threading.Thread(target=self._force_kill, args=(self.proc,), daemon=True).start()
            return ""

    def _force_kill(self, proc):
        try:
            proc.wait(timeout=15)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                pass

    def snapshot(self) -> dict:
        self._sync_results()
        done = sum(1 for s in self.sites if s["status"] not in ("queued", "working", "captcha_waiting", "not_run"))
        counts: dict[str, int] = {}
        for s in self.sites:
            counts[s["status"]] = counts.get(s["status"], 0) + 1
        return {
            "state": self.state, "mode": self.mode, "running": self.running,
            "total": self.total, "done": done, "current": self.current,
            "sites": self.sites, "counts": counts, "summary": self.summary,
            "log": self.log[-400:], "exit_code": self.exit_code,
            "started_at": self.started_at, "ended_at": self.ended_at,
            "pitch_info": self.pitch_info, "input_csv": self.input_csv,
            "plan": {k: v for k, v in self.plan_info.items() if k != "todo"},
            "results_csv": str(self.results_path), "captcha_csv": str(self.captcha_path),
            "screenshots": str(self.shots_dir),
        }


def plan_sites(input_csv: Path, cfg: dict, results_path: Path) -> dict:
    """Mirror the submitter's input filtering so the GUI can show the queue."""
    cols, raw = read_csv_rows(input_csv)
    url_col = url_column_for(cols, cfg)
    pitch_setting = cfg.get("pitch_column", "auto")
    pitch_col = fs.detect_column(cols, pitch_setting, fs.PITCH_COLUMN_NAMES)
    subj_col = fs.detect_column(cols, cfg.get("pitch_subject_column", "auto"), fs.SUBJECT_COLUMN_NAMES)
    info = {"columns": cols, "url_column": url_col, "pitch_column": pitch_col,
            "subject_column": subj_col, "rows": len(raw), "todo": []}
    if not url_col:
        info["error"] = f"No website column found. Columns: {', '.join(cols)}"
        return info
    name_col = None
    lower = {c.lower().strip(): c for c in cols}
    for cand in [cfg.get("name_column") or "name", "business_name", "title", "company"]:
        if cand and cand.lower() in lower:
            name_col = lower[cand.lower()]
            break
    rows = []
    no_url = 0
    for r in raw:
        url = fs.normalize_url(r.get(url_col, ""))
        if not url:
            no_url += 1
            continue
        rows.append({"url": url, "domain": fs.norm_domain(url), "name": r.get(name_col, "") if name_col else "",
                     "pitch": (r.get(pitch_col, "") if pitch_col else ""), "_row": r})
    done_urls, done_domains = set(), set()
    if cfg.get("resume", True) and results_path.exists():
        retry = set(cfg.get("retry_statuses") or [])
        for r in read_results(results_path):
            st = r.get("status", "")
            if st in retry:
                continue
            if not cfg.get("dry_run", True) and st == "dry_run" and cfg.get("rerun_dry_runs_when_live", True):
                continue
            done_urls.add(r.get("url", ""))
            if r.get("domain"):
                done_domains.add(r["domain"])
    todo, seen = [], set()
    skipped_done = skipped_dup = 0
    for r in rows:
        if r["url"] in done_urls or (cfg.get("dedupe_by_domain", True) and r["domain"] in done_domains):
            skipped_done += 1
            continue
        if cfg.get("dedupe_by_domain", True):
            if r["domain"] in seen:
                skipped_dup += 1
                continue
            seen.add(r["domain"])
        todo.append(r)
    limit = int(cfg.get("max_sites") or 0)
    if limit:
        todo = todo[:limit]
    info.update(with_url=len(rows), no_url=no_url, already_done=skipped_done, duplicates=skipped_dup,
                to_process=len(todo), with_pitch=sum(1 for r in todo if r["pitch"].strip()))
    # rendered preview of the message each site will get
    preview = []
    for r in todo:
        row = dict(r["_row"])
        row["_url"], row["_name"], row["_domain"] = r["url"], r["name"], r["domain"]
        preview.append(row)
    info["todo"] = [{k: v for k, v in r.items() if k != "_row"} for r in todo]
    info["_rows"] = preview
    return info


RUNNER = Runner()
LAST_PING = {"t": time.time(), "seen": False}
WINDOW = {"native": False}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "FormSubmitterGUI/1.0"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _file(self, path: Path, ctype: str):
        if not path.exists() or not path.is_file():
            self.send_error(404)
            return
        b = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode() or "{}")
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path
        if p in ("/", "/index.html"):
            return self._file(GUI_DIR / "index.html", "text/html; charset=utf-8")
        if p.startswith("/gui/"):
            name = Path(p).name
            ctype = {"css": "text/css", "js": "application/javascript"}.get(name.rsplit(".", 1)[-1], "application/octet-stream")
            return self._file(GUI_DIR / name, ctype)
        if p == "/api/state":
            LAST_PING["t"] = time.time()
            LAST_PING["seen"] = True
            return self._json(self.state())
        if p == "/api/status":
            LAST_PING["t"] = time.time()
            LAST_PING["seen"] = True
            return self._json(RUNNER.snapshot())
        if p == "/api/shot":
            rel = (q.get("p") or [""])[0]
            path = Path(rel) if os.path.isabs(rel) else HERE / rel
            try:
                path = path.resolve()
                ok = any(str(path).startswith(str(d.resolve())) for d in (HERE / "screenshots", RUNNER.shots_dir))
            except Exception:
                ok = False
            if not ok or path.suffix.lower() != ".png":
                return self.send_error(403)
            return self._file(path, "image/png")
        if p == "/api/proxy_file_count":
            return self._json({"count": _proxy_file_count(q.get("path", [""])[0])})
        if p == "/api/list_csv":
            return self._json(self.list_csv(q.get("dir", [""])[0], q.get("kind", ["csv"])[0]))
        self.send_error(404)

    def do_POST(self):
        p = urlparse(self.path).path
        body = self._body()
        try:
            if p == "/api/save":
                return self._json(self.save(body))
            if p == "/api/inspect":
                return self._json(self.inspect(body))
            if p == "/api/preview":
                return self._json(self.preview(body))
            if p == "/api/start":
                err = self.apply_form(body)
                if err:
                    return self._json({"error": err})
                err = RUNNER.start(body)
                return self._json({"error": err} if err else {"ok": True})
            if p == "/api/stop":
                err = RUNNER.stop()
                return self._json({"error": err} if err else {"ok": True})
            if p == "/api/open":
                return self._json(self.open_item(body))
            if p == "/api/upload":
                return self._json(self.upload(body))
            if p == "/api/quit":
                threading.Thread(target=shutdown, daemon=True).start()
                return self._json({"ok": True})
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
        self.send_error(404)

    # ----- api -----
    def state(self):
        cfg = fs.load_config(CONFIG_PATH)
        csvs = sorted({str(p.relative_to(HERE)) if str(p).startswith(str(HERE)) else str(p)
                       for p in list(HERE.glob("*.csv")) + list(UPLOADS.glob("*.csv"))})
        return {
            "config": {
                "input_csv": cfg.get("input_csv", ""),
                "sender": {k: cfg["sender"].get(k, "") for k in SENDER_KEYS},
                "subject": cfg.get("subject", ""),
                "message": (cfg.get("message") or "").rstrip("\n"),
                "pitch_column": cfg.get("pitch_column", "auto"),
                "captcha_mode": cfg.get("captcha_mode", "skip"),
                "resume": bool(cfg.get("resume", True)),
                "config_dry_run": bool(cfg.get("dry_run", True)),
                "variants": len(cfg.get("message_variants") or []),
                "delay_min": cfg.get("delay_min"), "delay_max": cfg.get("delay_max"),
                "proxies": [x if isinstance(x, str) else json.dumps(x) for x in (cfg.get("proxies") or [])],
                "proxy_file": cfg.get("proxy_file") or "",
                "proxy_file_count": _proxy_file_count(cfg.get("proxy_file")),
                "concurrency": cfg.get("concurrency", 1),
                "page_timeout": cfg.get("page_timeout", 30),
                "success_wait": cfg.get("success_wait", 12),
                "block_resources": bool(cfg.get("block_resources", False)),
            },
            "csv_files": csvs,
            "project_dir": str(HERE),
            "platform": sys.platform,
            "native_window": WINDOW["native"],
            "run": RUNNER.snapshot(),
        }

    def apply_form(self, body: dict) -> str:
        """Save sender/message/pitch settings (never dry_run) to config.yaml."""
        updates = {}
        sender = None
        if "subject" in body:
            updates["subject"] = body["subject"]
        if "message" in body:
            updates["message"] = body["message"]
        if "pitch_column" in body:
            updates["pitch_column"] = body["pitch_column"] or "auto"
        if "captcha_mode" in body and body["captcha_mode"] in ("skip", "manual"):
            updates["captcha_mode"] = body["captcha_mode"]
        if "input_csv" in body and body["input_csv"]:
            updates["input_csv"] = body["input_csv"]
        extra, err = coerce_extra(body)
        if err:
            return err
        if "proxy_file" in extra and extra["proxy_file"] == "" and not fs.load_config(CONFIG_PATH).get("proxy_file") \
                and not re.search(r"^proxy_file\s*:", CONFIG_PATH.read_text(encoding="utf-8") if CONFIG_PATH.exists() else "", re.M):
            extra.pop("proxy_file")  # don't add an empty proxy_file line if it was never set
        updates.update(extra)
        if isinstance(body.get("sender"), dict):
            sender = {k: str(v) for k, v in body["sender"].items() if k in SENDER_KEYS}
        if body.get("save_settings", True) and (updates or sender):
            save_config(updates, sender)
        return ""

    def save(self, body):
        err = self.apply_form(body)
        return {"error": err} if err else {"ok": True}

    def inspect(self, body):
        cfg = fs.load_config(CONFIG_PATH)
        path = resolve(body.get("input_csv") or cfg["input_csv"])
        if not path.exists():
            return {"error": f"File not found: {path}"}
        try:
            cols, rows = read_csv_rows(path)
        except Exception as e:
            return {"error": f"Could not read CSV: {e}"}
        setting = body.get("pitch_column", cfg.get("pitch_column", "auto"))
        pitch_col = fs.detect_column(cols, setting, fs.PITCH_COLUMN_NAMES)
        url_col = url_column_for(cols, cfg)
        filled = sum(1 for r in rows if pitch_col and (r.get(pitch_col) or "").strip())
        candidates = [c for c in cols if fs._colkey(c) in {fs._colkey(n) for n in fs.PITCH_COLUMN_NAMES}]
        return {"path": str(path), "columns": cols, "rows": len(rows), "url_column": url_col,
                "pitch_column": pitch_col, "pitch_setting": setting, "pitch_filled": filled,
                "pitch_candidates": candidates,
                "subject_column": fs.detect_column(cols, cfg.get("pitch_subject_column", "auto"), fs.SUBJECT_COLUMN_NAMES)}

    def preview(self, body):
        cfg = fs.load_config(CONFIG_PATH)
        path = resolve(body.get("input_csv") or cfg["input_csv"])
        if not path.exists():
            return {"error": f"File not found: {path}"}
        import copy
        rcfg = copy.deepcopy(cfg)
        for k in ("subject", "message"):
            if k in body:
                rcfg[k] = body[k]
        if isinstance(body.get("sender"), dict):
            rcfg["sender"].update({k: str(v) for k, v in body["sender"].items()})
        s = rcfg["sender"]
        if not s.get("full_name") or "full_name" not in (body.get("sender") or {}):
            if body.get("sender") and ("first_name" in body["sender"] or "last_name" in body["sender"]):
                s["full_name"] = f"{s.get('first_name', '')} {s.get('last_name', '')}".strip()
        rcfg["pitch_column"] = body.get("pitch_column", cfg.get("pitch_column", "auto"))
        # Preview shows the message for every site in the list, even ones resume would skip.
        rcfg["resume"] = False
        rcfg["dry_run"] = not bool(body.get("live"))
        if body.get("limit"):
            rcfg["max_sites"] = int(body["limit"])
        results_path = resolve(rcfg["results_csv"])
        info = plan_sites(path, rcfg, results_path)
        rows = info.pop("_rows", [])
        sub = fs.Submitter(rcfg, argparse.Namespace(results=None, input=None, headed=False, limit=0,
                                                    concurrency=0, no_resume=False), HERE)
        sub.pitch_col, sub.subject_col = info.get("pitch_column"), info.get("subject_column")
        out = []
        for i, (t, row) in enumerate(zip(info["todo"], rows)):
            subject, message, vi = sub.pick_message(row)
            out.append({"i": i, "name": t["name"], "domain": t["domain"], "url": t["url"],
                        "subject": subject, "message": message,
                        "source": "csv" if vi == "csv" else "default"})
        info["sites"] = out
        info.pop("todo", None)
        return info

    def open_item(self, body):
        cfg = fs.load_config(CONFIG_PATH)
        what = body.get("what")
        targets = {
            "results": resolve(cfg["results_csv"]),
            "captcha": resolve(cfg["captcha_sites_csv"]),
            "screenshots": resolve(cfg["screenshot_dir"]),
            "folder": HERE,
        }
        if what == "shot":
            rel = body.get("path", "")
            path = Path(rel) if os.path.isabs(rel) else HERE / rel
        elif what in targets:
            path = targets[what]
        else:
            return {"error": "unknown item"}
        if what == "screenshots":
            path.mkdir(parents=True, exist_ok=True)
        if what == "results":
            path.parent.mkdir(parents=True, exist_ok=True)
        err = open_path(path)
        return {"error": err} if err else {"ok": True, "path": str(path)}

    def upload(self, body):
        name = re.sub(r"[^\w.\- ]+", "_", Path(body.get("name") or "uploaded.csv").name)
        if not name.lower().endswith(".csv"):
            name += ".csv"
        content = body.get("content", "")
        UPLOADS.mkdir(parents=True, exist_ok=True)
        dest = UPLOADS / name
        dest.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(dest.relative_to(HERE))}

    def list_csv(self, d, kind="csv"):
        exts = (".txt", ".list", ".csv") if kind == "proxy" else (".csv",)
        base = Path(d).expanduser() if d else HERE
        if not base.is_dir():
            base = HERE
        items = []
        try:
            for p in sorted(base.iterdir(), key=lambda x: x.name.lower()):
                if p.name.startswith("."):
                    continue
                if p.is_dir():
                    items.append({"name": p.name, "path": str(p), "dir": True})
                elif p.suffix.lower() in exts:
                    items.append({"name": p.name, "path": str(p), "dir": False})
        except PermissionError:
            pass
        return {"dir": str(base), "parent": str(base.parent), "items": items, "home": str(Path.home())}


SERVER: ThreadingHTTPServer | None = None


def shutdown():
    time.sleep(0.3)
    if RUNNER.running:
        RUNNER.stop()
        try:
            RUNNER.proc.wait(timeout=20)
        except Exception:
            pass
    if SERVER:
        SERVER.shutdown()


def watch_browser():
    """In browser-fallback mode, exit when the page has been closed for a while."""
    while True:
        time.sleep(3)
        if LAST_PING["seen"] and time.time() - LAST_PING["t"] > 25:
            shutdown()
            return


def find_chrome() -> str | None:
    if sys.platform == "darwin":
        for p in ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                  "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
                  "/Applications/Chromium.app/Contents/MacOS/Chromium"]:
            if Path(p).exists():
                return p
        return None
    for n in ["google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"]:
        w = shutil.which(n)
        if w:
            return w
    return None


def main():
    global SERVER
    ap = argparse.ArgumentParser(description="Liquid glass GUI for the form submitter.")
    ap.add_argument("--browser", action="store_true", help="open in the default browser instead of an app window")
    ap.add_argument("--app-window", action="store_true", help="use a Chrome/Edge app window instead of pywebview")
    ap.add_argument("--no-window", action="store_true", help="only start the local server (for testing)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--config", help="settings file (default config.yaml)")
    args = ap.parse_args()
    global CONFIG_PATH
    if args.config:
        CONFIG_PATH = Path(args.config).expanduser().resolve()

    SERVER = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    port = SERVER.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()
    print(f"Form Submitter GUI: {url}", flush=True)

    def use_browser_fallback():
        proc = None
        chrome = None if args.browser else find_chrome()
        if chrome:
            profile = HERE / ".gui-browser-profile"
            proc = subprocess.Popen([chrome, f"--app={url}", f"--user-data-dir={profile}",
                                     "--window-size=1280,860", "--no-first-run", "--no-default-browser-check"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open(url)
        watch_browser()
        if proc and proc.poll() is None and not LAST_PING["seen"]:
            proc.wait()

    if args.no_window:
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        shutdown()
        return

    if not args.browser and not args.app_window:
        try:
            import webview  # pywebview
            WINDOW["native"] = True
            webview.create_window("Form Submitter", url, width=1280, height=860, min_size=(1040, 700),
                                  background_color="#1b1b1d")
            webview.start()
            WINDOW["native"] = False
            shutdown()
            return
        except Exception as e:
            print(f"Native window unavailable ({e}); opening an app window instead.", flush=True)
    use_browser_fallback()


if __name__ == "__main__":
    main()
