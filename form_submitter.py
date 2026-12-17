#!/usr/bin/env python3
"""
Website contact-form submitter (DRVN).

Reads a CSV of target websites (e.g. the Google Maps scraper output), finds each
site's contact form, maps and fills the fields from config.yaml, and either
stops before submitting (dry run, the default) or submits and checks the result.

Captchas are never solved automatically. In captcha_mode "skip" (default) a form
with a CAPTCHA is recorded as captcha_skipped. In "manual" mode a person solves
it in a visible browser window.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import os
import random
import re
import string
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

try:
    import yaml
except ImportError:  # pragma: no cover
    print("PyYAML is missing. Run ./setup.sh first.")
    sys.exit(1)

from playwright.async_api import async_playwright, TimeoutError as PWTimeout

HERE = Path(__file__).resolve().parent

RESULT_COLUMNS = [
    "url", "business_name", "domain", "contact_page_url", "status",
    "fields_filled", "message_variant", "error", "screenshot", "timestamp",
]
CAPTCHA_COLUMNS = ["business_name", "url", "contact_page_url", "phone", "email", "reason", "timestamp"]

DEFAULTS = {
    "input_csv": "sites.csv",
    "url_column": "website",
    "fallback_url_columns": ["url", "website_url", "site"],
    "name_column": "name",
    # Per-site pitch from the CSV. "auto" = use the first column named pitch, message, body, ...
    # (see PITCH_COLUMN_NAMES). A column name = use that column. "none" = always use the
    # default message below. Rows whose pitch cell is empty use the default message.
    "pitch_column": "auto",
    "pitch_subject_column": "auto",   # same idea for the subject (pitch_subject, message_subject)
    "results_csv": "results/results.csv",
    "captcha_sites_csv": "results/captcha_sites.csv",
    "screenshot_dir": "screenshots",
    "dry_run": True,
    "headless": True,
    "sender": {
        "first_name": "", "last_name": "", "full_name": "", "email": "",
        "phone": "", "company": "", "website": "", "zip": "", "city": "",
        "address": "", "state": "", "country": "", "job_title": "",
    },
    "subject": "Quick question about {name}'s website",
    "message": "Hi {name},\n\nI came across your website and wanted to reach out.\n\nThanks,\n{sender_full_name}",
    "message_variants": [],
    "variant_mode": "rotate",  # rotate | random
    "extra_values": {},        # e.g. zip: "33101" for address-ish fields not in sender
    "select_preferences": ["general", "other", "website", "inquiry", "enquiry", "question", "information", "sales", "marketing"],
    "check_optional_consent": False,
    "captcha_mode": "skip",     # skip | manual
    "manual_captcha_timeout": 120,
    "manual_captcha_at_end": True,
    "delay_min": 8,
    "delay_max": 20,
    "page_timeout": 30,
    "action_timeout": 10,
    "success_wait": 12,
    "concurrency": 1,
    "max_sites": 0,             # 0 = no limit
    "proxies": [],
    "proxy_file": None,         # optional file with one proxy per line (# comments and blank lines ignored)
    "dedupe_by_domain": True,
    "resume": True,
    "retry_statuses": [],       # e.g. [error] to retry errored sites on resume
    "block_resources": False,   # block images/fonts/media for speed
    "max_contact_candidates": 7,
    "extra_contact_paths": ["/contact", "/contact-us", "/contact-us/", "/contact/", "/get-in-touch",
                            "/contact.html", "/about-us/contact-us", "/pages/contact", "/about/contact"],
    "user_agent": "",
}

# ---------------------------------------------------------------------------
# JS that inspects forms. Runs inside the page (or a frame).
# ---------------------------------------------------------------------------
INSPECT_JS = r"""
() => {
  const visible = (el) => {
    if (!el) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    if (parseFloat(st.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    if (r.right < -50 || r.bottom < -50 || r.left > (window.innerWidth + 3000)) return false;
    // ancestors hidden?
    let p = el.parentElement;
    while (p) {
      const ps = getComputedStyle(p);
      if (ps.display === 'none' || ps.visibility === 'hidden') return false;
      p = p.parentElement;
    }
    return true;
  };
  const offscreen = (el) => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return st.position === 'absolute' && (r.left < -500 || r.top < -5000) || r.right < -100;
  };
  const text = (el) => (el ? (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim() : '');
  const labelFor = (el) => {
    const parts = [];
    try {
      if (el.labels) for (const l of el.labels) parts.push(text(l));
    } catch (e) {}
    const lb = el.getAttribute('aria-labelledby');
    if (lb) lb.split(/\s+/).forEach(id => { const n = document.getElementById(id); if (n) parts.push(text(n)); });
    if (!parts.length) {
      const wrap = el.closest('label');
      if (wrap) parts.push(text(wrap));
    }
    if (!parts.length) {
      // WPForms / CF7 / generic: label in same field container
      const cont = el.closest('.wpforms-field, .gfield, .wpcf7-form-control-wrap, .form-group, .field, .nf-field-container, .frm_form_field, .elementor-field-group, .hs-form-field, p, li, div');
      if (cont) {
        const l = cont.querySelector('label, legend, .label');
        if (l && !l.contains(el)) parts.push(text(l));
      }
    }
    return parts.join(' ').slice(0, 200);
  };
  const containerOf = (el) => {
    let f = el.closest('form');
    if (f) return f;
    // form-like container without <form> (some JS builders)
    let c = el.parentElement;
    for (let i = 0; i < 8 && c; i++) {
      const n = c.querySelectorAll('input, textarea, select').length;
      if (n >= 3 && c.querySelector('button, input[type=submit]')) return c;
      c = c.parentElement;
    }
    return null;
  };

  // group fields into containers
  const groups = new Map();
  document.querySelectorAll('input, textarea, select').forEach(el => {
    const c = containerOf(el);
    if (!c) return;
    if (!groups.has(c)) groups.set(c, []);
    groups.get(c).push(el);
  });

  const out = [];
  let gi = 0;
  for (const [c, els] of groups) {
    const gid = 'g' + (gi++);
    c.setAttribute('data-fs-form', gid);
    const fields = [];
    let fi = 0;
    for (const el of els) {
      const tag = el.tagName.toLowerCase();
      const type = (tag === 'input' ? (el.getAttribute('type') || 'text') : tag).toLowerCase();
      if (['hidden', 'submit', 'button', 'image', 'reset', 'file'].includes(type)) continue;
      const key = gid + '_f' + (fi++);
      el.setAttribute('data-fs-key', key);
      const vis = visible(el) && !offscreen(el);
      const f = {
        key, tag, type,
        name: el.getAttribute('name') || '',
        id: el.id || '',
        placeholder: el.getAttribute('placeholder') || '',
        aria: el.getAttribute('aria-label') || '',
        autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
        label: labelFor(el),
        cls: (el.className && el.className.toString ? el.className.toString() : ''),
        required: el.required || el.getAttribute('aria-required') === 'true' || /\*/.test(labelFor(el)),
        visible: vis,
        disabled: el.disabled,
        readonly: el.readOnly || false,
        value: (type === 'checkbox' || type === 'radio') ? (el.checked ? '1' : '') : (el.value || ''),
        maxlength: el.maxLength > 0 ? el.maxLength : 0,
        pattern: el.getAttribute('pattern') || '',
        inLabelText: text(el.closest('label')),
      };
      if (tag === 'select') {
        f.options = Array.from(el.options).map((o, i) => ({ i, value: o.value, text: text(o), disabled: o.disabled }));
      }
      fields.push(f);
    }
    // captcha detection within the container (and its parent area)
    const scope = c;
    const capSel = [
      '.g-recaptcha', 'iframe[src*="recaptcha"]', 'iframe[src*="hcaptcha"]', '.h-captcha',
      '.cf-turnstile', 'iframe[src*="challenges.cloudflare.com"]', '[data-sitekey]',
      'iframe[title*="captcha" i]', 'img[src*="captcha" i]', 'input[name*="captcha" i]',
      '.frc-captcha', '.wpcf7-quiz', 'input[name*="_wpcf7_quiz"]',
    ].join(',');
    let captcha = '';
    scope.querySelectorAll(capSel).forEach(n => {
      const s = ((n.className || '') + ' ' + (n.getAttribute('src') || '') + ' ' + (n.getAttribute('name') || '') + ' ' + n.tagName).toLowerCase();
      if (!captcha) {
        if (s.includes('hcaptcha')) captcha = 'hcaptcha';
        else if (s.includes('turnstile') || s.includes('cloudflare')) captcha = 'turnstile';
        else if (s.includes('recaptcha')) captcha = 'recaptcha';
        else captcha = 'captcha';
      }
    });
    // math / question captchas in labels ("What is 3 + 4?")
    const scopeText = text(scope).slice(0, 4000);
    if (!captcha && /(what is|calculate|solve)\s*\d+\s*[+\-*x×]\s*\d+/i.test(scopeText)) captcha = 'math';
    if (!captcha && /captcha/i.test(scope.innerHTML) && scope.querySelector('img, canvas')) captcha = 'captcha';

    const submitCandidates = [];
    scope.querySelectorAll('button, input[type=submit], input[type=image], input[type=button], a.button, a.btn, [role=button]').forEach((b, i) => {
      if (!visible(b)) return;
      const t = (b.tagName === 'INPUT' ? (b.value || '') : text(b)).toLowerCase();
      const bt = (b.getAttribute('type') || (b.tagName === 'BUTTON' ? 'submit' : '')).toLowerCase();
      if (/search|subscribe|login|log in|sign in|reset|clear|cancel|close|next slide|previous/.test(t)) return;
      let score = 0;
      if (bt === 'submit') score += 2;
      if (/send|submit|contact|get in touch|request|quote|enquir|inquir|reach/.test(t)) score += 3;
      if (score === 0 && b.tagName === 'BUTTON' && !t) score += 1;
      if (score > 0) {
        const k = gid + '_s' + i;
        b.setAttribute('data-fs-submit', k);
        submitCandidates.push({ key: k, text: t, score });
      }
    });
    submitCandidates.sort((a, b) => b.score - a.score);

    const r = c.getBoundingClientRect();
    out.push({
      gid,
      isFormTag: c.tagName === 'FORM',
      action: c.getAttribute('action') || '',
      id: c.id || '',
      cls: (c.className && c.className.toString ? c.className.toString() : ''),
      name: c.getAttribute('name') || '',
      role: c.getAttribute('role') || '',
      visible: visible(c) || fields.some(f => f.visible),
      hasPassword: els.some(e => (e.getAttribute('type') || '') === 'password'),
      hasSearchInput: els.some(e => (e.getAttribute('type') || '') === 'search'),
      fields,
      captcha,
      submits: submitCandidates,
      textSample: scopeText.slice(0, 600),
      top: r.top + window.scrollY,
    });
  }
  return out;
}
"""

LINKS_JS = r"""
() => Array.from(document.querySelectorAll('a[href]')).map(a => ({
  href: a.href,
  text: ((a.innerText || a.textContent || '') + ' ' + (a.getAttribute('aria-label') || '') + ' ' + (a.getAttribute('title') || '')).replace(/\s+/g, ' ').trim().slice(0, 120),
})).filter(l => l.href && !l.href.startsWith('javascript:') && !l.href.startsWith('mailto:') && !l.href.startsWith('tel:'))
"""

PAGE_STATE_JS = r"""
() => {
  const t = (document.body ? document.body.innerText : '') || '';
  const invalid = Array.from(document.querySelectorAll('input, textarea, select')).filter(e => {
    try { return e.willValidate && !e.checkValidity() && e.offsetParent !== null; } catch (x) { return false; }
  }).map(e => (e.name || e.id || e.type) + ': ' + (e.validationMessage || ''));
  const errs = Array.from(document.querySelectorAll('.wpcf7-not-valid-tip, .wpcf7-response-output, .error, .errors, .form-error, .alert-danger, .hs-error-msg, .wpforms-error, .gfield_validation_message, .frm_error, [role=alert]'))
    .filter(e => e.offsetParent !== null).map(e => (e.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean).slice(0, 5);
  const sent = !!document.querySelector('.wpcf7-mail-sent-ok, form.sent, .wpforms-confirmation-container, .gform_confirmation_message, .submitted-message, .hs-form__thankyou, .frm_message, .elementor-message-success, .nf-response-msg, .form-success, .success-message');
  const forms = Array.from(document.querySelectorAll('form')).filter(f => f.offsetParent !== null && f.querySelector('textarea, input[type=email]')).length;
  return { text: t.slice(0, 20000), invalid, errs, sent, visibleForms: forms, url: location.href };
}
"""

SUCCESS_RE = re.compile(
    r"(thank(s| you)|thanks for (contacting|reaching|getting|your)|message (has been |was )?(sent|received|submitted)|"
    r"(has been|was|successfully) (sent|submitted|received)|we('| wi)ll (be in touch|get back|contact you|respond)|"
    r"we will (be in touch|get back|contact you|respond)|submission (was )?successful|your (enquiry|inquiry|request|message) (has been|was)|"
    r"we('| ha)ve received|gracias|merci)",
    re.I,
)
ERROR_RE = re.compile(
    r"(there was (an|a) (error|problem)|failed to send|could not be sent|please (fill|complete|correct|enter|fix)|"
    r"(is|are) required|invalid (email|phone|captcha)|captcha (failed|error|verification)|spam|try again)",
    re.I,
)

CONTACT_TEXT_SCORES = [
    (re.compile(r"^(contact|contact us|contact us today|contactus)$", re.I), 10),
    (re.compile(r"contact", re.I), 8),
    (re.compile(r"get in touch|get-in-touch|reach us|reach out|talk to us|let'?s talk", re.I), 8),
    (re.compile(r"(free|request a|get a|request) (quote|estimate)|quote|estimate", re.I), 5),
    (re.compile(r"enquir|inquir", re.I), 6),
    (re.compile(r"schedule|book (online|now|an appointment)|appointment", re.I), 2),
]
CONTACT_HREF_RE = re.compile(r"contact|get-?in-?touch|reach-?us|enquir|inquir|request-?(a-)?quote|free-?(quote|estimate)", re.I)
SKIP_HREF_RE = re.compile(r"\.(pdf|jpg|jpeg|png|gif|zip|docx?)$|(facebook|instagram|twitter|linkedin|youtube|tiktok|google\.com/maps|yelp)\.", re.I)


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# Column names accepted as the per-row pitch / subject (compared case-insensitively,
# ignoring spaces, "_" and "-"; so "Pitch Text" == "pitch_text").
PITCH_COLUMN_NAMES = ["pitch", "message", "body", "pitch_text", "pitch_message", "message_body",
                      "custom_message", "custom_pitch", "outreach_message", "email_body", "email_message"]
SUBJECT_COLUMN_NAMES = ["pitch_subject", "message_subject", "subject_line", "email_subject"]


def _colkey(c: str) -> str:
    return re.sub(r"[\s_\-]+", "", (c or "").strip().lower())


def detect_column(columns, setting, names) -> str | None:
    """Return the CSV column to use, or None. setting: 'auto', 'none'/'' , or a column name."""
    cols = [c for c in (columns or []) if c]
    st = "auto" if setting is None else str(setting).strip()
    if st.lower() in ("", "none", "off", "false", "no"):
        return None
    if st.lower() != "auto":
        for c in cols:
            if _colkey(c) == _colkey(st):
                return c
        return None
    by_key = {}
    for c in cols:
        by_key.setdefault(_colkey(c), c)
    for n in names:
        if _colkey(n) in by_key:
            return by_key[_colkey(n)]
    return None


def norm_domain(url: str) -> str:
    try:
        host = urlparse(url if "://" in url else "http://" + url).hostname or ""
    except Exception:
        host = ""
    host = host.lower()
    host = host[4:] if host.startswith("www.") else host
    try:
        port = urlparse(url if "://" in url else "http://" + url).port
    except Exception:
        port = None
    key = f"{host}:{port}" if port else host
    if host in ("localhost", "127.0.0.1", "::1"):
        # local test sites often live on different paths of one server
        seg = [x for x in urlparse(url if "://" in url else "http://" + url).path.split("/") if x]
        if seg:
            key += "/" + seg[0]
    return key


def normalize_url(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


class SafeDict(dict):
    def __missing__(self, key):
        return ""


def render(template: str, values: dict) -> str:
    if not template:
        return ""
    try:
        return string.Formatter().vformat(template, (), SafeDict(values))
    except Exception:
        # fall back to literal replacement if the template has stray braces
        out = template
        for k, v in values.items():
            out = out.replace("{" + k + "}", str(v))
        return out


def load_config(path: Path) -> dict:
    cfg = {k: (v.copy() if isinstance(v, (dict, list)) else v) for k, v in DEFAULTS.items()}
    if path.exists():
        with open(path, encoding="utf-8") as f:
            user = yaml.safe_load(f) or {}
        for k, v in user.items():
            if k == "sender" and isinstance(v, dict):
                cfg["sender"].update({kk: ("" if vv is None else vv) for kk, vv in v.items()})
            else:
                cfg[k] = v
    s = cfg["sender"]
    if not s.get("full_name"):
        s["full_name"] = f"{s.get('first_name', '')} {s.get('last_name', '')}".strip()
    if s.get("full_name") and not s.get("first_name"):
        parts = s["full_name"].split()
        s["first_name"] = parts[0]
        s["last_name"] = s.get("last_name") or (" ".join(parts[1:]) if len(parts) > 1 else "")
    return cfg


# ---------------------------------------------------------------------------
# Proxies
# ---------------------------------------------------------------------------
def parse_proxy(p) -> dict:
    """Turn a proxy string into Playwright's proxy dict ({"server", "username"?, "password"?}).

    Accepts http://host:port, https://host:port, http://user:pass@host:port, socks5://host:port,
    socks5://user:pass@host:port, host:port and host:port:user:pass. Credentials are moved out of
    the URL into username/password (URL-decoded), because Playwright ignores them inside "server".
    """
    if isinstance(p, dict):
        out = dict(p)
        if "server" not in out:
            raise ValueError(f"proxy is missing 'server': {p!r}")
        return out
    s = str(p).strip()
    if not s:
        raise ValueError("empty proxy")
    if "://" not in s:
        parts = s.split(":")
        if len(parts) == 4:  # host:port:user:pass
            s = f"http://{urllib.parse.quote(parts[2])}:{urllib.parse.quote(parts[3])}@{parts[0]}:{parts[1]}"
        else:
            s = "http://" + s
    u = urllib.parse.urlsplit(s)
    scheme = (u.scheme or "http").lower()
    if scheme not in ("http", "https", "socks4", "socks5"):
        raise ValueError(f"unsupported proxy type '{scheme}' in {s!r}")
    if not u.hostname:
        raise ValueError(f"proxy has no host: {s!r}")
    host = u.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6
    port = u.port
    proxy = {"server": f"{scheme}://{host}:{port}" if port else f"{scheme}://{host}"}
    if u.username:
        proxy["username"] = urllib.parse.unquote(u.username)
    if u.password is not None:
        proxy["password"] = urllib.parse.unquote(u.password)
    return proxy


def read_proxy_file(path: Path) -> list[str]:
    """One proxy per line; blank lines and lines starting with # are ignored."""
    out = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def proxy_entries(cfg: dict, base: Path) -> list:
    """Raw proxy entries from 'proxies' plus 'proxy_file' (if set)."""
    raw = [p for p in (cfg.get("proxies") or []) if isinstance(p, dict) or str(p).strip()]
    pf = cfg.get("proxy_file")
    if pf:
        path = resolve(str(pf), base)
        if not path.exists():
            raise SystemExit(f"Proxy file not found: {path}")
        raw += read_proxy_file(path)
    return raw


def load_proxies(cfg: dict, base: Path) -> list[dict]:
    out = []
    for p in proxy_entries(cfg, base):
        try:
            out.append(parse_proxy(p))
        except ValueError as e:
            raise SystemExit(f"Bad proxy in config: {e}")
    return out


def resolve(p: str, base: Path) -> Path:
    pp = Path(p).expanduser()
    return pp if pp.is_absolute() else base / pp


# ---------------------------------------------------------------------------
# Field classification
# ---------------------------------------------------------------------------
def field_blob(f: dict) -> str:
    return " ".join([f.get("name", ""), f.get("id", ""), f.get("placeholder", ""), f.get("aria", ""),
                     f.get("label", ""), f.get("cls", "")]).lower()


HONEYPOT_RE = re.compile(r"honeypot|honey|_gotcha|leave.?(this|it).?(field|blank|empty)|do.?not.?fill|hp-|hp_|bot-?field|ak_hp|wpcf7-hp|nickname_hp", re.I)


def is_honeypot(f: dict) -> bool:
    if not f["visible"]:
        return True
    if HONEYPOT_RE.search(field_blob(f)):
        return True
    return False


def classify(f: dict, has_split_name: bool) -> str | None:
    t = f["type"]
    b = field_blob(f)
    ac = f.get("autocomplete", "")
    if t in ("checkbox", "radio"):
        return t
    if t == "search" or re.search(r"\bsearch\b|\bs\b", b) and "research" not in b:
        return "skip"
    if "captcha" in b:
        return "skip"
    if t == "email" or ac == "email" or re.search(r"e-?mail|correo", b):
        return "email_confirm" if re.search(r"confirm|verify|repeat|again", b) else "email"
    if re.search(r"first.?name|fname|given.?name|your.?first|primer.?nombre|forename", b) or ac == "given-name" \
            or f.get("placeholder", "").strip().lower().rstrip(" *:") == "first" or f.get("label", "").strip().lower().rstrip(" *:") == "first":
        return "first_name"
    if re.search(r"last.?name|(?<![a-z])lname|surname|family.?name|your.?last|apellido", b) or ac == "family-name" \
            or f.get("placeholder", "").strip().lower().rstrip(" *:") == "last" or f.get("label", "").strip().lower().rstrip(" *:") == "last":
        return "last_name"
    if re.search(r"company|business|organi[sz]ation|firm|empresa", b) and not re.search(r"website|url|web ?site", b) or ac == "organization":
        return "company"
    if t == "tel" or ac.startswith("tel") or re.search(r"phone|tel\b|telephone|mobile|cell|fone|telefono|teléfono|contact.?number", b):
        return "phone"
    if f["tag"] == "textarea" or re.search(r"message|comment|inquir|enquir|question|details|describe|how.?can.?we.?help|tell us|your.?msg|msg|project|notes|description|mensaje|additional info|anything else|reason", b):
        return "message"
    if re.search(r"subject|regarding|topic|asunto", b):
        return "subject"
    if t == "url" or re.search(r"website|web ?site|web ?address|\burl\b|domain|your.?site|\bsite\b|webpage", b) or ac == "url":
        return "website"
    if re.search(r"zip|postal|post.?code|postcode", b) or ac == "postal-code":
        return "zip"
    if re.search(r"\bcity\b|town|ciudad", b) or ac == "address-level2":
        return "city"
    if re.search(r"\bstate\b|province|region", b) or ac == "address-level1":
        return "state"
    if re.search(r"country|pa[ií]s", b) or ac == "country-name":
        return "country"
    if re.search(r"address|street|direcci|line.?1", b) or ac.startswith("street-address"):
        return "address"
    if re.search(r"job.?title|position|role", b) or ac == "organization-title":
        return "job_title"
    if re.search(r"\bname\b|nombre|full.?name|your.?name|contact.?person|nom\b", b) or ac == "name":
        return "full_name"
    if f["tag"] == "select":
        return "select"
    return None


def score_form(form: dict) -> float:
    if not form["visible"] or form["hasPassword"]:
        return -1
    if form.get("role") == "search":
        return -1
    meta = " ".join([form["action"], form["id"], form["cls"], form["name"]]).lower()
    if re.search(r"search", meta) or form["hasSearchInput"]:
        return -1
    if re.search(r"login|log-in|signin|sign-in|register|account|cart|checkout|password", meta):
        return -1
    fields = [f for f in form["fields"] if not is_honeypot(f) and f["type"] not in ("checkbox", "radio")]
    if not fields:
        return -1
    kinds = [classify(f, False) for f in fields]
    kinds = [k for k in kinds if k and k != "skip"]
    text_inputs = [f for f in fields if f["tag"] in ("input", "textarea", "select")]
    if re.search(r"newsletter|subscribe|signup|sign-up|mailing", meta) and "message" not in kinds:
        return -1
    if len(text_inputs) <= 2 and "message" not in kinds and set(kinds) <= {"email", "full_name", "first_name", None}:
        return -1  # newsletter / email signup
    score = 0.0
    if "message" in kinds:
        score += 5
    if "email" in kinds:
        score += 3
    if any(k in kinds for k in ("full_name", "first_name", "last_name")):
        score += 2
    if "phone" in kinds:
        score += 1
    score += min(len(fields), 6) * 0.3
    form["hasMessage"] = "message" in kinds
    if re.search(r"contact|enquir|inquir|quote|wpcf7|wpforms|gform|hs-form|elementor-form|nf-form|frm-show-form", meta):
        score += 2
    if form["submits"]:
        score += 1
    if score < 4:
        # conditional form: only a topic dropdown is visible until a choice is made
        sels = [f for f in fields if f["tag"] == "select" and f["visible"]]
        vis = [f for f in fields if f["visible"]]
        if len(sels) == 1 and len(vis) <= 2 and re.search(
                r"assist|help|reason|regarding|inquiry|enquiry|topic|department|question|contact", field_blob(sels[0])):
            return 3.5
        return -1
    return score


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
class Submitter:
    def __init__(self, cfg: dict, args, base: Path):
        self.cfg = cfg
        self.args = args
        self.base = base
        self.results_path = resolve(args.results or cfg["results_csv"], base)
        self.captcha_path = resolve(cfg["captcha_sites_csv"], base)
        self.shots_dir = resolve(cfg["screenshot_dir"], base)
        self.dry_run = cfg["dry_run"]
        self.headless = cfg["headless"] and not args.headed
        self.lock = asyncio.Lock()
        self.deferred_manual: list[dict] = []
        self.proxy_i = 0
        self.proxies = load_proxies(cfg, base)
        self.variant_i = 0
        self.processed = 0
        self.counts: dict[str, int] = {}
        self.input_columns: list[str] = []
        self.pitch_col: str | None = None
        self.subject_col: str | None = None
        self.pitch_used = 0
        self.pitch_default = 0

    # ---------- input ----------
    def read_input(self) -> list[dict]:
        path = resolve(self.args.input or self.cfg["input_csv"], self.base)
        if not path.exists():
            raise SystemExit(f"Input CSV not found: {path}")
        rows = []
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            cols = reader.fieldnames or []
            self.input_columns = [c for c in cols if c]
            self.pitch_col = detect_column(cols, self.cfg.get("pitch_column", "auto"), PITCH_COLUMN_NAMES)
            self.subject_col = detect_column(cols, self.cfg.get("pitch_subject_column", "auto"), SUBJECT_COLUMN_NAMES)
            lower = {c.lower().strip(): c for c in cols if c}
            url_col = None
            for cand in [self.cfg["url_column"]] + list(self.cfg.get("fallback_url_columns") or []):
                if cand and cand.lower() in lower:
                    url_col = lower[cand.lower()]
                    break
            if not url_col:
                raise SystemExit(f"No URL column found in {path}. Columns: {cols}. Set url_column in config.yaml.")
            name_col = None
            for cand in [self.cfg.get("name_column") or "name", "business_name", "title", "company"]:
                if cand and cand.lower() in lower:
                    name_col = lower[cand.lower()]
                    break
            for r in reader:
                url = normalize_url(r.get(url_col, ""))
                if not url:
                    continue
                row = {k.strip(): (v or "").strip() for k, v in r.items() if k}
                row["_url"] = url
                row["_name"] = row.get(name_col, "") if name_col else ""
                row["_domain"] = norm_domain(url)
                rows.append(row)
        return rows

    def load_done(self) -> tuple[set, set]:
        urls, domains = set(), set()
        if not self.cfg.get("resume", True) or self.args.no_resume or not self.results_path.exists():
            return urls, domains
        retry = set(self.cfg.get("retry_statuses") or [])
        with open(self.results_path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                st = r.get("status", "")
                if st in retry:
                    continue
                if not self.dry_run and st == "dry_run" and self.cfg.get("rerun_dry_runs_when_live", True):
                    continue
                urls.add(r.get("url", ""))
                if r.get("domain"):
                    domains.add(r["domain"])
        return urls, domains

    # ---------- output ----------
    def _append(self, path: Path, columns: list[str], row: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists() or path.stat().st_size == 0
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow(row)

    async def write_result(self, res: dict, row: dict) -> None:
        async with self.lock:
            self._append(self.results_path, RESULT_COLUMNS, res)
            if res["status"] == "captcha_skipped":
                self.write_captcha_row(res, row)
            self.counts[res["status"]] = self.counts.get(res["status"], 0) + 1

    def write_captcha_row(self, res: dict, row: dict) -> None:
        phone = next((row[k] for k in row if k.lower() in ("phone", "phone_number", "telephone")), "")
        email = next((row[k] for k in row if k.lower() in ("email", "emails", "email_address")), "")
        self._append(self.captcha_path, CAPTCHA_COLUMNS, {
            "business_name": res["business_name"], "url": res["url"],
            "contact_page_url": res["contact_page_url"], "phone": phone, "email": email,
            "reason": res.get("error", ""), "timestamp": res["timestamp"],
        })

    # ---------- helpers ----------
    def next_proxy(self):
        proxies = getattr(self, "proxies", None)
        if proxies is None:
            proxies = load_proxies(self.cfg, self.base)
        if not proxies:
            return None
        p = proxies[self.proxy_i % len(proxies)]
        self.proxy_i += 1
        return p

    def pick_message(self, row: dict) -> tuple[str, str, int]:
        variants = [{"subject": self.cfg.get("subject", ""), "message": self.cfg.get("message", "")}]
        for v in self.cfg.get("message_variants") or []:
            if isinstance(v, dict):
                variants.append({"subject": v.get("subject", self.cfg.get("subject", "")), "message": v.get("message", "")})
            elif isinstance(v, str):
                variants.append({"subject": self.cfg.get("subject", ""), "message": v})
        if len(variants) > 1 and self.cfg.get("variant_mode") == "random":
            idx = random.randrange(len(variants))
        else:
            idx = self.variant_i % len(variants)
            self.variant_i += 1
        values = {k: v for k, v in row.items() if not k.startswith("_")}
        values.update({k.lower(): v for k, v in row.items() if not k.startswith("_")})
        s = self.cfg["sender"]
        for k, v in s.items():
            values[f"sender_{k}"] = v
        values.setdefault("name", row.get("_name", ""))
        if not values.get("name"):
            values["name"] = row.get("_name", "")
        values["domain"] = row.get("_domain", "")
        if not values.get("city"):
            values["city"] = guess_city(row.get("address", ""))
        if not values.get("category") and row.get("categories"):
            values["category"] = row["categories"]
        v = variants[idx]
        subject, message = v["subject"], v["message"]
        # Per-row pitch from the CSV overrides the default message / variants.
        if self.pitch_col:
            row_pitch = (row.get(self.pitch_col) or "").strip()
            if row_pitch:
                message = row_pitch
                idx = "csv"
                self.pitch_used += 1
            else:
                self.pitch_default += 1
        if self.subject_col:
            row_subject = (row.get(self.subject_col) or "").strip()
            if row_subject:
                subject = row_subject
        return render(subject, values), render(message, values), idx

    async def new_context(self, browser, proxy=None):
        kw = {"viewport": {"width": 1366, "height": 900}, "ignore_https_errors": True, "locale": "en-US"}
        if self.cfg.get("user_agent"):
            kw["user_agent"] = self.cfg["user_agent"]
        if proxy:
            kw["proxy"] = proxy
        ctx = await browser.new_context(**kw)
        ctx.set_default_timeout(self.cfg["action_timeout"] * 1000)
        ctx.set_default_navigation_timeout(self.cfg["page_timeout"] * 1000)
        if self.cfg.get("block_resources"):
            async def route(r):
                if r.request.resource_type in ("image", "media", "font"):
                    await r.abort()
                else:
                    await r.continue_()
            await ctx.route("**/*", route)
        return ctx

    async def goto(self, page, url: str) -> bool:
        try:
            resp = await page.goto(url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except PWTimeout:
                pass
            await self.dismiss_popups(page)
            if resp is not None and resp.status >= 400:
                self._last_status = resp.status
                return False
            if await self.is_soft_404(page):
                return False
            return True
        except Exception:
            return False

    async def is_soft_404(self, page) -> bool:
        try:
            t = (await page.title()).lower()
            if re.search(r"\b404\b|not found|page doesn.t exist", t):
                return True
            body = (await page.inner_text("body", timeout=3000))[:1500].lower()
            return bool(re.search(r"\b404\b|page not found|page could not be found|page doesn.t exist", body)) and len(body) < 1500
        except Exception:
            return False

    async def bot_wall(self, page) -> str:
        try:
            t = (await page.title()).lower()
            body = (await page.inner_text("body", timeout=3000))[:3000].lower()
        except Exception:
            return ""
        blob = t + " " + body
        if re.search(r"confirm you are human|verify you are (a )?human|are you a robot|checking your browser|attention required|access denied|unusual traffic|press & hold|captcha", blob)                 and len(body) < 3000:
            return "site showed a bot check / access wall"
        try:
            if await page.locator('input[type=password]').count() and re.search(r"password|secure", blob) and len(body) < 1500:
                return "page is password protected"
        except Exception:
            pass
        return ""

    async def dismiss_popups(self, page) -> None:
        selectors = [
            "#onetrust-accept-btn-handler", "button:has-text('Accept all')", "button:has-text('Accept All')",
            "button:has-text('Accept cookies')", "button:has-text('I agree')", "button:has-text('Got it')",
            "button:has-text('Allow all')", ".cmplz-accept", "#cookie-accept",
        ]
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if await loc.count() and await loc.is_visible():
                    await loc.click(timeout=2000)
                    await page.wait_for_timeout(300)
                    break
            except Exception:
                continue

    async def reveal_conditional(self, page) -> None:
        """Some forms only show a 'How may we assist you?' dropdown first. Pick a sensible
        option so the rest of the fields appear. Never touches a submit button."""
        forms = await self.inspect(page)
        if any(f["score"] >= 4 for f in forms):
            return
        for fm in forms:
            if fm["score"] != 3.5:
                continue
            sels = [f for f in fm["fields"] if f["tag"] == "select" and f["visible"]]
            if not sels:
                continue
            sel = sels[0]
            prefs = ["marketing", "general", "other", "question", "feedback", "website", "inquiry"]
            opts = [o for o in sel.get("options", []) if not o.get("disabled") and o["value"].strip()]
            choice = None
            for pref in prefs:
                choice = next((o for o in opts if pref in o["text"].lower()), None)
                if choice:
                    break
            if not choice and opts:
                choice = opts[-1]
            if not choice:
                continue
            try:
                loc = fm["_frame"].locator(f'[data-fs-key="{sel["key"]}"]')
                await loc.select_option(index=choice["i"], timeout=4000)
                await page.wait_for_timeout(1500)
                log(f"    (conditional form: chose '{choice['text'][:50]}' to reveal fields)")
            except Exception:
                pass

    async def inspect(self, page) -> list[dict]:
        """Inspect forms in the main frame and child frames (embedded form providers)."""
        found = []
        for fr in page.frames:
            try:
                forms = await fr.evaluate(INSPECT_JS)
            except Exception:
                continue
            for fm in forms:
                fm["_frame"] = fr
                fm["score"] = score_form(fm)
                found.append(fm)
        return found

    def best_form(self, forms: list[dict]):
        good = [f for f in forms if f["score"] > 0]
        if not good:
            return None
        good.sort(key=lambda f: (bool(f.get("hasMessage")), f["score"], f["_frame"] == f["_frame"].page.main_frame), reverse=True)
        return good[0]

    async def find_contact(self, page, url: str):
        """Return (contact_url, form) or (last_url, None)."""
        ok = await self.goto(page, url)
        if not ok and url.startswith("https://"):
            ok = await self.goto(page, "http://" + url[len("https://"):])
        home_loaded = ok
        home_wall = await self.bot_wall(page) if page.url != "about:blank" else ""
        home = page.url if page.url and page.url != "about:blank" else url
        await self.reveal_conditional(page)
        forms = await self.inspect(page)
        best = self.best_form(forms)
        candidates: list[str] = []
        try:
            links = await page.main_frame.evaluate(LINKS_JS)
        except Exception:
            links = []
        dom = norm_domain(home)
        scored = []
        for l in links:
            href = l["href"]
            if SKIP_HREF_RE.search(href):
                continue
            hd = norm_domain(href)
            if hd and dom and not (hd == dom or hd.endswith("." + dom) or dom.endswith("." + hd)):
                # other domains only when the link text clearly says it is a contact page
                # (e.g. a hosted contact/feedback form), or it is a known form provider
                if not (re.search(r"contact|get in touch|feedback", l["text"], re.I)
                        or re.search(r"(jotform|typeform|hsforms|forms\.gle|docs\.google\.com/forms)", href)):
                    continue
            s = 0
            for rx, sc in CONTACT_TEXT_SCORES:
                if rx.search(l["text"].strip()):
                    s = max(s, sc)
            if CONTACT_HREF_RE.search(urlparse(href).path + "?" + (urlparse(href).query or "")):
                s = max(s, 6) + 1
            if s > 0:
                scored.append((s, href.split("#")[0]))
        scored.sort(key=lambda x: -x[0])
        for _, h in scored:
            if h not in candidates and h.rstrip("/") != home.rstrip("/"):
                candidates.append(h)
        base = f"{urlparse(home).scheme}://{urlparse(home).netloc}"
        for p in self.cfg.get("extra_contact_paths") or []:
            h = urljoin(base + "/", p.lstrip("/"))
            if h not in candidates and h.rstrip("/") != home.rstrip("/"):
                candidates.append(h)

        if best and best["score"] >= 8 and best.get("hasMessage"):
            return page.url, best
        home_best = (page.url, best)
        tried = 0
        max_c = int(self.cfg.get("max_contact_candidates", 4))
        fallback_forms = []
        loaded_contact_pages = []
        for cand in candidates:
            if tried >= max_c:
                break
            tried += 1
            if not await self.goto(page, cand):
                continue
            loaded_contact_pages.append(page.url)
            await self.reveal_conditional(page)
            forms = await self.inspect(page)
            b = self.best_form(forms)
            if b:
                if b["score"] >= 8 and b.get("hasMessage"):
                    return page.url, b
                fallback_forms.append((page.url, b, cand))
        if fallback_forms:
            rank = lambda b: (bool(b.get("hasMessage")), b["score"])
            fallback_forms.sort(key=lambda x: rank(x[1]), reverse=True)
            cu, b, _ = fallback_forms[0]
            if home_best[1] and rank(home_best[1]) >= rank(b):
                await self.goto(page, home_best[0])
                await self.reveal_conditional(page)
                forms = await self.inspect(page)
                return page.url, self.best_form(forms)
            await self.goto(page, cu)
            await self.reveal_conditional(page)
            forms = await self.inspect(page)
            b2 = self.best_form(forms)
            return page.url, (b2 or b)
        if home_best[1]:
            await self.goto(page, home_best[0])
            await self.reveal_conditional(page)
            forms = await self.inspect(page)
            return page.url, self.best_form(forms)
        # no form anywhere: report the most likely contact page (if one loaded) for reference
        if loaded_contact_pages:
            await self.goto(page, loaded_contact_pages[0])
            return page.url, None
        if home_loaded:
            await self.goto(page, home_best[0])
            return page.url, None
        self._home_failed = True
        return page.url, None

    # ---------- filling ----------
    async def safe_fill(self, fr, loc, val: str) -> None:
        """Fill a field, falling back to JS when the element can't be scrolled to or clicked
        (e.g. inside an embedded iframe far down the page)."""
        try:
            await loc.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            try:
                await loc.evaluate("e => e.scrollIntoView({block: 'center'})")
            except Exception:
                pass
        try:
            await loc.fill(val, timeout=4000)
            return
        except Exception:
            pass
        try:
            await loc.click(timeout=2000)
            await loc.press_sequentially(val, delay=15)
            return
        except Exception:
            pass
        await loc.evaluate("(e, v) => { e.focus(); e.value = v; }", val)
        got = await loc.evaluate("e => e.value")
        if got != val:
            raise RuntimeError("could not set field value")

    async def fill_form(self, page, form: dict, row: dict, subject: str, message: str) -> tuple[list[str], list[str]]:
        fr = form["_frame"]
        sender = self.cfg["sender"]
        extra = self.cfg.get("extra_values") or {}
        filled, notes = [], []
        fields = form["fields"]
        visible_fields = [f for f in fields if not is_honeypot(f)]
        names = [field_blob(f) for f in visible_fields]
        has_split = any(re.search(r"first.?name|fname|given", n) for n in names) and \
            any(re.search(r"last.?name|(?<![a-z])lname|surname|family", n) for n in names)
        # fallback: unlabeled text inputs -> assume first text input is name if no name field found
        kinds = {}
        for f in visible_fields:
            kinds[f["key"]] = classify(f, has_split)
        if not any(k in ("full_name", "first_name") for k in kinds.values()):
            for f in visible_fields:
                if f["tag"] == "input" and f["type"] in ("text", "") and kinds.get(f["key"]) is None and not field_blob(f).strip():
                    kinds[f["key"]] = "first_name" if has_split else "full_name"
                    break

        values = {
            "first_name": sender.get("first_name", ""),
            "last_name": sender.get("last_name", ""),
            "full_name": sender.get("full_name", ""),
            "email": sender.get("email", ""),
            "email_confirm": sender.get("email", ""),
            "phone": sender.get("phone", ""),
            "company": sender.get("company", ""),
            "website": sender.get("website", ""),
            "subject": subject,
            "message": message,
            "zip": sender.get("zip", "") or extra.get("zip", ""),
            "city": sender.get("city", "") or extra.get("city", ""),
            "state": sender.get("state", "") or extra.get("state", ""),
            "country": sender.get("country", "") or extra.get("country", ""),
            "address": sender.get("address", "") or extra.get("address", ""),
            "job_title": sender.get("job_title", "") or extra.get("job_title", ""),
        }
        used_fullname_for_first = False
        radio_done = set()
        phone_filled = False
        digits = re.sub(r"\D", "", values.get("phone", ""))
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        phone_parts = [f for f in visible_fields if kinds.get(f["key"]) == "phone"
                       and (f.get("maxlength") in (3, 4) or re.fullmatch(r"#+", f.get("label", "").strip()))]
        split_phone = {}
        if len(phone_parts) == 3 and len(digits) >= 10:
            split_phone = {phone_parts[0]["key"]: digits[:3], phone_parts[1]["key"]: digits[3:6], phone_parts[2]["key"]: digits[6:10]}
        for f in visible_fields:
            if f.get("disabled") or f.get("readonly"):
                continue
            kind = kinds.get(f["key"])
            loc = fr.locator(f'[data-fs-key="{f["key"]}"]')
            try:
                if f["type"] == "checkbox":
                    blob = (field_blob(f) + " " + f.get("inLabelText", "")).lower()
                    consent = re.search(r"consent|agree|privacy|terms|policy|gdpr|accept|authorize|permission|opt", blob)
                    if f["value"]:
                        continue
                    if f["required"] or (consent and self.cfg.get("check_optional_consent")) or (f["required"] and consent):
                        await loc.check(timeout=3000, force=True)
                        filled.append(f"checkbox:{f['name'] or f['id'] or 'consent'}")
                    continue
                if f["type"] == "radio":
                    grp = f["name"] or f["key"]
                    if grp in radio_done:
                        continue
                    if f["required"]:
                        await loc.check(timeout=3000, force=True)
                        radio_done.add(grp)
                        filled.append(f"radio:{grp}")
                    continue
                if f["tag"] == "select":
                    if kind == "state":
                        cur = next((o for o in f.get("options", []) if o["text"].strip() == (f.get("value") or "").strip()), None)
                        want = (values.get("state") or "").lower()
                        if f.get("value") and not want:
                            continue  # leave the site's default state
                        if want and f.get("value", "").lower() == want:
                            continue
                    choice = self.pick_option(f, kind, values)
                    if choice is not None:
                        await loc.select_option(index=choice["i"], timeout=3000)
                        filled.append(f"select:{f['name'] or f['id']}={choice['text'][:30]}")
                    continue
                if kind in (None, "skip", "select", "checkbox", "radio"):
                    if f["required"] and kind is None:
                        notes.append(f"unmapped required field {f['name'] or f['id'] or f['label'] or f['placeholder']}")
                    continue
                if kind == "first_name" and not has_split:
                    val = values["full_name"]
                else:
                    val = values.get(kind, "")
                if kind == "phone":
                    if f["key"] in split_phone:
                        val = split_phone[f["key"]]
                    elif phone_filled and not f["required"]:
                        continue  # optional second phone - leave it
                if kind in ("subject",) and f["tag"] == "input" and not val:
                    val = subject
                if not val:
                    if f["required"]:
                        notes.append(f"no value for {kind}")
                    continue
                if f["type"] == "number" and kind == "phone":
                    val = re.sub(r"\D", "", val)
                if f.get("maxlength") and len(val) > f["maxlength"]:
                    val = val[: f["maxlength"]]
                if f["type"] == "date":
                    continue
                await self.safe_fill(fr, loc, val)
                # some sites need blur to trigger validation
                try:
                    await loc.evaluate("e => { e.dispatchEvent(new Event('input', {bubbles:true})); e.dispatchEvent(new Event('change', {bubbles:true})); e.dispatchEvent(new Event('blur', {bubbles:true})); }")
                except Exception:
                    pass
                filled.append(kind)
                if kind == "phone":
                    phone_filled = True
            except Exception as e:
                notes.append(f"could not fill {kind or f['type']}: {str(e).splitlines()[0][:80]}")
        return filled, notes

    def pick_option(self, f: dict, kind, values: dict):
        opts = [o for o in f.get("options", []) if not o.get("disabled")]
        placeholder = re.compile(r"^\s*(--.*--|-\s*select.*|select.*|please.*|choose.*|pick.*|none|\*?\s*)$", re.I)
        real = [o for o in opts if o["value"].strip() and not placeholder.match(o["text"])] or \
               [o for o in opts if not placeholder.match(o["text"])]
        if not real:
            return None
        if kind in ("state", "country"):
            want = (values.get(kind) or "").lower()
            for o in real:
                if want and (o["text"].lower() == want or o["value"].lower() == want):
                    return o
            if kind == "country":
                for o in real:
                    if o["text"].strip().lower() in ("united states", "united states of america", "usa", "us"):
                        return o
            if not f.get("required"):
                return None
            return None if not want else real[0]
        # keep a real option that is already selected (site default or the conditional-form step)
        cur = (f.get("value") or "").strip()
        if cur and any(o["value"].strip() == cur for o in real):
            return None
        for pref in self.cfg.get("select_preferences") or []:
            for o in real:
                if pref.lower() in o["text"].lower():
                    return o
        return real[0]

    async def screenshot(self, page, form, row, tag: str) -> str:
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^a-z0-9.-]+", "_", row.get("_domain", "site"))[:60]
        path = self.shots_dir / f"{safe}_{tag}_{datetime.now().strftime('%Y%m%d-%H%M%S')}.png"
        try:
            if form:
                try:
                    loc = form["_frame"].locator(f'[data-fs-form="{form["gid"]}"]')
                    await loc.scroll_into_view_if_needed(timeout=3000)
                    await page.wait_for_timeout(300)
                except Exception:
                    pass
            await page.screenshot(path=str(path), full_page=False)
            return str(path.relative_to(self.base)) if str(path).startswith(str(self.base)) else str(path)
        except Exception:
            return ""

    # ---------- submit + success detection ----------
    async def submit_and_check(self, page, form) -> tuple[str, str]:
        fr = form["_frame"]
        before = await page.evaluate(PAGE_STATE_JS)
        before_frame_url = fr.url
        clicked = False
        if form["submits"]:
            btn = fr.locator(f'[data-fs-submit="{form["submits"][0]["key"]}"]')
            try:
                await btn.scroll_into_view_if_needed(timeout=3000)
                await btn.click(timeout=6000)
                clicked = True
            except Exception:
                try:
                    await btn.evaluate("b => b.click()")
                    clicked = True
                except Exception:
                    pass
        if not clicked:
            try:
                await fr.locator(f'[data-fs-form="{form["gid"]}"] textarea, [data-fs-form="{form["gid"]}"] input[type=email]').first.press("Enter")
                clicked = True
            except Exception:
                return "error", "no submit button found"
        deadline = time.time() + float(self.cfg.get("success_wait", 12))
        last = before
        while time.time() < deadline:
            await page.wait_for_timeout(1000)
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=3000)
                st = await page.evaluate(PAGE_STATE_JS)
            except Exception:
                continue
            last = st
            new_text = st["text"]
            # text that appeared after submit (ignore text already on the page, e.g. "thank you" in testimonials)
            appeared = new_text if before["text"] == new_text else _diff_text(before["text"], new_text)
            if st["sent"] and not before.get("sent"):
                return "success_confirmed", "success message element appeared"
            m = SUCCESS_RE.search(appeared)
            if m and (appeared is not new_text or len(new_text) < len(before["text"]) * 0.8 or st["url"] != before["url"]):
                return "success_confirmed", f"success text: '{m.group(0)}'"
            if st["url"] != before["url"] and re.search(r"thank|success|confirm|submitted|sent|received", st["url"], re.I):
                return "success_confirmed", f"redirected to {st['url']}"
            try:
                if fr.url != before_frame_url and re.search(r"thank|success|confirm|submitted|sent|received", fr.url, re.I):
                    return "success_confirmed", f"frame redirected to {fr.url}"
            except Exception:
                pass
            if st["invalid"]:
                return "error", "validation failed: " + "; ".join(st["invalid"])[:200]
            errs = [e for e in st["errs"] if e not in before["errs"]]
            if errs and ERROR_RE.search(" ".join(errs)):
                return "error", "site reported: " + " | ".join(errs)[:200]
            em = ERROR_RE.search(appeared) if appeared is not new_text else None
            if em and not m:
                return "error", f"site reported: '{em.group(0)}'"
        # form gone?
        try:
            still = await fr.locator(f'[data-fs-form="{form["gid"]}"]').count()
            visible = still and await fr.locator(f'[data-fs-form="{form["gid"]}"]').first.is_visible()
        except Exception:
            still, visible = 0, False
        if not visible and before["visibleForms"] > 0:
            return "success_confirmed", "form disappeared after submit"
        if last["url"] != before["url"]:
            return "submitted", f"page changed to {last['url']} but no confirmation detected"
        return "submitted", "submitted but no confirmation detected"

    # ---------- manual captcha ----------
    async def captcha_solved(self, page) -> bool:
        js = r"""() => {
          const names = ['g-recaptcha-response', 'h-captcha-response', 'cf-turnstile-response'];
          for (const n of names) {
            for (const el of document.getElementsByName(n)) { if (el.value && el.value.length > 20) return true; }
          }
          for (const el of document.querySelectorAll('textarea[id^="g-recaptcha-response"]')) { if (el.value && el.value.length > 20) return true; }
          return false;
        }"""
        for fr in page.frames:
            try:
                if await fr.evaluate(js):
                    return True
            except Exception:
                pass
        return False

    async def manual_captcha(self, browser_headed, row, res_base) -> dict:
        """Open a visible window, fill the form, wait for the person to solve the captcha, then submit."""
        res = dict(res_base)
        ctx = await self.new_context(browser_headed, self.next_proxy())
        page = await ctx.new_page()
        try:
            target = res.get("contact_page_url") or row["_url"]
            await self.goto(page, target)
            await self.reveal_conditional(page)
            forms = await self.inspect(page)
            form = self.best_form(forms)
            if not form:
                res.update(status="no_form", error="form not found when reopening for manual captcha")
                return res
            subject, message, vi = self.pick_message(row)
            filled, notes = await self.fill_form(page, form, row, subject, message)
            res["fields_filled"] = "; ".join(filled)
            res["message_variant"] = vi
            if self.dry_run:
                res["screenshot"] = await self.screenshot(page, form, row, "captcha")
                res.update(status="captcha_skipped", error="captcha present (dry run: not submitted)")
                return res
            timeout = int(self.cfg.get("manual_captcha_timeout", 120))
            print("\a", end="", flush=True)
            log(f"  >>> CAPTCHA on {row['_domain']}: please solve it in the browser window and click the checkbox if there is one. "
                f"Waiting up to {timeout}s...")
            deadline = time.time() + timeout
            solved = False
            while time.time() < deadline:
                if page.is_closed():
                    break
                if await self.captcha_solved(page):
                    solved = True
                    break
                # a person may also have pressed submit themselves
                try:
                    st = await page.evaluate(PAGE_STATE_JS)
                    if st["sent"]:
                        res.update(status="success_confirmed", error="submitted manually in the browser")
                        return res
                except Exception:
                    pass
                await asyncio.sleep(1.5)
            if not solved:
                res["screenshot"] = await self.screenshot(page, form, row, "captcha_timeout")
                res.update(status="captcha_skipped", error=f"captcha not solved within {timeout}s")
                return res
            status, info = await self.submit_and_check(page, form)
            res["screenshot"] = await self.screenshot(page, form, row, status)
            res.update(status=status, error="" if status == "success_confirmed" else info)
            if status == "success_confirmed":
                res["error"] = info
            return res
        finally:
            await ctx.close()

    # ---------- per site ----------
    async def process(self, browser, row: dict, headed_browser_getter) -> dict | None:
        url = row["_url"]
        res = {
            "url": url, "business_name": row.get("_name", ""), "domain": row.get("_domain", ""),
            "contact_page_url": "", "status": "", "fields_filled": "", "message_variant": "",
            "error": "", "screenshot": "", "timestamp": datetime.now().isoformat(timespec="seconds"),
        }
        ctx = await self.new_context(browser, self.next_proxy())
        page = await ctx.new_page()
        deferred = False
        try:
            self._home_failed = False
            contact_url, form = await self.find_contact(page, url)
            res["contact_page_url"] = contact_url
            if not form:
                wall = await self.bot_wall(page)
                if self._home_failed or not contact_url or contact_url == "about:blank":
                    res["status"] = "error"
                    res["error"] = wall or "site did not load"
                elif wall:
                    res["status"] = "error"
                    res["error"] = wall
                    res["screenshot"] = await self.screenshot(page, None, row, "blocked")
                else:
                    res["status"] = "no_form"
                    res["error"] = "no contact form found"
                    res["screenshot"] = await self.screenshot(page, None, row, "no_form")
                return res
            subject, message, vi = self.pick_message(row)
            res["message_variant"] = vi
            if form.get("captcha"):
                mode = self.cfg.get("captcha_mode", "skip")
                if mode == "manual" and not self.dry_run:
                    if self.cfg.get("manual_captcha_at_end", True):
                        deferred = True
                        self.deferred_manual.append({"row": row, "res": res, "captcha": form["captcha"]})
                        return None
                    await ctx.close()
                    hb = await headed_browser_getter()
                    return await self.manual_captcha(hb, row, res)
                filled, notes = await self.fill_form(page, form, row, subject, message)
                res["fields_filled"] = "; ".join(filled)
                res["screenshot"] = await self.screenshot(page, form, row, "captcha")
                res["status"] = "captcha_skipped"
                res["error"] = f"{form['captcha']} detected"
                return res
            filled, notes = await self.fill_form(page, form, row, subject, message)
            res["fields_filled"] = "; ".join(filled)
            if not any(k in filled for k in ("message", "email")):
                res["status"] = "error"
                res["error"] = "could not map email/message fields" + (f" ({'; '.join(notes)})" if notes else "")
                res["screenshot"] = await self.screenshot(page, form, row, "unmapped")
                return res
            if self.dry_run:
                res["status"] = "dry_run"
                res["error"] = "; ".join(notes)
                res["screenshot"] = await self.screenshot(page, form, row, "dry_run")
                return res
            status, info = await self.submit_and_check(page, form)
            res["status"] = status
            res["error"] = info if status != "success_confirmed" else info
            if notes:
                res["error"] = (res["error"] + " | " if res["error"] else "") + "; ".join(notes)
            res["screenshot"] = await self.screenshot(page, form, row, status)
            return res
        except Exception as e:
            res["status"] = "error"
            res["error"] = f"{type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}"
            try:
                res["screenshot"] = await self.screenshot(page, None, row, "error")
            except Exception:
                pass
            return res
        finally:
            try:
                await ctx.close()
            except Exception:
                pass

    async def run(self) -> None:
        rows = self.read_input()
        done_urls, done_domains = self.load_done()
        todo, seen_domains = [], set()
        skipped_done = skipped_dup = 0
        for r in rows:
            if r["_url"] in done_urls or (self.cfg.get("dedupe_by_domain", True) and r["_domain"] in done_domains):
                skipped_done += 1
                continue
            if self.cfg.get("dedupe_by_domain", True):
                if r["_domain"] in seen_domains:
                    skipped_dup += 1
                    continue
                seen_domains.add(r["_domain"])
            todo.append(r)
        if self.args.limit:
            todo = todo[: self.args.limit]
        elif self.cfg.get("max_sites"):
            todo = todo[: int(self.cfg["max_sites"])]
        log(f"Input rows with URL: {len(rows)} | already done: {skipped_done} | duplicate domains: {skipped_dup} | to process: {len(todo)}")
        if self.pitch_col:
            with_pitch = sum(1 for r in todo if (r.get(self.pitch_col) or "").strip())
            log(f"Pitch: using CSV column '{self.pitch_col}' ({with_pitch} of {len(todo)} sites have a pitch; the rest use the default message)")
        else:
            log("Pitch: no pitch column in the CSV, using the default message for every site")
        if self.subject_col:
            log(f"Subject: using CSV column '{self.subject_col}' where filled")
        log(f"Mode: {'DRY RUN (nothing will be submitted)' if self.dry_run else 'LIVE (forms will be submitted)'} | "
            f"browser: {'headless' if self.headless else 'headed'} | captcha_mode: {self.cfg.get('captcha_mode')}")
        if not todo:
            return
        conc = max(1, int(self.args.concurrency or self.cfg.get("concurrency", 1)))
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=self.headless)
            headed = {"b": None}

            async def headed_browser_getter():
                if not self.headless:
                    return browser
                if headed["b"] is None:
                    headed["b"] = await pw.chromium.launch(headless=False)
                return headed["b"]

            sem = asyncio.Semaphore(conc)

            async def worker(i, row):
                async with sem:
                    if i > 0:
                        d = random.uniform(float(self.cfg["delay_min"]), float(self.cfg["delay_max"]))
                        if conc > 1:
                            d = d / conc
                        await asyncio.sleep(d)
                    log(f"({i + 1}/{len(todo)}) {row['_domain']} ...")
                    res = await self.process(browser, row, headed_browser_getter)
                    if res is None:
                        log(f"    -> captcha found, saved for manual solving at the end")
                        return
                    await self.write_result(res, row)
                    log(f"    -> {res['status']} | {res['contact_page_url']} | {res['fields_filled']}"
                        + (f" | {res['error']}" if res['error'] else ""))

            await asyncio.gather(*(worker(i, r) for i, r in enumerate(todo)))

            # manual captcha batch
            if self.deferred_manual:
                log(f"Manual captcha: {len(self.deferred_manual)} site(s) waiting for you.")
                hb = await headed_browser_getter()
                for item in self.deferred_manual:
                    res = await self.manual_captcha(hb, item["row"], item["res"])
                    await self.write_result(res, item["row"])
                    log(f"    -> {item['row']['_domain']}: {res['status']} | {res['error']}")
            if headed["b"]:
                await headed["b"].close()
            await browser.close()
        log("Done. " + ", ".join(f"{k}: {v}" for k, v in sorted(self.counts.items())))
        log(f"Results: {self.results_path}")
        if self.captcha_path.exists():
            log(f"Captcha sites: {self.captcha_path}")


def _diff_text(before: str, after: str) -> str:
    bset = set(l.strip() for l in before.splitlines() if l.strip())
    return "\n".join(l for l in after.splitlines() if l.strip() and l.strip() not in bset)


def guess_city(address: str) -> str:
    # "123 Main St, Austin, TX 78701" -> "Austin"
    if not address:
        return ""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    if len(parts) >= 3:
        return parts[-2] if not re.match(r"^[A-Z]{2}\b", parts[-2]) else parts[-3] if len(parts) >= 3 else ""
    if len(parts) == 2:
        return parts[0] if not re.search(r"\d", parts[0]) else ""
    return ""


def main():
    ap = argparse.ArgumentParser(description="Find and fill (or submit) website contact forms from a CSV of URLs.")
    ap.add_argument("--config", default=str(HERE / "config.yaml"))
    ap.add_argument("--input", help="input CSV (overrides config)")
    ap.add_argument("--results", help="results CSV (overrides config)")
    ap.add_argument("--dry-run", action="store_true", help="fill but do not submit (overrides config)")
    ap.add_argument("--live", action="store_true", help="actually submit forms (overrides dry_run in config)")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    ap.add_argument("--limit", type=int, default=0, help="max sites this run")
    ap.add_argument("--concurrency", type=int, default=0)
    ap.add_argument("--captcha-mode", choices=["skip", "manual"])
    ap.add_argument("--no-resume", action="store_true", help="do not skip URLs already in the results CSV")
    ap.add_argument("--pitch-column", help="CSV column holding each site's pitch ('auto' to detect, 'none' to always use the default message)")
    args = ap.parse_args()

    cfg_path = Path(args.config).expanduser().resolve()
    cfg = load_config(cfg_path)
    # Relative paths (input, results, screenshots) are relative to the project folder,
    # unless the config sits elsewhere and names files next to itself.
    base = HERE
    if args.dry_run:
        cfg["dry_run"] = True
    if args.live:
        cfg["dry_run"] = False
    if args.captcha_mode:
        cfg["captcha_mode"] = args.captcha_mode
    if args.pitch_column is not None:
        cfg["pitch_column"] = args.pitch_column
    if cfg.get("captcha_mode") not in ("skip", "manual"):
        raise SystemExit("captcha_mode must be 'skip' or 'manual'")
    try:
        asyncio.run(Submitter(cfg, args, base).run())
    except KeyboardInterrupt:
        log("Stopped. Results saved so far are kept; run again to resume.")


if __name__ == "__main__":
    main()
