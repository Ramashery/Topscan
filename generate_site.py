"""
TOPSCAN — Static Site Generator
Reads content from Firestore, renders tpl_index.html / tpl_services.html /
tpl_offer.html / tpl_about.html (+ partials) via Jinja2, and writes a fully
static multi-language site to ./public — ready to be pushed to GitHub Pages.

URL scheme (no trailing slash anywhere except the bare domain):
  /en                        -> home
  /en/services                -> services catalog
  /en/services/{slug}          -> a single service ("offer") page
  /en/works                   -> works (case studies) catalog
  /en/works/{slug}              -> a single case-study ("cases") page
  /en/about                   -> about us + team
  /en/blog                    -> blog catalog
  /en/blog/{slug}             -> a single blog article ("posts")
  (same for /de, /ka, /ru)

Pages are written as FLAT .html files (en.html, en/services.html,
en/services/{slug}.html) rather than as en/index.html etc. On GitHub
Pages (and most static hosts), a directory containing an index.html
gets a 301 redirect from "/en" to "/en/" the moment it's requested
without the trailing slash — which would silently reintroduce a
trailing slash no matter what the href values say. Flat files sidestep
that: "/en" resolves straight to en.html with no redirect involved.

Run:
  FIREBASE_SERVICE_ACCOUNT='<service-account-json>' python3 generate_site.py
"""
import os, re, json, sys, shutil, hashlib, time
from html.parser import HTMLParser
from html import escape as html_escape
from urllib.parse import quote, urlparse
import urllib.request, urllib.error
from datetime import date, datetime

import firebase_admin
from firebase_admin import credentials, firestore
from jinja2 import Environment, FileSystemLoader

BASE_URL        = os.environ.get("BASE_URL", "https://topscan.tech").rstrip("/")
# Path prefix for every internal link (styles.css, main.js, /en, /en/services...).
# Leave empty ("") when the site is served from the root of its own domain
# (e.g. https://topscan.tech/en) — this is the production setup. Only on a
# GitHub Pages *project* site without a custom domain — served at
# https://<user>.github.io/<repo>/ — set SITE_PREFIX=/<repo> (e.g. "/Topscan")
# so every internal link resolves under that subpath instead of the domain root.
SITE_PREFIX     = os.environ.get("SITE_PREFIX", "").rstrip("/")
OUTPUT_DIR      = "public"
# Page-transition module (curtains + logo). Lives in its own file in the repo
# root, so it is copied to ./public by copy_static() like any other static
# asset and can be edited/replaced without touching the generator or the
# templates. Set PAGE_TRANSITION=0 to build the site without it.
PAGE_TRANSITION_FILE = "page-transition.js"
PAGE_TRANSITION_ON   = os.environ.get("PAGE_TRANSITION", "1") != "0"
# ── IndexNow (Bing & co.) ──────────────────────────────────────
# The generator only PREPARES the submission: it compares every page with the
# previous deploy and writes the list of new / changed / removed URLs to
# INDEXNOW_PENDING_FILE. The actual ping is done by indexnow_submit.py in a
# workflow step that runs AFTER the site is deployed (Bing has to be able to
# fetch the fresh pages and the key file). Off by default, so local builds
# never touch the network: set INDEXNOW_ENABLED=1 in CI.
#   INDEXNOW_ENABLED=1     turn the feature on
#   INDEXNOW_KEY=<key>     optional; otherwise auto-detected from <key>.txt in the repo root
#   INDEXNOW_FORCE_ALL=1   submit every URL, not only the changed ones
INDEXNOW_ON           = os.environ.get("INDEXNOW_ENABLED", "0") == "1"
INDEXNOW_FORCE_ALL    = os.environ.get("INDEXNOW_FORCE_ALL", "0") == "1"
INDEXNOW_STATE_FILE   = "indexnow-state.json"        # published to the site; = "what was deployed last time"
INDEXNOW_PENDING_FILE = "indexnow-pending.json"     # NOT published; read by indexnow_submit.py
SUPPORTED_LANGS = ["en", "de", "ka", "ru"]
LOGO_URL        = "https://raw.githubusercontent.com/Ramashery/Topscan/main/images/topscan_logo.png"

NAV_ITEMS = [
    {"id": "home",     "path": ""},
    {"id": "services", "path": "/services"},
    {"id": "works",    "path": "/works"},
    {"id": "blog",     "path": "/blog"},
    {"id": "about",    "path": "/about"},
]

# Files/folders in the repo root that should NOT be copied into the output
# (source files used only to build the site, not part of the site itself).
COPY_IGNORE = {
    OUTPUT_DIR, ".git", ".github", "__pycache__",
    "generate_site.py", "requirements.txt", "firebase-service-account.json",
    "README.md", "seed.html", "seed_about.html", "seed_works.html",
    "about-2.html",   # the static draft — replaced by tpl_about.html
    "tpl_index.html", "tpl_index_v2.html", "tpl_services.html", "tpl_offer.html", "tpl_about.html", "tpl_works.html", "tpl_cases.html",
    "tpl_blog.html", "tpl_post.html", "_blog_card.html", "seed_blog.html", "seed_blog_seo.html", "tpl_llms.txt",
    "_header.html", "_footer.html", "_footer_services.html", "_lead_form.html",
    "seed_services_seo.html", "seed_works_seo.html", "seed_works_cleanup.html",
    "tpl_legal.html", "seed_legal.html",
    "indexnow_submit.py", INDEXNOW_PENDING_FILE,
}

# Fallback category eyebrow labels, used only if a service document doesn't
# set its own translations.<lang>.categoryLabel explicitly.
DEFAULT_CATEGORY_LABELS = {
    "en": {"industry": "Industry",   "survey_type": "Survey type"},
    "de": {"industry": "Branche",    "survey_type": "Vermessungsart"},
    "ka": {"industry": "ინდუსტრია",  "survey_type": "აზომვის ტიპი"},
    "ru": {"industry": "Индустрия",  "survey_type": "Тип съёмки"},
}

print("=" * 55)
print("  TOPSCAN Static Site Generator")
print("=" * 55)

# ── Firebase ───────────────────────────────────────────────────
try:
    if not firebase_admin._apps:
        sa_env = os.environ.get("FIREBASE_SERVICE_ACCOUNT")
        if not sa_env:
            print("FIREBASE_SERVICE_ACCOUNT not set"); sys.exit(1)
        firebase_admin.initialize_app(credentials.Certificate(json.loads(sa_env)))
    db = firestore.client()
    print("Firebase OK")
except Exception as e:
    print(f"Firebase error: {e}"); sys.exit(1)

# ── Page transition injection ──────────────────────────────────
# Every rendered HTML page gets one <script> tag for page-transition.js,
# inserted right after <meta charset> (so the charset stays within the first
# 1024 bytes) and before everything else in <head>. It has to be a plain
# blocking script that runs first: on the destination page it closes the
# screen before the first paint, which is what makes the transition seamless.
# Doing it here (instead of in each tpl_*.html) means all pages — present and
# future — get it from this one place.

def _transition_tag():
    if not PAGE_TRANSITION_ON:
        return ""
    if not os.path.isfile(PAGE_TRANSITION_FILE):
        print(f"  ! {PAGE_TRANSITION_FILE} not found — building WITHOUT page transitions")
        return ""
    with open(PAGE_TRANSITION_FILE, "rb") as f:
        ver = hashlib.md5(f.read()).hexdigest()[:8]   # cache-busting: edits show up immediately
    return (f'<script src="{SITE_PREFIX}/{PAGE_TRANSITION_FILE}?v={ver}" '
            f'data-logo="{html_escape(LOGO_URL, quote=True)}"></script>')


TRANSITION_TAG = _transition_tag()


def inject_page_transition(page_html):
    if not TRANSITION_TAG or "page-transition.js" in page_html:
        return page_html
    # after <meta charset=...>, else right after <head>
    for pattern in (r"<meta[^>]*charset[^>]*>", r"<head[^>]*>"):
        m = re.search(pattern, page_html, flags=re.I)
        if m:
            return page_html[:m.end()] + "\n" + TRANSITION_TAG + page_html[m.end():]
    return page_html


# ── Yandex.Metrika injection ───────────────────────────────────
# The counter is injected into every rendered HTML page (all templates go
# through _WithTransition.render). It is placed right after <meta charset>,
# i.e. as close to the start of <head> as possible, as Metrika recommends.
# The page-transition script is then inserted before it (it must run first).
METRIKA_ID = 114905134
METRIKA_TAG = f"""<!-- Yandex.Metrika counter -->
<script type="text/javascript">
    (function(m,e,t,r,i,k,a){{
        m[i]=m[i]||function(){{(m[i].a=m[i].a||[]).push(arguments)}};
        m[i].l=1*new Date();
        for (var j = 0; j < document.scripts.length; j++) {{if (document.scripts[j].src === r) {{ return; }}}}
        k=e.createElement(t),a=e.getElementsByTagName(t)[0],k.async=1,k.src=r,a.parentNode.insertBefore(k,a)
    }})(window, document,'script','https://mc.yandex.ru/metrika/tag.js?id={METRIKA_ID}', 'ym');

    ym({METRIKA_ID}, 'init', {{ssr:true, webvisor:true, clickmap:true, ecommerce:"dataLayer", referrer: document.referrer, url: location.href, accurateTrackBounce:true, trackLinks:true}});
</script>
<noscript><div><img src="https://mc.yandex.ru/watch/{METRIKA_ID}" style="position:absolute; left:-9999px;" alt="" /></div></noscript>
<!-- /Yandex.Metrika counter -->"""


def inject_metrika(page_html):
    if f"mc.yandex.ru/metrika/tag.js?id={METRIKA_ID}" in page_html:
        return page_html
    for pattern in (r"<meta[^>]*charset[^>]*>", r"<head[^>]*>"):
        m = re.search(pattern, page_html, flags=re.I)
        if m:
            return page_html[:m.end()] + "\n" + METRIKA_TAG + page_html[m.end():]
    return page_html


# ── Favicon injection ──────────────────────────────────────────
# Favicon files live in ./favicon (copied to ./public/favicon by copy_static()).
# Tags are injected into every page right before </head>; any old icon/manifest
# <link> tags already present in the templates are removed first (no duplicates).
FAVICON_DIR = "favicon"


def _favicon_tags():
    ico = os.path.join(FAVICON_DIR, "favicon.ico")
    if not os.path.isfile(ico):
        print(f"  ! {ico} not found — building WITHOUT favicon")
        return ""
    with open(ico, "rb") as f:
        v = hashlib.md5(f.read()).hexdigest()[:8]   # cache-busting when the icon changes
    p = f"{SITE_PREFIX}/{FAVICON_DIR}"
    return (
        f'<link rel="icon" type="image/png" href="{p}/favicon-96x96.png?v={v}" sizes="96x96">\n'
        f'<link rel="icon" type="image/svg+xml" href="{p}/favicon.svg?v={v}">\n'
        f'<link rel="shortcut icon" href="{p}/favicon.ico?v={v}">\n'
        f'<link rel="apple-touch-icon" sizes="180x180" href="{p}/apple-touch-icon.png?v={v}">\n'
        f'<meta name="apple-mobile-web-app-title" content="TOPSCAN">\n'
        f'<link rel="manifest" href="{p}/site.webmanifest?v={v}">'
    )


