"""Reporting stage 2: render synthesized report_sections into bilingual HTML+PDF.

Reads reports/report_sections/report_section_articles for one report date (written
by synthesize.py) and produces 4 files: an HTML page and a PDF per language (Hebrew
RTL, English LTR). Each language gets exactly one HTML+CSS document - @media screen
rules style it for browsing (GitHub Pages), @media print rules (page size/margins/
footer) are the ones WeasyPrint applies when rendering the same string to PDF.
Independent one-shot run - not a long-running daemon.
"""

import argparse
import html
import json
import shutil
import sys
import time
from datetime import date as date_cls
from pathlib import Path

from src.common.db import (
    get_connection,
    get_report,
    get_report_sections_for_date,
    get_section_articles,
    get_section_citations,
    init_db,
)
from src.common.thin_day import banner_text, thin_day_status

try:
    from weasyprint import HTML as WeasyHTML
    WEASYPRINT_AVAILABLE = True
except Exception:
    WEASYPRINT_AVAILABLE = False

# Windows defaults stdout to the cp1252 console codepage even when redirected
# to a file, which raises UnicodeEncodeError on any print() containing a
# character outside it (e.g. Balkan/Slavic names) - fatal mid-run otherwise.
sys.stdout.reconfigure(encoding="utf-8")

REPORTS_DIR = Path(__file__).resolve().parents[2] / "reports"

# Single source of truth for the site-wide font (everything under render.py/publish.py -
# NOT scripts/build_background_doc.py, which deliberately uses Assistant too but as its
# own separate, independently-managed asset for a standalone document).
FONT_FAMILY = "Assistant"
FONT_WEIGHT_RANGE = "200 800"
FONT_FILENAME = "Assistant-Variable.ttf"
FONT_SOURCE_PATH = Path(__file__).resolve().parent / "assets" / "fonts" / FONT_FILENAME
FONT_RELATIVE_PATH = f"../assets/fonts/{FONT_FILENAME}"


def font_face_css(relative_path: str) -> str:
    return f"""@font-face {{
    font-family: "{FONT_FAMILY}";
    src: url("{relative_path}") format("truetype-variations");
    font-weight: {FONT_WEIGHT_RANGE};
  }}"""


# Same source logo already used in every top-nav (assets/images/MS_Logo.png) -
# not a separate design asset. Filenames match the standard names browsers/
# OSes look for by convention (favicon.ico, apple-touch-icon.png), so no
# additional <link> attributes are needed beyond what's declared here.
FAVICON_FILENAMES = ("favicon.ico", "favicon-32x32.png", "favicon-16x16.png", "apple-touch-icon.png")


def favicon_links_html(asset_prefix: str) -> str:
    """<link> tags for the page <head>. `asset_prefix` is the same depth-relative
    prefix used for the logo/font/map assets ("" at a docs/ root copy, "../" one
    level down under he/en) - not a per-file path like font_face_css takes,
    since all 4 favicon files always live together in assets/images/."""
    base = f"{asset_prefix}assets/images"
    return f"""<link rel="icon" href="{base}/favicon.ico">
<link rel="icon" type="image/png" sizes="32x32" href="{base}/favicon-32x32.png">
<link rel="icon" type="image/png" sizes="16x16" href="{base}/favicon-16x16.png">
<link rel="apple-touch-icon" sizes="180x180" href="{base}/apple-touch-icon.png">"""


def head_meta_html(page_title: str, asset_prefix: str) -> str:
    """The charset/viewport/anti-flicker-script/title/favicon sequence that
    opens every page's <head>, identical everywhere but for `page_title` and
    the prefix favicon_links_html() needs - previously retyped verbatim at
    all 10 page-builder call sites rather than centralized."""
    return f"""<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{THEME_TOGGLE_SCRIPT_HTML}
{ANALYTICS_BEACON_SCRIPT_HTML}
<title>{esc(page_title)}</title>
{favicon_links_html(asset_prefix)}"""

FALLBACK_CATEGORY = "additional_coverage"

NEWSPAPER_DISPLAY_NAMES = {
    "Guardian": "The Guardian",
    "Observer": "The Observer",
    "Daily Telegraph": "The Daily Telegraph",
    "Süddeutsche Zeitung": "Süddeutsche Zeitung",
    "Die Welt": "Die Welt",
    "New York Times International": "The New York Times International",
    "Wall Street Journal": "The Wall Street Journal",
    "Los Angeles Times": "Los Angeles Times",
    "USA Today": "USA Today",
    "Washington Post": "The Washington Post",
    "Economist": "The Economist",
    "Der Spiegel": "Der Spiegel",
    "Frankfurter Allgemeine Zeitung": "Frankfurter Allgemeine Zeitung",
    "Neue Zürcher Zeitung": "Neue Zürcher Zeitung",
    "Globe and Mail": "The Globe and Mail",
}

# Home country of each source, used only by the stage-2 opening-sentence gate (synthesize.national_framing_conflict):
# two sources of the same country can disagree, so an opening that divides the coverage by country is checkable.
# The Economist is deliberately "International" - the project treats it as a cross-border outlet, and a shared
# label would let it trigger the gate together with any British paper.
NEWSPAPER_COUNTRIES = {
    "Guardian": "UK",
    "Observer": "UK",
    "Daily Telegraph": "UK",
    "Economist": "International",
    "Wall Street Journal": "US",
    "Los Angeles Times": "US",
    "USA Today": "US",
    "Washington Post": "US",
    "New York Times International": "US",
    "Süddeutsche Zeitung": "Germany",
    "Die Welt": "Germany",
    "Der Spiegel": "Germany",
    "Frankfurter Allgemeine Zeitung": "Germany",
    "Neue Zürcher Zeitung": "Switzerland",
    "Globe and Mail": "Canada",
}

# Used only to sort topics by cross-border reach (see section_coverage) - not
# a display value, so no "The"/short-form nuance needed like NEWSPAPER_DISPLAY_NAMES.
NEWSPAPER_LANGUAGES = {
    "Guardian": "en",
    "Observer": "en",
    "Daily Telegraph": "en",
    "Wall Street Journal": "en",
    "Los Angeles Times": "en",
    "USA Today": "en",
    "Economist": "en",
    "New York Times International": "en",
    "Washington Post": "en",
    "Süddeutsche Zeitung": "de",
    "Die Welt": "de",
    "Der Spiegel": "de",
    "Frankfurter Allgemeine Zeitung": "de",
    "Neue Zürcher Zeitung": "de",
    "Globe and Mail": "en",
}


def section_coverage(newspapers: list[str]) -> tuple[int, int]:
    """(source_count, language_count) for a topic - the wider a topic's
    cross-source/cross-language reach, the more likely it reflects real
    geopolitical significance rather than a single outlet's local angle."""
    source_count = len(newspapers)
    language_count = len({NEWSPAPER_LANGUAGES.get(n, n) for n in newspapers})
    return source_count, language_count


def _coverage_badge_label(source_count: int, language_count: int, lang: str) -> str:
    if lang == "he":
        src_word = "מקור" if source_count == 1 else "מקורות"
        lang_word = "שפה" if language_count == 1 else "שפות"
    elif lang == "de":
        src_word = "Quelle" if source_count == 1 else "Quellen"
        lang_word = "Sprache" if language_count == 1 else "Sprachen"
    else:
        src_word = "source" if source_count == 1 else "sources"
        lang_word = "language" if language_count == 1 else "languages"
    return f"{source_count} {src_word} · {language_count} {lang_word}"

CATEGORY_LABELS = {
    "security_conflict": {"he": "ביטחון וסכסוכים", "en": "Security & Conflict", "de": "Sicherheit & Konflikte"},
    "diplomacy_international": {
        "he": "דיפלומטיה ויחסים בינלאומיים", "en": "Diplomacy & International Relations",
        "de": "Diplomatie & internationale Beziehungen",
    },
    "trade_economics": {"he": "כלכלה וסחר", "en": "Trade & Economics", "de": "Handel & Wirtschaft"},
    "domestic_politics": {"he": "פוליטיקה פנימית", "en": "Domestic Politics", "de": "Innenpolitik"},
    "migration_society": {"he": "הגירה וחברה", "en": "Migration & Society", "de": "Migration & Gesellschaft"},
    "society_culture": {"he": "תרבות וזהות", "en": "Society & Culture", "de": "Gesellschaft & Kultur"},
    "technology_media": {"he": "טכנולוגיה ומדיה", "en": "Technology & Media", "de": "Technologie & Medien"},
    "energy_environment": {"he": "אנרגיה וסביבה", "en": "Energy & Environment", "de": "Energie & Umwelt"},
    FALLBACK_CATEGORY: {"he": "כיסוי נוסף", "en": "Additional Coverage", "de": "Zusätzliche Berichterstattung"},
}

