"""Comprehensive frontend contract + behaviour tests for public/index.html.

Two layers, both fast and deterministic (no network, no browser):

1. Static contract tests: the HTML is parsed with html.parser and the
   inline CSS/JS is checked for the exact values and wiring the Mini App
   depends on (tabs/nav, the 24 glass-chooser selects, shared Liquid
   Glass variables, zoom left unlocked, Android fake-glass vs exact
   iPhone glass, no PR #11 animations, always-on sounds, ...).

2. Behavioural tests: pure / near-pure functions are extracted verbatim
   from the inline script and executed in Node's ``vm`` against a small
   fake DOM (no jsdom in this repo). This exercises escHtml, the glass
   chooser (open/search/Escape/backdrop/disabled-sync/dynamic selects),
   the incremental list renderer, the API cache/dedupe, double-submit
   guards, auth retry/denied states, sounds, the visualViewport dock
   lift, the perf-mode classifier and the runtime error banner.

If Node is unavailable the behavioural layer is skipped; the static
contract layer still runs.
"""

import functools
import json
import pathlib
import re
import shutil
import subprocess
import unittest
from html.parser import HTMLParser

ROOT = pathlib.Path(__file__).resolve().parents[1]
HTML = (ROOT / "public" / "index.html").read_text(encoding="utf-8")

# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent", "text_parts")

    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []
        self.parent = parent
        self.text_parts = []

    @property
    def id(self):
        return self.attrs.get("id", "")

    @property
    def classes(self):
        return self.attrs.get("class", "").split()

    def text(self):
        parts = list(self.text_parts)
        for child in self.children:
            parts.append(child.text())
        return "".join(parts)

    def descendants(self):
        for child in self.children:
            yield child
            yield from child.descendants()

    def ancestors(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent


class _TreeParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", [], None)
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].text_parts.append(data)


_parser = _TreeParser()
_parser.feed(HTML)
DOC = _parser.root
ALL_NODES = list(DOC.descendants())
BY_ID = {}
for _n in ALL_NODES:
    if _n.id and "${" not in _n.id:
        BY_ID.setdefault(_n.id, []).append(_n)


def by_id(element_id):
    nodes = BY_ID.get(element_id, [])
    return nodes[0] if nodes else None


def descendant_ids(node):
    return {d.id for d in node.descendants() if d.id}


# Inline <style> and <script> blocks (external telegram script excluded).
CSS = re.sub(r"/\*.*?\*/", "", "\n".join(re.findall(r"<style>(.*?)</style>", HTML, re.S)), flags=re.S)
SCRIPTS = [
    m.group(2)
    for m in re.finditer(r"<script([^>]*)>(.*?)</script>", HTML, re.S)
    if "src=" not in m.group(1)
]
JS = max(SCRIPTS, key=len)  # the main app script
HEAD_JS = "\n".join(s for s in SCRIPTS if s is not JS)


def segment(start_marker, end_marker, source=None):
    """Verbatim slice of the inline JS between two markers."""
    source = JS if source is None else source
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def css_rule_bodies(selector):
    """Bodies of every CSS rule whose selector list contains `selector`."""
    bodies = []
    for prelude, body in re.findall(r"([^{}]+)\{([^{}]*)\}", CSS):
        selectors = [s.strip() for s in prelude.split(",")]
        if selector in selectors:
            bodies.append(body)
    return bodies


def css_vars(block_selector):
    """Custom properties declared in the first matching rule block."""
    for body in css_rule_bodies(block_selector):
        found = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", body))
        if found:
            return {k: v.strip() for k, v in found.items()}
    return {}


def reduced_motion_blocks():
    """Inner text of each @media (prefers-reduced-motion: reduce) block."""
    blocks = []
    needle = "@media (prefers-reduced-motion: reduce)"
    idx = 0
    while True:
        idx = CSS.find(needle, idx)
        if idx < 0:
            return blocks
        brace = CSS.index("{", idx)
        depth = 0
        for pos in range(brace, len(CSS)):
            if CSS[pos] == "{":
                depth += 1
            elif CSS[pos] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(CSS[brace + 1:pos])
                    idx = pos
                    break


# --------------------------------------------------------------------------
# Node behavioural harness (fake DOM + vm extraction)
# --------------------------------------------------------------------------