FAVICON_TAGS = _favicon_tags()
_OLD_ICON_RE = re.compile(
    r'<link\b[^>]*\brel=["\'](?:shortcut icon|icon|apple-touch-icon|manifest)["\'][^>]*>\s*',
    re.I)


def inject_favicons(page_html):
    if not FAVICON_TAGS:
        return page_html
    page_html = _OLD_ICON_RE.sub("", page_html)
    m = re.search(r"</head>", page_html, flags=re.I)
    if not m:
        return page_html
    return page_html[:m.start()] + FAVICON_TAGS + "\n" + page_html[m.start():]


class _WithTransition:
    """Wraps a Jinja template so .render() output goes through inject_metrika() / inject_page_transition() / inject_favicons()."""
    def __init__(self, tpl):
        self._tpl = tpl

    def render(self, **ctx):
        return inject_favicons(inject_page_transition(inject_metrika(self._tpl.render(**ctx))))


# ── Jinja ──────────────────────────────────────────────────────
try:
    jinja = Environment(
        loader=FileSystemLoader("."),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    jinja.globals.update(
        BASE_URL=BASE_URL,
        SITE_PREFIX=SITE_PREFIX,
        LOGO_URL=LOGO_URL,
        SUPPORTED_LANGS=SUPPORTED_LANGS,
        NAV_ITEMS=NAV_ITEMS,
        CURRENT_YEAR=date.today().year,
    )
    T = {
        "index":    jinja.get_template("tpl_index.html"),
        # Experimental home design (see home-v2.css / home-v2.js). Optional: skipped if the file is absent.
        **({"index_v2": jinja.get_template("tpl_index_v2.html")} if os.path.isfile("tpl_index_v2.html") else {}),
        "services": jinja.get_template("tpl_services.html"),
        "offer":    jinja.get_template("tpl_offer.html"),
        "about":    jinja.get_template("tpl_about.html"),
        "works":    jinja.get_template("tpl_works.html"),
        "cases":    jinja.get_template("tpl_cases.html"),
        "blog":     jinja.get_template("tpl_blog.html"),
        "post":     jinja.get_template("tpl_post.html"),
        # Privacy policy page (pages/privacy). Optional: skipped if the file is absent.
        **({"legal": jinja.get_template("tpl_legal.html")} if os.path.isfile("tpl_legal.html") else {}),
    }
    # HTML pages only — llms.txt (added below) must stay untouched.
    T = {name: _WithTransition(tpl) for name, tpl in T.items()}
    # llms.txt is plain text, not HTML — autoescape must be OFF here, otherwise
    # every "&", quote or "<" in titles/descriptions turns into an HTML entity.
    jinja_txt = Environment(
        loader=FileSystemLoader("."),
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    T["llms"] = jinja_txt.get_template("tpl_llms.txt")
    print("Templates OK")
except Exception as e:
    print(f"Template error: {e}"); sys.exit(1)


# ── Helpers ────────────────────────────────────────────────────

def loc(doc, lang):
    """Return the translation dict for `lang`, falling back to English,
    then to an empty dict. Mirrors the admin's translations.<lang> shape."""
    translations = (doc or {}).get("translations") or {}
    result = translations.get(lang) or translations.get("en") or {}
    if lang not in translations and lang != "en":
        print(f"  ! missing '{lang}' translation for doc, falling back to 'en'")
    return result


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def lang_urls_for(path_per_lang_fn):
    """path_per_lang_fn(lang) -> url path (no leading BASE_URL, no SITE_PREFIX).
    Returns a dict {lang: '/Topscan/en/...'} for the language switcher,
    with SITE_PREFIX already applied."""
    return {l: SITE_PREFIX + path_per_lang_fn(l) for l in SUPPORTED_LANGS}


# ── llms.txt registry ──────────────────────────────────────────
# Every gen_* function registers the pages it writes; gen_llms() renders
# tpl_llms.txt from this registry. Shape:
#   LLMS[section][group_key] = [ {lang, title, url, description, lastModified}, ... ]
# (one group = one page in all its language versions).
LLMS = {}


def doc_modified(doc):
    """Last-modified date of a Firestore document (updatedAt > publishedAt > build date)."""
    d = doc or {}
    return (parse_date(d.get("lastModified")) or parse_date(d.get("updatedAt"))
            or parse_date(d.get("publishedAt")) or date.today())


def llms_add(section, group, lang, title, path, description, modified=None):
    one_line = lambda x: re.sub(r"\s+", " ", str(x or "")).strip()
    LLMS.setdefault(section, {}).setdefault(group, []).append({
        "lang": lang,
        "title": one_line(title),
        "url": f"{BASE_URL}{path}",
        "description": one_line(description),
        "lastModified": (modified or date.today()).isoformat(),
    })


# ── Load content from Firestore ───────────────────────────────

def strip_strings(obj):
    """Trim leading/trailing whitespace from every string in the loaded content.
    Admin fields often keep a stray space or newline from copy-paste ("TOPSCAN ",
    "video.mp4 "), which then lands in <title>, src="" and URLs. Only the ends are
    trimmed: text inside a value (e.g. the HTML body) is untouched. Dates, numbers
    and Firestore timestamps pass through unchanged. A value that is only
    whitespace becomes "" and so counts as empty (falls back like any empty field)."""
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, dict):
        return {k: strip_strings(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [strip_strings(v) for v in obj]
    return obj


def load_firestore():
    print("--- Loading Firestore ---")
    data = {}

    data["settings"]  = db.collection("settings").document("global").get().to_dict() or {}
    data["leadform"]  = db.collection("settings").document("leadForm").get().to_dict() or {}
    data["page_home"]     = db.collection("pages").document("home").get().to_dict() or {}
    data["page_services"] = db.collection("pages").document("services").get().to_dict() or {}
    data["page_about"]    = db.collection("pages").document("about").get().to_dict() or {}
    data["page_works"]    = db.collection("pages").document("works").get().to_dict() or {}
    data["page_blog"]     = db.collection("pages").document("blog").get().to_dict() or {}
    data["page_privacy"]  = db.collection("pages").document("privacy").get().to_dict() or {}

    services = []
    for doc in db.collection("services").stream():
        d = doc.to_dict() or {}
        d["_id"] = doc.id
        d["slug"] = d.get("slug") or doc.id
        if (d.get("status") or "").lower() != "published":
            continue
        services.append(d)
    services.sort(key=lambda s: (s.get("order") if s.get("order") is not None else 999))
    data["services"] = services

    team = []
    for doc in db.collection("team").stream():
        d = doc.to_dict() or {}
        d["_id"] = doc.id
        d["slug"] = d.get("slug") or doc.id
        if (d.get("status") or "").lower() != "published":
            continue
        team.append(d)
    team.sort(key=lambda m: (m.get("order") if m.get("order") is not None else 999, m.get("name", "")))
    data["team"] = team

    cases = []
    for doc in db.collection("cases").stream():
        d = doc.to_dict() or {}
        d["_id"] = doc.id
        d["slug"] = d.get("slug") or doc.id
        if (d.get("status") or "").lower() != "published":
            continue
        cases.append(d)
    cases.sort(key=lambda c: (c.get("order") if c.get("order") is not None else 999))
    data["cases"] = cases

    posts = []
    for doc in db.collection("posts").stream():
        d = doc.to_dict() or {}
        d["_id"] = doc.id
        d["slug"] = d.get("slug") or doc.id
        if (d.get("status") or "").lower() != "published":
            continue
        posts.append(d)
    # Newest first; `order` (lower = higher) breaks ties between same-day posts.
    posts.sort(key=lambda p: (parse_date(p.get("publishedAt")) or date.min,
                              -(p.get("order") if p.get("order") is not None else 999)),
               reverse=True)
    data["posts"] = posts

    print(f"  settings, leadForm, pages/home, pages/services, pages/about, pages/works, pages/blog loaded")
    print(f"  services: {len(services)} published")
    print(f"  team: {len(team)} published")
    print(f"  cases: {len(cases)} published")
    print(f"  posts: {len(posts)} published")
    return strip_strings(data)


# ── Per-language context builders ────────────────────────────

def contact_group(settings, lang, group):
    """Per-language contact block: settings/global.translations.<lang>.<group>
    ("general" or "social"). Contacts are individual per language version;
    a field left empty for `lang` falls back to the same field in 'en' so a
    link is never rendered with an empty href."""
    tr = (settings or {}).get("translations") or {}
    def clean(block):
        return {k: str(v).strip() for k, v in (block or {}).items() if v is not None and str(v).strip()}
    merged = clean((tr.get("en") or {}).get(group))
    merged.update(clean((tr.get(lang) or {}).get(group)))
    return merged


def build_site(data, lang):
    s = data["settings"]
    general = contact_group(s, lang, "general")
    social = {"facebook": "", "instagram": "", "linkedin": "", **contact_group(s, lang, "social")}
    # Company requisites (Law of Georgia "On Electronic Commerce", Art. 4(1)):
    # name + legal form, address, e-mail/contacts, ID number, licence (if any).
    # Unlike the rest of the footer these ARE localized per language
    # (translations.<lang>.legal), and the Georgian-language company name is
    # always shown too, because Art. 10 requires this information in Georgian.
    # Empty fields fall back to English. The older single-line fields
    # (legalEntityLine / legalTaxIdLine) remain as a fallback.
    en_t = loc(s, "en")
    lg_t = loc(s, lang)
    legal = {**(en_t.get("legal") or {})}
    legal.update({k: v for k, v in (lg_t.get("legal") or {}).items() if str(v).strip()})
    ka_legal = (loc(s, "ka").get("legal") or {})
    legal_out = {
        "name":         legal.get("legalName", ""),
        "nameKa":       ka_legal.get("legalName", ""),
        "form":         legal.get("legalForm", ""),
        "idNumber":     str(s.get("legalIdNumber", "")).strip(),
        "address":      legal.get("legalAddress", ""),
        "office":       legal.get("actualAddress", ""),
        "licence":      legal.get("licence", ""),
        "labelId":      legal.get("labelId", "ID number"),
        "labelAddress": legal.get("labelLegalAddress", "Legal address"),
        "labelOffice":  legal.get("labelOffice", "Office"),
        "labelLicence": legal.get("labelLicence", "Licence / permit"),
        "privacyLabel": legal.get("labelPrivacy", "Privacy Policy"),
        "entityLine":   en_t.get("legalEntityLine", ""),
        "taxIdLine":    en_t.get("legalTaxIdLine", ""),
    }
    return {
        "phone":          general.get("phone", ""),
        "phoneDisplay":   general.get("phoneDisplay") or general.get("phone", ""),
        "email":          general.get("email", ""),
        "whatsapp":       general.get("whatsapp", ""),
        "telegram":       general.get("telegram", ""),
        "navDrawerVideo": s.get("navDrawerVideo", ""),
        "footerVideo":    s.get("footerVideo", ""),
        "heroVideos":     s.get("heroVideos", []),
        "formAccessKey":  s.get("formAccessKey", ""),
        "social":         social,
        "legal":          legal_out,
        "hasPrivacy":     bool(data.get("page_privacy")) and "legal" in T,
    }


def build_nav(data, lang):
    # Navigation labels are intentionally NOT localized (client request: the
    # menu, wherever it appears — header, mobile drawer, footer — stays in
    # English on every language version).
    s_t = loc(data["settings"], "en")
    nav_labels = s_t.get("nav") or {}
    return {item["id"]: nav_labels.get(item["id"], item["id"].title()) for item in NAV_ITEMS}


def build_footer_labels(data, lang):
    # Footer labels (Menu / Contact / Legal / Imprint / Social / rights /
    # DJI credit) are intentionally NOT localized (client request: the
    # footer stays in English on every language version, instead of
    # being transliterated per-locale) — same rule as build_nav().
    s_t = loc(data["settings"], "en")
    return {
        "footerMenu":     s_t.get("footerMenu", "Menu"),
        "footerContact":  s_t.get("footerContact", "Contact"),
        "footerLegal":    s_t.get("footerLegal", "Legal / Imprint"),
        "footerSocial":   s_t.get("footerSocial", "Social"),
        "footerRights":   s_t.get("footerRights", "All rights reserved."),
        "footerDjiCredit": s_t.get("footerDjiCredit", "Media materials provided by DJI Enterprise"),
    }


def anglicize(t, en_t, dotted_paths):
    """Overwrite specific nested keys in `t` with the English value from
    `en_t`. Used for eyebrow/badge text, which the client wants to stay in
    English on every language version instead of being translated."""
    import copy
    t = copy.deepcopy(t)
    for path in dotted_paths:
        keys = path.split(".")
        src = en_t
        ok = True
        for k in keys:
            if not isinstance(src, dict) or k not in src:
                ok = False
                break
            src = src[k]
        if not ok:
            continue
        dst = t
        for k in keys[:-1]:
            if not isinstance(dst.get(k), dict):
                dst[k] = {}
            dst = dst[k]
        dst[keys[-1]] = src
    return t


def build_lead(data, lang):
    lead = dict(loc(data["leadform"], lang))
    # Eyebrow is a badge — not localized (client request).
    lead["eyebrow"] = loc(data["leadform"], "en").get("eyebrow", lead.get("eyebrow", ""))
    return lead


def category_label(service, lang):
    # Badge text is intentionally NOT localized (client request).
    svc_t = loc(service, "en")
    return svc_t.get("categoryLabel") or DEFAULT_CATEGORY_LABELS["en"].get(service.get("category"), service.get("category", ""))


def svc_summary(service, lang):
    """Compact per-language view of a service, used in cards/slider/related."""
    t = loc(service, lang)
    return {
        "slug": service["slug"],
        "title": t.get("title", ""),
        "cardDesc": t.get("cardDesc", ""),
        "bullets": t.get("bullets", []),
        "shortTag": t.get("shortTag", t.get("title", "")),
        "categoryLabel": category_label(service, lang),
        "video": service.get("video", ""),
    }


def case_industry_label(case, lang):
    # Badge text ("Construction" / "Municipal & GIS" / "Agriculture") is
    # intentionally NOT localized — same client rule as category_label()
    # for services — always read from the English translation.
    case_t = loc(case, "en")
    return case_t.get("industryLabel") or case_t.get("categoryLabel") or case.get("industry", "")


def case_summary(case, lang):
    """Compact per-language view of a case study, used in the works-catalog
    slider and in "related cases" cards."""
    t = loc(case, lang)
    return {
        "slug": case["slug"],
        "title": t.get("title", ""),
        "cardDesc": t.get("cardDesc", ""),
        "bullets": t.get("bullets", []),
        "shortTag": t.get("shortTag") or t.get("title", ""),
        "categoryLabel": case_industry_label(case, lang),
        "video": case.get("video", ""),
    }


def related_for(service, all_services, lang, limit=3):
    slugs = service.get("relatedSlugs")
    by_slug = {s["slug"]: s for s in all_services}
    if slugs:
        chosen = [by_slug[s] for s in slugs if s in by_slug]
    else:
        chosen = [s for s in all_services
                  if s["slug"] != service["slug"] and s.get("category") == service.get("category")]
    return [svc_summary(s, lang) for s in chosen[:limit]]


def related_cases_for(case, all_cases, lang, limit=3):
    slugs = case.get("relatedSlugs")
    by_slug = {c["slug"]: c for c in all_cases}
    if slugs:
        chosen = [by_slug[s] for s in slugs if s in by_slug]
    else:
        chosen = [c for c in all_cases
                  if c["slug"] != case["slug"] and c.get("industry") == case.get("industry")]
    return [case_summary(c, lang) for c in chosen[:limit]]


def team_summary(member, lang):
    """Per-language view of a team member. `name` and `photo` live on the
    document itself; `role` and `bio` (a list of paragraphs) are translated."""
    t = loc(member, lang)
    bio = t.get("bio") or []
    if isinstance(bio, str):  # tolerate one long string typed straight into the console
        bio = re.split(r"\n\s*\n", bio)
    return {
        "slug":  member["slug"],
        "name":  member.get("name", ""),
        "photo": member.get("photo", ""),
        "role":  t.get("role", ""),
        "bio":   [str(p).strip() for p in bio if str(p).strip()],
    }


def base_ctx(data, lang, active_page, path_fn):
    return dict(
        lang=lang,
        active_page=active_page,
        SITE=build_site(data, lang),
        nav=build_nav(data, lang),
        lead=build_lead(data, lang),
        lang_urls=lang_urls_for(path_fn),
    )


# ── Page generators ───────────────────────────────────────────

COUNTRY_NAMES = {"GE": "Georgia", "DE": "Germany"}


def page_region(doc, lang):
    """Target country of a language version: translations.<lang>.region, else GE (DE for the German version)."""
    code = hreflang_code(doc, lang)
    return code.split("-")[1] if "-" in code else ("DE" if lang == "de" else "GE")


def home_auto_ld(t, lang, region, url, site, image, modified):
    """Automatic Schema.org graph for the home page (used when schemaJsonLd is empty)."""
    org_id = f"{BASE_URL}/#organization"
    web_id = f"{BASE_URL}/#website"
    org = {
        "@type": "ProfessionalService", "@id": org_id, "name": "TOPSCAN", "url": BASE_URL,
        "logo": LOGO_URL, "image": image, "description": t.get("metaDescription", ""),
        "telephone": site.get("phone", ""), "email": site.get("email", ""),
        "areaServed": {"@type": "Country", "name": COUNTRY_NAMES.get(region, region)},
        "sameAs": [u for u in (site.get("social") or {}).values() if u],
        "knowsAbout": ["Aerial surveying", "Drone surveying", "Photogrammetry", "Orthophoto",
                       "Point clouds", "3D scanning", "RTK"],
    }
    org = {k: v for k, v in org.items() if v not in ("", [], None)}
    return {"@context": "https://schema.org", "@graph": [
        org,
        {"@type": "WebSite", "@id": web_id, "url": BASE_URL, "name": "TOPSCAN",
         "publisher": {"@id": org_id}, "inLanguage": SUPPORTED_LANGS},
        {"@type": "WebPage", "@id": f"{url}#webpage", "url": url, "name": t.get("seoTitle", ""),
         "description": t.get("metaDescription", ""), "inLanguage": hreflang_code({"translations": {lang: {"region": region}}}, lang),
         "isPartOf": {"@id": web_id}, "about": {"@id": org_id}, "dateModified": modified.isoformat(),
         "primaryImageOfPage": {"@type": "ImageObject", "url": image}},
    ]}


def gen_home(data):
    print("--- Home ---")
    sitemap = []
    for lang in SUPPORTED_LANGS:
        t = loc(data["page_home"], lang)
        t_en = loc(data["page_home"], "en")
        t = anglicize(t, t_en, [
            "hero.eyebrow", "industries.eyebrow", "equip.eyebrow", "results.eyebrow",
            "equip.caption", "results.terrainTag",
        ])
        footer_labels = build_footer_labels(data, lang)
        industry_services = [
            svc_summary(s, lang) for s in data["services"] if s.get("category") == "industry"
        ][:3]
        ctx = base_ctx(data, lang, "home", lambda l: f"/{l}")
        ctx["t"] = {**t, **footer_labels}
        ctx["industry_services"] = industry_services
        # ── SEO: hreflang (with country), Open Graph, JSON-LD, sitemap fields ──
        ph = data["page_home"]
        region = page_region(ph, lang)
        url = f"{BASE_URL}/{lang}"
        modified = doc_modified(ph)
        first_img = next((i.get("url") for i in (t.get("equip") or {}).get("images", []) if i.get("url")), "")
        og = og_for(t, ph, t.get("seoTitle", ""), t.get("metaDescription", ""), first_img,
                    f"{t.get('hero', {}).get('line1', '')} {t.get('hero', {}).get('line2', '')}".strip())
        og.update({"url": url, "locale": f"{lang}_{region}", "site_name": "TOPSCAN"})
        ld = parse_ld(t.get("schemaJsonLd"), f"pages/home[{lang}]") or home_auto_ld(
            t, lang, region, url, ctx["SITE"], og["image"], modified)
        ctx["hreflangs"] = hreflang_links(ph, lambda l: f"{BASE_URL}/{l}")
        ctx["terrain_videos"] = [u for u in (ph.get("terrainVideos") or []) if isinstance(u, str) and u.strip()]
        ctx["og"] = og
        ctx["ld_json"] = json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
        llms_add("Pages", "home", lang, t.get("seoTitle"), f"/{lang}", t.get("metaDescription"), modified)
        # HOME_DESIGN=v2 makes the experimental design the real home page.
        # Otherwise the current home stays as is, and (when tpl_index_v2.html exists)
        # the experiment is published next to it at /<lang>-v2 as a noindex preview.
        use_v2 = "index_v2" in T and os.environ.get("HOME_DESIGN", "v1") == "v2"
        html = T["index_v2" if use_v2 else "index"].render(**ctx)
        write(f"{OUTPUT_DIR}/{lang}.html", html)
        if "index_v2" in T and not use_v2:
            write(f"{OUTPUT_DIR}/{lang}-v2.html", T["index_v2"].render(**ctx, hv2_preview=True))
        sitemap.append({"path": f"/{lang}", "lang": lang, "hreflang": hreflang_code(ph, lang), **sitemap_extra(ph)})
    print(f"  {len(SUPPORTED_LANGS)} language(s) written")
    return sitemap


def org_node(site, desc, image, region):
    """Organization node shared by the services / service-page JSON-LD."""
    org = {
        "@type": "ProfessionalService", "@id": f"{BASE_URL}/#organization", "name": "TOPSCAN", "url": BASE_URL,
        "logo": LOGO_URL, "image": image, "description": desc,
        "telephone": site.get("phone", ""), "email": site.get("email", ""),
        "areaServed": {"@type": "Country", "name": COUNTRY_NAMES.get(region, region)},
        "sameAs": [u for u in (site.get("social") or {}).values() if u],
    }
    return {k: v for k, v in org.items() if v not in ("", [], None)}


def breadcrumb_node(items):
    """items = [(name, url), ...] -> BreadcrumbList."""
    return {"@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i, "name": n, "item": u} for i, (n, u) in enumerate(items, 1)]}


def seo_ctx(ctx, t, doc, lang, url, fallback_title, fallback_desc, image, alt, auto_ld):
    """Adds hreflangs / og / ld_json to a page context. `auto_ld(region, og_image, modified)` builds the automatic JSON-LD
    (used when translations.<lang>.schemaJsonLd is empty). Returns (region, modified)."""
    region = page_region(doc, lang)
    modified = doc_modified(doc)
    og = og_for(t, doc, fallback_title, fallback_desc, image, alt)
    og.update({"url": url, "locale": f"{lang}_{region}", "site_name": "TOPSCAN"})
    ld = parse_ld(t.get("schemaJsonLd"), f"{url}") or auto_ld(region, og["image"], modified)
    ctx["og"] = og
    ctx["ld_json"] = json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
    return region, modified


def gen_services_catalog(data):
    print("--- Services catalog ---")
    sitemap = []
    for lang in SUPPORTED_LANGS:
        t = loc(data["page_services"], lang)
        t_en = loc(data["page_services"], "en")
        t = anglicize(t, t_en, ["learnMore"])
        footer_labels = build_footer_labels(data, lang)
        services_view = [svc_summary(s, lang) for s in data["services"]]
        services_json = json.dumps([
            {
                "cat": sv["categoryLabel"], "title": sv["title"], "desc": sv["cardDesc"],
                "bullets": sv["bullets"], "href": f"{SITE_PREFIX}/{lang}/services/{sv['slug']}", "video": sv["video"],
            }
            for sv in services_view
        ], ensure_ascii=False)
        # Second list screen ("brands" panel): case studies and blog articles, interleaved
        # (newest first within each). Empty (with a warning) if neither has published documents.
        cases_v = []
        for c in data.get("cases", []):
            cs = case_summary(c, lang)
            img, vid = resolve_media(c)
            cases_v.append({"kind": "case", "title": cs["title"], "label": cs["categoryLabel"],
                            "href": f"{SITE_PREFIX}/{lang}/works/{cs['slug']}", "video": vid or cs["video"], "image": img})
        posts_v = []
        for p in data.get("posts", []):
            ps_ = post_summary(p, lang)
            posts_v.append({"kind": "post", "title": ps_["title"], "label": ps_["categoryLabel"],
                            "href": f"{SITE_PREFIX}/{lang}/blog/{ps_['slug']}", "video": ps_["video"], "image": ps_["image"]})
        latest = []
        for i in range(max(len(cases_v), len(posts_v))):
            if i < len(cases_v): latest.append(cases_v[i])
            if i < len(posts_v): latest.append(posts_v[i])
        latest = [x for x in latest if x["title"]][:8]      # skip documents without a title in this language
        if not latest:
            print(f"  ! services[{lang}]: no published cases/posts -> the second list screen will be empty "
                  f"(cases={len(data.get('cases', []))}, posts={len(data.get('posts', []))})")
        ctx = base_ctx(data, lang, "services", lambda l: f"/{l}/services")
        ctx["t"] = {**t, **footer_labels}
        ctx["services"] = services_view
        ctx["services_json"] = services_json
        ctx["latest"] = latest
        ctx["latest_json"] = json.dumps([{"video": x["video"], "image": x["image"]} for x in latest], ensure_ascii=False)
        ps = data["page_services"]
        url = f"{BASE_URL}/{lang}/services"
        home_img = data["page_home"].get("ogImage", "")

        def catalog_ld(region, image, modified, t=t, lang=lang, url=url, services_view=services_view, ctx=ctx):
            return {"@context": "https://schema.org", "@graph": [
                org_node(ctx["SITE"], t.get("metaDescription", ""), image, region),
                {"@type": "CollectionPage", "@id": f"{url}#webpage", "url": url, "name": t.get("seoTitle", ""),
                 "description": t.get("metaDescription", ""), "inLanguage": f"{lang}-{region}",
                 "dateModified": modified.isoformat(), "about": {"@id": f"{BASE_URL}/#organization"},
                 "mainEntity": {"@type": "ItemList", "itemListElement": [
                     {"@type": "ListItem", "position": i, "name": sv["title"],
                      "url": f"{BASE_URL}/{lang}/services/{sv['slug']}"} for i, sv in enumerate(services_view, 1)]}},
                breadcrumb_node([("TOPSCAN", f"{BASE_URL}/{lang}"), (ctx["nav"].get("services", "Services"), url)]),
            ]}

        _, modified = seo_ctx(ctx, t, ps, lang, url, t.get("seoTitle", ""), t.get("metaDescription", ""), home_img,
                              (t.get("seoText") or {}).get("title", ""), catalog_ld)
        ctx["hreflangs"] = hreflang_links(ps, lambda l: f"{BASE_URL}/{l}/services")
        llms_add("Pages", "services", lang, t.get("seoTitle"), f"/{lang}/services", t.get("metaDescription"), modified)
        html = T["services"].render(**ctx)
        write(f"{OUTPUT_DIR}/{lang}/services.html", html)
        sitemap.append({"path": f"/{lang}/services", "lang": lang, "hreflang": hreflang_code(ps, lang), **sitemap_extra(ps)})
    print(f"  {len(SUPPORTED_LANGS)} language(s) written")
    return sitemap


def gen_works_catalog(data):
    print("--- Works catalog ---")
    sitemap = []
    if not data["cases"]:
        print("  ! no published documents in 'cases' — skipping. Run seed_works.html once.")
        return sitemap
    ps = data["page_works"]
    home_img = data["page_home"].get("ogImage", "")
    for lang in SUPPORTED_LANGS:
        t = loc(ps, lang)
        t_en = loc(ps, "en")
        t = anglicize(t, t_en, ["learnMore"])
        footer_labels = build_footer_labels(data, lang)
        works_view = [case_summary(c, lang) for c in data["cases"]]
        # Key names (cat/title/desc/bullets/href/video) are read by the hero script in tpl_works.html.
        works_json = json.dumps([
            {
                "cat": w["categoryLabel"], "title": w["title"], "desc": w["cardDesc"],
                "bullets": w["bullets"], "href": f"{SITE_PREFIX}/{lang}/works/{w['slug']}", "video": w["video"],
            }
            for w in works_view
        ], ensure_ascii=False)
        # Last screen (the "brands" panel): links to the Services and Blog pages — services and blog
        # articles, interleaved (services in their catalog order, posts newest first). Empty (with a warning) if neither exists.
        services_v = []
        for sv_doc in data.get("services", []):
            sv = svc_summary(sv_doc, lang)
            img, vid = resolve_media(sv_doc)
            services_v.append({"kind": "service", "title": sv["title"], "label": sv["categoryLabel"],
                               "href": f"{SITE_PREFIX}/{lang}/services/{sv['slug']}", "video": vid or sv["video"], "image": img})
        posts_v = []
        for p in data.get("posts", []):
            ps_ = post_summary(p, lang)
            posts_v.append({"kind": "post", "title": ps_["title"], "label": ps_["categoryLabel"],
                            "href": f"{SITE_PREFIX}/{lang}/blog/{ps_['slug']}", "video": ps_["video"], "image": ps_["image"]})
        latest = []
        for i in range(max(len(services_v), len(posts_v))):
            if i < len(services_v): latest.append(services_v[i])
            if i < len(posts_v): latest.append(posts_v[i])
        latest = [x for x in latest if x["title"]][:8]      # skip documents without a title in this language
        if not latest:
            print(f"  ! works[{lang}]: no published services/posts -> the last list screen will be empty "
                  f"(services={len(data.get('services', []))}, posts={len(data.get('posts', []))})")
        ctx = base_ctx(data, lang, "works", lambda l: f"/{l}/works")
        ctx["t"] = {**t, **footer_labels}
        ctx["works"] = works_view
        ctx["works_json"] = works_json
        ctx["latest"] = latest
        ctx["latest_json"] = json.dumps([{"video": x["video"], "image": x["image"]} for x in latest], ensure_ascii=False)
        url = f"{BASE_URL}/{lang}/works"

        def works_ld(region, image, modified, t=t, lang=lang, url=url, works_view=works_view, ctx=ctx):
            return {"@context": "https://schema.org", "@graph": [
                org_node(ctx["SITE"], t.get("metaDescription", ""), image, region),
                {"@type": "CollectionPage", "@id": f"{url}#webpage", "url": url, "name": t.get("seoTitle", ""),
                 "description": t.get("metaDescription", ""), "inLanguage": f"{lang}-{region}",
                 "dateModified": modified.isoformat(), "about": {"@id": f"{BASE_URL}/#organization"},
                 "mainEntity": {"@type": "ItemList", "itemListElement": [
                     {"@type": "ListItem", "position": i, "name": w["title"],
                      "url": f"{BASE_URL}/{lang}/works/{w['slug']}"} for i, w in enumerate(works_view, 1)]}},
                breadcrumb_node([("TOPSCAN", f"{BASE_URL}/{lang}"), (ctx["nav"].get("works", "Works"), url)]),
            ]}

        _, modified = seo_ctx(ctx, t, ps, lang, url, t.get("seoTitle", ""), t.get("metaDescription", ""), home_img,
                              (t.get("seoText") or {}).get("title", ""), works_ld)
        ctx["hreflangs"] = hreflang_links(ps, lambda l: f"{BASE_URL}/{l}/works")
        llms_add("Pages", "works", lang, t.get("seoTitle"), f"/{lang}/works", t.get("metaDescription"), modified)
        html = T["works"].render(**ctx)
        write(f"{OUTPUT_DIR}/{lang}/works.html", html)
        sitemap.append({"path": f"/{lang}/works", "lang": lang, "hreflang": hreflang_code(ps, lang), **sitemap_extra(ps)})
    print(f"  {len(SUPPORTED_LANGS)} language(s) written ({len(data['cases'])} case(s))")
    return sitemap


# Generic section copy for the case-detail page. Case documents only carry
# each section's `eyebrow` (translated per case, forced to English below —
# same "badge text stays English" rule as included.eyebrow/process.eyebrow
# on the offer page) plus the actual data; the H2 wording is identical on
# every case, so — like relatedEyebrow/relatedTitle/learnMore on the offer
# page — it lives here as a plain constant rather than in Firestore.
# File-format legend shown under the deliverables of every case page. It used to live in pages/works
# (translations.<lang>.deliverablesLegend); it is static text, so it is now kept here and no longer edited in the admin.
# A deliverablesLegend still present in the database wins over these defaults.
DELIVERABLES_LEGEND = {
    "en": {
        "las_e57": {
            "label": "Dense point cloud",
            "ext": ".LAS / .E57",
            "desc": "For direct processing in Revit, Civil 3D and ArchiCAD."
        },
        "tif": {
            "label": "Orthomosaic / DTM",
            "ext": ".TIF",
            "desc": "High-resolution GeoTIFF orthophoto and terrain model."
        },
        "dxf_dwg": {
            "label": "Vector plan",
            "ext": ".DXF / .DWG",
            "desc": "Contours, breaklines and the as-built drawing."
        },
        "geojson": {
            "label": "GIS vector data",
            "ext": ".GeoJSON",
            "desc": "Attributed layers for GIS systems."
        },
        "obj_gltf": {
            "label": "Textured 3D model",
            "ext": ".OBJ / .gLTF",
            "desc": "For presentations and web viewers."
        },
        "report": {
            "label": "Report & volume sheet",
            "ext": "PDF / XLSX",
            "desc": "Earthwork or area calculations, ready for stakeholders."
        }
    },
    "ru": {
        "las_e57": {
            "label": "Плотное облако точек",
            "ext": ".LAS / .E57",
            "desc": "Для прямой обработки в Revit, Civil 3D и ArchiCAD."
        },
        "tif": {
            "label": "Ортофотоплан / ЦМР",
            "ext": ".TIF",
            "desc": "Сверхчёткий ортофотоплан и модель рельефа в GeoTIFF."
        },
        "dxf_dwg": {
            "label": "Векторный чертёж",
            "ext": ".DXF / .DWG",
            "desc": "Горизонтали, бровки и исполнительный чертёж."
        },
        "geojson": {
            "label": "Векторные ГИС-данные",
            "ext": ".GeoJSON",
            "desc": "Атрибутивные слои для ГИС-систем."
        },
        "obj_gltf": {
            "label": "Текстурированная 3D-модель",
            "ext": ".OBJ / .gLTF",
            "desc": "Для презентаций и веб-визуализации."
        },
        "report": {
            "label": "Отчёт и ведомость объёмов",
            "ext": "PDF / XLSX",
            "desc": "Расчёт объёмов или площадей, готовый для заказчика."
        }
    },
    "ka": {
        "las_e57": {
            "label": "მკვრივი წერტილოვანი ღრუბელი",
            "ext": ".LAS / .E57",
            "desc": "Revit, Civil 3D და ArchiCAD-ში პირდაპირი დამუშავებისთვის."
        },
        "tif": {
            "label": "ორთოფოტო / რელიეფის მოდელი",
            "ext": ".TIF",
            "desc": "მაღალხარისხოვანი GeoTIFF ორთოფოტო და რელიეფის მოდელი."
        },
        "dxf_dwg": {
            "label": "ვექტორული ნახაზი",
            "ext": ".DXF / .DWG",
            "desc": "ჰორიზონტალები, ბრტყელები და აღსრულების ნახაზი."
        },
        "geojson": {
            "label": "ვექტორული GIS მონაცემები",
            "ext": ".GeoJSON",
            "desc": "ატრიბუტული ფენები GIS სისტემებისთვის."
        },
        "obj_gltf": {
            "label": "ტექსტურირებული 3D მოდელი",
            "ext": ".OBJ / .gLTF",
            "desc": "პრეზენტაციებისა და ვებ-ვიზუალიზაციისთვის."
        },
        "report": {
            "label": "ანგარიში და მოცულობის ვედომოსტი",
            "ext": "PDF / XLSX",
            "desc": "მოცულობის ან ფართობის გაანგარიშება, მზად წარსადგენად."
        }
    },
    "de": {
        "las_e57": {
            "label": "Dichte Punktwolke",
            "ext": ".LAS / .E57",
            "desc": "Zur direkten Weiterverarbeitung in Revit, Civil 3D und ArchiCAD."
        },
        "tif": {
            "label": "Orthofoto / DGM",
            "ext": ".TIF",
            "desc": "Hochauflösendes GeoTIFF-Orthofoto und Geländemodell."
        },
        "dxf_dwg": {
            "label": "Vektorplan",
            "ext": ".DXF / .DWG",
            "desc": "Höhenlinien, Böschungskanten und Bestandsplan."
        },
        "geojson": {
            "label": "GIS-Vektordaten",
            "ext": ".GeoJSON",
            "desc": "Attributierte Layer für GIS-Systeme."
        },
        "obj_gltf": {
            "label": "Texturiertes 3D-Modell",
            "ext": ".OBJ / .gLTF",
            "desc": "Für Präsentationen und Web-Viewer."
        },
        "report": {
            "label": "Bericht & Massenermittlung",
            "ext": "PDF / XLSX",
            "desc": "Erdmassen- oder Flächenberechnung, präsentationsfertig."
        }
    }
}


CASE_SECTION_DEFAULTS = {
    "challengeTitle":     "Site & Client",
    "requiredAccuracy":   "Required accuracy",
    "flightParamsTitle":  "Flight Parameters",
    "accuracyQaTitle":    "Accuracy QA/QC",
    "deliverablesEyebrow": "Deliverables",
    "deliverablesTitle":  "What You Get",
    "businessValueTitle": "Business Value",
    "relatedEyebrow":     "See Also",
    "relatedTitle":       "Related Cases",
}


def gen_case_detail(data):
    print("--- Case (works) detail pages ---")
    sitemap = []
    count = 0
    works_t_en = loc(data["page_works"], "en")
    for case in data["cases"]:
        slug = case["slug"]
        for lang in SUPPORTED_LANGS:
            case_t = loc(case, lang)
            case_t_en = loc(case, "en")
            case_t = anglicize(case_t, case_t_en, [
                "challenge.eyebrow", "flightParams.eyebrow", "accuracyQa.eyebrow",
                "businessValue.eyebrow",
            ])
            footer_labels = build_footer_labels(data, lang)
            works_t = loc(data["page_works"], lang)
            # hudStats (area/turnaround/accuracy) comes straight from the
            # doc; equipment + RTK status are top-level, non-translated
            # fields (same "instrument name" nature as service.video), so
            # they're appended here as two more ready-made stat entries
            # instead of asking every case document to repeat them 4x.
            hud_stats = list(case_t.get("hudStats") or [])
            hud_stats.append({"value": case.get("equipment", ""), "label": "Equipment"})
            hud_stats.append({
                "value": "RTK FIX · ON" if case.get("rtkFix") else "RTK FIX · OFF",
                "label": "Survey status",
            })
            t = {
                **case_t,
                **footer_labels,
                "industryLabel": case_industry_label(case, lang),
                # Same non-localized-breadcrumb rule as the offer page.
                "breadcrumbTitle": case_t_en.get("shortTag") or case_t_en.get("title", ""),
                "hudStats": hud_stats,
                "deliverablesLegend": works_t.get("deliverablesLegend") or DELIVERABLES_LEGEND.get(lang) or DELIVERABLES_LEGEND["en"],
                "learnMore": case_t.get("learnMore") or works_t_en.get("learnMore") or "View case study",
                **CASE_SECTION_DEFAULTS,
            }
            ctx = base_ctx(data, lang, "works", lambda l, slug=slug: f"/{l}/works/{slug}")
            ctx["t"] = t
            ctx["case"] = {
                "slug": slug,
                "video": case.get("video", ""),
                "coords": case.get("coords", {}),
                "equipment": case.get("equipment", ""),
                "rtkFix": bool(case.get("rtkFix")),
                "deliverables": case.get("deliverables", []),
            }
            ctx["related_cases"] = related_cases_for(case, data["cases"], lang)
            llms_add("Works", slug, lang, case_t.get("title"), f"/{lang}/works/{slug}",
                     case_t.get("metaDescription") or case_t.get("cardDesc"), doc_modified(case))
            html = T["cases"].render(**ctx)
            write(f"{OUTPUT_DIR}/{lang}/works/{slug}.html", html)
            sitemap.append({"path": f"/{lang}/works/{slug}", "lang": lang})
            count += 1
    if not data["cases"]:
        print("  ! no published documents in 'cases' — skipping.")
    else:
        print(f"  {count} page(s) written ({len(data['cases'])} cases x {len(SUPPORTED_LANGS)} langs)")
    return sitemap


def gen_offers(data):
    print("--- Service (offer) pages ---")
    sitemap = []
    count = 0
    for service in data["services"]:
        slug = service["slug"]
        for lang in SUPPORTED_LANGS:
            svc_t = loc(service, lang)
            svc_t_en = loc(service, "en")
            svc_t = anglicize(svc_t, svc_t_en, [
                "included.eyebrow", "process.eyebrow", "results.eyebrow", "relatedEyebrow",
                "learnMore", "results.terrainTag",
            ])
            footer_labels = build_footer_labels(data, lang)
            catalog_t_en = loc(data["page_services"], "en")
            t = {
                **svc_t,
                **footer_labels,
                "categoryLabel": category_label(service, lang),
                # Item 3/7: the breadcrumb's last segment is intentionally NOT
                # localized (client request), which also sidesteps mobile
                # layout breakage from long untranslatable compound words.
                "breadcrumbTitle": svc_t_en.get("title", ""),
                # Item 2: hard English fallbacks so the "related services"
                # heading and each card's CTA never render blank just
                # because a service document doesn't set these fields.
                "relatedEyebrow": svc_t.get("relatedEyebrow") or "See Also",
                "relatedTitle": svc_t.get("relatedTitle") or "Related Services",
                "learnMore": svc_t.get("learnMore") or catalog_t_en.get("learnMore") or "Learn more",
            }
            ctx = base_ctx(data, lang, "services", lambda l, slug=slug: f"/{l}/services/{slug}")
            ctx["t"] = t
            ctx["service"] = {"slug": slug, "video": service.get("video", "")}
            ctx["related_services"] = related_for(service, data["services"], lang)
            url = f"{BASE_URL}/{lang}/services/{slug}"
            desc = svc_t.get("metaDescription") or svc_t.get("cardDesc", "")
            title = svc_t.get("title", "")
            home_img = data["page_home"].get("ogImage", "")

            def offer_ld(region, image, modified, t=t, lang=lang, url=url, desc=desc, title=title, ctx=ctx, slug=slug):
                return {"@context": "https://schema.org", "@graph": [
                    org_node(ctx["SITE"], "", image, region),
                    {"@type": "Service", "@id": f"{url}#service", "name": title, "description": desc, "url": url,
                     "serviceType": t.get("categoryLabel", ""), "inLanguage": f"{lang}-{region}", "image": image,
                     "provider": {"@id": f"{BASE_URL}/#organization"},
                     "areaServed": {"@type": "Country", "name": COUNTRY_NAMES.get(region, region)}},
                    breadcrumb_node([("TOPSCAN", f"{BASE_URL}/{lang}"),
                                     (ctx["nav"].get("services", "Services"), f"{BASE_URL}/{lang}/services"), (title, url)]),
                ]}

            _, modified = seo_ctx(ctx, svc_t, service, lang, url, svc_t.get("seoTitle") or title,
                                  desc, home_img, title, offer_ld)
            ctx["hreflangs"] = hreflang_links(service, lambda l, slug=slug: f"{BASE_URL}/{l}/services/{slug}")
            llms_add("Services", slug, lang, title, f"/{lang}/services/{slug}", desc, modified)
            html = T["offer"].render(**ctx)
            write(f"{OUTPUT_DIR}/{lang}/services/{slug}.html", html)
            sitemap.append({"path": f"/{lang}/services/{slug}", "lang": lang, "hreflang": hreflang_code(service, lang),
                            **sitemap_extra(service)})
            count += 1
    print(f"  {count} page(s) written ({len(data['services'])} services x {len(SUPPORTED_LANGS)} langs)")
    return sitemap


def gen_about(data):
    print("--- About ---")
    sitemap = []
    if not data["page_about"]:
        print("  ! pages/about not found in Firestore — skipping. Run seed_about.html once.")
        return sitemap
    # Intro video: pages/about.video, else the first home-hero video.
    hero_videos = data["settings"].get("heroVideos") or []
    intro_video = data["page_about"].get("video") or (hero_videos[0] if hero_videos else "")
    for lang in SUPPORTED_LANGS:
        t = loc(data["page_about"], lang)
        t_en = loc(data["page_about"], "en")
        # Eyebrow / badge text is intentionally NOT localized (client request).
        t = anglicize(t, t_en, ["eyebrow", "memberEyebrow"])
        footer_labels = build_footer_labels(data, lang)
        team_view = [team_summary(m, lang) for m in data["team"]]
        # A stat value of "{team_count}" is replaced with the number of
        # published members, so it stays right as people are added/removed.
        t["stats"] = [
            {**s, "value": str(s.get("value", "")).replace("{team_count}", str(len(team_view)))}
            for s in (t.get("stats") or [])
        ]
        ctx = base_ctx(data, lang, "about", lambda l: f"/{l}/about")
        ctx["t"] = {**t, **footer_labels}
        ctx["intro_video"] = intro_video
        ctx["team"] = team_view
        llms_add("Pages", "about", lang, t.get("seoTitle"), f"/{lang}/about", t.get("metaDescription"))
        html = T["about"].render(**ctx)
        write(f"{OUTPUT_DIR}/{lang}/about.html", html)
        sitemap.append({"path": f"/{lang}/about", "lang": lang})
    print(f"  {len(SUPPORTED_LANGS)} language(s) written ({len(data['team'])} team member(s))")
    return sitemap


# ── Blog ──────────────────────────────────────────────────────
# Firestore shape (see seed_blog.html):
#   pages/blog          translations.<lang>: seoTitle, metaDescription, eyebrow, title,
#                       subtitle + UI strings (readMore, minRead, tocTitle, ...)
#   posts/{slug}        slug, status, order, publishedAt ("YYYY-MM-DD"), updatedAt,
#                       category, author, video | image, relatedSlugs,
#                       translations.<lang>: title, shortTag, seoTitle, metaDescription,
#                       excerpt, categoryLabel, body[]  (blocks: h2 h3 p ul ol quote callout)

MONTHS = {
    "en": ["January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"],
    "de": ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August",
           "September", "Oktober", "November", "Dezember"],
    "ru": ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
           "сентября", "октября", "ноября", "декабря"],
    "ka": ["იანვარი", "თებერვალი", "მარტი", "აპრილი", "მაისი", "ივნისი", "ივლისი", "აგვისტო",
           "სექტემბერი", "ოქტომბერი", "ნოემბერი", "დეკემბერი"],
}

# English fallbacks so the blog never renders blank if pages/blog is missing
# or a language doesn't set a given string.
BLOG_UI_DEFAULTS = {
    "seoTitle": "Blog — TOPSCAN | Aerial Surveying Articles",
    "metaDescription": "Practical articles on drone surveying, RTK accuracy, volume measurement and survey deliverables.",
    "eyebrow": "Blog",
    "title": "Aerial Surveying, Explained",
    "subtitle": "Practical notes from the field: accuracy, methods and the data you actually receive.",
    "allPosts": "All articles",
    "readMore": "Read article",
    "minRead": "{n} min read",
    "emptyTitle": "Articles are coming soon",
    "emptyText": "We are preparing the first publications. Check back shortly.",
    "backToBlog": "All articles",
    "tocTitle": "In this article",
    "shareTitle": "Share",
    "byAuthor": "By",
    "relatedEyebrow": "Keep reading",
    "relatedTitle": "More articles",
    "ctaTitle": "Planning a survey?",
    "ctaText": "Describe your site and we will propose a flight plan and the right deliverables.",
    "ctaButton": "Request a test flight",
}


def parse_date(value):
    """Accepts 'YYYY-MM-DD', ISO datetime strings, datetime/date and Firestore
    Timestamps (which arrive as datetime). Returns a date or None."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def fmt_date(d, lang):
    if not d:
        return ""
    m = MONTHS.get(lang, MONTHS["en"])[d.month - 1]
    if lang == "en":
        return f"{m} {d.day}, {d.year}"
    if lang == "de":
        return f"{d.day}. {m} {d.year}"
    return f"{d.day} {m} {d.year}"


IMG_EXT = re.compile(r"\.(png|jpe?g|webp|gif|avif|svg)(\?.*)?$", re.I)
VID_EXT = re.compile(r"\.(mp4|webm|mov|m4v)(\?.*)?$", re.I)


def resolve_media(doc):
    """Main image / video from the `media` list (one URL per line in the admin);
    falls back to the legacy `image` / `video` fields when `media` is empty."""
    media = [str(m).strip() for m in (doc.get("media") or []) if str(m).strip()]
    img = (next((m for m in media if IMG_EXT.search(m)), "")
           or next((m for m in media if not VID_EXT.search(m)), "")
           or doc.get("image", ""))
    vid = next((m for m in media if VID_EXT.search(m)), "") or doc.get("video", "")
    return img, vid


def hreflang_code(doc, lang):
    """'ka' or 'ka-GE' when translations.<lang>.region is a 2-letter code."""
    r = str(((doc.get("translations") or {}).get(lang) or {}).get("region", "")).strip().upper()
    return f"{lang}-{r}" if re.fullmatch(r"[A-Z]{2}", r) else lang


def hreflang_links(doc, url_fn):
    links = [{"code": hreflang_code(doc, l), "url": url_fn(l)} for l in SUPPORTED_LANGS]
    links.append({"code": "x-default", "url": url_fn("en")})
    return links


def sitemap_extra(doc):
    """lastmod / changefreq / priority from the document's Sitemap fields."""
    out = {"lastmod": doc_modified(doc).isoformat()}
    cf = str(doc.get("sitemapChangefreq") or "").strip().lower()
    if cf in ("always", "hourly", "daily", "weekly", "monthly", "yearly", "never"):
        out["changefreq"] = cf
    try:
        pr = float(doc.get("sitemapPriority"))
        if 0 <= pr <= 1:
            out["priority"] = pr
    except (TypeError, ValueError):
        pass
    return out


def parse_ld(value, label=""):
    """Custom Schema.org JSON-LD typed in the admin (string). None if empty/invalid."""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return json.loads(value)
    except ValueError as e:
        print(f"  ! invalid schemaJsonLd {label}: {e} — using auto-generated")
        return None


def og_for(t, doc, fallback_title, fallback_desc, image, alt=""):
    return {
        "title": t.get("ogTitle") or t.get("seoTitle") or fallback_title,
        "description": t.get("ogDescription") or t.get("metaDescription") or fallback_desc,
        "image": doc.get("ogImage") or image or LOGO_URL,
        "alt": t.get("ogImageAlt") or alt,
    }


def blog_ui(data, lang):
    return {**BLOG_UI_DEFAULTS, **loc(data["page_blog"], "en"), **loc(data["page_blog"], lang)}


# ── Article body as HTML typed into the admin ─────────────────
# The admin has no login, so the HTML is sanitised before it reaches the
# page: only the tags/attributes below survive, scripts/iframes/on* handlers
# and javascript: links are dropped. <h2> headings get ids (s1, s2…) and feed
# the table of contents.
_ALLOWED_TAGS = {"p", "h2", "h3", "h4", "ul", "ol", "li", "a", "strong", "b", "em", "i", "u", "s", "mark",
                 "small", "sup", "sub", "code", "pre", "blockquote", "cite", "br", "hr", "img", "figure",
                 "figcaption", "table", "thead", "tbody", "tr", "th", "td", "div", "span"}
_VOID_TAGS = {"br", "hr", "img"}
_DROP_CONTENT = {"script", "style", "iframe", "object", "embed", "noscript", "template", "textarea", "svg", "math"}
_ATTRS = {"a": {"href", "title", "target", "rel"}, "img": {"src", "alt", "title", "width", "height", "loading"},
          "th": {"colspan", "rowspan"}, "td": {"colspan", "rowspan"}}
_GLOBAL_ATTRS = {"class"}
_URL_OK = re.compile(r"^(https?://|/|#|mailto:|tel:)", re.I)


class _Sanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.stack, self.toc = [], [], []
        self.skip = 0
        self.h2_n = 0
        self.h2_buf = None

    def handle_starttag(self, tag, attrs):
        if tag in _DROP_CONTENT:
            self.skip += 1
            return
        if self.skip or tag not in _ALLOWED_TAGS:
            return
        parts = []
        if tag == "h2":
            self.h2_n += 1
            parts.append(f' id="s{self.h2_n}"')
            self.h2_buf = []
        allowed = _ATTRS.get(tag, set()) | _GLOBAL_ATTRS
        has_blank = False
        for name, val in attrs:
            name = (name or "").lower()
            val = val or ""
            if name not in allowed:
                continue
            if name in ("href", "src"):
                clean = re.sub(r"[\x00-\x20]+", "", val)
                if not _URL_OK.match(clean):
                    continue
            if name == "target":
                if val != "_blank":
                    continue
                has_blank = True
            if name == "class":
                val = re.sub(r"[^\w\- ]", "", val)
            parts.append(f' {name}="{html_escape(val, quote=True)}"')
        if has_blank:
            parts.append(' rel="noopener"')
        self.out.append(f"<{tag}{''.join(parts)}>")
        if tag not in _VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS and tag in _ALLOWED_TAGS and not self.skip:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in _DROP_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or tag not in self.stack:
            return
        while self.stack:
            top = self.stack.pop()
            self.out.append(f"</{top}>")
            if top == "h2" and self.h2_buf is not None:
                self.toc.append({"id": f"s{self.h2_n}", "text": "".join(self.h2_buf).strip()})
                self.h2_buf = None
            if top == tag:
                break

    def handle_data(self, data):
        if self.skip:
            return
        if self.h2_buf is not None:
            self.h2_buf.append(data)
        self.out.append(html_escape(data, quote=False))

    def result(self):
        while self.stack:
            self.out.append(f"</{self.stack.pop()}>")
        return "".join(self.out)


def sanitize_body_html(raw):
    p = _Sanitizer()
    p.feed(raw)
    p.close()
    return p.result(), [t for t in p.toc if t["text"]]


def build_body(blocks):
    """Normalise the `body` array into render-ready blocks + a table of contents.
    Plain text only — Jinja autoescape handles the rest (no raw HTML from Firestore)."""
    if isinstance(blocks, str) and re.search(r"<\s*[a-zA-Z][^>]*>", blocks):
        clean, toc = sanitize_body_html(blocks)
        return ([{"type": "html", "html": clean}] if clean.strip() else []), toc
    if isinstance(blocks, str):   # plain text without tags: blank line = new paragraph
        blocks = [{"type": "p", "text": x} for x in re.split(r"\n\s*\n", blocks) if x.strip()]
    out, toc, n = [], [], 0
    for b in blocks or []:
        if isinstance(b, str):
            b = {"type": "p", "text": b}
        kind = b.get("type", "p")
        if kind in ("ul", "ol"):
            items = [str(i).strip() for i in (b.get("items") or []) if str(i).strip()]
            if items:
                out.append({"type": kind, "items": items})
        elif kind in ("h2", "h3", "p", "quote", "callout"):
            text = str(b.get("text", "")).strip()
            if not text:
                continue
            blk = {"type": kind, "text": text, "cite": str(b.get("cite", "")).strip()}
            if kind == "h2":
                n += 1
                blk["id"] = f"s{n}"
                toc.append({"id": blk["id"], "text": text})
            out.append(blk)
    return out, toc


def reading_minutes(body):
    words = 0
    for b in body:
        if b.get("type") == "html":
            words += len(re.sub(r"<[^>]+>", " ", b["html"]).split())
        else:
            words += len(" ".join(b.get("items", [])).split()) if "items" in b else len(b.get("text", "").split())
    return max(1, round(words / 200))


def post_category_label(post):
    # Badge text stays English on every language version (same client rule as services/cases).
    t_en = loc(post, "en")
    return t_en.get("categoryLabel") or str(post.get("category", "")).replace("-", " ").title()


def post_summary(post, lang):
    t = loc(post, lang)
    t_en = (post.get("translations") or {}).get("en") or {}
    d = parse_date(post.get("publishedAt"))
    body, _ = build_body(t.get("body"))
    img, vid = resolve_media(post)
    # Some posts are not fully filled in every language (no title / excerpt / shortTag): fall back to the
    # page heading (h1) and the meta description of the same language, then to English.
    title = t.get("title") or t.get("h1") or t_en.get("title") or t_en.get("h1") or ""
    return {
        "slug": post["slug"],
        "title": title,
        "excerpt": t.get("excerpt") or t.get("metaDescription") or t_en.get("excerpt") or t_en.get("metaDescription") or "",
        "subtitle": t.get("subtitle", ""),
        "categoryLabel": post_category_label(post),
        # one hero-list column per category; "Guides" / " guides" etc. are the same column
        "catKey": (str(post.get("category") or post_category_label(post))).strip().lower(),
        "shortTag": t.get("shortTag") or title or t_en.get("shortTag") or "",
        "dateISO": d.isoformat() if d else "",
        "dateText": fmt_date(d, lang),
        "readingTime": t.get("readingTime") or reading_minutes(body),
        "video": vid,
        "image": img,
        "imageAlt": t.get("mainImageAlt") or t.get("title", ""),
    }


def related_posts_for(post, all_posts, lang, limit=3):
    by_slug = {p["slug"]: p for p in all_posts}
    slugs = post.get("relatedSlugs")
    if slugs:
        chosen = [by_slug[s] for s in slugs if s in by_slug and s != post["slug"]]
    else:
        others = [p for p in all_posts if p["slug"] != post["slug"]]
        same = [p for p in others if p.get("category") == post.get("category")]
        chosen = same + [p for p in others if p not in same]
    return [post_summary(p, lang) for p in chosen[:limit]]


def gen_privacy(data):
    """Privacy policy: pages/privacy (translations.<lang>.{h1, updated, body, seoTitle, metaDescription}).
    Linked from the footer and from the lead form (/<lang>/privacy)."""
    print("--- Privacy policy ---")
    sitemap = []
    doc = data["page_privacy"]
    if not doc or "legal" not in T:
        print("  ! pages/privacy or tpl_legal.html missing — skipping. Open seed_legal.html once.")
        return sitemap
    for lang in SUPPORTED_LANGS:
        t = loc(doc, lang)
        body, toc = build_body(t.get("body") or "")
        ctx = base_ctx(data, lang, "privacy", lambda l: f"/{l}/privacy")
        ctx["t"] = {**t, **build_footer_labels(data, lang)}
        ctx["page"] = {"h1": t.get("h1", ""), "updated": t.get("updated", ""), "body": body}
        ctx["hreflangs"] = hreflang_links(doc, lambda l: f"{BASE_URL}/{l}/privacy")
        ctx["canonical"] = f"{BASE_URL}/{lang}/privacy"
        ctx["og"] = og_for(t, doc, t.get("seoTitle", ""), t.get("metaDescription", ""), "")
        llms_add("Pages", "privacy", lang, t.get("seoTitle"), f"/{lang}/privacy", t.get("metaDescription"))
        write(f"{OUTPUT_DIR}/{lang}/privacy.html", T["legal"].render(**ctx))
        sitemap.append({"path": f"/{lang}/privacy", "lang": lang, "hreflang": hreflang_code(doc, lang),
                        "changefreq": "yearly", "priority": 0.3})
    print(f"  {len(SUPPORTED_LANGS)} language(s) written")
    return sitemap


def gen_blog_catalog(data):
    print("--- Blog catalog ---")
    sitemap = []
    pb = data["page_blog"]
    home_img = data["page_home"].get("ogImage", "")
    for lang in SUPPORTED_LANGS:
        ui = blog_ui(data, lang)
        footer_labels = build_footer_labels(data, lang)
        posts_view = [post_summary(p, lang) for p in data["posts"]]
        # The hero list has one column per category: keep the members of a category next to each other
        # (stable sort: newest first inside a group) so the numbering and the autoplay order follow the columns.
        order = []
        for p in posts_view:
            if p["catKey"] not in order:
                order.append(p["catKey"])
        posts_view.sort(key=lambda p: order.index(p["catKey"]))
        # Key names (cat/title/desc/href/video) are read by the hero script in tpl_blog.html.
        posts_json = json.dumps([
            {"cat": p["categoryLabel"], "title": p["title"], "desc": p["excerpt"], "bullets": [],
             "href": f"{SITE_PREFIX}/{lang}/blog/{p['slug']}", "video": p["video"]}
            for p in posts_view
        ], ensure_ascii=False)
        # Last screen (the "brands" panel): links to the Services and Works pages — services and case studies,
        # interleaved (services in their catalog order, cases in theirs). Empty (with a warning) if neither exists.
        services_v = []
        for sv_doc in data.get("services", []):
            sv = svc_summary(sv_doc, lang)
            img, vid = resolve_media(sv_doc)
            services_v.append({"kind": "service", "title": sv["title"], "label": sv["categoryLabel"],
                               "href": f"{SITE_PREFIX}/{lang}/services/{sv['slug']}", "video": vid or sv["video"], "image": img})
        cases_v = []
        for c_doc in data.get("cases", []):
            cv = case_summary(c_doc, lang)
            img, vid = resolve_media(c_doc)
            cases_v.append({"kind": "case", "title": cv["shortTag"] or cv["title"], "label": cv["categoryLabel"],
                            "href": f"{SITE_PREFIX}/{lang}/works/{cv['slug']}", "video": vid or cv["video"], "image": img})
        latest = []
        for i in range(max(len(services_v), len(cases_v))):
            if i < len(services_v): latest.append(services_v[i])
            if i < len(cases_v): latest.append(cases_v[i])
        latest = [x for x in latest if x["title"]][:8]
        if not latest:
            print(f"  ! blog[{lang}]: no published services/cases -> the last list screen will be empty "
                  f"(services={len(data.get('services', []))}, cases={len(data.get('cases', []))})")
        ctx = base_ctx(data, lang, "blog", lambda l: f"/{l}/blog")
        ctx["t"] = {**ui, **footer_labels}
        ctx["ui"] = ui
        ctx["posts"] = posts_view
        ctx["posts_json"] = posts_json
        ctx["latest"] = latest
        ctx["latest_json"] = json.dumps([{"video": x["video"], "image": x["image"]} for x in latest], ensure_ascii=False)
        url = f"{BASE_URL}/{lang}/blog"

        def blog_ld(region, image, modified, ui=ui, lang=lang, url=url, posts_view=posts_view, ctx=ctx):
            return {"@context": "https://schema.org", "@graph": [
                org_node(ctx["SITE"], ui.get("metaDescription", ""), image, region),
                {"@type": "Blog", "@id": f"{url}#webpage", "url": url, "name": ui.get("seoTitle", ""),
                 "description": ui.get("metaDescription", ""), "inLanguage": f"{lang}-{region}",
                 "dateModified": modified.isoformat(), "publisher": {"@id": f"{BASE_URL}/#organization"},
                 "blogPost": [{"@type": "BlogPosting", "headline": p["title"], "url": f"{BASE_URL}/{lang}/blog/{p['slug']}",
                               **({"datePublished": p["dateISO"]} if p["dateISO"] else {})} for p in posts_view]},
                breadcrumb_node([("TOPSCAN", f"{BASE_URL}/{lang}"), (ctx["nav"].get("blog", "Blog"), url)]),
            ]}

        _, modified = seo_ctx(ctx, ui, pb, lang, url, ui.get("seoTitle", ""), ui.get("metaDescription", ""), home_img,
                              (ui.get("seoText") or {}).get("title", ""), blog_ld)
        ctx["hreflangs"] = hreflang_links(pb, lambda l: f"{BASE_URL}/{l}/blog")
        llms_add("Pages", "blog", lang, ui.get("seoTitle"), f"/{lang}/blog", ui.get("metaDescription"), modified)
        write(f"{OUTPUT_DIR}/{lang}/blog.html", T["blog"].render(**ctx))
        sitemap.append({"path": f"/{lang}/blog", "lang": lang, "hreflang": hreflang_code(pb, lang), **sitemap_extra(pb)})
    print(f"  {len(SUPPORTED_LANGS)} language(s) written ({len(data['posts'])} post(s))")
    return sitemap


def gen_post_detail(data):
    print("--- Blog post pages ---")
    sitemap = []
    count = 0
    for post in data["posts"]:
        slug = post["slug"]
        for lang in SUPPORTED_LANGS:
            post_t = loc(post, lang)
            post_t_en = loc(post, "en")
            ui = blog_ui(data, lang)
            footer_labels = build_footer_labels(data, lang)
            body, toc = build_body(post_t.get("body"))
            summary = post_summary(post, lang)
            post_url = f"{BASE_URL}/{lang}/blog/{slug}"
            upd = parse_date(post.get("updatedAt")) or parse_date(post.get("publishedAt"))
            auto_ld = {
                "@context": "https://schema.org",
                "@type": "BlogPosting",
                "headline": post_t.get("title", ""),
                "description": post_t.get("metaDescription") or post_t.get("excerpt", ""),
                "inLanguage": lang,
                "mainEntityOfPage": post_url,
                "author": {"@type": "Organization", "name": post.get("author") or "TOPSCAN"},
                "publisher": {"@type": "Organization", "name": "TOPSCAN",
                              "logo": {"@type": "ImageObject", "url": LOGO_URL}},
            }
            if summary["dateISO"]:
                auto_ld["datePublished"] = summary["dateISO"]
                auto_ld["dateModified"] = (doc_modified(post) if post.get("lastModified") else (upd or doc_modified(post))).isoformat()
            if summary["image"]:
                auto_ld["image"] = summary["image"]
            ld = parse_ld(post_t.get("schemaJsonLd"), f"posts/{slug}[{lang}]") or auto_ld
            t = {
                **post_t,
                **footer_labels,
                "seoTitle": post_t.get("seoTitle") or post_t.get("title", ""),
                "metaDescription": post_t.get("metaDescription") or post_t.get("excerpt", ""),
                "h1": post_t.get("h1") or post_t.get("title", ""),
                # Breadcrumb's last segment stays English / short (same rule as offers & cases).
                "breadcrumbTitle": post_t_en.get("shortTag") or post_t_en.get("title", ""),
            }
            ctx = base_ctx(data, lang, "blog", lambda l, slug=slug: f"/{l}/blog/{slug}")
            ctx["t"] = t
            ctx["ui"] = ui
            ctx["post"] = {**summary, "author": post.get("author") or "TOPSCAN"}
            ctx["post_url"] = post_url
            ctx["share"] = {
                "url":   quote(post_url, safe=""),
                "title": quote(post_t.get("title", ""), safe=""),
                "both":  quote(f"{post_t.get('title', '')} {post_url}", safe=""),
            }
            ctx["body"] = body
            ctx["toc"] = toc
            ctx["related_posts"] = related_posts_for(post, data["posts"], lang)
            ctx["ld_json"] = json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
            ctx["hreflangs"] = hreflang_links(post, lambda l, slug=slug: f"{BASE_URL}/{l}/blog/{slug}")
            ctx["og"] = og_for(post_t, post, t["seoTitle"], t["metaDescription"], summary["image"], summary["imageAlt"])
            llms_add("Blog", slug, lang, post_t.get("title"), f"/{lang}/blog/{slug}",
                     post_t.get("metaDescription") or post_t.get("excerpt"), doc_modified(post))
            write(f"{OUTPUT_DIR}/{lang}/blog/{slug}.html", T["post"].render(**ctx))
            sitemap.append({"path": f"/{lang}/blog/{slug}", "lang": lang,
                            "hreflang": hreflang_code(post, lang), **sitemap_extra(post)})
            count += 1
    if not data["posts"]:
        print("  ! no published documents in 'posts' — run seed_blog.html once.")
    else:
        print(f"  {count} page(s) written ({len(data['posts'])} posts x {len(SUPPORTED_LANGS)} langs)")
    return sitemap


def gen_trailing_slash_redirect():
    """Item 3: redirect any URL that ends with a trailing slash to the
    same URL without it, for every page on the site.

    Static hosts (GitHub Pages and similar) don't support server-side
    rewrite rules, and since pages are written as flat .html files
    (see gen_home / gen_services_catalog / gen_offers), a path with a
    trailing slash no longer matches any file at all — it falls
    through to 404.html. This turns that fallback into the redirect:
    strip the trailing slash and send the browser to the real page.
    A path that isn't just a stray trailing slash (a genuine 404) is
    sent to the home page instead of showing a dead end.
    """
    home = f"{SITE_PREFIX}/en"
    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<title>Redirecting…</title>
<script>
(function () {{
  var path = window.location.pathname;
  if (path.length > 1 && path.charAt(path.length - 1) === '/') {{
    var target = path.slice(0, -1) + window.location.search + window.location.hash;
    window.location.replace(target);
  }} else {{
    window.location.replace('{home}');
  }}
}})();
</script>
</head>
<body></body>
</html>"""
    write(f"{OUTPUT_DIR}/404.html", inject_favicons(html))


def gen_root_redirect():
    target = f"{SITE_PREFIX}/en"
    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<meta http-equiv="refresh" content="0; url={target}">
<link rel="canonical" href="{BASE_URL}/en">
<script>window.location.replace('{target}');</script>
</head>
<body></body>
</html>"""
    write(f"{OUTPUT_DIR}/index.html", inject_favicons(html))


def gen_sitemap(entries):
    print("--- sitemap.xml ---")
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
             'xmlns:xhtml="http://www.w3.org/1999/xhtml">']
    # group by everything-after-the-lang-prefix so we can emit hreflang alternates
    by_suffix = {}
    for e in entries:
        suffix = e["path"][len(f"/{e['lang']}"):]  # '' , '/services', '/services/slug'
        by_suffix.setdefault(suffix, {})[e["lang"]] = e

    for suffix, items in by_suffix.items():
        for lang, e in items.items():
            lines.append("<url>")
            lines.append(f"  <loc>{BASE_URL}{e['path']}</loc>")
            if e.get("lastmod"):
                lines.append(f"  <lastmod>{e['lastmod']}</lastmod>")
            if e.get("changefreq"):
                lines.append(f"  <changefreq>{e['changefreq']}</changefreq>")
            if e.get("priority") is not None:
                lines.append(f"  <priority>{e['priority']:.1f}</priority>")
            for l2, e2 in items.items():
                lines.append(f'  <xhtml:link rel="alternate" hreflang="{e2.get("hreflang", l2)}" href="{BASE_URL}{e2["path"]}"/>')
            if "en" in items:
                lines.append(f'  <xhtml:link rel="alternate" hreflang="x-default" href="{BASE_URL}{items["en"]["path"]}"/>')
            lines.append("</url>")
    lines.append("</urlset>")
    write(f"{OUTPUT_DIR}/sitemap.xml", "\n".join(lines))
    print(f"  {len(entries)} URLs written")


def gen_llms(data):
    print("--- llms.txt ---")
    html = T["llms"].render(
        supported_langs=SUPPORTED_LANGS,
        collections=LLMS,
        base_url=BASE_URL,
        site=build_site(data, "en"),
    )
    write(f"{OUTPUT_DIR}/llms.txt", html.rstrip("\n") + "\n")
    n = sum(len(items) for groups in LLMS.values() for items in groups.values())
    print(f"  {n} URL(s) listed")


# ── IndexNow: detect new / changed / removed pages ─────────────
_KEY_FILE_RE = re.compile(r"^[A-Za-z0-9-]{8,128}\.txt$")


def _find_indexnow_key():
    """Key from INDEXNOW_KEY, else from a root file <key>.txt whose content is exactly <key>."""
    env = os.environ.get("INDEXNOW_KEY", "").strip()
    if env:
        return env
    for name in sorted(os.listdir(".")):
        if _KEY_FILE_RE.match(name) and os.path.isfile(name):
            try:
                with open(name, encoding="utf-8") as f:
                    if f.read().strip() == name[:-4]:
                        return name[:-4]
            except OSError:
                pass
    return ""


def _page_hash(path):
    """Hash of a rendered page. `dateModified` equal to today's date is masked:
    pages without any date in Firestore fall back to date.today(), which would
    otherwise make every such page look 'changed' on every single build."""
    with open(f"{OUTPUT_DIR}{path}.html", encoding="utf-8") as f:
        raw = f.read()
    raw = re.sub(r'"dateModified"\s*:\s*"%s"' % date.today().isoformat(), '"dateModified":""', raw)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _fetch_previous_state():
    """Hashes of the previous deploy, read from the live site.
    {} -> first run (state file does not exist yet); None -> could not be read."""
    url = f"{BASE_URL}/{INDEXNOW_STATE_FILE}?t={int(time.time())}"   # ?t= defeats CDN caching
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "topscan-site-generator"})
        with urllib.request.urlopen(req, timeout=20) as r:
            pages = json.loads(r.read().decode("utf-8")).get("pages")
        return pages if isinstance(pages, dict) else None
    except urllib.error.HTTPError as e:
        return {} if e.code == 404 else None
    except Exception as e:
        print(f"  ! could not read previous state: {e}")
        return None