# (light color, light bg tint, dark color, dark bg tint) per category - defined once
# here and turned into CSS custom properties by build_report_html, so there is a
# single source of truth for the palette instead of colors hardcoded in two places.
# trade_economics' light-mode foreground was #93691a until a WCAG 2.0 AA audit
# (2026-09-16) measured it at 4.37:1 against its bg - below the 4.5:1 minimum for
# normal text. Darkened to #8a6114 (4.92:1) - every other pairing here already
# passed when measured the same way.
CATEGORY_STYLES = {
    "security_conflict":       ("#8a3324", "#f7e6e2", "#e0a08f", "#3a2019"),
    "diplomacy_international": ("#2a5b8a", "#e3edf5", "#8fb8dd", "#182a38"),
    "trade_economics":         ("#8a6114", "#faf1dd", "#e0b859", "#332a13"),
    "domestic_politics":       ("#5c3d82", "#f0e9f6", "#c6a6ea", "#2c2138"),
    "migration_society":       ("#1f6f76", "#e6f3f2", "#6fc9d0", "#12302f"),
    "society_culture":         ("#a5457a", "#f8e8f0", "#e2a0c6", "#381e2c"),
    "technology_media":        ("#3d6b3d", "#e9f2e6", "#8fc98f", "#1c2e1c"),
    "energy_environment":      ("#7a6a1a", "#f5f0dd", "#cdbb5c", "#2e2913"),
    FALLBACK_CATEGORY:         ("#6b6560", "#efece6", "#a89f91", "#2a2620"),
}

# Bilingual pages that predate the trilingual expansion (2026-09-22) and are staying
# bilingual for now - the homepage (build_homepage_html), accessibility.html and
# terms.html (see CLAUDE.md "השלב הבא: תלת-לשוניות" for the scope decision) - still
# use this. Everything that went trilingual (report/about/archive/topic) uses
# ALL_LANGS/other_langs() below instead, via build_nav_html's lang_hrefs dict.
OTHER_LANG = {"he": "en", "en": "he"}

ALL_LANGS = ("he", "en", "de")


def other_langs(lang: str) -> tuple[str, ...]:
    """The other languages besides `lang`, always in ALL_LANGS order - what a
    trilingual page's nav switcher offers, given as many hrefs as are passed to
    build_nav_html (2 for a trilingual page, 1 for a still-bilingual one)."""
    return tuple(l for l in ALL_LANGS if l != lang)


LANG_LABEL = {"he": "עברית", "en": "English", "de": "Deutsch"}
BACK_LABEL = {"he": "← לכל הדוחות", "en": "← All reports", "de": "← Alle Berichte"}

HE_WEEKDAYS = ["יום שני", "יום שלישי", "יום רביעי", "יום חמישי", "יום שישי", "יום שבת", "יום ראשון"]
HE_MONTHS = [
    "ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני",
    "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר",
]
EN_MONTHS_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
DE_WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
DE_MONTHS = [
    "Januar", "Februar", "März", "April", "Mai", "Juni",
    "Juli", "August", "September", "Oktober", "November", "Dezember",
]

CITATION_PAGE_LABEL = {"he": "עמ'", "en": "p.", "de": "S."}


def format_date_he(report_date: str) -> str:
    d = date_cls.fromisoformat(report_date)
    return f"{HE_WEEKDAYS[d.weekday()]}, {d.day} ב{HE_MONTHS[d.month - 1]} {d.year}"


def format_date_en(report_date: str) -> str:
    d = date_cls.fromisoformat(report_date)
    return d.strftime("%A, %B %d, %Y")


def format_date_de(report_date: str) -> str:
    d = date_cls.fromisoformat(report_date)
    return f"{DE_WEEKDAYS[d.weekday()]}, {d.day}. {DE_MONTHS[d.month - 1]} {d.year}"


FORMAT_DATE = {"he": format_date_he, "en": format_date_en, "de": format_date_de}


def format_citation_date_he(date_str: str) -> str:
    d = date_cls.fromisoformat(date_str)
    return f"{d.day}.{d.month}.{d.year}"


def format_citation_date_en(date_str: str) -> str:
    d = date_cls.fromisoformat(date_str)
    return f"{EN_MONTHS_ABBR[d.month - 1]} {d.day}, {d.year}"


def format_citation_date_de(date_str: str) -> str:
    d = date_cls.fromisoformat(date_str)
    return f"{d.day}.{d.month}.{d.year}"  # same numeric day.month.year convention as Hebrew


FORMAT_CITATION_DATE = {"he": format_citation_date_he, "en": format_citation_date_en, "de": format_citation_date_de}


def _truncate_headline(headline: str, max_words: int = 6) -> str:
    words = headline.split()
    if len(words) <= max_words:
        return headline
    return " ".join(words[:max_words]) + "…"


def category_css() -> str:
    root_light, root_dark = [], []
    selectors = []
    for key, (color, bg, dark_color, dark_bg) in CATEGORY_STYLES.items():
        root_light.append(f"  --tok-{key}-color: {color};\n  --tok-{key}-bg: {bg};")
        root_dark.append(f"  --tok-{key}-color: {dark_color};\n  --tok-{key}-bg: {dark_bg};")
        selectors.append(
            f'[data-category="{key}"] {{ --cat-color: var(--tok-{key}-color); --cat-bg: var(--tok-{key}-bg); }}'
        )
    return (
        ":root {\n" + "\n".join(root_light) + "\n}\n"
        '@media (prefers-color-scheme: dark) {\n  :root:not([data-theme="light"]) {\n    '
        + "\n    ".join(root_dark) + "\n  }\n}\n"
        ':root[data-theme="dark"] {\n  ' + "\n  ".join(root_dark) + "\n}\n"
        + "\n".join(selectors)
    )


# Site-wide base color tokens (2026-09-27 palette refresh, approved from design
# mockups before rollout - see PROJECT_LOG). Single source of truth for every
# page's :root block, consumed via theme_tokens_css() below instead of each
# page builder hardcoding its own near-duplicate copy - 7 separate hardcoded
# blocks (1 here, 6 in publish.py) had drifted into existence before this
# refresh. Not every page uses every token (--pill-*/--chip-selected-text are
# report/homepage-specific) - an unused custom property is harmless, so the
# same full union applies everywhere rather than tracking a bespoke per-page
# subset.
#
# --pill-bg/--pill-text/--pill-border deliberately reuse --bg-elevated/--text/
# --border rather than getting distinct values of their own - the refresh's
# design brief only specified the 7 primary tokens below (plus the new
# --accent2); dark-mode --pill-text was already identical to dark-mode --text
# under the pre-refresh palette, so this isn't a new pattern. --chip-selected-
# text (publish.py's homepage-only token) keeps its pre-refresh values
# unchanged (#ffffff light / #2a1210 dark) - checked by hand against the new
# --masthead-accent values before keeping them (WCAG contrast ~8.23:1 light,
# ~5.53:1 dark, both clear of the 4.5:1 AA minimum for normal text).
LIGHT_TOKENS = {
    "--bg": "#e8dfc9",
    "--bg-elevated": "#fffbf2",
    "--text": "#1c1712",
    "--text-muted": "#5f5240",
    "--border": "#cdb98d",
    "--masthead-accent": "#8f2c22",
    "--accent2": "#a8702f",
    "--pill-bg": "#fffbf2",
    "--pill-text": "#1c1712",
    "--pill-border": "#cdb98d",
    "--chip-selected-text": "#ffffff",
}

DARK_TOKENS = {
    "--bg": "#1b1815",
    "--bg-elevated": "#242019",
    "--text": "#f1ebe0",
    "--text-muted": "#b6ac98",
    "--border": "#3c3527",
    "--masthead-accent": "#df6f5f",
    "--accent2": "#dba75c",
    "--pill-bg": "#242019",
    "--pill-text": "#f1ebe0",
    "--pill-border": "#3c3527",
    "--chip-selected-text": "#2a1210",
}