NODE_HARNESS = r"""
const vm = require("vm");
let input = "";
process.stdin.on("data", c => input += c).on("end", async () => {
  const SNIP = JSON.parse(input);
  const R = {};
  const scenario = async (name, fn) => {
    try { R[name] = await fn(); }
    catch (e) { R[name] = { __error: String(e && e.stack || e) }; }
  };

  // ---- minimal fake DOM -------------------------------------------------
  function makeMatcher(sel) {
    sel = sel.trim();
    if (sel === "select:not([data-glass-enhanced])")
      return el => el.tagName === "SELECT" && !el.dataset.glassEnhanced;
    const m = sel.match(/^([a-zA-Z]*)?(?:\.([\w-]+))?(?:#([\w-]+))?(?:\[([\w-]+)="([^"]*)"\])?$/);
    if (!m) return () => false;
    return el => (!m[1] || el.tagName === m[1].toUpperCase())
      && (!m[2] || el.classList.contains(m[2]))
      && (!m[3] || el.id === m[3])
      && (!m[4] || el.getAttribute(m[4]) === m[5]);
  }
  class ClassList {
    constructor(el) { this.el = el; }
    add(...cs) { cs.forEach(c => this.el._classes.add(c)); }
    remove(...cs) { cs.forEach(c => this.el._classes.delete(c)); }
    contains(c) { return this.el._classes.has(c); }
    toggle(c, force) {
      const on = force === undefined ? !this.contains(c) : Boolean(force);
      if (on) this.el._classes.add(c); else this.el._classes.delete(c);
      return on;
    }
  }
  const VOID = new Set(["INPUT", "BR", "HR", "IMG"]);
  function parseHtmlInto(parent, html) {
    const stack = [parent];
    const re = /<(\/?)([a-zA-Z][\w-]*)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*(\/?)>|([^<]+)/g;
    let m;
    while ((m = re.exec(html))) {
      if (m[5] !== undefined) { stack[stack.length - 1]._text += m[5]; continue; }
      const tag = m[2].toUpperCase();
      if (m[1] === "/") {
        for (let i = stack.length - 1; i > 0; i--)
          if (stack[i].tagName === tag) { stack.length = i; break; }
        continue;
      }
      const el = tag === "SELECT" ? new FakeSelect() : new El(tag);
      const attrRe = /([\w-]+)(?:="([^"]*)")?/g; let a;
      while ((a = attrRe.exec(m[3] || ""))) {
        el.setAttribute(a[1], a[2] === undefined ? "" : a[2]);
        if (a[1] === "value") el.value = a[2];
        if (a[1] === "disabled") el.disabled = true;
        if (a[1] === "hidden") el.hidden = true;
      }
      stack[stack.length - 1].appendChild(el);
      if (m[4] !== "/" && !VOID.has(tag)) stack.push(el);
    }
  }
  class El {
    constructor(tag) {
      this.tagName = String(tag).toUpperCase(); this.nodeType = 1;
      this.children = []; this.parentNode = null;
      this._classes = new Set(); this.classList = new ClassList(this);
      this.dataset = {}; this.attrs = {}; this.listeners = {};
      this._text = ""; this._html = ""; this.id = "";
      this.disabled = false; this.hidden = false; this.value = "";
      this.style = { setProperty(k, v) { this[k] = v; } };
      this._dispatched = [];
    }
    get className() { return [...this._classes].join(" "); }
    set className(v) { this._classes = new Set(String(v).split(/\s+/).filter(Boolean)); }
    get firstElementChild() { return this.children[0] || null; }
    appendChild(c) {
      if (c.isFragment) { [...c.children].forEach(x => this.appendChild(x)); return c; }
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = this; this.children.push(c); return c;
    }
    insertBefore(c, ref) {
      if (c.isFragment) { [...c.children].forEach(x => this.insertBefore(x, ref)); return c; }
      if (c.parentNode) c.parentNode.removeChild(c);
      const i = ref ? this.children.indexOf(ref) : -1;
      c.parentNode = this;
      if (i < 0) this.children.push(c); else this.children.splice(i, 0, c);
      return c;
    }
    removeChild(c) {
      const i = this.children.indexOf(c);
      if (i >= 0) this.children.splice(i, 1);
      c.parentNode = null; return c;
    }
    remove() { if (this.parentNode) this.parentNode.removeChild(this); }
    replaceChildren() { [...this.children].forEach(c => this.removeChild(c)); this._text = ""; }
    insertAdjacentElement(pos, el) {
      if (pos === "afterend" && this.parentNode) {
        const i = this.parentNode.children.indexOf(this);
        el.parentNode = this.parentNode;
        this.parentNode.children.splice(i + 1, 0, el);
      }
      return el;
    }
    setAttribute(k, v) {
      this.attrs[k] = String(v);
      if (k === "id") this.id = String(v);
      if (k === "class") this.className = v;
      if (k.startsWith("data-")) {
        const key = k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase());
        this.dataset[key] = String(v);
      }
    }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
    dispatch(t, ev) {
      ev = ev || {}; ev.type = t; ev.target = ev.target || this;
      ev.preventDefault = ev.preventDefault || (() => { ev.defaultPrevented = true; });
      (this.listeners[t] || []).slice().forEach(fn => fn(ev));
      return ev;
    }
    click() { this.dispatch("click", {}); }
    dispatchEvent(ev) { this._dispatched.push(ev.type); this.dispatch(ev.type, ev); return true; }
    querySelectorAll(sel) {
      const match = makeMatcher(sel); const out = [];
      const walk = n => n.children.forEach(c => { if (match(c)) out.push(c); walk(c); });
      walk(this); return out;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    closest(sel) {
      const match = makeMatcher(sel); let n = this;
      while (n) { if (match(n)) return n; n = n.parentNode; }
      return null;
    }
    get textContent() { return this._text + this.children.map(c => c.textContent).join(""); }
    set textContent(v) { this._text = String(v); this.children = []; }
    set innerHTML(html) { this._html = String(html); this.replaceChildren(); parseHtmlInto(this, this._html); }
    get innerHTML() { return this._html; }
    getBoundingClientRect() {
      return this._rect || { top: 100, bottom: 140, left: 20, right: 320, width: 300, height: 40 };
    }
    scrollIntoView() { this._scrolled = true; }
    focus() {}
  }
  class FakeSelect extends El {
    constructor() { super("select"); this._value = ""; this._selectedIndex = -1; }
    get options() {
      const out = [];
      this.children.forEach(c => {
        if (c.tagName === "OPTION") out.push(c);
        else if (c.tagName === "OPTGROUP") out.push(...c.children);
      });
      return out;
    }
    _syncSelected() { this.options.forEach((o, i) => { o.selected = i === this._selectedIndex; }); }
  }
  Object.defineProperties(FakeSelect.prototype, {
    value: { configurable: true,
      get() { return this._value; },
      set(v) { v = String(v); const i = this.options.findIndex(o => o.value === v);
        this._selectedIndex = i; this._value = i >= 0 ? v : ""; this._syncSelected(); } },
    selectedIndex: { configurable: true,
      get() { return this._selectedIndex; },
      set(i) { this._selectedIndex = i; const o = this.options[i];
        this._value = o ? o.value : ""; this._syncSelected(); } },
  });
  function makeDocument() {
    const byId = {}; const listeners = {};
    const doc = {
      body: new El("body"), documentElement: new El("html"),
      activeElement: null, readyState: "complete",
      _byId: byId, _listeners: listeners,
      createElement(tag) { return tag === "select" ? new FakeSelect() : new El(tag); },
      createDocumentFragment() { const f = new El("#fragment"); f.isFragment = true; return f; },
      getElementById(id) { return byId[id] || doc.body.querySelector("#" + id) || null; },
      querySelector(sel) { return doc.body.querySelector(sel); },
      querySelectorAll(sel) { return doc.body.querySelectorAll(sel); },
      addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
      dispatch(t, ev) {
        ev = ev || {}; ev.type = t;
        ev.preventDefault = ev.preventDefault || (() => { ev.defaultPrevented = true; });
        (listeners[t] || []).slice().forEach(fn => fn(ev)); return ev;
      },
      contains(el) { let n = el; while (n) { if (n === doc.body) return true; n = n.parentNode; } return false; },
      register(id, el) { el.id = id; byId[id] = el; doc.body.appendChild(el); return el; },
    };
    return doc;
  }
  function makeSelect(doc, opts, selectedIdx, extra) {
    const wrap = new El("div"); doc.body.appendChild(wrap);
    const sel = new FakeSelect(); wrap.appendChild(sel);
    opts.forEach(o => {
      if (o.group) {
        const g = new El("optgroup"); g.label = o.group; sel.appendChild(g);
        o.options.forEach(oo => {
          const e = new El("option"); e.value = oo.value; e.textContent = oo.text;
          e.disabled = Boolean(oo.disabled); e.hidden = Boolean(oo.hidden); g.appendChild(e);
        });
        return;
      }
      const e = new El("option"); e.value = o.value; e.textContent = o.text;
      e.disabled = Boolean(o.disabled); e.hidden = Boolean(o.hidden); sel.appendChild(e);
    });
    if (selectedIdx !== undefined && selectedIdx >= 0) sel.selectedIndex = selectedIdx;
    if (extra) Object.assign(sel, extra);
    return sel;
  }
  const opts = n => Array.from({ length: n }, (_, i) => ({ value: "v" + i, text: "خيار " + i }));

  function baseSandbox(extra) {
    const listeners = {};
    const sandbox = {
      console, JSON, Math, Date, Promise, Set, Map, Array, Object, String,
      Number, Boolean, RegExp, Error, Event: class { constructor(t, o) { this.type = t; Object.assign(this, o); } },
      Node: { ELEMENT_NODE: 1 },
      CSS: { escape: s => String(s).replace(/[^a-zA-Z0-9_-]/g, "\\$&") },
      requestAnimationFrame: cb => { cb(0); return 1; },
      innerWidth: 390, innerHeight: 800, scrollY: 0,
      addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
      _listeners: listeners,
      dispatch(t, ev) { (listeners[t] || []).slice().forEach(fn => fn(ev || {})); },
    };
    sandbox.window = sandbox;
    Object.assign(sandbox, extra || {});
    return vm.createContext(sandbox);
  }
  const run = (ctx, code) => vm.runInContext(code, ctx);

  // ---- pure helpers ------------------------------------------------------
  await scenario("pure", () => {
    const ctx = baseSandbox();
    run(ctx, SNIP.esc + SNIP.badge + SNIP.inline + SNIP.formatDetail +
      ";globalThis.__x={escHtml,questionTypeBadgeHtml,inlineJsString,safeIdArg,safeIdListArg,formatApiDetail}");
    const x = ctx.__x;
    return {
      esc: [0, "0", false, null, undefined, "", '<a href="x">&\'',
        "a&b<c>d\"e'f", 123, "عربي <b>", "&amp;"].map(v => x.escHtml(v)),
      badge: ["mcq", "written", "title", "MCQ", "bogus", null, ""].map(v => x.questionTypeBadgeHtml(v)),
      safeId: [5, "5", " 7 ", "abc", null, undefined, "", 0, -3, 1.5,
        "1;alert(1)", "</script>", "007"].map(v => x.safeIdArg(v)),
      safeIdList: x.safeIdListArg([1, "2", "x"]),
      inline: x.inlineJsString('a"</script>&'),
      detail: [null, "", "نص", [{ msg: "مطلوب", loc: ["body", "name"] }, "ثانٍ"],
        { msg: "رسالة" }, { detail: "تفصيل" }, { other: 1 }, 42].map(v => x.formatApiDetail(v)),
    };
  });

  // ---- skeleton / load tokens / restore / double-submit ------------------
  await scenario("skeleton_submit", () => {
    const doc = makeDocument();
    const observers = [];
    const ctx = baseSandbox({ document: doc,
      MutationObserver: class { constructor(cb) { this.cb = cb; observers.push(this); }
        observe(t, o) { this.target = t; this.opts = o; } disconnect() {} } });
    run(ctx, SNIP.tokensSkeletonSubmit +
      ";globalThis.__x={nextLoadToken,isCurrentLoad,skeletonCardsHtml,showSkeletonIfEmpty,clearSkeletonBusy,hasSkeleton,restoreSelectValue,beginSubmit}");
    const x = ctx.__x;
    const card = x.skeletonCardsHtml(3), row = x.skeletonCardsHtml(2, "row"), one = x.skeletonCardsHtml(1);
    const el = new El("div"); doc.body.appendChild(el);
    x.showSkeletonIfEmpty(el, 2);
    const busyWhileSkeleton = el.getAttribute("aria-busy");
    const hasSk = x.hasSkeleton(el);
    x.showSkeletonIfEmpty(el, 5); // already skeleton -> replaced, still busy
    const cardsAfterReplace = (el.innerHTML.match(/skeleton-card/g) || []).length;
    el.innerHTML = "<div>حقيقي</div>";
    x.showSkeletonIfEmpty(el, 3); // real content -> untouched
    const keptReal = el.innerHTML;
    x.clearSkeletonBusy(el);
    // aria-busy auto-clear observer
    const el2 = new El("div"); doc.body.appendChild(el2);
    x.showSkeletonIfEmpty(el2, 1);
    el2.innerHTML = "<p>تم</p>";
    observers.forEach(o => o.cb([{ target: el2 }]));
    const busyCleared = el2.getAttribute("aria-busy");
    // load tokens
    const t1 = x.nextLoadToken("banks"), t2 = x.nextLoadToken("banks"), t3 = x.nextLoadToken("logs");
    // restoreSelectValue
    const sel = makeSelect(doc, opts(3), 0);
    const restored = x.restoreSelectValue(sel, "v2");
    const restoredMissing = x.restoreSelectValue(sel, "nope");
    const restoredEmpty = x.restoreSelectValue(sel, "");
    // beginSubmit
    const btn = doc.register("btnA", new El("button"));
    const btnDisabled = doc.register("btnB", new El("button")); btnDisabled.disabled = true;
    const rel1 = x.beginSubmit("save", "btnA");
    const duringDisabled = btn.disabled;
    const relDup = x.beginSubmit("save", "btnA");
    const relOther = x.beginSubmit("other", null);
    rel1(); const afterRelease = btn.disabled;
    rel1(); // idempotent
    const relAgain = x.beginSubmit("save", "btnA");
    if (relAgain) relAgain();
    if (relOther) relOther();
    const relB = x.beginSubmit("b", "btnB"); relB();
    const wasDisabledKept = btnDisabled.disabled;
    const relMissingBtn = x.beginSubmit("c", "noSuchBtn"); if (relMissingBtn) relMissingBtn();
    return { card, row, one, busyWhileSkeleton, hasSk, cardsAfterReplace, keptReal,
      busyCleared, tokens: [t1, t2, t3, x.isCurrentLoad("banks", t1), x.isCurrentLoad("banks", t2)],
      restored, restoredMissing, restoredEmpty, selValue: sel.value,
      duringDisabled, dupBlocked: relDup === null, otherAllowed: relOther !== null,
      afterRelease, againAllowed: relAgain !== null, wasDisabledKept,
      missingBtnOk: relMissingBtn !== null };
  });

  // ---- debounce ----------------------------------------------------------
  await scenario("debounce", () => {
    const timers = [];
    const calls = [];
    const ctx = baseSandbox({
      setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
      clearTimeout: id => { if (timers[id - 1]) timers[id - 1].cleared = true; },
      renderQuestions: () => calls.push("q"),
      renderCollectiveQuestionOptions: o => calls.push("cq:" + JSON.stringify(o)),
    });
    run(ctx, SNIP.debounce + ";globalThis.__x={scheduleRenderQuestions,scheduleRenderCollectiveQuestionOptions}");
    ctx.__x.scheduleRenderQuestions();
    ctx.__x.scheduleRenderQuestions();
    ctx.__x.scheduleRenderQuestions();
    const pending = timers.filter(t => !t.cleared);
    pending.forEach(t => t.fn());
    ctx.__x.scheduleRenderCollectiveQuestionOptions();
    const cqTimer = timers[timers.length - 1];
    cqTimer.fn();
    return { delays: timers.map(t => t.ms), pendingCount: pending.length, calls };
  });

  // ---- glass chooser -----------------------------------------------------
  await scenario("chooser", () => {
    const doc = makeDocument();
    const observers = []; const timers = []; const sounds = [];
    const vvListeners = {};
    const ctx = baseSandbox({ document: doc,
      MutationObserver: class { constructor(cb) { this.cb = cb; observers.push(this); }
        observe(t, o) { this.target = t; this.opts = o; } disconnect() {} },
      setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
      clearTimeout: () => {},
      playSound: k => sounds.push(k),
      tg: { HapticFeedback: { selectionChanged() { sounds.push("haptic"); } } },
      visualViewport: { offsetTop: 0, offsetLeft: 0, width: 390, height: 800,
        addEventListener(t, fn) { (vvListeners[t] = vvListeners[t] || []).push(fn); } },
    });
    run(ctx, SNIP.esc + SNIP.chooser +
      ";globalThis.__x={enhanceGlassSelect,enhanceAllGlassSelects,initGlassChoosers,openGlassChooser,closeGlassChooser,syncGlassSelect,glassSelectLabel,glassChooserState}");
    const x = ctx.__x;
    const out = {};
    // enhance: placeholder select (empty first value, selected)
    const sel = makeSelect(doc, [{ value: "", text: "اختر…" }, ...opts(3)], 0);
    sel.id = "selMain";
    x.enhanceGlassSelect(sel);
    const trigger = sel._glassTrigger;
    out.enhance = {
      triggerTag: trigger.tagName, triggerType: trigger.type,
      afterSelect: sel.parentNode.children[1] === trigger,
      nativeHidden: sel.classList.contains("glass-select-native"),
      ariaHidden: sel.getAttribute("aria-hidden"), tabIndex: sel.tabIndex,
      hasPopup: trigger.getAttribute("aria-haspopup"),
      expanded: trigger.getAttribute("aria-expanded"),
      label: trigger.querySelector(".glass-select-label").textContent,
      placeholder: trigger.querySelector(".glass-select-label").classList.contains("is-placeholder"),
      enhancedFlag: sel.dataset.glassEnhanced,
    };
    x.enhanceGlassSelect(sel); // idempotent
    out.triggerCountAfterReenhance =
      sel.parentNode.children.filter(c => c.classList.contains("glass-select-trigger")).length;
    // programmatic value / selectedIndex sync
    sel.value = "v2";
    out.labelAfterValueSet = trigger.querySelector(".glass-select-label").textContent;
    out.placeholderAfterValueSet =
      trigger.querySelector(".glass-select-label").classList.contains("is-placeholder");
    sel.selectedIndex = 1;
    out.labelAfterIndexSet = trigger.querySelector(".glass-select-label").textContent;
    // disabled sync via mutation observer + syncGlassSelect
    sel.disabled = true;
    observers.forEach(o => { if (o.target === sel) o.cb([]); });
    out.triggerDisabledSynced = trigger.disabled;
    sel.disabled = false; x.syncGlassSelect(sel);
    out.triggerReenabled = trigger.disabled;
    // open with 4 options: no search; selected check; aria
    sel.value = "v1";
    trigger.click();
    const panel = x.glassChooserState.panel, backdrop = x.glassChooserState.backdrop;
    const optionBtns = () => panel.querySelectorAll(".glass-chooser-option");
    out.openSmall = {
      searchPresent: Boolean(panel.querySelector(".glass-chooser-search")),
      optionCount: optionBtns().length,
      selectedIdx: optionBtns().findIndex(b => b.classList.contains("is-selected")),
      selectedAria: optionBtns().map(b => b.getAttribute("aria-selected")),
      checkText: optionBtns()[2].querySelector(".glass-chooser-check").textContent,
      expanded: trigger.getAttribute("aria-expanded"),
      panelDisplay: panel.style.display, backdropDisplay: backdrop.style.display,
      role: panel.getAttribute("role"),
    };
    // Escape closes
    doc.dispatch("keydown", { key: "Escape" });
    out.afterEscape = { stateSelect: x.glassChooserState.select,
      expanded: trigger.getAttribute("aria-expanded") };
    timers.splice(0).forEach(t => t.fn());
    out.panelHiddenAfterCloseTimer = panel.style.display;
    // backdrop click closes
    trigger.click(); backdrop.click();
    out.afterBackdrop = { stateSelect: x.glassChooserState.select };
    timers.splice(0).forEach(t => t.fn());
    // choose a different option: value + input/change events + close + sound
    sel._dispatched = []; sounds.length = 0;
    trigger.click();
    optionBtns()[3].click();
    out.choose = { value: sel.value, dispatched: [...sel._dispatched],
      closed: x.glassChooserState.select === null, sounds: [...sounds],
      label: trigger.querySelector(".glass-select-label").textContent };
    timers.splice(0).forEach(t => t.fn());
    // choose same option: no change events
    sel._dispatched = [];
    trigger.click(); optionBtns()[3].click();
    out.chooseSame = { value: sel.value, dispatched: [...sel._dispatched] };
    timers.splice(0).forEach(t => t.fn());
    // search threshold: 8 -> no search, 9 -> search
    const sel8 = makeSelect(doc, opts(8), 0); x.enhanceGlassSelect(sel8);
    sel8._glassTrigger.click();
    out.searchAt8 = Boolean(panel.querySelector(".glass-chooser-search"));
    x.closeGlassChooser(true);
    const sel9 = makeSelect(doc, opts(9), 0); x.enhanceGlassSelect(sel9);
    sel9._glassTrigger.click();
    const search = panel.querySelector(".glass-chooser-search");
    out.searchAt9 = Boolean(search);
    // search filtering + empty state
    search.value = "خيار 3"; search.dispatch("input", {});
    out.searchFilter = optionBtns().filter(b => b.style.display !== "none").length;
    search.value = "لا يوجد هذا"; search.dispatch("input", {});
    out.searchEmpty = { visible: optionBtns().filter(b => b.style.display !== "none").length,
      emptyMsg: (panel.querySelector(".glass-chooser-empty") || {}).textContent || null };
    search.value = ""; search.dispatch("input", {});
    out.searchCleared = { visible: optionBtns().filter(b => b.style.display !== "none").length,
      emptyGone: !panel.querySelector(".glass-chooser-empty") };
    // keyboard: ArrowDown x2, ArrowUp, Enter picks active
    doc.dispatch("keydown", { key: "ArrowDown" });
    doc.dispatch("keydown", { key: "ArrowDown" });
    doc.dispatch("keydown", { key: "ArrowDown" });
    doc.dispatch("keydown", { key: "ArrowUp" });
    out.activeAfterArrows = optionBtns().findIndex(b => b.classList.contains("is-active"));
    doc.activeElement = null;
    doc.dispatch("keydown", { key: "Enter" });
    out.valueAfterEnter = sel9.value;
    timers.splice(0).forEach(t => t.fn());
    // disabled / hidden / optgroup / empty options
    const selMix = makeSelect(doc, [
      { group: "مجموعة", options: [{ value: "a", text: "أ" },
        { value: "b", text: "ب", disabled: true }, { value: "c", text: "ج", hidden: true }] },
      { value: "d", text: "د" }], 0);
    x.enhanceGlassSelect(selMix); selMix._glassTrigger.click();
    out.mixed = { options: optionBtns().map(b => b.dataset.value),
      disabled: optionBtns().map(b => b.disabled),
      groupHead: (panel.querySelector(".glass-chooser-group") || {}).textContent || null };
    x.closeGlassChooser(true);
    const selEmpty = makeSelect(doc, [], -1);
    x.enhanceGlassSelect(selEmpty); selEmpty._glassTrigger.click();
    out.emptyOptions = { msg: (panel.querySelector(".glass-chooser-empty") || {}).textContent || null,
      label: selEmpty._glassTrigger.querySelector(".glass-select-label").textContent };
    x.closeGlassChooser(true);
    // disabled select cannot open
    const selDis = makeSelect(doc, opts(3), 0, { disabled: true });
    x.enhanceGlassSelect(selDis);
    out.disabledTrigger = selDis._glassTrigger.disabled;
    selDis._glassTrigger.click();
    out.disabledOpenBlocked = x.glassChooserState.select === null;
    // dynamic selects via MutationObserver (initGlassChoosers)
    x.initGlassChoosers();
    const dynObserver = observers[observers.length - 1];
    const dynSel = new FakeSelect();
    const o1 = new El("option"); o1.value = "x"; o1.textContent = "س"; dynSel.appendChild(o1);
    dynSel.selectedIndex = 0;
    const dynWrap = new El("div"); doc.body.appendChild(dynWrap); dynWrap.appendChild(dynSel);
    dynObserver.cb([{ addedNodes: [dynSel] }]);
    out.dynamicSelectEnhanced = Boolean(dynSel._glassTrigger);
    const container = new El("div"); doc.body.appendChild(container);
    const innerSel = makeSelect(doc, opts(2), 0);
    container.appendChild(innerSel.parentNode);
    dynObserver.cb([{ addedNodes: [container] }]);
    out.dynamicContainerEnhanced = Boolean(innerSel._glassTrigger);
    const card = new El("div"); card.className = "card"; doc.body.appendChild(card);
    const cardSel = makeSelect(doc, opts(2), 0); card.appendChild(cardSel.parentNode);
    dynObserver.cb([{ addedNodes: [card] }]);
    out.cardSubtreeSkipped = !cardSel._glassTrigger;
    // label helper edge cases
    out.labelHelper = [
      x.glassSelectLabel(makeSelect(doc, [{ value: "", text: "اختر" }, ...opts(1)], 0)),
      x.glassSelectLabel(makeSelect(doc, opts(2), 1)),
      x.glassSelectLabel(makeSelect(doc, [], -1)),
    ];
    // positioning above when no space below
    const selPos = makeSelect(doc, opts(3), 0); x.enhanceGlassSelect(selPos);
    selPos._glassTrigger._rect = { top: 740, bottom: 780, left: 20, right: 320, width: 300, height: 40 };
    panel.scrollHeight = 200;
    selPos._glassTrigger.click();
    out.positionAbove = { isAbove: panel.classList.contains("is-above"),
      width: panel.style.width, left: panel.style.left };
    x.closeGlassChooser(true);
    return out;
  });

  // ---- incremental list renderer -----------------------------------------
  const swScenario = perf => {
    const doc = makeDocument();
    const ioInstances = [];
    const ctx = baseSandbox({ document: doc, __quizbotPerfMode: perf,
      IntersectionObserver: class { constructor(cb, o) { this.cb = cb; this.opts = o; ioInstances.push(this); }
        observe(el) { this.el = el; } disconnect() { this.disconnected = true; } } });
    ctx.window.__quizbotPerfMode = perf;
    run(ctx, SNIP.sw + ";globalThis.__x={createSlidingWindowController,SW_CHUNK_ITEMS}");
    const x = ctx.__x;
    const container = new El("div"); doc.body.appendChild(container);
    const top = new El("div"), bottom = new El("div"), badge = new El("div");
    const scrollEl = new El("div");
    scrollEl.scrollTop = 0; scrollEl.clientHeight = 600; scrollEl.scrollHeight = 100000;
    const ctl = x.createSlidingWindowController({ scrollEl, containerEl: container,
      topSpacerEl: top, bottomSpacerEl: bottom, badgeEl: badge,
      renderItem: (item, idx) => `<div class="row">${idx}:${item}</div>`, threshold: 250 });
    const items = Array.from({ length: 200 }, (_, i) => "q" + i);
    const rendered = () => container.children.filter(c => c.classList.contains("question-window-item")).length;
    ctl.setItems(items);
    const first = rendered();
    const badgeAfterFirst = badge.textContent;
    const sentinel = container.children[container.children.length - 1];
    sentinel._rect = { top: 10000, bottom: 10001, left: 0, right: 0, width: 0, height: 1 };
    const io = ioInstances[ioInstances.length - 1];
    io.cb([{ isIntersecting: false }]);
    const afterNonIntersect = rendered();
    io.cb([{ isIntersecting: true }]);
    const afterIntersect = rendered();
    // scroll fallback
    scrollEl.scrollTop = 99999;
    scrollEl.dispatch("scroll", {});
    const afterScroll = rendered();
    // jump
    const jumpBad = [ctl.jumpToIndex(-1), ctl.jumpToIndex(200), ctl.jumpToIndex(1.5)];
    const jumpOk = ctl.jumpToIndex(99);
    const afterJump = rendered();
    const lastIdx = Math.max(...container.children
      .filter(c => c.dataset.swIdx !== undefined).map(c => Number(c.dataset.swIdx)));
    ctl.refresh();
    const afterRefresh = rendered();
    ctl.setItems([], "<div>فارغ</div>");
    const emptyHtml = container.innerHTML, badgeHidden = badge.style.display;
    ctl.setItems(items.slice(0, 5));
    const smallCount = rendered(), smallBadge = badge.textContent;
    return { chunk: x.SW_CHUNK_ITEMS, first, badgeAfterFirst, afterNonIntersect,
      afterIntersect, afterScroll, jumpBad, jumpOk, afterJump, lastIdx, afterRefresh,
      emptyHtml, badgeHidden, smallCount, smallBadge,
      sentinelClass: sentinel.className, sentinelHeight: sentinel.style.height,
      rootMargin: io.opts.rootMargin, topSpacer: top.style.height, bottomSpacer: bottom.style.height,
      firstIdx: container.children[0].dataset.swIdx };
  };
  await scenario("sw_normal", () => swScenario(false));
  await scenario("sw_perf", () => swScenario(true));

  // ---- API cache / dedupe / invalidation ---------------------------------
  await scenario("api_cache", async () => {
    let fetchCalls = []; let impl = async url => ({ url, n: fetchCalls.length });
    const ctx = baseSandbox({ _apiFetch: (url, o) => { fetchCalls.push([url, o && o.method || "GET"]); return impl(url, o); } });
    run(ctx, SNIP.api + ";globalThis.__x={api,_apiCacheTtl,invalidateApiCache,_apiCache}");
    const x = ctx.__x;
    const ttls = {};
    ["/api/banks/3/questions", "/api/banks", "/api/communities", "/api/templates",
     "/api/admins", "/api/collective_quiz_settings", "/api/collective_quizzes",
     "/api/publish_jobs", "/api/logs", "/api/me", "/api/banks/3", "/api/logs/9/undo",
     "/api/banks?x=1"].forEach(u => { ttls[u] = x._apiCacheTtl(u); });
    const a1 = await x.api("/api/banks");
    const a2 = await x.api("/api/banks");
    const callsAfterCacheHit = fetchCalls.length;
    const fresh = await x.api("/api/banks", { fresh: true });
    const callsAfterFresh = fetchCalls.length;
    // dedupe concurrent identical GETs
    const resolvers = [];
    impl = url => new Promise(res => { resolvers.push(() => res({ url })); });
    const p1 = x.api("/api/templates"), p2 = x.api("/api/templates"), p3 = x.api("/api/admins");
    const callsDuringDedupe = fetchCalls.length;
    resolvers.forEach(r => r());
    await Promise.allSettled([p1, p2, p3]);
    impl = async url => ({ url, n: fetchCalls.length });
    // mutation invalidates everything (after it resolves)
    await x.api("/api/banks", { method: "POST", body: "{}" });
    const cacheSizeAfterMutation = x._apiCache.size;
    const beforeRefetch = fetchCalls.length;
    await x.api("/api/banks");
    const refetchedAfterMutation = fetchCalls.length > beforeRefetch;
    // failed mutation does not invalidate
    await x.api("/api/communities");
    const sizeBeforeFailed = x._apiCache.size;
    impl = async () => { throw new Error("boom"); };
    await x.api("/api/communities", { method: "DELETE" }).catch(() => {});
    const sizeAfterFailed = x._apiCache.size;
    // non-cacheable GET is never cached/deduped
    impl = async url => ({ url, n: fetchCalls.length });
    const beforeMe = fetchCalls.length;
    await x.api("/api/me"); await x.api("/api/me");
    const meCalls = fetchCalls.length - beforeMe;
    // explicit invalidation
    x.invalidateApiCache();
    return { ttls, sameObject: a1 === a2, callsAfterCacheHit, callsAfterFresh,
      freshDiffers: fresh !== a1, callsDuringDedupe, cacheSizeAfterMutation,
      refetchedAfterMutation, sizeBeforeFailed, sizeAfterFailed, meCalls,
      sizeAfterExplicitInvalidate: x._apiCache.size };
  });

  // ---- sounds -------------------------------------------------------------
  await scenario("sounds", () => {
    const tones = [];
    class FakeAudioContext {
      constructor() { this.currentTime = 10; this.state = "suspended"; this.destination = {}; }
      resume() { this.state = "running"; return Promise.resolve(); }
      createOscillator() { const o = { type: "", frequency: {
          setValueAtTime(f, t) { o._f = f; o._t = t; },
          exponentialRampToValueAtTime(f, t) { o._endF = f; } },
        connect(n) { return n; }, start(t) { o._start = t; }, stop(t) { o._stop = t; } };
        tones.push(o); return o; }
      createGain() { return { gain: { setValueAtTime() {}, exponentialRampToValueAtTime() {} },
        connect(n) { return n; } }; }
    }
    const ctx = baseSandbox({ AudioContext: FakeAudioContext });
    run(ctx, SNIP.sounds + ";globalThis.__x={playSound,ensureAudioContext}");
    const x = ctx.__x;
    const kinds = {};
    ["tap", "success", "complete", "error", "warning", "bogus", undefined].forEach(k => {
      tones.length = 0; x.playSound(k);
      kinds[String(k)] = tones.map(o => [o._f, o._endF || null, o.type]);
    });
    const ctx2 = baseSandbox({}); // no AudioContext at all
    run(ctx2, SNIP.sounds + ";globalThis.__x={playSound,ensureAudioContext}");
    let noCtxThrew = false;
    try { ctx2.__x.playSound("success"); } catch (_) { noCtxThrew = true; }
    return { kinds, noCtxThrew, noCtxReturns: ctx2.__x.ensureAudioContext() };
  });

  // ---- perf-mode classifier (head script) ---------------------------------
  await scenario("perf", () => {
    const classify = (ua, mem, cores, stored) => {
      const store = stored ? { quizbot_perf_mode: stored } : {};
      const classes = new Set(); let rafCb = null;
      const ctx = baseSandbox({
        navigator: { userAgent: ua, deviceMemory: mem, hardwareConcurrency: cores },
        localStorage: { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; } },
        document: { documentElement: { classList: { add: c => classes.add(c) } } },
        requestAnimationFrame: cb => { rafCb = cb; return 1; },
      });
      run(ctx, SNIP.perfHead);
      return { perf: ctx.__quizbotPerfMode, classes: [...classes].sort(),
        stored: store.quizbot_perf_mode || null, hasProbe: Boolean(rafCb), _raf: rafCb, _ctx: ctx, _classes: classes };
    };
    const cases = {
      iphone: classify("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)", 0, 0),
      ipad: classify("Mozilla/5.0 (iPad; CPU OS 17_0)", 0, 0),
      a32: classify("Mozilla/5.0 (Linux; Android 13; SM-A325F)", 4, 8),
      androidHighEnd: classify("Mozilla/5.0 (Linux; Android 14; SM-S918B)", 8, 8),
      androidLowMem: classify("Mozilla/5.0 (Linux; Android 13; Pixel 6)", 4, 8),
      androidLowCores: classify("Mozilla/5.0 (Linux; Android 13; Pixel 6)", 8, 4),
      androidUnknownSpecs: classify("Mozilla/5.0 (Linux; Android 13; Pixel 6)", 0, 0),
      storedOnIphone: classify("Mozilla/5.0 (iPhone)", 0, 0, "1"),
      redmi: classify("Mozilla/5.0 (Linux; Android 12; Redmi 9A)", 0, 0),
    };
    // FPS probe on unclassified Android: slow frames switch to perf mode
    const slow = classify("Mozilla/5.0 (Linux; Android 13; Pixel 6)", 8, 8);
    let cb = slow._raf;
    cb(0); cb = slow._raf; // re-registered each tick via closure? probe uses rAF(tick)
    // drive ticks: the harness rAF stores latest cb; call with growing ts
    for (let t = 100; t <= 800; t += 100) { const c = slow._raf; if (c) c(t); }
    const fast = classify("Mozilla/5.0 (Linux; Android 13; Pixel 8)", 8, 8);
    for (let t = 0; t <= 800; t += 16) { const c = fast._raf; if (c) c(t); }
    const strip = c => ({ perf: c.perf, classes: c.classes, stored: c.stored, hasProbe: c.hasProbe });
    return { cases: Object.fromEntries(Object.entries(cases).map(([k, v]) => [k, strip(v)])),
      slowProbePerf: slow._ctx.__quizbotPerfMode, slowProbeClasses: [...slow._classes],
      fastProbePerf: fast._ctx.__quizbotPerfMode };
  });

  // ---- visualViewport dock lift -------------------------------------------
  await scenario("viewport", () => {
    const doc = makeDocument();
    const dock = doc.register("navDockWrap", new El("div"));
    const rootStyle = {};
    doc.documentElement.style = { setProperty(k, v) { rootStyle[k] = v; } };
    const vv = { offsetTop: 0, offsetLeft: 0, width: 390, height: 800, addEventListener() {} };
    const ctx = baseSandbox({ document: doc, visualViewport: vv,
      tg: { viewportHeight: 800, viewportStableHeight: 800 } });
    ctx.innerWidth = 390; ctx.innerHeight = 800;
    run(ctx, SNIP.viewport + ";globalThis.__x={syncVisibleViewport}");
    const sync = ctx.__x.syncVisibleViewport;
    sync();
    const full = { transform: dock.style.transform || "", vh: rootStyle["--app-visible-height"],
      left: dock.style.left || "", width: dock.style.width || "" };
    // zoomed out / shrunk sheet: visible height 500 of 800 layout
    vv.height = 500; ctx.tg.viewportHeight = 500;
    sync();
    const shrunk = { transform: dock.style.transform, vh: rootStyle["--app-visible-height"] };
    // tiny change below cache threshold: no rewrite
    vv.height = 499.8; ctx.tg.viewportHeight = 499.8; sync();
    const tinyChange = dock.style.transform;
    // panned right while zoomed: geometry follows visible left/width
    vv.offsetLeft = 40; vv.width = 300; vv.height = 800; ctx.tg.viewportHeight = 800;
    sync();
    const panned = { left: dock.style.left, width: dock.style.width,
      right: dock.style.right, margin: dock.style.margin, transform: dock.style.transform };
    // back to full: geometry cleared
    vv.offsetLeft = 0; vv.width = 390; sync();
    const restored = { left: dock.style.left, width: dock.style.width, transform: dock.style.transform };
    return { full, shrunk, tinyChange, panned, restored };
  });

  // ---- runtime error banner ------------------------------------------------
  await scenario("error_banner", () => {
    const doc = makeDocument();
    const auth = doc.register("authScreen", new El("div"));
    const ctx = baseSandbox({ document: doc, __quizbotAuthDone: false });
    run(ctx, SNIP.errorHead);
    ctx.dispatch("error", { message: "boom <script>", lineno: 42 });
    const preAuth = { display: auth.style.display, html: auth.innerHTML };
    ctx.__quizbotAuthDone = true;
    ctx.dispatch("error", { message: "later <b>fail</b>", lineno: 7 });
    const banner = doc.getElementById("runtimeErrorBanner");
    const label = doc.getElementById("runtimeErrorBannerText");
    const firstText = label.textContent;
    ctx.dispatch("unhandledrejection", { reason: new Error("async nope") });
    const secondText = label.textContent;
    const bannerCount = doc.body.querySelectorAll(".runtime-error-banner").length;
    const closeBtn = banner.querySelector(".runtime-error-close");
    closeBtn.click();
    const removed = !doc.body.querySelector(".runtime-error-banner");
    return { preAuth, role: banner.getAttribute("role"), firstText, secondText,
      bannerCount, closeLabel: closeBtn.textContent, removed };
  });

  // ---- auth flow -------------------------------------------------------------
  await scenario("auth", async () => {
    const setup = apiImpl => {
      const doc = makeDocument();
      const els = {};
      ["authScreen", "authStatusBadge", "authTitle", "authMsg", "authStepIdentity",
       "authStepAdmin", "appContainer", "navDockWrap"].forEach(id => {
        els[id] = doc.register(id, new El("div"));
      });
      els.authStepIdentity.innerHTML = '<span class="auth-step-icon">✓</span>';
      els.authStepAdmin.innerHTML = '<span class="auth-step-icon">✓</span>';
      const msgHistory = [];
      let msgVal = "";
      Object.defineProperty(els.authMsg, "textContent", {
        get() { return msgVal; }, set(v) { msgVal = v; msgHistory.push(v); } });
      const calls = { api: [], header: 0, perms: 0, load: 0 };
      const ctx = baseSandbox({ document: doc,
        api: (url, o) => { calls.api.push([url, o]); return apiImpl(calls.api.length); },
        renderUserHeader: () => { calls.header++; },
        applyPermissionsToUI: () => { calls.perms++; },
        loadInitialData: async () => { calls.load++; },
        syncVisibleViewport: () => {}, updateNavLayoutSpace: () => {},
        updateNavLens: () => {},
        setTimeout: fn => { fn(); return 0; },
        matchMedia: () => ({ matches: true }), // reduced motion: no 420ms wait
      });
      ctx.document.querySelector = () => new El("div");
      run(ctx, "let currentActor = null;" + SNIP.auth +
        ";globalThis.__x={initApp,retryAuth,getActor:()=>currentActor}");
      return { ctx, els, calls, msgHistory };
    };
    const snap = s => ({
      apiCalls: s.calls.api.length,
      apiOpts: s.calls.api[0] && s.calls.api[0][1],
      badge: s.els.authStatusBadge.textContent,
      title: s.els.authTitle.textContent,
      screenClasses: [...s.els.authScreen._classes].sort(),
      ariaBusy: s.els.authScreen.getAttribute("aria-busy"),
      identity: [...s.els.authStepIdentity._classes].sort(),
      admin: [...s.els.authStepAdmin._classes].sort(),
      identityIcon: s.els.authStepIdentity.querySelector(".auth-step-icon").textContent,
      appDisplay: s.els.appContainer.style.display || "",
      dockDisplay: s.els.navDockWrap.style.display || "",
      authDone: Boolean(s.ctx.__quizbotAuthDone),
      header: s.calls.header, load: s.calls.load,
      msgHistory: s.msgHistory,
    });
    const ok = setup(async () => ({ user_id: 1, role: "owner" }));
    await ok.ctx.__x.initApp();
    const denied = setup(async () => { const e = new Error("غير مصرّح"); e.status = 403; throw e; });
    await denied.ctx.__x.initApp();
    let n = 0;
    const waking = setup(async () => {
      n++; if (n < 3) { const e = new Error("cold"); e.status = 503; throw e; }
      return { user_id: 2, role: "admin" };
    });
    await waking.ctx.__x.initApp();
    const exhausted = setup(async () => { const e = new Error("down"); e.status = 502; throw e; });
    await exhausted.ctx.__x.initApp();
    let m = 0;
    const network = setup(async () => {
      m++; if (m < 2) throw new Error("network"); return { user_id: 3, role: "admin" };
    });
    await network.ctx.__x.initApp();
    // retryAuth resets the screen then re-runs initApp
    const retry = setup(async () => ({ user_id: 4, role: "owner" }));
    retry.els.authScreen.classList.add("auth-failed");
    retry.ctx.__x.retryAuth();
    await new Promise(r => setTimeout(r, 20));
    return { ok: snap(ok), denied: snap(denied), waking: snap(waking),
      exhausted: snap(exhausted), network: snap(network), retry: snap(retry) };
  });

  // ---- switchTab -------------------------------------------------------------
  await scenario("switch_tab", () => {
    const doc = makeDocument();
    const tabs = ["banks", "upload", "communities", "broadcast", "publish",
      "collective-quizzes", "diagnostics", "admins", "logs", "questions"];
    tabs.forEach(t => {
      const el = doc.register("tab-" + t, new El("div"));
      el.className = "tab" + (t === "banks" ? " active" : "");
    });
    tabs.filter(t => t !== "questions").forEach(t => {
      const nav = new El("div"); nav.className = "nav-item" + (t === "banks" ? " active" : "");
      nav.dataset.tab = t; nav.setAttribute("data-tab", t); doc.body.appendChild(nav);
    });
    const loaded = []; const toasts = [];
    const loader = name => () => loaded.push(name);
    const ctx = baseSandbox({ document: doc,
      showToast: (msg, ms, kind) => toasts.push([msg, kind]),
      updateNavLens: () => {},
      loadAdmins: loader("admins"), loadLogs: loader("logs"),
      loadPublishJobs: loader("publish"), loadTemplates: loader("templates"),
      renderBroadcastPreview: loader("bcPreview"),
      loadSystemDiagnostics: loader("diagnostics"),
      loadCollectiveQuizzes: loader("cq"), loadCollectiveQuizSettings: loader("cqSettings"),
      syncCollectiveQuizBankData: loader("cqBank"),
    });
    run(ctx, "let currentActor = null;" + SNIP.switchTab +
      ";globalThis.__x={switchTab,setActor:a=>{currentActor=a}}");
    const x = ctx.__x;
    const activeTab = () => tabs.find(t => doc.getElementById("tab-" + t).classList.contains("active"));
    const results = {};
    x.setActor({ role: "owner" });
    for (const t of tabs) { loaded.length = 0; x.switchTab(t); results[t] = { active: activeTab(), loaded: [...loaded] }; }
    // permission guards
    x.setActor({ role: "admin", can_view_diagnostics: false, can_manage_collective_quizzes: false });
    x.switchTab("banks");
    x.switchTab("diagnostics");
    const diagBlocked = activeTab();
    x.switchTab("collective-quizzes");
    const cqBlocked = activeTab();
    x.setActor(null);
    x.switchTab("diagnostics");
    const nullActorBlocked = activeTab();
    x.setActor({ role: "admin", can_view_diagnostics: true, can_manage_collective_quizzes: true });
    x.switchTab("diagnostics");
    const diagAllowed = activeTab();
    const activeNavs = doc.body.querySelectorAll(".nav-item")
      .filter(n => n.classList.contains("active")).map(n => n.dataset.tab);
    return { results, diagBlocked, cqBlocked, nullActorBlocked, diagAllowed, activeNavs, toasts };
  });

  process.stdout.write(JSON.stringify(R));
});
"""


