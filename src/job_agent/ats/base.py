"""ATS adapter contract and shared, site-independent detection (IMPLEMENTATION §6).

Adapters only *read* pages and fill fields from a resolved plan. Nothing here clicks a submit, next or
apply button, solves a challenge, or logs in. Detection runs a fixed script in the page (no page-provided
code is evaluated) and tags each field with a `data-ja` attribute that later locators use.
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from job_agent.answers import FormField

DETECT_JS = r"""
(scope) => {
  const CTRL = 'input, select, textarea, [role="combobox"], [role="radio"], [role="checkbox"], button';
  // The form = the scope match with the most controls (never Ashby's "autofill from resume" pane), PLUS every
  // other match of the same kind: Ashby renders its Diversity Survey as a second .ashby-application-form-container
  // (live finding 2026-12-14). "Same kind" = carries all of the best match's non-generated class names.
  let roots = [document];
  if (scope) {
    let best = null, bestK = 0;
    const all = Array.from(document.querySelectorAll(scope));
    for (const s of all) { const k = s.querySelectorAll(CTRL).length; if (k > bestK) { bestK = k; best = s; } }
    if (best) {
      roots = [best];
      const kind = Array.from(best.classList).filter(c => !c.startsWith('_'));
      if (kind.length) {
        for (const s of all) {
          if (roots.some(r => r === s || r.contains(s) || s.contains(r))) continue;
          if (kind.every(c => s.classList.contains(c)) && s.querySelectorAll(CTRL).length) roots.push(s);
        }
      }
    }
  }
  const txt = (el) => (el ? (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim() : '');
  const visible = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const byId = (id) => (id ? document.getElementById(id) : null);
  const labelOf = (el) => {
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const t = lb.split(/\s+/).map(i => txt(byId(i))).join(' ').trim(); if (t) return t; }
    if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l && txt(l)) return txt(l); }
    const wrap = el.closest('label'); if (wrap && txt(wrap)) return txt(wrap);
    if (el.getAttribute('aria-label')) return el.getAttribute('aria-label').trim();
    const box = el.closest('.field, .application-question, .application-field, [class*="question"], [class*="field"], [data-automation-id*="formField"], li, fieldset');
    if (box) {
      const l = box.querySelector('label, legend, .application-label, [class*="label"], [data-automation-id*="label"]');
      if (l && txt(l)) return txt(l);
    }
    return (el.getAttribute('placeholder') || el.getAttribute('name') || '').trim();
  };
  const isReq = (el, label) => el.required || el.getAttribute('aria-required') === 'true' || /\*\s*$|\*\s*\(|\(required\)/i.test(label) ||
      !!(el.closest('.required, [class*="required"], [data-required="true"]')) ||
      (() => { const q = el.closest('fieldset, [class*="fieldEntry"], [class*="field-entry"], .application-question');
               return !!(q && q.querySelector(':scope > label[class*="required"], :scope > legend[class*="required"], ' +
                                           ':scope > div > label[class*="required"]')); })();
  let n = 0; const out = []; const groups = {};
  const QBOX = 'fieldset, [role="radiogroup"], [role="group"], .application-question, [class*="question"], ' +
               '[class*="fieldEntry"], .field';
  const addOption = (gname, el, glabel, olabel, tagName, type, widget) => {
    const oid = 'o' + (n++); el.setAttribute('data-ja', oid);
    if (!groups[gname]) {
      groups[gname] = {idx: 'g' + (n++), tag: tagName, type, name: gname, label: glabel || olabel, required: false,
                       options: [], accept: '', widget};
      out.push(groups[gname]);
    }
    groups[gname].options.push({label: olabel, idx: oid});
    groups[gname].required = groups[gname].required || isReq(el, groups[gname].label);
  };
  const groupOf = (el, prefix) => {
    const fs = el.closest(QBOX);
    if (!fs) return [prefix + (n++), ''];
    if (!fs.getAttribute('data-ja-group')) fs.setAttribute('data-ja-group', prefix + (n++));
    const named = (b) => {
      const lb = b.getAttribute('aria-labelledby');
      if (lb) { const t = lb.split(/\s+/).map(i => txt(byId(i))).join(' ').trim(); if (t) return t; }
      return (b.getAttribute('aria-label') || '').trim() ||
             txt(b.querySelector(':scope > legend, :scope > label, :scope > .application-label, :scope > [class*="label"]'));
    };
    let g = named(fs), p = fs.parentElement, hops = 0;
    while (!g && p && hops < 3) { g = named(p); p = p.parentElement; hops++; }   // label sits beside the group
    return [fs.getAttribute('data-ja-group'), g];
  };
  const els = roots.flatMap(r => Array.from(r.querySelectorAll(CTRL)));
  for (const el of els) {
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role');
    if (tag === 'button') {
      // Yes/No toggle buttons (e.g. Ashby boolean questions). Only explicit type="button" elements: a plain
      // <button> inside a form is a submit button and is never touched.
      const t = txt(el).toLowerCase();
      if (el.type !== 'button' || !['yes', 'no'].includes(t) || el.disabled || !visible(el)) continue;
      const box = el.closest(QBOX) || el.parentElement;
      const peers = box ? Array.from(box.querySelectorAll('button')).filter(b => b.type === 'button' &&
                          ['yes', 'no'].includes(txt(b).toLowerCase())) : [];
      if (peers.length !== 2) continue;
      const [gname, glabel] = groupOf(el, '_yn');
      addOption(gname, el, glabel, txt(el), 'radio', 'radio', 'buttons');
      continue;
    }
    if ((role === 'radio' || role === 'checkbox') && tag !== 'input') {
      if (el.getAttribute('aria-disabled') === 'true' || !visible(el)) continue;
      const [gname, glabel] = groupOf(el, role === 'radio' ? '_ar' : '_ac');
      const olabel = el.getAttribute('aria-label') || txt(el);
      addOption(gname, el, glabel, olabel, role === 'radio' ? 'radio' : 'checkbox_group', role, 'aria');
      continue;
    }
    const type = (tag === 'input' ? (el.getAttribute('type') || 'text') : (tag === 'select' ? 'select-one' : tag)).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type)) continue;
    if (el.disabled) continue;
    // styled radios/checkboxes often hide the real input and show its label instead
    const shownLabel = (type === 'radio' || type === 'checkbox') &&
        ((el.id && (() => { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                            return l && visible(l); })()) || (el.closest('label') && visible(el.closest('label'))));
    if (type !== 'file' && !visible(el) && !shownLabel) continue;
    const isCustom = el.getAttribute('role') === 'combobox' && tag !== 'select';
    if (type === 'radio' || type === 'checkbox') {
      const fs = el.closest('fieldset, [role="radiogroup"], [role="group"], .application-question, [class*="question"], .field');
      let gname = el.name || ('_cb' + (n++));
      if (type === 'checkbox' && fs && fs.querySelectorAll('input[type="checkbox"]').length > 1) {
        if (!fs.getAttribute('data-ja-group')) fs.setAttribute('data-ja-group', '_grp' + (n++));
        gname = fs.getAttribute('data-ja-group');
      }
      const glabel = fs ? txt(fs.querySelector('legend, label, .application-label, [class*="label"]')) : '';
      const oid = 'o' + (n++); el.setAttribute('data-ja', oid);
      let olabel = '';
      if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); olabel = txt(l); }
      if (!olabel) olabel = txt(el.closest('label')) || el.value || '';
      if (!groups[gname]) {
        groups[gname] = {idx: 'g' + (n++), tag: type === 'radio' ? 'radio' : 'checkbox_group', type, name: gname,
                         label: (type === 'checkbox' && !glabel) ? olabel : (glabel || olabel), required: false,
                         options: [], accept: '', widget: 'native'};
        out.push(groups[gname]);
      }
      groups[gname].options.push({label: olabel, idx: oid});
      groups[gname].required = groups[gname].required || isReq(el, groups[gname].label);
      continue;
    }
    const idx = 'f' + (n++); el.setAttribute('data-ja', idx);
    const label = labelOf(el);
    const f = {idx, tag: isCustom ? 'custom' : tag, type: isCustom ? 'combobox' : type, name: el.getAttribute('name') || el.id || '',
               label, required: isReq(el, label), options: [], accept: el.getAttribute('accept') || '',
               widget: isCustom ? 'custom' : 'native'};
    if (tag === 'select') f.options = Array.from(el.options).map(o => ({label: (o.textContent || '').trim(), idx: o.value}));
    out.push(f);
  }
  return out;
}
"""

PROBE_JS = r"""
() => {
  const vis = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  // "shown" = a person could actually see it: rendered with a size, not hidden by visibility/opacity on any
  // ancestor, and not parked off-page (reCAPTCHA keeps its idle challenge frame at visibility:hidden,
  // top:-10000px). A challenge the user can see still blocks.
  const shown = (el) => {
    if (!vis(el)) return false;
    if (el.checkVisibility && !el.checkVisibility({visibilityProperty: true, opacityProperty: true})) return false;
    const r = el.getBoundingClientRect();
    const docW = Math.max(document.documentElement.scrollWidth, window.innerWidth);
    const docH = Math.max(document.documentElement.scrollHeight, window.innerHeight);
    return r.width > 2 && r.height > 2 && r.bottom + window.scrollY > 0 && r.right + window.scrollX > 0 &&
           r.top + window.scrollY < docH && r.left + window.scrollX < docW;
  };
  const frames = Array.from(document.querySelectorAll('iframe')).map(f => ({src: f.getAttribute('src') || '', visible: shown(f)}));
  const widgets = Array.from(document.querySelectorAll('.g-recaptcha, .h-captcha, .cf-turnstile, [data-sitekey]')).filter(shown).length;
  const badge = !!document.querySelector('.grecaptcha-badge');
  const pw = Array.from(document.querySelectorAll('input[type="password"]')).filter(vis).length;
  const subs = Array.from(document.querySelectorAll('button, input[type="submit"], [role="button"]')).filter(vis)
      .map(b => ((b.innerText || b.value || b.getAttribute('aria-label') || '') + '').replace(/\s+/g, ' ').trim())
      .filter(t => /submit|send application|apply( now)?$|complete application/i.test(t));
  // a page viewport taller than the window (emulated viewport) hides the bottom of the page - and the Submit
  // button - below the screen where no scrolling reaches it
  // only meaningful for a window that is actually shown (a minimized window reports a tiny outer height), and
  // only when the page area is also taller than the screen's usable height: a real window can never be, while
  // outerHeight alone lags behind for a moment while the window is being maximized (false alarm 2026-12-14)
  const viewport_exceeds_window = document.visibilityState === 'visible' && window.outerHeight > 150 &&
      window.innerHeight > window.outerHeight + 2 && window.innerHeight > (screen.availHeight || 0) + 2;
  return {frames, widgets, badge, password_fields: pw, submit_buttons: subs, viewport_exceeds_window,
          text: (document.body ? document.body.innerText : '').slice(0, 20000), title: document.title, url: location.href};
}
"""

CAPTCHA_FRAME_RX = re.compile(r"recaptcha/(api2|enterprise)/(anchor|bframe)|hcaptcha\.com|challenges\.cloudflare\.com|"
                              r"arkoselabs|funcaptcha|geo\.captcha-delivery|perimeterx", re.I)
LOGIN_RX = re.compile(r"sign in to (continue|apply)|log ?in to (continue|apply)|create (an )?account to apply|"
                      r"verification code|one-?time (pass(word|code)|code)|two-?factor|multi-?factor|"
                      r"enter the code we sent", re.I)
CLOSED_PAGE_RX = re.compile(r"no longer (accepting applications|available|open)|this (job|position|posting) "
                            r"(has been|is) (closed|filled|removed)|job not found|page not found|posting has expired",
                            re.I)
GENERIC_CONFIRM_RX = re.compile(r"thank you for (applying|your application)|thanks for applying|application "
                                r"(has been )?(submitted|received)|we('ve| have) received your application|"
                                r"successfully submitted", re.I)


@dataclass
class PageProbe:
    url: str
    title: str
    text: str
    captcha_visible: bool
    captcha_invisible: bool
    login_wall: bool
    closed: bool
    submit_buttons: list[str]
    viewport_exceeds_window: bool = False


@dataclass
class AtsAdapter:
    name: str
    hosts: list[str] = field(default_factory=list)
    form_scope: str | None = None                      # CSS selector of the application form, if known
    confirm_rx: re.Pattern = GENERIC_CONFIRM_RX
    confirm_url_rx: re.Pattern | None = None
    apply_suffix: str = ""                             # appended to a listing URL to reach the form
    # Which POST/PUT requests to an allowed host count as a submission attempt. None = every one (conservative).
    # Ashby's page also POSTs while you type (op=ApiSetFormValue) and on load; only its submit operation counts.
    submit_request_rx: re.Pattern | None = None

    def matches(self, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return any(fnmatch.fnmatch(host, h) for h in self.hosts)

    def application_url(self, url: str) -> str:
        if self.apply_suffix and not url.rstrip("/").endswith(self.apply_suffix.strip("/")):
            return url.rstrip("/") + self.apply_suffix
        return url

    # ---- page reading
    def probe(self, page) -> PageProbe:
        p = page.evaluate(PROBE_JS)
        visible_frames = [f for f in p["frames"] if f["visible"] and CAPTCHA_FRAME_RX.search(f["src"])]
        anchor_only = all("anchor" in f["src"] and "size=invisible" in f["src"] for f in visible_frames) \
            if visible_frames else False
        captcha_visible = (bool(visible_frames) and not anchor_only) or p["widgets"] > 0
        return PageProbe(url=p["url"], title=p["title"], text=p["text"], captcha_visible=captcha_visible,
                         captcha_invisible=p["badge"] or anchor_only,
                         login_wall=p["password_fields"] > 0 or bool(LOGIN_RX.search(p["text"][:4000])),
                         closed=bool(CLOSED_PAGE_RX.search(p["text"][:6000])), submit_buttons=p["submit_buttons"],
                         viewport_exceeds_window=bool(p.get("viewport_exceeds_window")))

    def detect_fields(self, page) -> list[FormField]:
        raw = page.evaluate(DETECT_JS, self.form_scope)
        return [FormField(**r) for r in raw]

    def detect_confirmation(self, page) -> str | None:
        """Returns the matched confirmation text, or None."""
        try:
            url = page.url
            text = page.evaluate("() => document.body ? document.body.innerText.slice(0, 8000) : ''")
        except Exception:                               # page closed / navigating
            return None
        m = self.confirm_rx.search(text) or GENERIC_CONFIRM_RX.search(text)
        if m:
            return m.group(0)
        if self.confirm_url_rx and self.confirm_url_rx.search(url):
            return "url:" + url.split("?", 1)[0].split("#", 1)[0]    # never query data in evidence
        return None

    def form_present(self, page) -> bool:
        try:
            sel = self.form_scope or "form"
            return page.locator(sel).count() > 0 and page.locator("[data-ja]").count() > 0
        except Exception:
            return False