def theme_tokens_css() -> str:
    """The standard 3-block token structure (bare :root for light, the
    prefers-color-scheme+:not([data-theme="light"]) pair for automatic dark,
    and :root[data-theme="dark"] for the manual toggle - see CLAUDE.md's
    theming rule) built once from LIGHT_TOKENS/DARK_TOKENS above. Every page
    builder calls this instead of hardcoding its own copy of the same three
    blocks, so a future palette change touches one place, not seven."""
    light_body = "\n    ".join(f"{k}: {v};" for k, v in LIGHT_TOKENS.items())
    dark_body_nested = "\n      ".join(f"{k}: {v};" for k, v in DARK_TOKENS.items())
    dark_body_flat = "\n    ".join(f"{k}: {v};" for k, v in DARK_TOKENS.items())
    return f"""  :root {{
    {light_body}
  }}

  @media (prefers-color-scheme: dark) {{
    :root:not([data-theme="light"]) {{
      {dark_body_nested}
    }}
  }}
  :root[data-theme="dark"] {{
    {dark_body_flat}
  }}"""


def print_force_light_css() -> str:
    """A :root rule, meant to be nested inside an @media print block, that
    pins every color token (base + per-category) back to its light value with
    !important. Printing must never reflect a live page's dark-mode state -
    system-level (prefers-color-scheme) or the manual toggle's localStorage
    choice - whether that's WeasyPrint's server-side PDF render (which never
    sees a dark [data-theme] anyway, so this is a no-op safety net there) or a
    real visitor hitting Ctrl+P / topic.html's own window.print() export on a
    page they'd switched to dark. Both :root[data-theme="dark"] and the
    :not([data-theme="light"]) media-query pairing carry selector specificity
    (0,2,0) - a plain @media print { :root {...} } at (0,1,0) would not
    reliably beat them without !important, so this follows the same
    !important convention already used elsewhere in this codebase for must-
    win-regardless-of-cascade print overrides (e.g. .section-body[hidden]
    above). Custom properties resolve at the point of use, so overriding the
    --tok-{key}-color/-bg category tokens here is enough to also fix any
    element that reads them through --cat-color/--cat-bg (see category_css())
    - no need to also override those derived properties separately."""
    base = "\n    ".join(f"{k}: {v} !important;" for k, v in LIGHT_TOKENS.items())
    category = "\n    ".join(
        f"--tok-{key}-color: {color} !important;\n    --tok-{key}-bg: {bg} !important;"
        for key, (color, bg, _, _) in CATEGORY_STYLES.items()
    )
    return f"""  :root {{
    {base}
    {category}
  }}"""


THEME_TOGGLE_LABEL = {"he": "מצב כהה", "en": "Dark mode", "de": "Dunkelmodus"}


def theme_toggle_html(lang: str) -> str:
    """A small circular toggle button, styled like the existing nav pills -
    click flips :root[data-theme] between "light"/"dark" (see
    THEME_TOGGLE_SCRIPT_HTML) and remembers the choice in localStorage. No
    stored choice at all (the default, and what a fresh visitor/incognito
    window sees) leaves data-theme unset, so prefers-color-scheme keeps
    deciding exactly as before this refresh - this button only ever *adds* an
    override, it never replaces the automatic system-preference behavior. The
    two icon spans are shown/hidden by the SAME three-block CSS selectors as
    the color tokens (see the .theme-toggle rules in shared_chrome_css())
    rather than by JS, so the visible icon can never drift out of sync with
    the actually-active theme. aria-pressed starts at "false" in the markup
    and is corrected on load by __syncThemeToggles() (see
    THEME_TOGGLE_SCRIPT_HTML) - never left to guess client state at build
    time, since the real answer depends on the visitor's own localStorage/OS
    setting, neither of which exists at build time."""
    label = esc(THEME_TOGGLE_LABEL[lang])
    return (
        f'<button type="button" class="theme-toggle" onclick="__toggleTheme()" '
        f'aria-label="{label}" aria-pressed="false">'
        f'<span class="theme-toggle-icon icon-sun" aria-hidden="true">☀</span>'
        f'<span class="theme-toggle-icon icon-moon" aria-hidden="true">☾</span>'
        f"</button>"
    )


THEME_TOGGLE_SCRIPT_HTML = """<script>
  (function () {
    try {
      var stored = localStorage.getItem("theme");
      if (stored === "light" || stored === "dark") {
        document.documentElement.setAttribute("data-theme", stored);
      }
    } catch (e) {}
  })();
  function __themeIsDark() {
    var stored = document.documentElement.getAttribute("data-theme");
    if (stored === "dark") return true;
    if (stored === "light") return false;
    return !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  }
  function __syncThemeToggles() {
    document.querySelectorAll(".theme-toggle").forEach(function (btn) {
      btn.setAttribute("aria-pressed", String(__themeIsDark()));
    });
  }
  function __toggleTheme() {
    try {
      var next = __themeIsDark() ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      localStorage.setItem("theme", next);
    } catch (e) {}
    __syncThemeToggles();
  }
  document.addEventListener("DOMContentLoaded", __syncThemeToggles);
</script>"""


# Privacy-protected visit counter (cf-analytics/, decided 2026-10-02, see
# PROJECT_LOG 4.70 - deployed server-side then, beacon connection deliberately
# deferred for separate approval, now approved). Fires once per page load via
# navigator.sendBeacon, sending only document.referrer - no cookies, no
# fingerprint, no persistent identifier of any kind. Uses a `text/plain` Blob
# rather than `application/json` deliberately: application/json is not a
# CORS-safelisted content type, so it would trigger a preflight OPTIONS
# round-trip that the Worker's corsHeaders() doesn't fully support (no
# Access-Control-Allow-Headers) - text/plain keeps this a CORS "simple
# request" instead, sent with no preflight at all. The Worker's
# handleCollect() already parses the body as JSON regardless of the declared
# Content-Type, so this costs nothing server-side. sendBeacon itself is
# fire-and-forget (no response is ever read, failures are silent by design,
# matching the server's own "never fail the ping" stance on a malformed
# body) - wrapped in try/catch only for the sendBeacon-undefined case (very
# old browsers).
ANALYTICS_COLLECT_URL = "https://geopolitics-analytics.meirshemesh.workers.dev/collect"

ANALYTICS_BEACON_SCRIPT_HTML = f"""<script>
  (function () {{
    try {{
      if (navigator.sendBeacon) {{
        var payload = JSON.stringify({{ referrer: document.referrer }});
        navigator.sendBeacon("{ANALYTICS_COLLECT_URL}", new Blob([payload], {{ type: "text/plain" }}));
      }}
    }} catch (e) {{}}
  }})();
</script>"""


def contact_menu_html(lang: str) -> str:
    """Replaces the old single mailto "Contact" link with a 3-option dropdown
    (email/website/LinkedIn) - added 2026-10-08 per explicit feedback, with the
    existing nav-overflow issue (PROJECT_LOG action item 74) in mind: this
    adds ZERO new top-level nav items (still one "Contact" entry), only
    revealing the extra two links inside a small popup on interaction.

    Built on the native <details>/<summary> element rather than a JS-driven
    menu - click-to-open/close, keyboard-operable (Enter/Space), and fully
    functional even if JS never runs, all for free. The one native gap (no
    auto-close on an outside click) is covered by the small inline <script>
    appended right after the markup - self-contained with the dropdown
    itself, not a separate injection point to remember at each of the many
    page-builder call sites (the exact kind of page this project has
    historically forgotten to update - see CLAUDE.md/PROJECT_LOG on
    Contact/Advanced filter once missing from the homepage/archive, which
    build their own nav separately from build_nav_html()). Shared CSS lives
    in shared_chrome_css() instead, which is already injected at every one
    of those same call sites.

    External links get target="_blank" + rel="noopener" (new tab, no
    window.opener access back to this page) - the email link does not, since
    mailto: already opens the user's own mail client, not a browser tab."""
    return f"""<details class="contact-menu">
      <summary class="top-nav-link">{esc(CONTACT_LABEL[lang])}</summary>
      <div class="contact-menu-popup" role="menu">
        <a role="menuitem" href="mailto:{CONTACT_EMAIL}">{esc(CONTACT_EMAIL_LABEL[lang])}</a>
        <a role="menuitem" href="{CONTACT_WEBSITE_URL}" target="_blank" rel="noopener">{esc(CONTACT_WEBSITE_LABEL[lang])}</a>
        <a role="menuitem" href="{CONTACT_LINKEDIN_URL}" target="_blank" rel="noopener">{esc(CONTACT_LINKEDIN_LABEL[lang])}</a>
      </div>
    </details>
    <script>
      document.addEventListener("click", function (e) {{
        document.querySelectorAll("details.contact-menu[open]").forEach(function (d) {{
          if (!d.contains(e.target)) d.removeAttribute("open");
        }});
      }});
    </script>"""