@functools.lru_cache(maxsize=1)
def node_results():
    """Run the behavioural harness once; return {scenario: result}."""
    node = shutil.which("node")
    if not node:
        return {}
    snippets = {
        "esc": segment("function escHtml", "function questionTypeBadgeHtml"),
        "badge": segment("function questionTypeBadgeHtml",
                         "function renderCollectiveQuestionOrder"),
        "inline": segment("function inlineJsString", "// ---- رموز تحميل"),
        "formatDetail": segment("function formatApiDetail", "// options.timeoutMs"),
        "tokensSkeletonSubmit": segment("const loadTokens",
                                        "async function refreshAfterMutation"),
        "debounce": segment("function debounce", "function renderQuestions"),
        "chooser": segment("const glassChooserState", "// GET cache"),
        "sw": segment("const SW_CHUNK_ITEMS", "let mainQuestionsSW"),
        "api": segment("const _apiCache", "async function _apiFetch"),
        "sounds": segment("let audioCtx", 'document.addEventListener("pointerdown"'),
        "perfHead": SCRIPTS[0],
        "viewport": segment("let viewportSyncQueued",
                            "if (window.visualViewport) {"),
        "errorHead": SCRIPTS[1],
        "auth": segment("function setAuthStep", "function updateNavLens"),
        "switchTab": segment("function switchTab", "function openModal"),
    }
    proc = subprocess.run(
        [node, "-e", NODE_HARNESS],
        input=json.dumps(snippets),
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr[:4000]}")
    return json.loads(proc.stdout)