def gen_indexnow(sitemap):
    print("--- IndexNow ---")
    if not INDEXNOW_ON:
        print("  skipped (set INDEXNOW_ENABLED=1 to enable)")
        return
    key = _find_indexnow_key()
    if not key:
        print("  ! IndexNow key not found (expected <key>.txt in the repo root) — skipped")
        return
    if not os.path.isfile(f"{OUTPUT_DIR}/{key}.txt"):
        print(f"  ! {key}.txt is not in {OUTPUT_DIR}/ — Bing will not be able to verify the key")

    current = {f"{BASE_URL}{e['path']}": _page_hash(e["path"]) for e in sitemap}
    write(f"{OUTPUT_DIR}/{INDEXNOW_STATE_FILE}",
          json.dumps({"version": 1, "generated": datetime.utcnow().isoformat() + "Z", "pages": current},
                     ensure_ascii=False, indent=0))

    previous = _fetch_previous_state()
    if INDEXNOW_FORCE_ALL or previous is None or not previous:
        reason = ("forced" if INDEXNOW_FORCE_ALL else "first run" if previous == {} else "previous state unavailable")
        urls = list(current)
        print(f"  {reason}: submitting all {len(urls)} URL(s)")
    else:
        changed = [u for u, h in current.items() if previous.get(u) != h]
        removed = [u for u in previous if u not in current]      # deleted pages: IndexNow accepts them too
        urls = changed + removed
        print(f"  {len(changed)} new/changed, {len(removed)} removed, {len(current) - len(changed)} unchanged")

    payload = {
        "host": urlparse(BASE_URL).netloc,
        "key": key,
        "keyLocation": f"{BASE_URL}/{key}.txt",
        "urlList": urls,
    }
    with open(INDEXNOW_PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def copy_static():
    print("--- Copying static files ---")
    for name in os.listdir("."):
        if name in COPY_IGNORE or name.startswith("."):
            continue
        src, dst = f"./{name}", f"{OUTPUT_DIR}/{name}"
        try:
            if os.path.isfile(src):
                shutil.copy2(src, dst)
            elif os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
        except Exception as e:
            print(f"  ! {name}: {e}")
    # browsers/crawlers request /favicon.ico from the site root by default
    ico = os.path.join(FAVICON_DIR, "favicon.ico")
    if os.path.isfile(ico):
        shutil.copy2(ico, f"{OUTPUT_DIR}/favicon.ico")
    print("  done")


def main():
    if os.path.exists(OUTPUT_DIR):
        shutil.rmtree(OUTPUT_DIR)
    os.makedirs(OUTPUT_DIR)

    gen_root_redirect()
    gen_trailing_slash_redirect()
    data = load_firestore()

    sitemap = []
    sitemap += gen_home(data)
    sitemap += gen_services_catalog(data)
    sitemap += gen_offers(data)
    sitemap += gen_works_catalog(data)
    sitemap += gen_case_detail(data)
    sitemap += gen_about(data)
    sitemap += gen_blog_catalog(data)
    sitemap += gen_post_detail(data)
    sitemap += gen_privacy(data)
    gen_sitemap(sitemap)
    gen_llms(data)
    copy_static()
    gen_indexnow(sitemap)      # after copy_static(): checks that the key file is in ./public

    print("\n" + "=" * 55)
    print("  DONE")
    print("=" * 55)


if __name__ == "__main__":
    main()