def esc(text: str) -> str:
    return html.escape(text)


LOGO_LINK_LABEL = {
    "he": "מעקב גאופוליטיקה יומי - דף הבית", "en": "Daily Geopolitics - home", "de": "Tägliche Geopolitik - Startseite",
}
PDF_LABEL = {"he": "⬇ הורד PDF", "en": "⬇ Download PDF", "de": "⬇ PDF herunterladen"}
CONTACT_EMAIL = "meir@meirshemesh.com"
CONTACT_LABEL = {"he": "צור קשר", "en": "Contact", "de": "Kontakt"}
# Added 2026-10-08: "Contact" became a 3-option dropdown (email/website/LinkedIn)
# instead of a single mailto link - see contact_menu_html() below. Labels for
# the two new external links; the email link's own label inside the dropdown
# is distinct from CONTACT_LABEL (the trigger word) since both are visible at
# once once the menu is open.
CONTACT_WEBSITE_URL = "https://meirshemesh.com"
CONTACT_LINKEDIN_URL = "https://www.linkedin.com/in/meir-shemesh-a18633aa/"
CONTACT_EMAIL_LABEL = {"he": "אימייל", "en": "Email", "de": "E-Mail"}
CONTACT_WEBSITE_LABEL = {"he": "אתר אישי", "en": "Website", "de": "Webseite"}
CONTACT_LINKEDIN_LABEL = {"he": "לינקדאין", "en": "LinkedIn", "de": "LinkedIn"}
FILTER_LABEL = {"he": "סינון מתקדם", "en": "Advanced filter", "de": "Erweiterte Filterung"}
TRENDS_LABEL = {"he": "מגמות", "en": "Trends", "de": "Trends"}


def build_nav_html(
    back_href: str | None,
    lang_hrefs: dict[str, str],
    lang: str,
    pdf_href: str | None = None,
    asset_prefix: str = "../",
    filter_href: str = "filter.html",
    trends_href: str = "trends.html",
    logo_linked: bool = True,
) -> str:
    """`lang_hrefs` maps every OTHER language this page exists in (a subset of
    other_langs(lang) - 2 entries for a trilingual page, 1 for a still-bilingual
    one) to that language's href for this same page. Each becomes its own
    top-nav-link, in ALL_LANGS order - a real N-way switcher, not a single
    fixed "other language" link. `top-nav-lang-link` (in addition to the
    shared `top-nav-link` styling class) marks these specifically, so page-
    local JS that needs to find just the language links (e.g. topic.html's
    query-string preservation) doesn't have to guess by position. A mailto
    "Contact" link is always appended last, after the language links and the
    optional PDF link - single point of change so every page type that calls
    this function gets it automatically.

    `back_href=None` omits the "all reports" link entirely - archive.html and
    the homepage are the two pages that ARE the back-target, so neither wants
    a link back to itself (added 2026-10-08 when both were migrated off their
    own hand-rolled nav markup onto this function - see CLAUDE.md).

    `asset_prefix`/`filter_href`/`trends_href` default to the single fixed
    depth (docs/{lang}/, one level under the site root) that every caller used
    to assume implicitly - everything EXCEPT archive.html and the homepage
    lives only at that depth. Those two also exist at the site root (depth 0),
    so they pass their own already-computed, depth-aware values through
    instead (see build_index_html()/build_homepage_html() in publish.py,
    which solved this root-vs-lang-folder distinction long before they used
    this function for their nav markup).

    `logo_linked=False` renders a bare, unlinked logo image - the homepage's
    one documented exception (CLAUDE.md: the logo on the homepage itself
    isn't a link, since you're already home); every other caller keeps the
    default linked logo."""
    pdf_link = ""
    if pdf_href is not None:
        pdf_link = f'\n      <a class="top-nav-link" href="{esc(pdf_href)}">{esc(PDF_LABEL[lang])}</a>'
    filter_link = f'\n      <a class="top-nav-link" href="{esc(filter_href)}">{esc(FILTER_LABEL[lang])}</a>'
    trends_link = f'\n      <a class="top-nav-link" href="{esc(trends_href)}">{esc(TRENDS_LABEL[lang])}</a>'
    lang_links = "".join(
        f'\n      <a class="top-nav-link top-nav-lang-link" href="{esc(lang_hrefs[other])}">{esc(LANG_LABEL[other])}</a>'
        for other in other_langs(lang) if other in lang_hrefs
    )
    contact_link = f"\n      {contact_menu_html(lang)}"
    toggle_button = f"\n      {theme_toggle_html(lang)}"
    back_link = ""
    if back_href is not None:
        back_link = f'\n      <a class="top-nav-link" href="{esc(back_href)}">{esc(BACK_LABEL[lang])}</a>'
    logo_html = (
        f'<a class="top-nav-logo-link" href="{esc(asset_prefix)}index.html" aria-label="{esc(LOGO_LINK_LABEL[lang])}">'
        f'<img class="top-nav-logo" src="{esc(asset_prefix)}assets/images/MS_Logo.png" alt=""></a>'
        if logo_linked
        else f'<img class="top-nav-logo" src="{esc(asset_prefix)}assets/images/MS_Logo.png" alt="">'
    )
    return f"""
  <nav class="top-nav">
    {logo_html}
    <div class="top-nav-links">
      {back_link}{filter_link}{trends_link}{lang_links}{pdf_link}{contact_link}{toggle_button}
    </div>
  </nav>"""


def nav_chrome_css(max_width: str = "44rem") -> str:
    """The `.top-nav` styling that every page type needs alongside
    build_nav_html()'s markup - previously copy-pasted as raw CSS text into
    10 separate <style> blocks (daily report, biweekly report, and 8 page
    types in publish.py), which is exactly how "Contact"/"Advanced filter"
    ended up missing from pages that hand-rolled their own nav AND their own
    matching CSS in parallel (see CLAUDE.md). `max_width` is the one real,
    deliberate divergence found across those 10 copies: every page but two
    used 44rem (matching their own content column); trendschart.html's wider
    content column uses 48rem, and the homepage's wider three-module layout
    uses 60rem - both pass their own value through here instead of losing it
    in the unification."""
    return f"""
  .top-nav {{
    max-width: {max_width};
    margin: 0 auto;
    padding: 0.65rem 1.5rem;
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 0.82rem;
    border-bottom: 1px solid var(--border);
  }}
  .top-nav-logo-link {{ display: flex; align-items: center; }}
  .top-nav-logo {{ height: 56px; width: auto; display: block; }}
  .top-nav-links {{ display: flex; align-items: center; gap: 1.1rem; }}
  .top-nav-link {{
    color: var(--text-muted);
    text-decoration: none;
    font-weight: 500;
  }}
  .top-nav-link:hover {{
    color: var(--masthead-accent);
    text-decoration: underline;
  }}"""


def build_footer_html(
    lang: str,
    accessibility_href: str = "accessibility.html",
    terms_href: str = "terms.html",
    privacy_href: str = "privacy.html",
) -> str:
    accessibility_label = {
        "he": "הצהרת נגישות", "en": "Accessibility statement", "de": "Barrierefreiheitserklärung",
    }[lang]
    terms_label = {"he": "תנאי שימוש", "en": "Terms of use", "de": "Nutzungsbedingungen"}[lang]
    privacy_label = {"he": "מדיניות פרטיות", "en": "Privacy policy", "de": "Datenschutzerklärung"}[lang]
    return f"""
  <footer class="site-footer">
    <a class="footer-link" href="{esc(accessibility_href)}">{esc(accessibility_label)}</a>
    <a class="footer-link" href="{esc(terms_href)}">{esc(terms_label)}</a>
    <a class="footer-link" href="{esc(privacy_href)}">{esc(privacy_label)}</a>
  </footer>"""