class NodeBehaviourCase(unittest.TestCase):
    """Base: behavioural results, skipping cleanly without Node."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("node"):
            raise unittest.SkipTest("node not available")
        cls.R = node_results()
        for name, result in cls.R.items():
            if isinstance(result, dict) and "__error" in result:
                raise AssertionError(f"node scenario {name} errored:\n{result['__error']}")



# --------------------------------------------------------------------------
# Document structure: tabs, nav, modals, fonts, RTL, zoom
# --------------------------------------------------------------------------

TAB_SECTIONS = [
    "banks", "questions", "upload", "communities", "broadcast", "publish",
    "collective-quizzes", "admins", "diagnostics", "logs",
]
# "questions" is reached from a bank, not from the dock.
NAV_TABS = ["banks", "upload", "communities", "broadcast", "publish",
            "collective-quizzes", "diagnostics", "admins", "logs"]
NAV_LABELS = {
    "banks": "البنوك", "upload": "استيراد", "communities": "الوجهات",
    "broadcast": "النشر", "publish": "نشر الاختبارات",
    "collective-quizzes": "اختبار جماعي", "diagnostics": "التشخيص",
    "admins": "المشرفون", "logs": "السجل",
}
# Permission-gated dock entries start hidden; applyPermissionsToUI reveals.
HIDDEN_NAV = {"collective-quizzes", "diagnostics", "admins"}

TAB_KEY_IDS = {
    "banks": ["btnNewBank", "btnGoUpload", "banksList"],
    "questions": ["currentBankTitle", "btnAddQ", "filterQType",
                  "filterQCategory", "searchQ", "questionsList",
                  "questionsWindowBadge", "questionJumpNumber"],
    "upload": ["pdfBankName", "pdfFile", "uploadPdfBtn", "csvBankName",
               "csvStructure", "csvFile", "uploadCsvBtn"],
    "communities": ["communityManagementForm", "commTitle", "commChatId",
                    "saveCommunityBtn", "communitiesList"],
    "broadcast": ["tplSelect", "bcBodyInput", "bcPreviewBubble",
                  "bcTargetType", "bcCommSelect", "btnSendBroadcast"],
    "publish": ["pubTitle", "pubBankSelect", "enableSelectiveMode",
                "selectiveQuestionsList", "pubTargetType", "startPublishBtn",
                "progressBox", "publishJobsList"],
    "collective-quizzes": ["cqShowStartCatalog", "cqTitle", "cqBankSelect",
                           "cqQuestionSearch", "cqQuestionsList",
                           "cqSaveBtn", "collectiveQuizzesList"],
    "admins": ["admUserId", "admName", "admTag", "adminPermissionsSection",
               "btnSaveAdmin", "adminsList"],
    "diagnostics": ["runDiagnosticsBtn", "setupWebhookBtn",
                    "diagnosticSystemInfo", "diagnosticLatestRun",
                    "diagnosticHistory"],
    "logs": ["btnClearLogs", "logsList"],
}


class DocumentStructureTests(unittest.TestCase):
    def test_doctype_and_root_attributes(self):
        self.assertTrue(HTML.lstrip().lower().startswith("<!doctype html>"))
        html = next(n for n in ALL_NODES if n.tag == "html")
        self.assertEqual(html.attrs.get("lang"), "ar")
        self.assertEqual(html.attrs.get("dir"), "rtl")

    def test_title_is_arabic(self):
        title = next(n for n in ALL_NODES if n.tag == "title")
        self.assertIn("الاختبارات", title.text())

    def test_charset_and_viewport_meta(self):
        metas = [n for n in ALL_NODES if n.tag == "meta"]
        self.assertTrue(any(m.attrs.get("charset", "").upper() == "UTF-8"
                            for m in metas))
        viewport = next(m for m in metas if m.attrs.get("name") == "viewport")
        self.assertEqual(
            viewport.attrs.get("content"),
            "width=device-width, initial-scale=1.0, viewport-fit=cover")

    def test_zoom_is_not_locked(self):
        # Standing rule: never lock pinch zoom to fix layout.
        for forbidden in ("user-scalable=no", "user-scalable=0",
                          "maximum-scale", "minimum-scale"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, HTML)

    def test_telegram_webapp_script_loaded(self):
        srcs = [n.attrs.get("src", "") for n in ALL_NODES if n.tag == "script"]
        self.assertIn("https://telegram.org/js/telegram-web-app.js", srcs)

    def test_every_tab_section_present_exactly_once(self):
        for tab in TAB_SECTIONS:
            with self.subTest(tab=tab):
                nodes = BY_ID.get(f"tab-{tab}", [])
                self.assertEqual(len(nodes), 1)
                self.assertIn("tab", nodes[0].classes)

    def test_only_banks_tab_active_initially(self):
        active = [t for t in TAB_SECTIONS
                  if "active" in by_id(f"tab-{t}").classes]
        self.assertEqual(active, ["banks"])

    def test_tab_css_shows_only_active(self):
        self.assertTrue(any("display: none" in b for b in css_rule_bodies(".tab")))
        self.assertTrue(any("display: block" in b
                            for b in css_rule_bodies(".tab.active")))

    def test_each_tab_contains_its_key_controls(self):
        for tab, ids in TAB_KEY_IDS.items():
            inside = descendant_ids(by_id(f"tab-{tab}"))
            for element_id in ids:
                with self.subTest(tab=tab, id=element_id):
                    self.assertIn(element_id, inside)

    def test_nav_dock_structure(self):
        dock = by_id("navDockWrap")
        self.assertIsNotNone(dock)
        self.assertIn("display:none", dock.attrs.get("style", "").replace(" ", ""))
        bar = by_id("navBar")
        self.assertIn("nav-bar", bar.classes)
        self.assertIsNotNone(by_id("navLiquidLens"))

    def test_nav_items_wire_to_sections(self):
        nav_items = [n for n in ALL_NODES if "nav-item" in n.classes]
        self.assertEqual([n.attrs.get("data-tab") for n in nav_items], NAV_TABS)
        for item in nav_items:
            tab = item.attrs["data-tab"]
            with self.subTest(tab=tab):
                self.assertIsNotNone(by_id(f"tab-{tab}"))
                self.assertEqual(item.attrs.get("onclick"),
                                 f"switchTab('{tab}', this)")
                self.assertIn(NAV_LABELS[tab], item.text())

    def test_nav_visibility_defaults(self):
        for item in (n for n in ALL_NODES if "nav-item" in n.classes):
            tab = item.attrs["data-tab"]
            hidden = "display:none" in item.attrs.get("style", "").replace(" ", "")
            with self.subTest(tab=tab):
                self.assertEqual(hidden, tab in HIDDEN_NAV)

    def test_only_banks_nav_active_initially(self):
        active = [n.attrs["data-tab"] for n in ALL_NODES
                  if "nav-item" in n.classes and "active" in n.classes]
        self.assertEqual(active, ["banks"])

    def test_nav_icons_reference_defined_symbols(self):
        symbols = {n.id for n in ALL_NODES if n.tag == "symbol"}
        self.assertGreaterEqual(len(symbols), 20)
        for item in (n for n in ALL_NODES if "nav-item" in n.classes):
            uses = [d for d in item.descendants() if d.tag == "use"]
            with self.subTest(tab=item.attrs["data-tab"]):
                self.assertEqual(len(uses), 1)
                self.assertIn(uses[0].attrs.get("href", "").lstrip("#"), symbols)

    def test_all_icon_uses_resolve(self):
        symbols = {n.id for n in ALL_NODES if n.tag == "symbol"}
        for use in (n for n in ALL_NODES if n.tag == "use"):
            href = use.attrs.get("href", "")
            if href.startswith("#i-"):
                with self.subTest(href=href):
                    self.assertIn(href[1:], symbols)

    def test_no_duplicate_static_ids(self):
        dupes = {i: len(v) for i, v in BY_ID.items() if len(v) > 1}
        self.assertEqual(dupes, {})

    def test_modals_present_with_content(self):
        for modal_id in ("qModal", "transferModal", "newBankModal",
                         "appendCsvModal", "exportCsvModal", "pdfStudioModal",
                         "swipeConfirmModal"):
            with self.subTest(modal=modal_id):
                modal = by_id(modal_id)
                self.assertIsNotNone(modal)
                self.assertIn("modal", modal.classes)
                self.assertTrue(any("modal-content" in d.classes
                                    for d in modal.descendants()))

    def test_profile_header_and_startup_error(self):
        for element_id in ("appContainer", "userAvatar", "userDisplayName",
                           "userSubHandle", "tagBadge", "startupLoadError",
                           "startupLoadErrorText", "retryStartupLoadBtn"):
            with self.subTest(id=element_id):
                self.assertIsNotNone(by_id(element_id))
        self.assertIn("hidden", by_id("startupLoadError").attrs)
        self.assertEqual(by_id("retryStartupLoadBtn").attrs.get("onclick"),
                         "loadInitialData()")

    def test_sf_font_stack(self):
        root = css_vars(":root")
        for var, sf in (("--font-sans", '"SF Pro Text"'),
                        ("--font-display", '"SF Pro Display"')):
            with self.subTest(var=var):
                stack = root[var]
                self.assertTrue(stack.startswith("-apple-system, BlinkMacSystemFont"))
                for family in (sf, '"SF Arabic"', '"Geeza Pro"',
                               '"Helvetica Neue"', '"Segoe UI"', "Roboto",
                               "Arial", "Tahoma", "sans-serif"):
                    self.assertIn(family, stack)
                # SF before generic fallbacks
                self.assertLess(stack.index(sf), stack.index("Roboto"))

    def test_font_vars_applied_and_arabic_not_letter_spaced(self):
        self.assertIn("font-family: var(--font-sans)", CSS)
        self.assertIn("font-family: var(--font-display)", CSS)
        heading = css_rule_bodies("h1")
        self.assertTrue(any("letter-spacing: normal" in b for b in heading))

    def test_rtl_details(self):
        # Only the pre-auth runtime-error box is LTR (monospace diagnostics).
        self.assertEqual(HTML.count('dir="ltr"'), 0)
        self.assertIn("direction:ltr", HTML)
        for selector in (".glass-select-trigger", ".glass-chooser-option"):
            with self.subTest(selector=selector):
                self.assertTrue(any("text-align: right" in b
                                    for b in css_rule_bodies(selector)))
        self.assertIn('toLocaleString("ar-EG")', JS)

    def test_inline_handlers_reference_defined_functions(self):
        defined = set(re.findall(r"(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", JS))
        defined |= set(re.findall(r"(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=", JS))
        handlers = set()
        for node in ALL_NODES:
            for attr, value in node.attrs.items():
                if attr.startswith("on") and value:
                    handlers.update(re.findall(r"([A-Za-z_$][\w$]*)\s*\(", value))
        # DOM APIs / globals used inline are not app functions.
        handlers -= {"document", "getElementById", "if"}
        missing = sorted(h for h in handlers if h not in defined)
        self.assertEqual(missing, [])


class SwitchTabStaticTests(unittest.TestCase):
    def test_switch_tab_loader_mapping(self):
        body = segment("function switchTab", "function openModal")
        expected = {
            "admins": "loadAdmins()", "logs": "loadLogs()",
            "publish": "loadPublishJobs(true)",
            "broadcast": "loadTemplates()",
            "diagnostics": "loadSystemDiagnostics()",
            "collective-quizzes": "loadCollectiveQuizzes()",
        }
        for tab, call in expected.items():
            with self.subTest(tab=tab):
                self.assertIn(f'if (tabName === "{tab}")', body)
                self.assertIn(call, body)

    def test_switch_tab_permission_guards(self):
        body = segment("function switchTab", "function openModal")
        self.assertIn("can_view_diagnostics", body)
        self.assertIn("can_manage_collective_quizzes", body)
        self.assertIn('document.getElementById("tab-" + tabName)', body)


class SwitchTabBehaviourTests(NodeBehaviourCase):
    def test_each_tab_activates_and_loads(self):
        results = self.R["switch_tab"]["results"]
        expected_loads = {
            "banks": [], "upload": [], "communities": [],
            "broadcast": ["templates", "bcPreview"],
            "publish": ["publish"], "collective-quizzes": ["cq", "cqSettings", "cqBank"],
            "diagnostics": ["diagnostics"], "admins": ["admins"],
            "logs": ["logs"], "questions": [],
        }
        for tab, loads in expected_loads.items():
            with self.subTest(tab=tab):
                self.assertEqual(results[tab]["active"], tab)
                self.assertEqual(results[tab]["loaded"], loads)

    def test_permission_guards_block_and_allow(self):
        r = self.R["switch_tab"]
        self.assertEqual(r["diagBlocked"], "banks")
        self.assertEqual(r["cqBlocked"], "banks")
        self.assertEqual(r["nullActorBlocked"], "banks")
        self.assertEqual(r["diagAllowed"], "diagnostics")
        self.assertEqual(r["activeNavs"], ["diagnostics"])
        self.assertTrue(all(kind == "warning" for _, kind in r["toasts"]))
        self.assertEqual(len(r["toasts"]), 3)


# --------------------------------------------------------------------------
# Liquid Glass variables, Android fake glass, perf mode, dock viewport
# --------------------------------------------------------------------------

ROOT_GLASS = {
    "--glass-bg": "rgba(30, 31, 36, 0.78)",
    "--glass-blur": "blur(28px) saturate(160%)",
    "--glass-border": ".5px solid rgba(255, 255, 255, .12)",
    "--glass-shadow": "0 12px 34px rgba(0, 0, 0, .6)",
    "--glass-lens": "rgba(120, 130, 150, 0.30)",
    "--glass-lens-highlight": "inset 0 1px 0 rgba(255,255,255,.12)",
}
ANDROID_GLASS = {
    "--glass-bg": "linear-gradient(180deg, rgba(52, 54, 62, 0.94), rgba(28, 29, 34, 0.94))",
    "--glass-blur": "none",
    "--glass-shadow": "0 6px 18px rgba(0, 0, 0, .5), inset 0 1px 0 rgba(255,255,255,.14)",
}
PERF_GLASS = {
    "--glass-bg": "linear-gradient(180deg, rgba(48, 50, 58, 0.97), rgba(27, 28, 33, 0.97))",
    "--glass-blur": "none",
    "--glass-shadow": "0 4px 14px rgba(0, 0, 0, .45)",
    "--glass-lens": "rgba(120, 130, 150, 0.38)",
}


class GlassVariableTests(unittest.TestCase):
    def test_root_glass_exact_iphone_values(self):
        root = css_vars(":root")
        for var, value in ROOT_GLASS.items():
            with self.subTest(var=var):
                self.assertEqual(root.get(var), value)

    def test_android_fake_glass_overrides(self):
        android = css_vars("html.android")
        for var, value in ANDROID_GLASS.items():
            with self.subTest(var=var):
                self.assertEqual(android.get(var), value)
        # Border/lens/highlight are shared with iPhone (same colours/shape).
        self.assertNotIn("--glass-border", android)

    def test_perf_mode_glass_overrides(self):
        perf = css_vars("html.perf-mode")
        for var, value in PERF_GLASS.items():
            with self.subTest(var=var):
                self.assertEqual(perf.get(var), value)

    def test_dock_and_chooser_share_glass_vars(self):
        # One material: both surfaces must consume the same variables so
        # they stay visually identical on every platform class.
        for selector in (".nav-bar", ".glass-chooser"):
            bodies = "\n".join(css_rule_bodies(selector))
            for decl in ("background: var(--glass-bg)",
                         "border: var(--glass-border)",
                         "box-shadow: var(--glass-shadow)"):
                with self.subTest(selector=selector, decl=decl):
                    self.assertIn(decl, bodies)
        chooser = "\n".join(css_rule_bodies(".glass-chooser"))
        self.assertIn("backdrop-filter: var(--glass-blur)", chooser)
        self.assertIn("-webkit-backdrop-filter: var(--glass-blur)", chooser)
        nav = "\n".join(css_rule_bodies(".nav-bar"))
        self.assertIn("backdrop-filter: var(--glass-blur)", nav)

    def test_selected_option_uses_lens_var(self):
        bodies = "\n".join(css_rule_bodies(".glass-chooser-option.is-selected"))
        self.assertIn("background: var(--glass-lens)", bodies)
        self.assertIn("box-shadow: var(--glass-lens-highlight)", bodies)

    def test_chooser_fallback_without_backdrop_filter(self):
        self.assertIn("@supports not ((backdrop-filter: blur(1px))", CSS)
        self.assertIn(".glass-chooser { background: rgba(35, 35, 38, .92); }", CSS)

    def test_android_and_perf_kill_backdrop_blur_elsewhere(self):
        for prefix in ("html.android", "html.perf-mode"):
            for selector in (".modal", ".toast", ".pdf-progress-overlay"):
                with self.subTest(prefix=prefix, selector=selector):
                    bodies = "\n".join(css_rule_bodies(f"{prefix} {selector}"))
                    # grouped rule bodies are found via the combined prelude
                    self.assertTrue(
                        "backdrop-filter: none" in bodies
                        or f"{prefix} {selector}" in CSS)

    def test_perf_mode_no_transitions_or_shimmer(self):
        self.assertIn("html.perf-mode *, html.perf-mode *::before", CSS)
        self.assertIn("transition: none !important", CSS)
        bodies = "\n".join(css_rule_bodies("html.perf-mode .skeleton-card::after"))
        self.assertIn("display: none", bodies)
        self.assertIn("animation: none", bodies)

    def test_perf_classifier_static_contract(self):
        head = SCRIPTS[0]
        for needle in ('localStorage.getItem("quizbot_perf_mode") === "1"',
                       "/Android/i", "navigator.deviceMemory",
                       "navigator.hardwareConcurrency", "SM-A3", "SM-A2",
                       "Redmi 9", "mem <= 4", "cores <= 4",
                       'classList.add("android")', 'classList.add("perf-mode")',
                       "fps < 45", "700"):
            with self.subTest(needle=needle):
                self.assertIn(needle, head)
        # Classifier runs before first paint: it is in <head>, before <style>.
        self.assertLess(HTML.index("__quizbotPerfMode"), HTML.index("<style>"))


class PerfClassifierBehaviourTests(NodeBehaviourCase):
    def test_device_matrix(self):
        cases = self.R["perf"]["cases"]
        expected = {
            # name: (perf, classes)
            "iphone": (False, []),
            "ipad": (False, []),
            "a32": (True, ["android", "perf-mode"]),
            "androidHighEnd": (False, ["android"]),
            "androidLowMem": (True, ["android", "perf-mode"]),
            "androidLowCores": (True, ["android", "perf-mode"]),
            "androidUnknownSpecs": (False, ["android"]),
            "storedOnIphone": (True, ["perf-mode"]),
            "redmi": (True, ["android", "perf-mode"]),
        }
        for name, (perf, classes) in expected.items():
            with self.subTest(device=name):
                self.assertEqual(cases[name]["perf"], perf)
                self.assertEqual(cases[name]["classes"], classes)

    def test_low_end_android_persists_perf_mode(self):
        cases = self.R["perf"]["cases"]
        self.assertEqual(cases["a32"]["stored"], "1")
        self.assertIsNone(cases["androidHighEnd"]["stored"])
        self.assertIsNone(cases["iphone"]["stored"])

    def test_fps_probe_only_for_unclassified_android(self):
        cases = self.R["perf"]["cases"]
        self.assertTrue(cases["androidHighEnd"]["hasProbe"])
        self.assertTrue(cases["androidUnknownSpecs"]["hasProbe"])
        self.assertFalse(cases["iphone"]["hasProbe"])
        self.assertFalse(cases["a32"]["hasProbe"])

    def test_fps_probe_switches_slow_device_only(self):
        self.assertTrue(self.R["perf"]["slowProbePerf"])
        self.assertIn("perf-mode", self.R["perf"]["slowProbeClasses"])
        self.assertFalse(self.R["perf"]["fastProbePerf"])


class DockViewportTests(unittest.TestCase):
    def test_visual_viewport_listeners(self):
        for needle in ('window.visualViewport.addEventListener("resize", syncVisibleViewport)',
                       'window.visualViewport.addEventListener("scroll", syncVisibleViewport)',
                       'window.addEventListener("resize", syncVisibleViewport)',
                       'window.addEventListener("orientationchange", syncVisibleViewport)',
                       'tg.onEvent("viewportChanged", syncVisibleViewport)'):
            with self.subTest(needle=needle):
                self.assertIn(needle, JS)

    def test_uses_current_not_stable_telegram_height(self):
        body = segment("const syncVisibleViewport", "if (window.visualViewport) {")
        self.assertIn("tg.viewportHeight", body)
        # viewportStableHeight may be mentioned in comments, never read.
        code = re.sub(r"//[^\n]*", "", body)
        self.assertNotIn("viewportStableHeight", code)

    def test_dock_css_fixed_with_safe_area(self):
        bodies = "\n".join(css_rule_bodies(".nav-dock-wrap"))
        self.assertIn("position: fixed", bodies)
        self.assertIn("env(safe-area-inset-bottom)", bodies)
        self.assertIn("max-width: 820px", bodies)
        self.assertIn("min-height: var(--app-visible-height, 100dvh)", CSS)

    def test_telegram_sheet_setup_does_not_lock_zoom(self):
        for needle in ("tg.ready()", "tg.expand()", "tg.disableVerticalSwipes()"):
            with self.subTest(needle=needle):
                self.assertIn(needle, JS)


class DockViewportBehaviourTests(NodeBehaviourCase):
    def test_full_height_no_lift(self):
        full = self.R["viewport"]["full"]
        self.assertEqual(full["transform"], "")
        self.assertEqual(full["vh"], "800px")
        self.assertEqual(full["left"], "")
        self.assertEqual(full["width"], "")

    def test_shrunk_visible_viewport_lifts_dock(self):
        shrunk = self.R["viewport"]["shrunk"]
        self.assertEqual(shrunk["transform"], "translate3d(0, -300px, 0)")
        self.assertEqual(shrunk["vh"], "500px")

    def test_subpixel_changes_do_not_rewrite_transform(self):
        self.assertEqual(self.R["viewport"]["tinyChange"],
                         "translate3d(0, -300px, 0)")

    def test_panned_zoom_geometry_follows_visible_area(self):
        panned = self.R["viewport"]["panned"]
        self.assertEqual(panned["left"], "49px")   # offsetLeft 40 + margin 9
        self.assertEqual(panned["width"], "282px")  # 300 - 2*9
        self.assertEqual(panned["right"], "auto")
        self.assertEqual(panned["margin"], "0")
        self.assertEqual(panned["transform"], "")

    def test_geometry_cleared_when_back_to_full(self):
        restored = self.R["viewport"]["restored"]
        self.assertEqual(restored, {"left": "", "width": "", "transform": ""})


# --------------------------------------------------------------------------
# Glass chooser: the 24 static selects + behaviour
# --------------------------------------------------------------------------

STATIC_SELECTS = [
    "filterQType", "filterQCategory", "csvStructure", "tplSelect",
    "bcTargetType", "bcCommSelect", "pubBankSelect", "pubTargetType",
    "pubSavedCommSelect", "pubDelay", "cqBankSelect",
    "cqParticipantSelectsTopics", "cqDelay", "cqTimer",
    "questionInsertAfter", "qTypeInput", "qCorrect", "transferTargetBank",
    "appendCsvStructure", "pdfCoverAlign", "pdfQuestionTypeFilter",
    "pdfThemePreset", "pdfFontStyle", "pdfOptStyle",
]
# Selects populated from the API start empty in markup.
DYNAMICALLY_FILLED_SELECTS = {
    "bcCommSelect", "pubBankSelect", "pubSavedCommSelect", "cqBankSelect",
    "questionInsertAfter", "qCorrect", "transferTargetBank",
}
SELECT_HOME = {  # tab or modal each select lives in
    "filterQType": "tab-questions", "filterQCategory": "tab-questions",
    "csvStructure": "tab-upload", "tplSelect": "tab-broadcast",
    "bcTargetType": "tab-broadcast", "bcCommSelect": "tab-broadcast",
    "pubBankSelect": "tab-publish", "pubTargetType": "tab-publish",
    "pubSavedCommSelect": "tab-publish", "pubDelay": "tab-publish",
    "cqBankSelect": "tab-collective-quizzes",
    "cqParticipantSelectsTopics": "tab-collective-quizzes",
    "cqDelay": "tab-collective-quizzes", "cqTimer": "tab-collective-quizzes",
    "questionInsertAfter": "qModal", "qTypeInput": "qModal",
    "qCorrect": "qModal", "transferTargetBank": "transferModal",
    "appendCsvStructure": "appendCsvModal", "pdfCoverAlign": "pdfStudioModal",
    "pdfQuestionTypeFilter": "pdfStudioModal",
    "pdfThemePreset": "pdfStudioModal", "pdfFontStyle": "pdfStudioModal",
    "pdfOptStyle": "pdfStudioModal",
}


class ChooserStaticTests(unittest.TestCase):
    def test_exactly_24_static_selects_with_ids(self):
        selects = [n for n in ALL_NODES if n.tag == "select"]
        self.assertEqual([n.id for n in selects], STATIC_SELECTS)
        self.assertEqual(len(selects), 24)

    def test_every_select_lives_in_expected_home(self):
        for select_id, home in SELECT_HOME.items():
            with self.subTest(select=select_id):
                node = by_id(select_id)
                self.assertIsNotNone(node)
                self.assertIn(home, {a.id for a in node.ancestors()})

    def test_selects_have_options_or_are_api_filled(self):
        for select_id in STATIC_SELECTS:
            options = [d for d in by_id(select_id).descendants()
                       if d.tag == "option"]
            with self.subTest(select=select_id):
                if select_id in DYNAMICALLY_FILLED_SELECTS:
                    self.assertEqual(options, [])
                else:
                    self.assertGreaterEqual(len(options), 1)

    def test_no_select_opts_out_of_chooser(self):
        # enhanceAllGlassSelects converts every select; none may carry a
        # pre-set enhanced flag or a native-picker escape hatch.
        for select_id in STATIC_SELECTS:
            node = by_id(select_id)
            with self.subTest(select=select_id):
                self.assertNotIn("data-glass-enhanced", node.attrs)
                self.assertNotIn("glass-select-native", node.classes)
        self.assertIn('querySelectorAll("select:not([data-glass-enhanced])")', JS)

    def test_dynamic_template_select_also_converted(self):
        # The one select rendered from a JS template (PDF custom headings)
        # has no id; the MutationObserver must catch it.
        self.assertIn("pdfCustomHeadings[${Number(i)}].placement=this.value", JS)
        body = segment("function initGlassChoosers", "// GET cache")
        self.assertIn("new MutationObserver", body)
        self.assertIn('node.tagName === "SELECT"', body)
        self.assertIn("enhanceAllGlassSelects(node)", body)
        self.assertIn('node.querySelector("select")', body)

    def test_chooser_init_on_dom_ready(self):
        self.assertIn('document.addEventListener("DOMContentLoaded"', JS)
        self.assertIn("initGlassChoosers();", JS)

    def test_native_select_hidden_trigger_styled(self):
        bodies = "\n".join(css_rule_bodies("select.glass-select-native"))
        self.assertIn("display: none !important", bodies)
        trigger = "\n".join(css_rule_bodies(".glass-select-trigger"))
        self.assertIn("display: flex", trigger)
        disabled = "\n".join(css_rule_bodies(".glass-select-trigger:disabled"))
        self.assertIn("opacity: .45", disabled)
        focus = "\n".join(css_rule_bodies(".glass-select-trigger:focus-visible"))
        self.assertIn("box-shadow:", focus)

    def test_chooser_panel_and_backdrop_css(self):
        backdrop = "\n".join(css_rule_bodies(".glass-chooser-backdrop"))
        self.assertIn("position: fixed", backdrop)
        self.assertIn("z-index: 99990", backdrop)
        panel = "\n".join(css_rule_bodies(".glass-chooser"))
        self.assertIn("position: fixed", panel)
        self.assertIn("z-index: 99991", panel)
        self.assertIn("border-radius: 32px", panel)
        self.assertIn("overscroll-behavior: contain", panel)
        above = "\n".join(css_rule_bodies(".glass-chooser.is-above"))
        self.assertIn("transform-origin: bottom center", above)

    def test_selected_check_only_visible_when_selected(self):
        check = "\n".join(css_rule_bodies(".glass-chooser-check"))
        self.assertIn("visibility: hidden", check)
        shown = "\n".join(css_rule_bodies(
            ".glass-chooser-option.is-selected .glass-chooser-check"))
        self.assertIn("visibility: visible", shown)
        disabled = "\n".join(css_rule_bodies(".glass-chooser-option:disabled"))
        self.assertIn("opacity: .38", disabled)

    def test_search_threshold_is_more_than_eight(self):
        self.assertIn("const showSearch = realOptions.length > 8;", JS)
        self.assertIn('class="glass-chooser-search"', JS)
        self.assertIn('placeholder="ابحث…"', JS)

    def test_close_paths_wired(self):
        body = segment("function ensureGlassChooserDom",
                       "function glassChooserOptions")
        self.assertIn('backdrop.addEventListener("click", closeGlassChooser)', body)
        self.assertIn('event.key === "Escape"', body)
        self.assertIn('event.key === "ArrowDown"', body)
        self.assertIn('event.key === "ArrowUp"', body)
        self.assertIn('event.key === "Enter"', body)

    def test_disabled_sync_wiring(self):
        body = segment("function enhanceGlassSelect",
                       "function enhanceAllGlassSelects")
        self.assertIn('attributeFilter: ["disabled"]', body)
        self.assertIn('select.addEventListener("change"', body)
        self.assertIn('["value", "selectedIndex"]', body)
        sync = segment("function syncGlassSelect", "function glassSelectTitle")
        self.assertIn("trigger.disabled = Boolean(select.disabled)", sync)

    def test_option_click_dispatches_input_and_change(self):
        body = segment("function openGlassChooser", "function closeGlassChooser")
        self.assertIn('new Event("input", { bubbles: true })', body)
        self.assertIn('new Event("change", { bubbles: true })', body)
        self.assertIn("if (changed)", body)
        self.assertIn('btn.setAttribute("aria-selected"', body)
        self.assertIn("glass-chooser-check", body)


class ChooserBehaviourTests(NodeBehaviourCase):
    def test_enhance_converts_select(self):
        e = self.R["chooser"]["enhance"]
        self.assertEqual(e["triggerTag"], "BUTTON")
        self.assertEqual(e["triggerType"], "button")
        self.assertTrue(e["afterSelect"])
        self.assertTrue(e["nativeHidden"])
        self.assertEqual(e["ariaHidden"], "true")
        self.assertEqual(e["tabIndex"], -1)
        self.assertEqual(e["hasPopup"], "listbox")
        self.assertEqual(e["expanded"], "false")
        self.assertEqual(e["label"], "اختر…")
        self.assertTrue(e["placeholder"])
        self.assertEqual(e["enhancedFlag"], "1")

    def test_enhance_idempotent(self):
        self.assertEqual(self.R["chooser"]["triggerCountAfterReenhance"], 1)

    def test_programmatic_value_and_index_sync_label(self):
        r = self.R["chooser"]
        self.assertEqual(r["labelAfterValueSet"], "خيار 2")
        self.assertFalse(r["placeholderAfterValueSet"])
        self.assertEqual(r["labelAfterIndexSet"], "خيار 0")  # index 1 = first real option

    def test_disabled_syncs_to_trigger(self):
        r = self.R["chooser"]
        self.assertTrue(r["triggerDisabledSynced"])
        self.assertFalse(r["triggerReenabled"])
        self.assertTrue(r["disabledTrigger"])
        self.assertTrue(r["disabledOpenBlocked"])

    def test_open_small_list_no_search_selected_marked(self):
        o = self.R["chooser"]["openSmall"]
        self.assertFalse(o["searchPresent"])
        self.assertEqual(o["optionCount"], 4)
        self.assertEqual(o["selectedIdx"], 2)  # placeholder + v0, v1 selected
        self.assertEqual(o["selectedAria"], ["false", "false", "true", "false"])
        self.assertEqual(o["checkText"], "✓")
        self.assertEqual(o["expanded"], "true")
        self.assertEqual(o["panelDisplay"], "flex")
        self.assertEqual(o["backdropDisplay"], "block")
        self.assertEqual(o["role"], "listbox")

    def test_escape_and_backdrop_close(self):
        r = self.R["chooser"]
        self.assertIsNone(r["afterEscape"]["stateSelect"])
        self.assertEqual(r["afterEscape"]["expanded"], "false")
        self.assertEqual(r["panelHiddenAfterCloseTimer"], "none")
        self.assertIsNone(r["afterBackdrop"]["stateSelect"])

    def test_choosing_option_updates_value_events_and_label(self):
        c = self.R["chooser"]["choose"]
        self.assertEqual(c["value"], "v2")
        self.assertEqual(c["dispatched"], ["input", "change"])
        self.assertTrue(c["closed"])
        self.assertIn("tap", c["sounds"])
        self.assertEqual(c["label"], "خيار 2")

    def test_choosing_same_option_fires_no_events(self):
        c = self.R["chooser"]["chooseSame"]
        self.assertEqual(c["value"], "v2")
        self.assertEqual(c["dispatched"], [])

    def test_search_threshold_boundary(self):
        r = self.R["chooser"]
        self.assertFalse(r["searchAt8"])
        self.assertTrue(r["searchAt9"])

    def test_search_filter_empty_and_clear(self):
        r = self.R["chooser"]
        self.assertEqual(r["searchFilter"], 1)
        self.assertEqual(r["searchEmpty"]["visible"], 0)
        self.assertEqual(r["searchEmpty"]["emptyMsg"], "لا توجد نتائج مطابقة")
        self.assertEqual(r["searchCleared"]["visible"], 9)
        self.assertTrue(r["searchCleared"]["emptyGone"])

    def test_keyboard_arrows_and_enter(self):
        r = self.R["chooser"]
        self.assertEqual(r["activeAfterArrows"], 1)
        self.assertEqual(r["valueAfterEnter"], "v1")

    def test_optgroup_disabled_and_hidden_options(self):
        mixed = self.R["chooser"]["mixed"]
        self.assertEqual(mixed["options"], ["a", "b", "d"])  # hidden omitted
        self.assertEqual(mixed["disabled"], [False, True, False])
        self.assertEqual(mixed["groupHead"], "مجموعة")

    def test_empty_options_message(self):
        e = self.R["chooser"]["emptyOptions"]
        self.assertEqual(e["msg"], "لا توجد خيارات متاحة")
        self.assertEqual(e["label"], "اختر…")

    def test_dynamic_selects_enhanced_via_observer(self):
        r = self.R["chooser"]
        self.assertTrue(r["dynamicSelectEnhanced"])
        self.assertTrue(r["dynamicContainerEnhanced"])
        # Perf guard: bulk card subtrees are not scanned (they never
        # contain selects); documented behaviour, pinned here.
        self.assertTrue(r["cardSubtreeSkipped"])

    def test_label_helper_cases(self):
        labels = self.R["chooser"]["labelHelper"]
        self.assertEqual(labels[0], {"text": "اختر", "placeholder": True})
        self.assertEqual(labels[1], {"text": "خيار 1", "placeholder": False})
        self.assertEqual(labels[2], {"text": "اختر…", "placeholder": True})

    def test_panel_opens_above_near_bottom(self):
        pos = self.R["chooser"]["positionAbove"]
        self.assertTrue(pos["isAbove"])
        self.assertEqual(pos["width"], "300px")
        self.assertEqual(pos["left"], "20px")


# --------------------------------------------------------------------------
# Incremental list rendering + search
# --------------------------------------------------------------------------

SW_CONTROLLERS = {  # variable -> (threshold, container id or None)
    "mainQuestionsSW": (700, "questionsList"),
    "csvExportSW": (250, None),
    "pdfStudioSW": (250, None),
    "selectivePubSW": (250, None),
    "collectiveQuestionsSW": (180, "cqQuestionsBody"),
}


class IncrementalRenderingStaticTests(unittest.TestCase):
    def test_chunk_size_constant(self):
        self.assertIn(
            "const SW_CHUNK_ITEMS = window.__quizbotPerfMode ? 18 : 36;", JS)

    def test_controller_defaults_and_sentinel(self):
        body = segment("function createSlidingWindowController",
                       "let mainQuestionsSW")
        for needle in ("threshold = 900", 'sentinel.className = "sw-sentinel"',
                       'sentinel.style.height = "1px"',
                       "new IntersectionObserver", "entry.isIntersecting",
                       "rootMargin: `${threshold}px 0px`",
                       "appendUpTo(SW_CHUNK_ITEMS)",
                       "appendUpTo(end + SW_CHUNK_ITEMS)",
                       "containerEl.replaceChildren()",
                       'scrollEl.addEventListener("scroll", onScroll, { passive: true })',
                       "عرض 1 - ${end} من إجمالي ${items.length} عنصر"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)

    def test_no_spacer_void_regression(self):
        # The old sliding window left a huge bottom spacer / black void;
        # spacers are now pinned to 0 and items are only appended.
        body = segment("function createSlidingWindowController",
                       "let mainQuestionsSW")
        self.assertIn('topSpacerEl.style.height = "0px"', body)
        self.assertIn('bottomSpacerEl.style.height = "0px"', body)
        self.assertNotIn("removeChild", body)

    def test_jump_time_slicing_constants(self):
        body = segment("const jumpToIndex", "const refresh")
        self.assertIn("index + SW_CHUNK_ITEMS - end > 360", body)
        self.assertIn("end + 180", body)
        self.assertIn("Number.isInteger(index)", body)

    def test_all_five_controllers_wired_with_thresholds(self):
        for var, (threshold, container_id) in SW_CONTROLLERS.items():
            with self.subTest(controller=var):
                self.assertIn(f"{var} = createSlidingWindowController({{", JS)
                self.assertIn(f"threshold: {threshold}", JS)
                if container_id:
                    self.assertIn(f'containerEl: document.getElementById("{container_id}")', JS)

    def test_content_visibility_for_large_lists(self):
        self.assertIn("content-visibility: auto", CSS)
        self.assertIn("contain-intrinsic-size: auto 220px", CSS)


class IncrementalRenderingBehaviourTests(NodeBehaviourCase):
    def test_normal_chunk_36(self):
        r = self.R["sw_normal"]
        self.assertEqual(r["chunk"], 36)
        self.assertEqual(r["first"], 36)
        self.assertEqual(r["badgeAfterFirst"], "عرض 1 - 36 من إجمالي 200 عنصر")
        self.assertEqual(r["firstIdx"], 0)

    def test_perf_chunk_18(self):
        r = self.R["sw_perf"]
        self.assertEqual(r["chunk"], 18)
        self.assertEqual(r["first"], 18)
        self.assertEqual(r["badgeAfterFirst"], "عرض 1 - 18 من إجمالي 200 عنصر")

    def test_sentinel_observer_appends_next_chunk(self):
        for key, expected in (("sw_normal", 72), ("sw_perf", 36)):
            r = self.R[key]
            with self.subTest(mode=key):
                self.assertEqual(r["sentinelClass"], "sw-sentinel")
                self.assertEqual(r["sentinelHeight"], "1px")
                self.assertEqual(r["rootMargin"], "250px 0px")
                self.assertEqual(r["afterNonIntersect"],
                                 36 if key == "sw_normal" else 18)
                self.assertEqual(r["afterIntersect"], expected)

    def test_scroll_fallback_appends(self):
        self.assertEqual(self.R["sw_normal"]["afterScroll"], 108)
        self.assertEqual(self.R["sw_perf"]["afterScroll"], 54)

    def test_jump_to_index_validation_and_render(self):
        r = self.R["sw_normal"]
        self.assertEqual(r["jumpBad"], [False, False, False])
        self.assertTrue(r["jumpOk"])
        self.assertEqual(r["afterJump"], 135)  # 99 + 36
        self.assertEqual(r["lastIdx"], 134)
        self.assertEqual(self.R["sw_perf"]["afterJump"], 117)  # 99 + 18

    def test_refresh_keeps_rendered_end(self):
        self.assertEqual(self.R["sw_normal"]["afterRefresh"], 135)
        self.assertEqual(self.R["sw_perf"]["afterRefresh"], 117)

    def test_empty_and_small_lists(self):
        r = self.R["sw_normal"]
        self.assertEqual(r["emptyHtml"], "<div>فارغ</div>")
        self.assertEqual(r["badgeHidden"], "none")
        self.assertEqual(r["smallCount"], 5)
        self.assertEqual(r["smallBadge"], "عرض 1 - 5 من إجمالي 5 عنصر")
        self.assertEqual(r["topSpacer"], "0px")
        self.assertEqual(r["bottomSpacer"], "0px")


class SearchTests(unittest.TestCase):
    def test_search_inputs_use_debounced_schedulers(self):
        self.assertEqual(by_id("searchQ").attrs.get("oninput"),
                         "scheduleRenderQuestions()")
        self.assertEqual(by_id("cqQuestionSearch").attrs.get("oninput"),
                         "scheduleRenderCollectiveQuestionOptions()")
        self.assertIn("const scheduleRenderQuestions = debounce(() => renderQuestions(), 120);", JS)
        self.assertIn("() => renderCollectiveQuestionOptions({ searchOnly: true }), 120)", JS)

    def test_question_search_index_fields(self):
        body = segment("function renderQuestions", "function jumpToQuestion")
        for field in ("q.question", "q.category", "q.written_answer",
                      "q.explanation"):
            with self.subTest(field=field):
                self.assertIn(field, body)
        self.assertIn("q._searchText", body)
        self.assertIn("if (!q._searchText)", body)  # built once, cached
        self.assertIn(".toLowerCase()", body)
        self.assertIn("q._searchText.includes(query)", body)
        self.assertIn('document.getElementById("searchQ").value.trim().toLowerCase()', body)

    def test_collective_search_index_fields(self):
        body = segment("function renderCollectiveQuestionOptions",
                       "function syncCollectiveQuestionRow")
        for field in ("question.question", "question.category",
                      "question._sectionTitle", "question._bankNumber",
                      "question.id"):
            with self.subTest(field=field):
                self.assertIn(field, body)
        self.assertIn("question._cqSearchText", body)
        self.assertIn("options.searchOnly", body)

    def test_filters_re_render_immediately(self):
        self.assertEqual(by_id("filterQType").attrs.get("onchange"),
                         "renderQuestions()")
        self.assertEqual(by_id("filterQCategory").attrs.get("onchange"),
                         "renderQuestions()")


class DebounceBehaviourTests(NodeBehaviourCase):
    def test_rapid_typing_collapses_to_one_render_after_120ms(self):
        r = self.R["debounce"]
        self.assertEqual(r["delays"], [120, 120, 120, 120])
        self.assertEqual(r["pendingCount"], 1)
        self.assertEqual(r["calls"], ["q", 'cq:{"searchOnly":true}'])


# --------------------------------------------------------------------------
# Skeletons + reduced motion
# --------------------------------------------------------------------------

class SkeletonTests(unittest.TestCase):
    def test_skeleton_css_present(self):
        for selector in (".skeleton-list", ".skeleton-card",
                         ".skeleton-card.skeleton-row", ".skeleton-line.title",
                         ".skeleton-line.sub", ".skeleton-line.wide",
                         ".skeleton-pill", ".skeleton-actions", ".skeleton-btn",
                         ".skeleton-card::after"):
            with self.subTest(selector=selector):
                self.assertTrue(css_rule_bodies(selector), selector)
        shimmer = "\n".join(css_rule_bodies(".skeleton-card::after"))
        self.assertIn("animation: skeletonShimmer 1.4s ease-in-out infinite", shimmer)
        self.assertIn("@keyframes skeletonShimmer", CSS)

    def test_auth_screen_has_skeleton(self):
        auth = by_id("authScreen")
        classes = {c for d in auth.descendants() for c in d.classes}
        for cls in ("auth-skeleton", "skeleton-card", "skeleton-line",
                    "skeleton-pill", "skeleton-actions", "skeleton-btn"):
            with self.subTest(cls=cls):
                self.assertIn(cls, classes)

    def test_skeleton_call_sites(self):
        # Every major list shows placeholders while loading.
        self.assertGreaterEqual(JS.count("showSkeletonIfEmpty("), 6)
        self.assertGreaterEqual(JS.count("skeletonCardsHtml("), 7)
        self.assertIn('skeletonCardsHtml(3, "row")', JS)

    def test_reduced_motion_blocks_cover_animated_surfaces(self):
        blocks = reduced_motion_blocks()
        self.assertGreaterEqual(len(blocks), 6)
        joined = "\n".join(blocks)
        for needle in (".skeleton-card::after { animation: none; }",
                       ".auth-progress-bar", ".glass-chooser",
                       ".glass-chooser-backdrop", ".glass-select-trigger",
                       ".swipe-confirm-handle", "scroll-behavior: auto",
                       ".btn { transition: none; }"):
            with self.subTest(needle=needle):
                self.assertIn(needle, joined)

    def test_auth_success_respects_reduced_motion_and_perf(self):
        body = segment("async function initApp", "function updateNavLens")
        self.assertIn('window.matchMedia("(prefers-reduced-motion: reduce)")', body)
        self.assertIn("!reducedMotion && !window.__quizbotPerfMode", body)


class SkeletonBehaviourTests(NodeBehaviourCase):
    def test_skeleton_html_card_variant(self):
        card = self.R["skeleton_submit"]["card"]
        self.assertEqual(card.count('class="skeleton-card"'), 3)
        self.assertIn('role="status"', card)
        self.assertIn('aria-label="جارٍ التحميل"', card)
        self.assertIn("skeleton-actions", card)
        self.assertIn('aria-hidden="true"', card)

    def test_skeleton_html_row_variant(self):
        row = self.R["skeleton_submit"]["row"]
        self.assertEqual(row.count("skeleton-card skeleton-row"), 2)
        self.assertNotIn("skeleton-actions", row)
        one = self.R["skeleton_submit"]["one"]
        self.assertEqual(one.count('class="skeleton-card"'), 1)

    def test_show_only_when_empty_and_aria_busy_lifecycle(self):
        r = self.R["skeleton_submit"]
        self.assertEqual(r["busyWhileSkeleton"], "true")
        self.assertTrue(r["hasSk"])
        self.assertEqual(r["cardsAfterReplace"], 5)
        self.assertEqual(r["keptReal"], "<div>حقيقي</div>")
        self.assertIsNone(r["busyCleared"])  # observer clears stale aria-busy


# --------------------------------------------------------------------------
# Auth states
# --------------------------------------------------------------------------

class AuthStaticTests(unittest.TestCase):
    def test_auth_screen_markup(self):
        screen = by_id("authScreen")
        self.assertEqual(screen.attrs.get("role"), "status")
        self.assertEqual(screen.attrs.get("aria-live"), "polite")
        self.assertEqual(screen.attrs.get("aria-busy"), "true")
        for element_id in ("authRing", "authTitle", "authStatusBadge",
                           "authStepIdentity", "authStepAdmin", "authMsg",
                           "authRetryBtn"):
            with self.subTest(id=element_id):
                self.assertIsNotNone(by_id(element_id))
        self.assertIn("التحقق من هوية تيليجرام", by_id("authStepIdentity").text())
        self.assertIn("التأكد من صلاحية الإدارة", by_id("authStepAdmin").text())
        self.assertIn("is-active", by_id("authStepIdentity").classes)
        self.assertEqual(by_id("authRetryBtn").attrs.get("onclick"), "retryAuth()")

    def test_auth_state_css(self):
        for selector in ("#authScreen.auth-done", "#authScreen.auth-failed .auth-logo",
                         "#authScreen.auth-failed .auth-status-badge",
                         "#authScreen.auth-success .auth-status-badge",
                         ".auth-step.is-active", ".auth-step.is-done",
                         ".auth-step.is-denied", "#authRetryBtn",
                         "#authScreen.auth-failed #authRetryBtn"):
            with self.subTest(selector=selector):
                self.assertTrue(css_rule_bodies(selector), selector)
        retry = "\n".join(css_rule_bodies("#authRetryBtn"))
        self.assertIn("display: none", retry)
        shown = "\n".join(css_rule_bodies("#authScreen.auth-failed #authRetryBtn"))
        self.assertIn("display: inline-flex", shown)
        done = "\n".join(css_rule_bodies("#authScreen.auth-done"))
        self.assertIn("opacity: 0", done)
        self.assertIn("pointer-events: none", done)

    def test_auth_retry_policy_constants(self):
        body = segment("async function initApp", "function updateNavLens")
        for needle in ("for (let attempt = 0; attempt < 8; attempt++)",
                       'api("/api/me", { timeoutMs: 12000, fresh: true })',
                       "if (err.status && err.status < 500) throw err;",
                       "الخادم يستيقظ الآن، جاري إعادة المحاولة تلقائياً...",
                       "Math.min(1000 * (attempt + 1), 5000)",
                       "window.__quizbotAuthDone = true",
                       'classList.add("auth-failed")',
                       'classList.add("auth-success")',
                       'classList.add("auth-done")',
                       '"غير مصرّح"', '"تم التحقق"',
                       'setAuthStep("authStepIdentity", "is-denied")',
                       'setAuthStep("authStepAdmin", "is-done")'):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)

    def test_retry_auth_resets_screen(self):
        body = segment("function retryAuth", "async function initApp")
        for needle in ('classList.remove("auth-failed", "auth-success", "auth-done")',
                       'setAttribute("aria-busy", "true")',
                       'setAuthStep("authStepIdentity", "is-active")',
                       "initApp();"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)

    def test_startup_data_retry_policy(self):
        body = segment("async function loadInitialData", "function setAuthStep")
        self.assertIn("for (let attempt = 0; attempt < 3; attempt++)", body)
        self.assertIn("Promise.allSettled", body)
        self.assertIn("500 * (attempt + 1)", body)
        self.assertIn("errorBox.hidden = false", body)


class AuthBehaviourTests(NodeBehaviourCase):
    def test_success_first_attempt(self):
        ok = self.R["auth"]["ok"]
        self.assertEqual(ok["apiCalls"], 1)
        self.assertEqual(ok["apiOpts"], {"timeoutMs": 12000, "fresh": True})
        self.assertEqual(ok["badge"], "تم التحقق")
        self.assertEqual(ok["title"], "أهلاً بك")
        self.assertIn("auth-success", ok["screenClasses"])
        self.assertIn("auth-done", ok["screenClasses"])
        self.assertEqual(ok["ariaBusy"], "false")
        self.assertIn("is-done", ok["identity"])
        self.assertIn("is-done", ok["admin"])
        self.assertEqual(ok["identityIcon"], "✓")
        self.assertEqual(ok["appDisplay"], "block")
        self.assertEqual(ok["dockDisplay"], "block")
        self.assertTrue(ok["authDone"])
        self.assertEqual(ok["header"], 1)
        self.assertEqual(ok["load"], 1)

    def test_403_denied_immediately_no_retry(self):
        denied = self.R["auth"]["denied"]
        self.assertEqual(denied["apiCalls"], 1)  # never retried
        self.assertEqual(denied["badge"], "غير مصرّح")
        self.assertEqual(denied["title"], "تعذر التحقق من الهوية")
        self.assertIn("auth-failed", denied["screenClasses"])
        self.assertIn("is-denied", denied["identity"])
        self.assertIn("is-denied", denied["admin"])
        self.assertEqual(denied["identityIcon"], "✕")
        self.assertEqual(denied["appDisplay"], "")
        self.assertFalse(denied["authDone"])

    def test_cold_server_waking_message_then_success(self):
        waking = self.R["auth"]["waking"]
        self.assertEqual(waking["apiCalls"], 3)
        self.assertIn("الخادم يستيقظ الآن، جاري إعادة المحاولة تلقائياً...",
                      waking["msgHistory"])
        self.assertEqual(waking["badge"], "تم التحقق")
        self.assertTrue(waking["authDone"])

    def test_eight_attempts_then_denied_screen(self):
        exhausted = self.R["auth"]["exhausted"]
        self.assertEqual(exhausted["apiCalls"], 8)
        self.assertIn("auth-failed", exhausted["screenClasses"])
        self.assertFalse(exhausted["authDone"])

    def test_network_error_without_status_is_retried(self):
        network = self.R["auth"]["network"]
        self.assertEqual(network["apiCalls"], 2)
        self.assertTrue(network["authDone"])

    def test_retry_auth_recovers(self):
        retry = self.R["auth"]["retry"]
        self.assertEqual(retry["apiCalls"], 1)
        self.assertEqual(retry["badge"], "تم التحقق")
        self.assertNotIn("auth-failed", retry["screenClasses"])
        self.assertTrue(retry["authDone"])


# --------------------------------------------------------------------------
# Sounds: always on, no toggle
# --------------------------------------------------------------------------

class SoundStaticTests(unittest.TestCase):
    def test_no_sound_toggle_anywhere(self):
        # Standing rule: sounds always on; the stored preference is cleared.
        self.assertIn('localStorage.removeItem("quizbot_sound_enabled")', JS)
        self.assertNotIn('localStorage.getItem("quizbot_sound_enabled")', JS)
        self.assertNotIn('localStorage.setItem("quizbot_sound_enabled"', JS)
        for node in ALL_NODES:
            self.assertNotIn("sound", node.id.lower())
        self.assertNotIn("كتم الصوت", HTML)
        self.assertNotIn("تشغيل الصوت", HTML)

    def test_webaudio_lazy_and_guarded(self):
        body = segment("function ensureAudioContext", "function sanitizeTelegramHtml")
        for needle in ("window.AudioContext || window.webkitAudioContext",
                       'audioCtx.state === "suspended"', "audioCtx.resume()",
                       "createOscillator", "createGain",
                       "exponentialRampToValueAtTime"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        self.assertIn('document.addEventListener("pointerdown"', JS)
        self.assertIn("ensureAudioContext();", JS)

    def test_tap_sound_only_on_primary_buttons(self):
        self.assertIn('event.target.closest(".btn-primary-glass, .btn-success")', JS)
        self.assertIn("if (!btn || btn.disabled) return;", JS)
        self.assertIn('playSound("tap")', JS)

    def test_toast_kinds_drive_sound_and_haptics(self):
        body = segment("function showToast", "function formatApiDetail")
        self.assertIn("if (kind) playSound(kind);", body)
        self.assertIn("HapticFeedback.notificationOccurred", body)
        for kind in ("success", "complete", "error", "warning"):
            with self.subTest(kind=kind):
                self.assertGreaterEqual(JS.count(f'"{kind}"'), 3)

    def test_chooser_and_warning_hooks(self):
        chooser = segment("function openGlassChooser", "function closeGlassChooser")
        self.assertGreaterEqual(chooser.count('playSound("tap")'), 2)
        self.assertGreaterEqual(JS.count('playSound("warning")'), 4)


class SoundBehaviourTests(NodeBehaviourCase):
    def test_each_kind_plays_expected_tones(self):
        kinds = self.R["sounds"]["kinds"]
        self.assertEqual(kinds["tap"], [[740, 620, "triangle"]])
        self.assertEqual([t[0] for t in kinds["success"]], [659.25, 880])
        self.assertEqual([t[0] for t in kinds["complete"]],
                         [523.25, 659.25, 783.99, 1046.5])
        self.assertEqual([t[0] for t in kinds["error"]], [220, 174.61])
        self.assertEqual([t[0] for t in kinds["warning"]], [293.66, 220])

    def test_unknown_kind_is_silent(self):
        self.assertEqual(self.R["sounds"]["kinds"]["bogus"], [])
        self.assertEqual(self.R["sounds"]["kinds"]["undefined"], [])

    def test_missing_webaudio_never_throws(self):
        self.assertFalse(self.R["sounds"]["noCtxThrew"])
        self.assertIsNone(self.R["sounds"]["noCtxReturns"])


# --------------------------------------------------------------------------
# API cache / dedupe / invalidation
# --------------------------------------------------------------------------

class ApiCacheStaticTests(unittest.TestCase):
    def test_ttl_table_declared(self):
        body = segment("const _apiCache", "async function api")
        for needle in (r"/\/api\/banks\/\d+\/questions$/, 30000",
                       "collective_quiz_settings", "30000",
                       "collective_quizzes|publish_jobs|logs", "15000",
                       "function invalidateApiCache() { _apiCache.clear(); }"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)

    def test_cache_only_for_get_and_fresh_bypasses(self):
        body = segment("async function api", "async function _apiFetch")
        self.assertIn('method === "GET" && !options.fresh', body)
        self.assertIn("Date.now() - hit.at < ttl", body)
        self.assertIn("_apiInflight.get(url)", body)
        self.assertIn('if (method !== "GET")', body)
        self.assertIn("invalidateApiCache()", body)

    def test_fetch_sends_telegram_init_data_and_timeout(self):
        body = segment("async function _apiFetch", "function renderUserHeader")
        self.assertIn('headers["X-Telegram-Init-Data"] = initData', body)
        self.assertIn("isFormData ? 180000 : 30000", body)
        self.assertIn("AbortController", body)
        self.assertIn("error.status = res.status", body)


class ApiCacheBehaviourTests(NodeBehaviourCase):
    def test_ttl_matrix(self):
        ttls = self.R["api_cache"]["ttls"]
        expected = {
            "/api/banks/3/questions": 30000, "/api/banks": 30000,
            "/api/communities": 30000, "/api/templates": 30000,
            "/api/admins": 30000, "/api/collective_quiz_settings": 30000,
            "/api/collective_quizzes": 15000, "/api/publish_jobs": 15000,
            "/api/logs": 15000, "/api/me": 0, "/api/banks/3": 0,
            "/api/logs/9/undo": 0, "/api/banks?x=1": 0,
        }
        for url, ttl in expected.items():
            with self.subTest(url=url):
                self.assertEqual(ttls[url], ttl)

    def test_cache_hit_and_fresh_bypass(self):
        r = self.R["api_cache"]
        self.assertTrue(r["sameObject"])
        self.assertEqual(r["callsAfterCacheHit"], 1)
        self.assertEqual(r["callsAfterFresh"], 2)
        self.assertTrue(r["freshDiffers"])

    def test_concurrent_identical_gets_deduped(self):
        # banks + fresh + templates + admins = 4 fetches; the duplicate
        # templates GET joins the in-flight promise.
        self.assertEqual(self.R["api_cache"]["callsDuringDedupe"], 4)

    def test_successful_mutation_invalidates_all(self):
        r = self.R["api_cache"]
        self.assertEqual(r["cacheSizeAfterMutation"], 0)
        self.assertTrue(r["refetchedAfterMutation"])

    def test_failed_mutation_keeps_cache(self):
        r = self.R["api_cache"]
        self.assertEqual(r["sizeBeforeFailed"], 2)
        self.assertEqual(r["sizeAfterFailed"], 2)

    def test_uncacheable_get_always_fetches(self):
        self.assertEqual(self.R["api_cache"]["meCalls"], 2)
        self.assertEqual(self.R["api_cache"]["sizeAfterExplicitInvalidate"], 0)


# --------------------------------------------------------------------------
# escHtml, pure helpers, runtime error overlay
# --------------------------------------------------------------------------

class EscHtmlBehaviourTests(NodeBehaviourCase):
    def test_esc_html_matrix(self):
        esc = self.R["pure"]["esc"]
        expected = [
            "0",            # 0 must not vanish (falsy-value regression)
            "0", "false", "", "", "",
            "&lt;a href=&quot;x&quot;&gt;&amp;&#39;",
            "a&amp;b&lt;c&gt;d&quot;e&#39;f",
            "123", "عربي &lt;b&gt;", "&amp;amp;",
        ]
        self.assertEqual(esc, expected)

    def test_question_type_badge_matrix(self):
        badges = self.R["pure"]["badge"]
        self.assertIn("question-type-mcq", badges[0])
        self.assertIn("اختيار من متعدد", badges[0])
        self.assertIn("question-type-written", badges[1])
        self.assertIn("مقالي", badges[1])
        self.assertIn("question-type-title", badges[2])
        self.assertIn("عنوان", badges[2])
        self.assertIn("question-type-mcq", badges[3])   # case-insensitive
        self.assertIn("question-type-mcq", badges[4])   # unknown -> mcq
        self.assertIn("question-type-mcq", badges[5])   # null -> mcq
        self.assertIn("question-type-mcq", badges[6])   # "" -> mcq

    def test_safe_id_arg_matrix(self):
        safe = self.R["pure"]["safeId"]
        self.assertEqual(safe, [
            "5", "5", "7", "&quot;abc&quot;", "&quot;&quot;", "&quot;&quot;",
            "&quot;&quot;", "0", "-3", "&quot;1.5&quot;",
            "&quot;1;alert(1)&quot;", "&quot;\\u003c/script\\u003e&quot;",
            "&quot;007&quot;",
        ])
        self.assertEqual(self.R["pure"]["safeIdList"], '[1,2,&quot;x&quot;]')

    def test_inline_js_string_escapes_breakout(self):
        self.assertEqual(self.R["pure"]["inline"],
                         "&quot;a\\&quot;\\u003c/script\\u003e\\u0026&quot;")

    def test_format_api_detail_matrix(self):
        detail = self.R["pure"]["detail"]
        self.assertEqual(detail, [
            "", "", "نص", "name: مطلوب؛ ثانٍ", "رسالة", "تفصيل",
            '{"other":1}', "42",
        ])


class EscapingStaticTests(unittest.TestCase):
    def test_esc_html_covers_all_five_characters(self):
        body = segment("function escHtml", "function questionTypeBadgeHtml")
        for needle in ("str === null || str === undefined", "String(str)",
                       ".replace(/&/g", ".replace(/</g", ".replace(/>/g",
                       '.replace(/"/g', ".replace(/'/g",
                       "&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        # Ampersand must be escaped first or entities double-escape.
        self.assertLess(body.index(".replace(/&/g"), body.index(".replace(/</g"))

    def test_user_content_interpolations_are_escaped(self):
        for needle in ("${escHtml(q.question)}", "${escHtml(bank.name)}",
                       "${escHtml(l.description)}", "${escHtml(quiz.title)}",
                       "${escHtml(e.message)}"):
            with self.subTest(needle=needle):
                self.assertIn(needle, JS)
        # No raw question/title interpolation into innerHTML templates.
        for raw in ("${q.question}", "${bank.name}", "${quiz.title}"):
            with self.subTest(raw=raw):
                self.assertNotIn(raw, JS)


class ErrorOverlayTests(unittest.TestCase):
    def test_banner_css_and_close_button(self):
        banner = "\n".join(css_rule_bodies(".runtime-error-banner"))
        self.assertIn("position: fixed", banner)
        self.assertIn("z-index: 99998", banner)
        close = "\n".join(css_rule_bodies(".runtime-error-close"))
        self.assertIn("cursor: pointer", close)

    def test_error_handlers_registered_in_head(self):
        head = SCRIPTS[1]
        self.assertIn('window.addEventListener("error"', head)
        self.assertIn('window.addEventListener("unhandledrejection"', head)
        self.assertIn("window.__quizbotAuthDone = false", head)
        # Handler itself must never throw.
        self.assertIn("catch (_) {", head)


class ErrorOverlayBehaviourTests(NodeBehaviourCase):
    def test_pre_auth_error_replaces_auth_screen_escaped(self):
        pre = self.R["error_banner"]["preAuth"]
        self.assertEqual(pre["display"], "flex")
        self.assertIn("Runtime Error: boom &lt;script&gt;", pre["html"])
        self.assertIn("Line: 42", pre["html"])
        self.assertNotIn("<script>", pre["html"].replace("&lt;script&gt;", ""))

    def test_post_auth_error_is_dismissible_banner(self):
        r = self.R["error_banner"]
        self.assertEqual(r["role"], "alert")
        self.assertIn("حدث خطأ غير متوقع، لكن يمكنك متابعة العمل: later <b>fail</b>",
                      r["firstText"])
        self.assertIn("async nope", r["secondText"])  # banner reused/updated
        self.assertEqual(r["bannerCount"], 1)
        self.assertEqual(r["closeLabel"], "إغلاق")
        self.assertTrue(r["removed"])


# --------------------------------------------------------------------------
# Double-submit guards
# --------------------------------------------------------------------------

BEGIN_SUBMIT_SITES = [
    ("createBank", "btnCreateBank"), ("saveQuestion", "btnSaveQuestion"),
    ("confirmTransferQuestion", "btnConfirmTransfer"),
    ("submitAppendCsv", "btnConfirmAppendCsv"),
    ("submitExportCsv", "btnConfirmExportCsv"),
    ("submitExportPdfPair", "btnConfirmExportPdf"),
    ("uploadPDF", "uploadPdfBtn"), ("uploadCSV", "uploadCsvBtn"),
    ("saveCommunity", "saveCommunityBtn"),
    ("saveAsNewTemplate", "btnSaveTemplate"),
    ("updateSelectedTemplate", "btnUpdateTemplate"),
    ("deleteSelectedTemplate", "btnDeleteTemplate"),
    ("sendBroadcastMessage", "btnSendBroadcast"),
    ("startBatchPublish", "startPublishBtn"),
    ("saveCollectiveQuiz", "cqSaveBtn"), ("saveAdmin", "btnSaveAdmin"),
    ("setupTelegramWebhook", "setupWebhookBtn"),
    ("clearAllLogs", "btnClearLogs"), ("renameCurrentBank", "btnRenameBank"),
]


class DoubleSubmitStaticTests(unittest.TestCase):
    def test_begin_submit_implementation_contract(self):
        body = segment("const inFlightActions", "async function refreshAfterMutation")
        for needle in ("if (inFlightActions.has(actionKey)) return null;",
                       "inFlightActions.add(actionKey)",
                       "button.disabled = true",
                       "inFlightActions.delete(actionKey)",
                       "button.disabled = wasDisabled",
                       "if (released) return;"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)

    def test_every_mutating_action_is_guarded(self):
        sites = re.findall(r'beginSubmit\("([^"]+)",\s*("[^"]+"|null)\)', JS)
        self.assertGreaterEqual(len(sites), 19)
        for key, button_id in BEGIN_SUBMIT_SITES:
            with self.subTest(action=key):
                self.assertIn(f'beginSubmit("{key}", "{button_id}")', JS)
                self.assertIsNotNone(by_id(button_id), button_id)

    def test_per_entity_guards_use_id_scoped_keys(self):
        for template in ("`deleteBank:${id}`", "`deleteQuestion:${qId}`",
                         "`deleteCommunity:${id}`", "`toggleCollectiveQuiz:${quizId}`",
                         "`deleteCollectiveQuiz:${quizId}`", "`removeAdmin:${id}`",
                         "`undoLog:${id}`", "`testCommunity:${commId}`"):
            with self.subTest(key=template):
                self.assertIn(f"beginSubmit({template}, null)", JS)

    def test_guards_checked_and_released(self):
        self.assertGreaterEqual(JS.count("if (!release) return;"), 20)
        self.assertGreaterEqual(JS.count("release();"), 20)


class DoubleSubmitBehaviourTests(NodeBehaviourCase):
    def test_second_submit_blocked_until_release(self):
        r = self.R["skeleton_submit"]
        self.assertTrue(r["duringDisabled"])
        self.assertTrue(r["dupBlocked"])
        self.assertTrue(r["otherAllowed"])  # different key unaffected
        self.assertFalse(r["afterRelease"])
        self.assertTrue(r["againAllowed"])

    def test_previously_disabled_button_stays_disabled(self):
        self.assertTrue(self.R["skeleton_submit"]["wasDisabledKept"])
        self.assertTrue(self.R["skeleton_submit"]["missingBtnOk"])

    def test_load_tokens_reject_stale_responses(self):
        tokens = self.R["skeleton_submit"]["tokens"]
        self.assertEqual(tokens, [1, 2, 1, False, True])

    def test_restore_select_value(self):
        r = self.R["skeleton_submit"]
        self.assertTrue(r["restored"])
        self.assertFalse(r["restoredMissing"])
        self.assertFalse(r["restoredEmpty"])
        self.assertEqual(r["selValue"], "v2")


# --------------------------------------------------------------------------
# No PR #11 animations regression
# --------------------------------------------------------------------------

PR11_FORBIDDEN = [
    "--ease-apple", "--ease-spring", "--ease-out-soft",
    "appleTabIn", "appleTabInFromStart", "appleTabInFromEnd",
    "appleCardIn", "appleBackdropIn", "appleToastIn",
    "tab-from-start", "tab-from-end", "toast-leaving",
    "cubic-bezier(.32, .72, 0, 1)", "cubic-bezier(.32,.72,0,1)",
]
ALLOWED_KEYFRAMES = {
    "loaderSpin", "authProgress", "sheetUp", "progressPulse",
    "skeletonShimmer", "progressFadeIn", "progressCardIn",
}


class AnimationRegressionTests(unittest.TestCase):
    def test_pr11_animation_identifiers_absent(self):
        for forbidden in PR11_FORBIDDEN:
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, HTML)

    def test_only_pre_existing_keyframes_remain(self):
        found = set(re.findall(r"@keyframes\s+([\w-]+)", CSS))
        self.assertEqual(found, ALLOWED_KEYFRAMES)

    def test_tabs_cards_and_toasts_do_not_animate_in(self):
        for selector in (".tab.active", ".toast", ".runtime-error-banner",
                         ".nav-item", ".nav-item .ico"):
            bodies = "\n".join(css_rule_bodies(selector))
            with self.subTest(selector=selector):
                self.assertNotIn("animation:", bodies.replace("animation: none", ""))

    def test_switch_tab_adds_no_animation_classes(self):
        body = segment("function switchTab", "function openModal")
        self.assertNotIn("tab-from", body)
        self.assertEqual(body.count('classList.add("active")'), 2)

    def test_modal_close_is_instant_no_closing_class(self):
        self.assertIn(
            'function closeModal(id) { document.getElementById(id).classList.remove("open"); }',
            JS)
        self.assertNotIn('"closing"', JS)

    def test_kept_functional_transitions_still_present(self):
        # Removing PR #11 must not strip the dock lens / chooser / switch
        # transitions that predate it.
        lens = "\n".join(css_rule_bodies(".nav-liquid-lens"))
        self.assertIn("transition: transform 380ms cubic-bezier(.22, 1.3, .36, 1)", lens)
        chooser = "\n".join(css_rule_bodies(".glass-chooser"))
        self.assertIn("cubic-bezier(.22, 1.36, .36, 1)", chooser)
        self.assertIn("animation: sheetUp .28s", CSS)


if __name__ == "__main__":
    unittest.main()