def footer_hrefs_for(lang: str) -> tuple[str, str, str]:
    """(accessibility_href, terms_href, privacy_href) for build_footer_html - same-
    folder-relative for all three languages. German got its own accessibility.html/
    terms.html on 2026-09-22 (same day as the rest of the trilingual expansion, just
    a later pass - see CLAUDE.md), so this no longer needs a de->en fallback.
    privacy.html (added 2026-10-02) follows the exact same no-root-copy convention."""
    return "accessibility.html", "terms.html", "privacy.html"


def shared_chrome_css() -> str:
    """Footer + focus-visible styles shared identically across all 5 page types
    (report/about/archive/topic/homepage) - each page inlines its own <style>
    block (no shared external stylesheet, see CLAUDE.md), so this is called
    from each page builder rather than duplicated as raw CSS text 5 times.
    Added in the 2026-09-16 accessibility pass: no page previously had a
    <footer> at all, and no page had a custom :focus-visible style (nothing
    suppressed the browser default either, so this wasn't a violation - just
    an inconsistent default across differently-shaped custom buttons)."""
    return """
  .site-footer {
    max-width: 44rem;
    margin: 0 auto;
    padding: 1.75rem 1.5rem;
    display: flex;
    gap: 1.25rem;
    justify-content: center;
    font-size: .8rem;
  }
  .footer-link { color: var(--text-muted); text-decoration: none; }
  .footer-link:hover { color: var(--masthead-accent); text-decoration: underline; }
  a:focus-visible, button:focus-visible, [tabindex]:focus-visible {
    outline: 2px solid var(--masthead-accent);
    outline-offset: 2px;
  }
  .theme-toggle {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    width: 1.9rem;
    height: 1.9rem;
    border-radius: 50%;
    border: 1px solid var(--pill-border, var(--border));
    background: var(--pill-bg, var(--bg-elevated));
    color: var(--pill-text, var(--text));
    cursor: pointer;
    padding: 0;
    font-size: 1rem;
    line-height: 1;
  }
  /* border-color only, not the icon's `color` - measured contrast: --accent2
     against the light pill background is 4.05:1, clearing the 3:1 minimum
     for a non-text UI element (this border) but short of the 4.5:1 normal-
     text minimum, so it's not used for the icon glyph itself (which stays
     --masthead-accent, already verified safe everywhere, on hover too). */
  .theme-toggle:hover { color: var(--masthead-accent); border-color: var(--accent2); }
  .theme-toggle-icon { display: none; }
  .theme-toggle .icon-moon { display: inline; }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) .theme-toggle .icon-moon { display: none; }
    :root:not([data-theme="light"]) .theme-toggle .icon-sun { display: inline; }
  }
  :root[data-theme="dark"] .theme-toggle .icon-moon { display: none; }
  :root[data-theme="dark"] .theme-toggle .icon-sun { display: inline; }
  /* "Contact" dropdown (added 2026-10-08) - built on native <details>/
     <summary> (see contact_menu_html()), styled here so every page type
     that injects shared_chrome_css() gets it without a separate per-page
     CSS edit (the exact kind of page this project has historically missed -
     see CLAUDE.md on Contact/Advanced filter once forgotten on the
     homepage/archive, which build their own nav/CSS separately). */
  .contact-menu { position: relative; }
  .contact-menu summary { list-style: none; cursor: pointer; }
  .contact-menu summary::-webkit-details-marker { display: none; }
  .contact-menu-popup {
    position: absolute;
    top: 100%;
    inset-inline-end: 0;
    margin-top: .4rem;
    display: flex;
    flex-direction: column;
    min-width: 9rem;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: .5rem;
    box-shadow: 0 4px 14px rgba(0, 0, 0, .18);
    padding: .4rem;
    z-index: 50;
  }
  .contact-menu-popup a {
    padding: .4rem .6rem;
    border-radius: .35rem;
    font-size: .82rem;
    color: var(--text);
    text-decoration: none;
    white-space: nowrap;
  }
  .contact-menu-popup a:hover { background: var(--bg); color: var(--masthead-accent); }
  @media print {
    .site-footer { display: none; }
    .theme-toggle { display: none; }
    .contact-menu { display: none; }
  }"""


def _build_citations_html(citations: list, lang: str, section_id: int) -> str:
    if not citations:
        return ""

    format_date = FORMAT_CITATION_DATE[lang]
    page_label = CITATION_PAGE_LABEL[lang]
    quote_marks = {"he": ("“", "”"), "en": ('"', '"'), "de": ("„", "“")}[lang]

    # citations arrive pre-sorted by (newspaper, page_number) - group consecutive
    # same-newspaper rows so we know, per group, whether a headline is needed to
    # disambiguate (only when a newspaper contributes more than one article here).
    groups: list[list] = []
    for c in citations:
        if groups and groups[-1][0]["newspaper"] == c["newspaper"]:
            groups[-1].append(c)
        else:
            groups.append([c])

    lines = []
    for group in groups:
        show_headline = len(group) > 1
        for c in group:
            display_name = esc(NEWSPAPER_DISPLAY_NAMES.get(c["newspaper"], c["newspaper"]))
            date_str = esc(format_date(c["published_date"]))
            line = f"{display_name}, {date_str}, {page_label} {c['page_number']}"
            if show_headline:
                snippet = esc(_truncate_headline(c["headline"]))
                line += f" — {quote_marks[0]}{snippet}{quote_marks[1]}"
            lines.append(f"            <li>{line}</li>")

    toggle_label = {"he": "מראי מקום", "en": "Citations", "de": "Quellenangaben"}[lang]
    popup_id = f"citations-{section_id}"
    items_html = "\n".join(lines)
    return f"""
          <button class="citations-toggle" type="button" aria-expanded="false" aria-controls="{popup_id}">
            {esc(toggle_label)} ({len(citations)})
            <span class="chevron-circle" aria-hidden="true">⌄</span>
          </button>
          <div class="citations-popup" id="{popup_id}" hidden>
            <ul>
{items_html}
            </ul>
          </div>"""


def _render_section(section: dict, lang: str, show_sources: bool) -> str:
    label = CATEGORY_LABELS.get(section["category"], CATEGORY_LABELS[FALLBACK_CATEGORY])[lang]
    topic = section[f"topic_label_{lang}"]
    text = section[f"comparison_text_{lang}"]

    source_count, language_count = section_coverage(section["newspapers"])
    badge_label = _coverage_badge_label(source_count, language_count, lang)
    # Subtle size/width bump for wide-reach topics only - not a hard cutoff for
    # a single metric, since either a high source_count (many outlets, even if
    # same language) or a high language_count (cross-border by definition,
    # even with few outlets) independently signals real geopolitical weight.
    prominent = source_count >= 3 or language_count >= 2
    section_class = "topic-section topic-section--prominent" if prominent else "topic-section"

    section_id = section["id"]
    anchor = f"section-{section_id}"
    body_id = f"body-{section_id}"

    sources_html = ""
    if show_sources and section["newspapers"]:
        names = ", ".join(esc(NEWSPAPER_DISPLAY_NAMES.get(n, n)) for n in section["newspapers"])
        sources_label = {"he": "מקורות", "en": "Sources", "de": "Quellen"}[lang]
        sources_html = f'<p class="section-sources">{sources_label}: <b>{names}</b></p>'

    citations_html = _build_citations_html(section["citations"], lang, section_id)

    share_label = {"he": "🔗 העתק קישור", "en": "🔗 Copy link", "de": "🔗 Link kopieren"}[lang]
    copied_label = {"he": "הועתק!", "en": "Copied!", "de": "Kopiert!"}[lang]
    share_html = (
        f'<button class="share-link-btn" type="button" data-anchor="{anchor}" '
        f'data-copied-label="{esc(copied_label)}">{esc(share_label)}</button>'
    )

    return f"""
      <section class="{section_class}" id="{anchor}" data-category="{esc(section['category'])}">
        <div class="section-header" role="button" tabindex="0" aria-expanded="true" aria-controls="{body_id}">
          <div class="topic-meta">
            <span class="category-dot"></span>
            <span class="category-label">{esc(label)}</span>
            <span class="coverage-badge">{esc(badge_label)}</span>
          </div>
          <div class="section-title-row">
            <h2 class="section-title">{esc(topic)}</h2>
            <span class="expand-chevron" aria-hidden="true">⌄</span>
          </div>
        </div>
        <div class="section-body" id="{body_id}">
          <p class="comparison-text">{esc(text)}</p>
          {sources_html}
          <div class="section-actions">
            {share_html}
            {citations_html}
          </div>
        </div>
      </section>"""


def _build_category_nav_html(category_nav: list[tuple[str, int]], lang: str) -> str:
    links = "".join(
        f'<a class="category-nav-link" href="#section-{section_id}">'
        f'{esc(CATEGORY_LABELS.get(cat, CATEGORY_LABELS[FALLBACK_CATEGORY])[lang])}</a>'
        for cat, section_id in category_nav
    )
    toggle_all_label = {
        "he": "הרחב הכל / כווץ הכל", "en": "Expand all / Collapse all", "de": "Alle aufklappen / einklappen",
    }[lang]
    return f"""
  <nav class="category-nav">
    <div class="category-nav-links">{links}</div>
    <button class="toggle-all-btn" type="button">{esc(toggle_all_label)}</button>
  </nav>"""


def _revision_note_html(lang: str, created_at: str | None, updated_at: str | None) -> str:
    """Small, generic revision note - shown only when a report has been
    rebuilt (synthesize.py --force) over a date that was already published
    AND the rebuild landed on a different calendar day than the original
    publish. A same-day rebuild is normal same-day operation (see CLAUDE.md's
    standing distinction between that and reopening a stable archive date),
    not a revision worth flagging to a reader who may have seen the earlier
    version. Deliberately generic wording - not tied to any one specific past
    change - since this is a reusable mechanism, not a one-off patch."""
    if not updated_at or not created_at:
        return ""
    if created_at[:10] == updated_at[:10]:
        return ""
    date_str = FORMAT_DATE[lang](updated_at[:10])
    text = {
        "he": f"עודכן לאחרונה ב-{date_str} (עדכון רטרואקטיבי בעקבות שינוי בשלב הניתוח)",
        "en": f"Last updated {date_str} (retroactive update following an analysis-stage change)",
        "de": f"Zuletzt aktualisiert am {date_str} (rückwirkende Aktualisierung nach einer Änderung der Analysephase)",
    }[lang]
    return f'<p class="revision-note">{esc(text)}</p>\n      '


def _thin_day_note_html(report_date: str, lang: str, thin_day: dict | None) -> str:
    """Thin-day banner (src/common/thin_day.py, PLAN.md v2): numbers only, built from the DB at every render,
    so render and publish reproduce it and docs/ is never hand-edited. Same look as the 25.11 manual note."""
    if not thin_day:
        return ""
    text = banner_text(report_date, thin_day["readable"], thin_day["expected"], lang)
    return f'<p class="thin-day-note" role="note">{esc(text)}</p>\n      '


def build_report_html(
    report_date: str,
    sources: list[str],
    sections: list[dict],
    lang: str,
    category_nav: list[tuple[str, int]],
    created_at: str | None = None,
    updated_at: str | None = None,
    thin_day: dict | None = None,
) -> str:
    is_he = lang == "he"
    dir_attr = "rtl" if is_he else "ltr"

    date_str = FORMAT_DATE[lang](report_date)
    page_title = {
        "he": f"דוח יומי - {date_str}",
        "en": f"Daily Geopolitics Report - {date_str}",
        "de": f"Tagesbericht - {date_str}",
    }[lang]
    eyebrow = {"he": "מעקב גאופוליטיקה יומי", "en": "Daily Geopolitics", "de": "Tägliche Geopolitik"}[lang]
    sources_label = {
        "he": "עיתונים שנסקרו היום:", "en": "Sources covering today:", "de": "Heutige Quellen:",
    }[lang]
    revision_note = _revision_note_html(lang, created_at, updated_at)
    thin_day_note = _thin_day_note_html(report_date, lang, thin_day)

    source_pills = "".join(f"<li>{esc(NEWSPAPER_DISPLAY_NAMES.get(s, s))}</li>" for s in sources)

    # Sections arrive pre-sorted by coverage (see run()) - fallback topics
    # (category == FALLBACK_CATEGORY) render inline at their sorted position,
    # not pushed into a separate trailing block: a fallback topic is only a
    # single article by construction (source_count=language_count=1), so it
    # naturally settles near the bottom on its own merit, but it is not
    # structurally forced there - a genuinely wide fallback would rank
    # normally, same as any other topic. Its own category badge ("Additional
    # Coverage") is still what visually marks it as fallback-origin.
    sections_html = "\n".join(_render_section(s, lang, show_sources=True) for s in sections)

    return f"""<!doctype html>
<html lang="{lang}" dir="{dir_attr}">
<head>
{head_meta_html(page_title, "../")}
<style>
  {font_face_css(FONT_RELATIVE_PATH)}

  {category_css()}

{theme_tokens_css()}

  * {{ box-sizing: border-box; }}

  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: "{FONT_FAMILY}", system-ui, sans-serif;
    line-height: 1.7;
  }}

  {nav_chrome_css()}

  .category-nav {{
    position: sticky;
    top: 0;
    z-index: 20;
    max-width: 44rem;
    margin: 0 auto;
    padding: .55rem 1.5rem;
    display: flex;
    align-items: center;
    gap: .75rem;
    background: var(--bg-elevated);
    border-bottom: 1px solid var(--border);
  }}
  /* Only the category pills scroll horizontally (flex:1 + min-width:0 lets
     this shrink below its content width inside the flex row, which is what
     actually makes overflow-x kick in) - .toggle-all-btn sits outside this
     scrollable area as a fixed sibling, so it's always visible without
     having to scroll the pill list first, even on a many-category day. */
  .category-nav-links {{
    display: flex;
    gap: .5rem;
    flex-wrap: nowrap;
    overflow-x: auto;
    flex: 1;
    min-width: 0;
  }}
  .category-nav-link {{
    flex-shrink: 0;
    font-size: .78rem;
    font-weight: 500;
    color: var(--text-muted);
    text-decoration: none;
    white-space: nowrap;
    padding: .3rem .7rem;
    border-radius: 999px;
    border: 1px solid var(--pill-border);
  }}
  .category-nav-link:hover {{ color: var(--masthead-accent); border-color: var(--masthead-accent); }}
  .toggle-all-btn {{
    flex-shrink: 0;
    background: none;
    border: 1px solid var(--pill-border);
    border-radius: 999px;
    padding: .3rem .7rem;
    font: inherit;
    font-size: .78rem;
    font-weight: 500;
    color: var(--text-muted);
    cursor: pointer;
    white-space: nowrap;
  }}
  .toggle-all-btn:hover {{ color: var(--masthead-accent); border-color: var(--masthead-accent); }}

  .masthead {{
    background: var(--bg-elevated);
    border-bottom: 3px solid var(--masthead-accent);
    padding: 2.75rem 1.5rem 2.25rem;
  }}
  .masthead-inner {{ max-width: 44rem; margin: 0 auto; }}
  .eyebrow {{
    margin: 0 0 .5rem;
    font-size: .85rem;
    font-weight: 600;
    letter-spacing: .04em;
    color: var(--masthead-accent);
    text-transform: uppercase;
  }}
  .report-title {{ margin: 0 0 1.5rem; font-size: 2.1rem; font-weight: 800; letter-spacing: -0.01em; }}
  .thin-day-note {{ margin: -.5rem 0 1.25rem; padding: .5rem .9rem; border-inline-start: 3px solid var(--masthead-accent); background: var(--bg); color: var(--text); font-size: .9rem; line-height: 1.5; }}
  .revision-note {{ margin: -1rem 0 1.5rem; font-size: .85rem; color: var(--text-muted); font-style: italic; }}
  .sources-row {{ display: flex; flex-wrap: wrap; align-items: center; gap: .75rem 1rem; }}
  .sources-label {{ font-size: .85rem; color: var(--text-muted); font-weight: 500; white-space: nowrap; }}
  .sources-pills {{ list-style: none; display: flex; flex-wrap: wrap; gap: .5rem; margin: 0; padding: 0; }}
  .sources-pills li {{
    background: var(--pill-bg);
    border: 1px solid var(--pill-border);
    color: var(--pill-text);
    padding: .35rem .85rem;
    border-radius: 999px;
    font-size: .85rem;
    font-weight: 500;
  }}

  .report-body {{
    max-width: 44rem;
    margin: 0 auto;
    padding: 2.25rem 1.5rem 4rem;
    display: flex;
    flex-direction: column;
    gap: 1.5rem;
  }}

  .topic-section {{
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: .9rem;
    padding: 1.5rem 1.6rem 1.65rem;
    border-inline-start: 5px solid var(--cat-color);
  }}
  /* Subtle featured-item bleed for wide-reach topics (source_count>=3 or
     language_count>=2) - the negative inline margin is symmetric (both
     sides), so a prominent card stays centered under narrower neighbors
     above/below it rather than shifting to one side; padding-inline is
     bumped by the same amount pulled out by the margin, so the actual
     text column still lines up with regular cards, not just the card box. */
  .topic-section--prominent {{
    margin-inline: -.75rem;
    padding-inline: 2.35rem;
  }}
  .topic-section--prominent .section-title {{ font-size: 1.45rem; }}

  .section-header {{ cursor: pointer; }}
  .section-header:hover .section-title {{ color: var(--masthead-accent); }}
  .topic-meta {{ display: flex; align-items: center; gap: .5rem; margin-bottom: .6rem; }}
  .category-dot {{ width: .55rem; height: .55rem; border-radius: 50%; background: var(--cat-color); flex-shrink: 0; }}
  .category-label {{
    font-size: .78rem;
    font-weight: 600;
    letter-spacing: .02em;
    color: var(--cat-color);
    background: var(--cat-bg);
    padding: .2rem .6rem;
    border-radius: 999px;
  }}
  .coverage-badge {{ font-size: .72rem; color: var(--text-muted); }}
  .section-title-row {{ display: flex; align-items: center; justify-content: space-between; gap: .75rem; }}
  .section-title {{ margin: 0; font-size: 1.3rem; font-weight: 700; line-height: 1.4; transition: color .15s ease; }}
  .expand-chevron {{
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 1.5rem;
    height: 1.5rem;
    border-radius: 50%;
    border: 1px solid var(--pill-border);
    color: var(--text-muted);
    /* Rotation is purely vertical (180deg <-> 0deg) - never left/right - so
       it reads identically in RTL and LTR, unlike a sideways-pointing chevron. */
    transform: rotate(180deg);
    transition: transform .15s ease, background .15s ease;
  }}
  .section-header:hover .expand-chevron {{ background: var(--pill-bg); }}
  .section-header[aria-expanded="false"] .expand-chevron {{ transform: rotate(0deg); }}
  .section-body {{ margin-top: .75rem; }}
  .comparison-text {{ margin: 0 0 1rem; font-size: 1rem; color: var(--text); line-height: 1.85; }}
  .section-sources {{
    margin: 0;
    font-size: .82rem;
    color: var(--text-muted);
    border-top: 1px solid var(--border);
    padding-top: .75rem;
  }}
  .section-sources b {{ color: var(--text); font-weight: 600; }}

  .section-actions {{ position: relative; margin-top: .6rem; display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; }}
  .share-link-btn {{
    background: none;
    border: none;
    padding: .2rem .3rem;
    margin: 0;
    font: inherit;
    font-size: .78rem;
    color: var(--text-muted);
    cursor: pointer;
    border-radius: .4rem;
    transition: background .15s ease, color .15s ease;
  }}
  .share-link-btn:hover {{ background: var(--pill-bg); color: var(--masthead-accent); }}
  .citations-toggle {{
    background: none;
    border: none;
    padding: .2rem .3rem;
    margin: 0;
    font: inherit;
    font-size: .78rem;
    color: var(--text-muted);
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: .35rem;
    border-radius: .4rem;
    transition: background .15s ease, color .15s ease;
  }}
  .citations-toggle:hover {{ background: var(--pill-bg); color: var(--masthead-accent); }}
  .chevron-circle {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 1.1rem;
    height: 1.1rem;
    border-radius: 50%;
    border: 1px solid var(--pill-border);
    font-size: .65rem;
    line-height: 1;
    transition: transform .15s ease;
  }}
  .citations-toggle[aria-expanded="true"] .chevron-circle {{ transform: rotate(180deg); }}
  .citations-popup {{
    position: absolute;
    top: 100%;
    inset-inline-start: 0;
    z-index: 10;
    margin-top: .4rem;
    width: max-content;
    min-width: 14rem;
    max-width: min(26rem, 100%);
    max-height: 14rem;
    overflow-y: auto;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: .5rem;
    padding: .6rem .8rem;
    box-shadow: 0 4px 14px rgba(0, 0, 0, .18);
  }}
  .citations-popup ul {{
    margin: 0;
    padding: 0;
    list-style: none;
    display: flex;
    flex-direction: column;
    gap: .4rem;
    /* Citation lines are almost entirely Latin/numeric (newspaper name, date,
       page, headline) - only the page-label word is in the page's own script.
       Forcing ltr here keeps each line in one predictable reading order
       instead of letting the surrounding RTL page bidi-reorder the mixed
       script segments (this is applied to the list, not .citations-popup
       itself, so the popup's own inset-inline-start positioning still
       follows the real page direction). */
    direction: ltr;
    text-align: left;
  }}
  .citations-popup li {{ font-size: .8rem; color: var(--text); line-height: 1.5; }}

  @media print {{
    @page {{
      size: A4;
      margin: 2cm 1.8cm;
      @bottom-center {{ content: counter(page) " / " counter(pages); font-size: 9px; color: #888; }}
    }}
{print_force_light_css()}
    body {{ background: #fff; }}
    .top-nav {{ display: none; }}
    .category-nav {{ display: none; }}
    /* The on-screen column of sections is a flex container (gap between cards). WeasyPrint lays a flex container
       out again for every page it spans, so PDF time grew with the square of the number of sections (measured
       2026-11-16: 50 sections took 209 s per language, 5 s with this rule). In print the sections are ordinary
       blocks and the gap becomes a bottom margin. The screen layout is untouched. */
    .report-body {{ display: block; }}
    .report-body > .topic-section {{ margin-bottom: 1.5rem; }}
    .report-body > .topic-section:last-child {{ margin-bottom: 0; }}
    /* .section-actions used to be display:none outright (it only ever held the
       share-link button, meaningless on paper) - but it's also the citations
       toggle+popup's containing element, so hiding it wholesale silently hid
       the citations fix below too (caught via an actual PDF-text check, not
       just reading the CSS - the popup's [hidden] override alone did nothing
       while its ancestor stayed display:none). Now only the share button is
       hidden; the container itself switches to a plain block flow so the
       citations toggle-label and popup stack vertically under it. */
    .section-actions {{ display: block; }}
    .share-link-btn {{ display: none; }}
    /* PDF is generated once from the default (all-expanded) HTML string, so
       this only guards against someone printing the live page in a browser
       after collapsing sections there - the body must never be hidden in print. */
    .section-body[hidden] {{ display: block !important; }}
    .expand-chevron {{ display: none; }}
    .section-header {{ cursor: default; }}
    /* Same reasoning as .section-body above: the citations popup is only ever
       un-hidden by the click-handler JS below, and WeasyPrint (which renders
       the PDF from this same HTML string) never runs JS - so without this,
       per-article citations would never appear in the PDF, only the plain
       "Sources: X, Y, Z" line rendered elsewhere in the section. Forcing it
       visible here does not touch the on-screen [hidden] toggle behavior,
       since this rule only applies inside @media print. */
    .citations-toggle {{ cursor: default; pointer-events: none; }}
    .citations-toggle .chevron-circle {{ display: none; }}
    .citations-popup[hidden] {{
      display: block !important;
      position: static;
      width: auto;
      max-width: none;
      max-height: none;
      overflow: visible;
      box-shadow: none;
      border: none;
      background: none;
      margin: .3rem 0 0;
      padding: 0;
    }}
  }}

  {shared_chrome_css()}
</style>
</head>
<body>
{build_nav_html("archive.html", {other: f"../{other}/report_{report_date}_{other}.html" for other in other_langs(lang)}, lang, f"report_{report_date}_{lang}.pdf")}
{_build_category_nav_html(category_nav, lang)}
  <header class="masthead">
    <div class="masthead-inner">
      <p class="eyebrow">{esc(eyebrow)}</p>
      <h1 class="report-title">{esc(page_title)}</h1>
      {revision_note}{thin_day_note}<div class="sources-row">
        <span class="sources-label">{esc(sources_label)}</span>
        <ul class="sources-pills">{source_pills}</ul>
      </div>
    </div>
  </header>
  <main class="report-body">
{sections_html}
  </main>
{build_footer_html(lang, *footer_hrefs_for(lang))}
  <script>
    function toggleSection(header) {{
      var body = document.getElementById(header.getAttribute('aria-controls'));
      var wasExpanded = header.getAttribute('aria-expanded') === 'true';
      header.setAttribute('aria-expanded', String(!wasExpanded));
      body.hidden = wasExpanded;
    }}

    document.addEventListener('click', function (e) {{
      var shareBtn = e.target.closest('.share-link-btn');
      if (shareBtn) {{
        var url = location.origin + location.pathname + '#' + shareBtn.getAttribute('data-anchor');
        navigator.clipboard.writeText(url).then(function () {{
          if (!shareBtn.dataset.original) {{ shareBtn.dataset.original = shareBtn.textContent; }}
          shareBtn.textContent = shareBtn.getAttribute('data-copied-label');
          clearTimeout(shareBtn._copyTimeout);
          shareBtn._copyTimeout = setTimeout(function () {{
            shareBtn.textContent = shareBtn.dataset.original;
          }}, 1600);
        }});
        return;
      }}

      var header = e.target.closest('.section-header');
      if (header) {{
        toggleSection(header);
        return;
      }}

      var toggleAll = e.target.closest('.toggle-all-btn');
      if (toggleAll) {{
        var headers = document.querySelectorAll('.section-header');
        var anyCollapsed = Array.prototype.some.call(headers, function (h) {{
          return h.getAttribute('aria-expanded') === 'false';
        }});
        headers.forEach(function (h) {{
          var body = document.getElementById(h.getAttribute('aria-controls'));
          h.setAttribute('aria-expanded', String(anyCollapsed));
          body.hidden = !anyCollapsed;
        }});
        return;
      }}

      var toggle = e.target.closest('.citations-toggle');
      document.querySelectorAll('.citations-popup:not([hidden])').forEach(function (popup) {{
        if (!toggle || popup.id !== toggle.getAttribute('aria-controls')) {{
          popup.hidden = true;
          var btn = document.querySelector('[aria-controls="' + popup.id + '"]');
          if (btn) btn.setAttribute('aria-expanded', 'false');
        }}
      }});
      if (toggle) {{
        var popup = document.getElementById(toggle.getAttribute('aria-controls'));
        var wasHidden = popup.hidden;
        popup.hidden = !wasHidden;
        toggle.setAttribute('aria-expanded', String(wasHidden));
      }}
    }});
    document.addEventListener('keydown', function (e) {{
      if (e.key === 'Escape') {{
        document.querySelectorAll('.citations-popup:not([hidden])').forEach(function (popup) {{
          popup.hidden = true;
        }});
        return;
      }}
      var header = e.target.closest('.section-header');
      if (header && (e.key === 'Enter' || e.key === ' ')) {{
        e.preventDefault();
        toggleSection(header);
      }}
    }});
  </script>
</body>
</html>
"""


def _ensure_font_asset() -> None:
    dest = REPORTS_DIR / "assets" / "fonts" / FONT_SOURCE_PATH.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        shutil.copyfile(FONT_SOURCE_PATH, dest)


def render_report(conn, report_date: str) -> None:
    report_row = get_report(conn, report_date)
    if report_row is None:
        print(f"No report found for {report_date} - run synthesize.py for this date first.")
        return

    sources = json.loads(report_row["sources_included"])

    raw_sections = get_report_sections_for_date(conn, report_date)
    if not raw_sections:
        print(f"Report for {report_date} exists but has no sections - nothing to render.")
        return

    sections = []
    for s in raw_sections:
        newspapers = [r["newspaper"] for r in get_section_articles(conn, s["id"])]
        citations = [dict(r) for r in get_section_citations(conn, s["id"])]
        sections.append(
            {
                "id": s["id"],
                "topic_label_he": s["topic_label_he"],
                "topic_label_en": s["topic_label_en"],
                "topic_label_de": s["topic_label_de"],
                "comparison_text_he": s["comparison_text_he"],
                "comparison_text_en": s["comparison_text_en"],
                "comparison_text_de": s["comparison_text_de"],
                "category": s["category"],
                "newspapers": newspapers,
                "citations": citations,
            }
        )

    # German is only rendered once every section of this report has been backfilled/
    # generated in German - a report synthesized before the 2026-09-22 trilingual
    # change (and not yet covered by scripts/backfill_german_translation.py) has
    # topic_label_de/comparison_text_de = NULL, and this is the one place that
    # matters: writing "None" into the page would be worse than just not writing a
    # German file yet. he/en are unaffected either way.
    render_langs = ["he", "en"]
    if all(s["topic_label_de"] and s["comparison_text_de"] for s in sections):
        render_langs.append("de")
    else:
        print(f"  note: German content missing for some section(s) of {report_date} - skipping the German render.")

    _ensure_font_asset()

    thin_day = thin_day_status(conn, report_date)
    if thin_day:
        print(f"  thin-day: {thin_day['readable']} newspaper(s) against a usual {thin_day['expected']:g} - banner shown")

    # Order topics by cross-border reach (language_count desc, source_count
    # desc as tiebreaker) - a zoom-out-to-zoom-in reading order, not the
    # arbitrary order stage-1 grouping happened to return them in. Fallback
    # topics are sorted in on equal footing, not forced to the end (see the
    # comment in build_report_html).
    sections.sort(key=lambda s: tuple(-x for x in section_coverage(s["newspapers"])))

    main_count = sum(1 for s in sections if s["category"] != FALLBACK_CATEGORY)
    fallback_count = len(sections) - main_count

    # Sticky-nav jump targets: one per category actually present that day (not
    # a fixed list of 8), each pointing at that category's first section in
    # the coverage-sorted order above - so jumping there lands on exactly what
    # the reader would scroll to anyway. Nav item order itself follows
    # CATEGORY_LABELS' fixed key order (stable day-to-day), independent of
    # where each category's content happens to land in the sorted report.
    first_id_for_category: dict[str, int] = {}
    for s in sections:
        first_id_for_category.setdefault(s["category"], s["id"])
    category_nav = [
        (cat, first_id_for_category[cat]) for cat in CATEGORY_LABELS if cat in first_id_for_category
    ]

    timings = []  # (lang, html seconds, pdf seconds or None, pdf pages or None) - printed once at the end
    for lang in render_langs:
        t_html = time.perf_counter()
        html_str = build_report_html(
            report_date, sources, sections, lang, category_nav,
            created_at=report_row["created_at"], updated_at=report_row["updated_at"],
            thin_day=thin_day,
        )

        t_html = time.perf_counter() - t_html
        out_dir = REPORTS_DIR / lang
        out_dir.mkdir(parents=True, exist_ok=True)
        html_path = out_dir / f"report_{report_date}_{lang}.html"
        html_path.write_text(html_str, encoding="utf-8")
        print(f"  wrote {html_path}")

        if WEASYPRINT_AVAILABLE:
            pdf_path = out_dir / f"report_{report_date}_{lang}.pdf"
            t_pdf = time.perf_counter()
            document = WeasyHTML(string=html_str, base_url=str(html_path)).render()  # same work as write_pdf(), page count included
            document.write_pdf(str(pdf_path))
            timings.append((lang, t_html, time.perf_counter() - t_pdf, len(document.pages)))
            print(f"  wrote {pdf_path}")
        else:
            print("  PDF skipped: WeasyPrint/GTK runtime not available on this machine.")

    if timings:  # one line, so it survives the 40-line stdout tail the daily log keeps
        print("Render timing: " + " | ".join(f"{l}: html {h:.1f}s, pdf {p:.1f}s, {n} pages" for l, h, p, n in timings))
    print(
        f"\nRender complete for {report_date}: {len(sections)} section(s) "
        f"({main_count} main + {fallback_count} additional-coverage)."
    )


def run(report_date: str) -> None:
    conn = get_connection()
    init_db(conn)
    render_report(conn, report_date)
    conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Reporting stage 2: render a synthesized report to bilingual HTML+PDF."
    )
    parser.add_argument("--date", required=True, help="Report date to render, format YYYY-MM-DD.")
    args = parser.parse_args()
    run(report_date=args.date)
