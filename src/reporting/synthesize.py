"""Reporting stage 1: synthesize cross-source topic sections for one report date.

Two-stage architecture: a single grouping pass (Sonnet, compact article fields only,
Hebrew/English topic labels only) places every article into a real-world topic, then
one comparison-writing call per topic (Sonnet, full article fields, run concurrently
with prompt caching on the shared system prompt) writes the trilingual comparison -
Hebrew, English and German. Replaces the original single-mega-call design, which
became unstable at 9+ sources / 250+ articles - see PROJECT_LOG.md 4.23 for the
failure history that motivated this. German was added to Stage 2 only, generated
natively from the source articles alongside Hebrew/English in the same call - not a
translation pass, and Stage 1 (grouping) is untouched by the trilingual expansion,
by design (see PROJECT_LOG.md 4.4x): Stage 1 already has a known, unexplained
"mostly unassigned" failure mode, and this keeps German's addition from being able
to make that worse. Stage 2 also invents topic_label_de itself (Stage 1's
topic_label_he/en are given to it only as context, not translated).
Results are stored in reports / report_sections / report_section_articles.
Independent one-shot run - not a long-running daemon.
"""

import argparse
import json
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from src.common import batch_runner
from src.common.about_content import CONTENT
from src.reporting.render import NEWSPAPER_COUNTRIES, NEWSPAPER_DISPLAY_NAMES
from src.reporting.text_checks import (  # one shared copy for the daily and the biweekly writer
    attached_prefix_repairs,
    fix_attached_prefixes,
    foreign_script_chars,
    hebrew_newspaper_name_tells,
    latin_name_form_counts,
    low_hebrew_ratio,
    mixed_script_words,
    problem_kind,
    problems_feedback,
    tag_fragments,
    writer_problems,
)
from src.common.db import (
    BATCH_STAGE_SUFFIX,
    close_api_batch,
    delete_report,
    get_articles_for_date,
    get_connection,
    get_open_api_batches,
    get_report,
    get_sources_for_date,
    init_db,
    insert_api_batch,
    insert_report,
    insert_report_section,
    link_section_article,
    print_usage_summary,
    record_api_usage,
    summarize_api_usage,
    usage_marker,
    report_exists,
    report_row_exists,
)

# Windows defaults stdout to the cp1252 console codepage even when redirected
# to a file, which raises UnicodeEncodeError on any print() containing a
# character outside it (e.g. Balkan/Slavic names) - fatal mid-run otherwise.
sys.stdout.reconfigure(encoding="utf-8")

PROJECT_ROOT = Path(__file__).resolve().parents[2]

MODEL = "claude-sonnet-5"

FALLBACK_PREFIX_HE = "כיסוי נוסף (לא שובץ להשוואה בין מקורות): "
FALLBACK_PREFIX_EN = "Additional coverage (not merged into a cross-source comparison): "
FALLBACK_PREFIX_DE = "Zusätzliche Berichterstattung (nicht in einen quellenübergreifenden Vergleich einbezogen): "

# Stage 1 (grouping) retry threshold - same value/spirit as the old single-call
# fallback threshold, now scoped narrowly to "did stage 1 place every article,"
# which is cheap to recheck and retry (one small call, not the whole day's work).
GROUPING_RATIO_THRESHOLD = 0.20

# Stage 1 output budget. Raised 16,000 -> 20,000 on 2026-10-30 (PROJECT_LOG 4.113): the 466-article day used
# 13,970 tokens (~30 per article, 87% of the old ceiling), so the old ceiling held ~530 articles. 20,000 stays under
# the ~21,333 cutoff above which the SDK refuses a non-streaming request. A truncated answer is not a crash: it
# shows up as unassigned articles (retry once, then per-article fallback sections), so the warning below fires
# BEFORE that happens.
STAGE1_MAX_TOKENS = 20000
STAGE1_NEAR_CEILING_RATIO = 0.85


def stage1_ceiling_warning(output_tokens: int, stop_reason: str | None, max_tokens: int = STAGE1_MAX_TOKENS) -> str | None:
    """A human-readable warning when the stage-1 answer came close to (or hit) its output ceiling, else None."""
    if stop_reason == "max_tokens" or output_tokens >= max_tokens:
        return (f"STAGE-1 OUTPUT HIT THE CEILING: {output_tokens} of {max_tokens} tokens (stop_reason={stop_reason}) - "
                f"the grouping is probably truncated; unassigned articles will fall back to individual sections")
    if output_tokens >= STAGE1_NEAR_CEILING_RATIO * max_tokens:
        return (f"STAGE-1 OUTPUT NEAR CEILING: {output_tokens} of {max_tokens} tokens "
                f"({output_tokens / max_tokens:.0%}) - one more heavy day may truncate the grouping")
    return None

# Not rate-limit-driven (this tier allows far more - measured: 1000 req/min, 2M
# input tok/min, 400K output tok/min, vs. the ~25-30 calls a typical day needs) -
# a plain engineering choice for manageable error-handling/progress-reporting.
STAGE2_CONCURRENCY = 6

# --- Message Batches API for stage 2 (SYNTH_USE_BATCH; PROJECT_LOG 4.136) ---------------------------------------------
# Stage 1 (grouping) stays a regular call. Each topic's first-attempt comparison goes out in ONE batch (50% price;
# build_stage2_params() is the single definition of the request, shared with write_topic_comparison()). Everything
# after an answer comes back is the same per-topic logic as before: a suspicious answer, a Hebrew-letter newspaper name
# or a nationality-framed opening takes the regular synchronous retry, and a topic without a usable batch result
# (errored/expired/canceled/refused/malformed, batch timed out or unreadable) takes the regular synchronous path.
# Experiment 2026-11-10 (replay of 9.11 and 6.11 stored groupings, 214 topics): 0 failures, 3.1 min wait, 0.48 of the
# synchronous cost, cache hit 80-85%. End to end on a DB copy (9.11, 73 topics): all answered by the batch, 4.4 min
# for the whole stage, 50% price in the stage summary. ON from 13:52 on 2026-11-10, turned OFF the same day after the first daily run crashed on a '%' in the --batch help
# text (argparse), which no test exercised. ON again since 2026-11-11 with Meir's explicit approval (first daily run in batch:
# 102/102 topics, stage 2 cost 0.54 of baseline, 0 fallbacks to regular calls; PROJECT_LOG 4.140/4.141). Run once with --batch / --no-batch.
SYNTH_USE_BATCH = True
SYNTH_BATCH_TIMEOUT_SECONDS = 12 * 60  # 3.1 min observed for 215 requests; the worst case adds a full synchronous pass
SYNTH_BATCH_POLL_SECONDS = 20.0
SYNTH_BATCH_STAGE = "synthesize"

CATEGORIES = [
    "security_conflict",
    "diplomacy_international",
    "trade_economics",
    "domestic_politics",
    "migration_society",
    "society_culture",
    "technology_media",
    "energy_environment",
]

FALLBACK_CATEGORY = "additional_coverage"

# --- Stage 1: topic grouping (one call/day, compact fields, no prose) -------

STAGE1_SYSTEM_PROMPT = """You are a synthesis editor for a geopolitical news-monitoring report, doing the first of two passes over today's articles. You will be given a compact list of individual articles already identified from today's editions of several newspapers - each with an id, source newspaper, headline, and an original per-article topic tag and stance summary (no full excerpt at this stage - that comes later).

Your task in this pass: group the articles by the actual real-world topic/story a reader would recognize as "the same conversation" - not by matching the literal per-article topic tag string, which was generated independently for each article and may use different wording for the same underlying subject. Use your own judgment of the substantive subject matter. Do NOT write any comparison prose in this pass - a later pass handles that, per topic, once grouping is settled.

The goal is an integrative picture of the day's major geopolitical issues - not maximally granular, one-article-per-topic splitting. If two or more articles, even from different sources, cover related aspects of the same broader issue, group them together even if their specific angle differs somewhat. When there is reasonable doubt about whether two articles belong together, prefer the broader, more richly-populated topic over a narrower split - a report of a few substantial, well-populated topics serves the reader's need for a coherent daily picture far better than many thin, single-article ones.

Rules:
- A topic can be covered by anywhere from one source to all of them.
- Every article id you were given must appear in exactly one topic's article_ids - do not omit any article, and do not place the same article in more than one topic.
- If two or more articles from the SAME newspaper describe the same specific event (for example, a front-page teaser and a fuller inside article about the same story), they still belong together in the same topic here - a later pass handles merging them into one voice.

Character set: every output field may contain ONLY Hebrew letters (in Hebrew text), Latin letters (including accented ones such as ä ö ü ß é), digits and standard punctuation - never Cyrillic, Arabic, Devanagari, Thai, CJK or any other script, not even as a by-product of trying to phonetically transcribe a non-English name. When you are not certain of the exact Hebrew transliteration of a name (Russian names, German names with umlauts, etc.), keep the name in its original Latin spelling instead of transliterating it.

For each topic, call record_topic_groups with one entry containing:
- topic_label_he / topic_label_en: a short section heading identifying the topic/story, in Hebrew and English respectively. Pay attention to correct Hebrew grammar, including gender agreement between numbers and nouns. The Hebrew heading must be natural, idiomatic Hebrew that means exactly what the English one means - never a word-for-word calque. Failures seen in published reports: "Iran war spillover" rendered as "מהומות עוטפות מערכת היחסים", "Trump tactics" rendered as "מרגלות טראמפ", "gerrymandering" written "גרמנדרינג" (the standard form is "ג'רימנדרינג"). If you cannot find a natural Hebrew equivalent, simplify the heading rather than inventing wording.
- category: the single best-fitting category for this topic, chosen from a fixed list (see the tool schema) - security_conflict, diplomacy_international, trade_economics, domestic_politics, migration_society, society_culture, technology_media, or energy_environment. Pick whichever category captures the topic's primary/dominant angle; every topic must get exactly one.
- article_ids: the ids of every input article belonging to this topic.

If you are given no articles, call record_topic_groups with an empty topics list."""

GROUP_TOOL = {
    "name": "record_topic_groups",
    "description": "Group today's articles into real-world topics, without writing comparison prose yet.",
    "input_schema": {
        "type": "object",
        "properties": {
            "topics": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "topic_label_he": {"type": "string"},
                        "topic_label_en": {"type": "string"},
                        "category": {"type": "string", "enum": CATEGORIES},
                        "article_ids": {"type": "array", "items": {"type": "integer"}},
                    },
                    "required": ["topic_label_he", "topic_label_en", "category", "article_ids"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["topics"],
        "additionalProperties": False,
    },
    "strict": True,
}


def format_articles_compact(articles) -> str:
    blocks = []
    for a in articles:
        blocks.append(
            f"id={a['id']} | newspaper={a['newspaper']} | headline: {a['headline']}\n"
            f"  original topic tag: {a['region_topic']}\n"
            f"  stance: {a['stance_summary']}"
        )
    return "\n\n".join(blocks)


def group_articles_into_topics(client: anthropic.Anthropic, articles, model: str = MODEL) -> tuple[list[dict], dict]:
    """`model` defaults to the production Stage 1 model (MODEL) - the parameter
    exists so a controlled experiment can swap just this one call (e.g. to
    compare Sonnet vs. Opus on the known "mostly unassigned" failure mode,
    2026-09-23) without touching Stage 2 or any other part of the pipeline.
    Not wired to any production behavior change unless --stage1-model is
    passed explicitly - see run()'s argparse default.

    tool_choice is model-conditional, not a single fixed value - discovered
    2026-09-23 running the model-comparison experiment referenced above, in
    that order:
    1. claude-opus-5-5 rejects forced tool_choice outright (400 "tool_choice:
       type 'tool' and 'any' are not supported for this model" - the same
       restriction the Fable 5.1 family has), so it requires {"type": "auto"}
       plus an explicit "call the tool" instruction.
    2. Switching Sonnet to that same "auto" mode as a blanket fix broke
       Sonnet badly: repeated real runs on the 2026-09-18/21 inputs went from
       8/8 successful under forced tool_choice to 3/8 under auto, each
       failure burning the full 16,000-token output budget on free-text
       reasoning instead of calling the tool. Forced tool_choice measurably
       helps Sonnet specifically - auto is a requirement for Opus 5.5, not a
       general improvement, and reverting Sonnet to forced was necessary to
       avoid a real reliability regression in production."""
    articles_text = format_articles_compact(articles)
    forced_tool_choice_incompatible = model == "claude-opus-5-5"
    tool_choice = {"type": "auto"} if forced_tool_choice_incompatible else {"type": "tool", "name": "record_topic_groups"}
    user_content = f"Today's articles ({len(articles)} total):\n\n{articles_text}"
    if forced_tool_choice_incompatible:
        user_content += "\n\nCall record_topic_groups exactly once with your grouping - do not respond with plain text."

    response = client.messages.create(
        model=model,
        max_tokens=STAGE1_MAX_TOKENS,  # under the ~21,333 non-streaming cutoff for this model
        thinking={"type": "adaptive"},
        output_config={"effort": "medium"},
        system=STAGE1_SYSTEM_PROMPT,
        tools=[GROUP_TOOL],
        tool_choice=tool_choice,
        messages=[{"role": "user", "content": user_content}],
    )
    record_api_usage("synthesize_stage1", model, response.usage)
    usage = {
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
        "cache_creation_input_tokens": getattr(response.usage, "cache_creation_input_tokens", 0) or 0,
        "cache_read_input_tokens": getattr(response.usage, "cache_read_input_tokens", 0) or 0,
        "stop_reason": getattr(response, "stop_reason", None),  # audit only (stage-1 grouping audit below)
    }
    ceiling_warning = stage1_ceiling_warning(response.usage.output_tokens, response.stop_reason)
    if ceiling_warning:
        print(f"  *** {ceiling_warning} ***")
        usage["ceiling_warning"] = ceiling_warning
    tool_use = next((b for b in response.content if b.type == "tool_use"), None)
    if tool_use is None:
        print(
            f"  warning: stage-1 grouping response had no tool_use block at all "
            f"(stop_reason={response.stop_reason}) - treating as 0 topics."
        )
        return [], usage
    topics = tool_use.input.get("topics")
    if not isinstance(topics, list):
        print(
            f"  warning: malformed stage-1 grouping response (stop_reason={response.stop_reason}, "
            f"no valid 'topics' list) - treating as 0 topics."
        )
        return [], usage
    return topics, usage


# --- Stage 2: per-topic comparison (one call/topic, full fields, cached) ----

# A real excerpt of the project's established German house style (src/common/about_content.py),
# given to the model as a concrete register/terminology anchor for comparison_text_de/topic_label_de
# below - the same anchor scripts/backfill_german_translation.py uses for the archive, so newly
# generated and backfilled German sections read consistently. Added 2026-09-22 for the trilingual
# expansion - see CLAUDE.md "השלב הבא: תלת-לשוניות" for why this lives in Stage 2 only, not Stage 1.
_GERMAN_STYLE_ANCHOR = CONTENT["de"]["sections"][0]["blocks"][0][1]

# Built from the canonical mapping instead of typed out: the typed copy that used to sit in the prompt
# stopped at 11 names and silently lacked Frankfurter Allgemeine Zeitung, Neue Zürcher Zeitung and The
# Globe and Mail (added 2026-10-12) - the 19.10 report then rendered the first one in Hebrew letters
# with Arabic characters in the middle (PROJECT_LOG 4.105).
_NEWSPAPER_NAME_LIST = ", ".join(f'"{name}"' for name in NEWSPAPER_DISPLAY_NAMES.values())

# Home country of every newspaper, injected into the stage-2 prompt (PROJECT_LOG 4.131): the model used to see only the
# newspaper key and the articles' topic tags, so a story about the US filed by a British paper's US desk could be
# written up as "the American papers ... The Guardian". Built from NEWSPAPER_COUNTRIES (the same mapping the framing
# gate uses), so the prompt, the gate and the audit below can never disagree.
_NEWSPAPER_COUNTRY_LIST = "; ".join(
    f"{NEWSPAPER_DISPLAY_NAMES[key]} = {country}" for key, country in NEWSPAPER_COUNTRIES.items() if key in NEWSPAPER_DISPLAY_NAMES
)

STAGE2_SYSTEM_PROMPT = f"""You are a synthesis editor for a geopolitical news-monitoring report, writing the cross-source comparison for ONE already-identified topic (grouping already happened in an earlier pass). You will be given every article assigned to this topic, each with an id, source newspaper, headline, an original per-article topic tag, a stance summary, and a key excerpt, plus that topic's already-decided English and Hebrew labels, for reference only.

Your task: write a comparative analysis (a few sentences to a short paragraph) of how the sources covering this topic frame it differently, their differing emphasis, stance, or angle, not a neutral summary of "what happened." If two or more articles from the SAME newspaper describe the same specific event (for example, a front-page teaser and a fuller inside article about the same story), treat them as ONE voice for that newspaper in your narrative, do not present that newspaper's position on the same event twice, even though you were given both ids. If only one source covers the topic, describe that source's stance/angle on its own.

Attribution: some articles carry an "author (byline)" line, this marks a named opinion columnist or a signed letter/op-ed, not straight institutional reporting. When an article has a named author, attribute its claim/stance to that PERSON, not to the newspaper as an institution, for example "In his column in The Los Angeles Times, Jonah Goldberg argues..." or "In a letter to The Guardian, Mergen Mongush writes...", never "The Los Angeles Times argues..." for that same piece. Reserve institutional phrasing ("The Guardian reports...", "Die Welt argues...") for articles with no author line, these are presumed to be unsigned reporting or an unsigned editorial position, where attributing the newspaper itself is correct. When a topic mixes both (a signed column alongside unsigned reporting from other sources), attribute each article according to its own author line, do not let one override the other.

Reference sources by name only, never by article id or page number. Article id numbers must NEVER appear inside comparison_text_he/en/de, in any language, even in parentheses. For example, write "The Daily Telegraph and Die Welt report...", never "The Daily Telegraph (257, 265, 266) and Die Welt (284) report...". Write natural, fluent prose in each language conveying the same substantive content, not a mechanical translation of one into the other (and not a translation of comparison_text_he or comparison_text_en into German either, compose comparison_text_de independently, from the same source articles).

Newspaper names: whenever you refer to a source by name, you must use EXACTLY one of these forms, in their original Latin script, never transliterate, translate, abbreviate, or mix scripts, in any language: {_NEWSPAPER_NAME_LIST}. This applies identically inside Hebrew and German text, a Latin-script proper name is never rendered in Hebrew letters or Germanized. For example, a correct Hebrew sentence looks like: "The Daily Telegraph מדווח כי הממשלה הבריטית...", never "הדיילי טלגרף", "טלגרף", or any other transliteration or mangled rendering of the name. The same rule covers ANY other newspaper, magazine or media outlet you mention by name, for example a regional paper that one of the sources quotes, such as "Lausitzer Rundschau" (never "הלאוזיצר רונדשאו"): keep its original Latin-script name.

Newspaper nationality: the home country of each newspaper is fixed: {_NEWSPAPER_COUNTRY_LIST}. (The Economist is treated as an international outlet, belonging to no single country; The Globe and Mail is Canadian; Neue Zürcher Zeitung is Swiss, German-language but not German.) A newspaper's country is NOT the country its article is about, and NOT the desk or edition that filed it: The Guardian is a British newspaper even when the piece comes from its Guardian US desk and is about American politics. Never group or label newspapers by nationality or language ("the American papers", "both British outlets", "the German-language press", "die amerikanischen Zeitungen", "העיתונים הבריטיים") unless EVERY newspaper you place in that group has that country in the list above. If in doubt, name the newspapers and do not label them by country.

Hebrew grammar: comparison_text_he must be grammatically correct, standard Hebrew. Pay particular attention to gender agreement between numbers and the nouns they modify, for example "שתי זוויות" not "שני זוויות" (זווית is feminine), "שלוש כתבות" not "שלושה כתבות" (כתבה is feminine). When attributing a claim to a named columnist, use exactly the form "בטור ב-{{שם המקור}}" (for example "בטור ב-Süddeutsche Zeitung", "בטור ב-The Guardian"), never insert an extra word between "בטור ב" and the source name (for example "בטור בזמן Die Welt" is wrong, no such word belongs in this phrase, regardless of which source it precedes). Also watch for part-of-speech mismatches between an adjective and the noun it modifies, an adjective like "מושחת" (corrupt) correctly describes a concrete entity (a regime, an administration, officials, an economy, e.g. "מערכת מושחתת", "פקידים מושחתים") but not an abstract concept such as a fear or concern (never "חששות מושחתות", if the intended meaning involves corruption as a concept, phrase it with "שחיתות" itself as the noun, e.g. "חששות מפני שחיתות"). Reread each Hebrew sentence you write for all of these kinds of errors before finalizing it.
Hebrew terminology: the Hebrew term for the US "midterm elections" is "בחירות האמצע".

Hebrew style rules (each one is a mistake observed in published reports, PROJECT_LOG 4.105):
(1) Definite construct state (smichut): in a definite chain "X of Y" the definite article belongs to the SECOND noun (the dependent one), never to the first. Correct: "ושאלת ניגוד העניינים", "בנתוני דעת הקהל", "ניגוד העניינים". Incorrect: "ושאלת הניגוד עניינים", "בנתוני הדעת הקהל".
(2) Terminology: write "בדלנות" / "בדלנים" / "בדלנית" for separatism / separatists / separatist, never "פרדתנות", "פרדתנים" or "פרדתנית" (a non-standard rendering of the word).
(3) Direct quotations are translated into the language of the text you are writing. Keep a quotation in its original language only when translating it would lose something real, a pun, a coined word, or a distinctive turn of phrase whose exact wording is the point, and then give a short paraphrase in the text's own language next to it. Translate: Trump's plain statement "doesn't want to end this war, and probably never did" becomes "אינו רוצה לסיים את המלחמה, וכנראה מעולם לא רצה". Keep (with a paraphrase): a coinage like "Remoaners", whose meaning depends on the English wording.
(4) Students vs. school pupils: English "student" covers both, Hebrew and German do not. Hebrew "תלמידים" / German "Schüler" are school pupils (high school, lycée); Hebrew "סטודנטים" / German "Studenten" or "Studierende" are university students. Decide from the evidence in the articles, the German-language sources ("Schüler" vs. "Student"), and cues such as high school, lycée, class sizes, school funding versus campuses, universities, admissions, and write the matching word in all three languages. Never default to "סטודנטים" just because the English word is "student". If the movement includes both groups, say so ("תלמידים וסטודנטים").

Newspaper names always take grammatically MASCULINE agreement in Hebrew (verbs, possessive suffixes, relative pronouns), regardless of any grammatical gender implied by the source language or the English name's surface form, this applies even when a newspaper name is itself grammatically feminine in its own language, such as German "Die Welt" or "Die Zeit" ("die" is feminine in German), or sounds like it could be feminine in English. Correct: "Die Welt מציע", "Die Welt, המציג את העמדה". Incorrect: "Die Welt מציעה", "Die Welt, המציגה את העמדה". The agreement must survive a phrase placed between the newspaper name and the verb, in particular the name of an author of a different grammatical gender: correct "USA Today, בכתבתה של קריסטין פיליפס, מוסיף זווית"; incorrect "USA Today, בכתבתה של קריסטין פיליפס, מוסיפה זווית" (the verb wrongly agrees with the feminine author instead of the newspaper). The same applies to a compound subject: "Neue Zürcher Zeitung ו-Süddeutsche Zeitung נוקטים" not "נוקטות". This rule applies only when the newspaper name itself is the direct grammatical subject, a sentence whose real subject is a feminine Hebrew noun like "הכתבה" (the article) or "כתבה חתומה בידי X" (an article signed by X) correctly keeps feminine agreement with that noun even when the newspaper is named nearby (e.g. "הכתבה ב-Der Spiegel ממסגרת..." is correct, "הכתבה", not "Der Spiegel", is the subject there). Never introduce a Hebrew descriptor that misidentifies what kind of outlet a source is just to make the grammar work (e.g. calling Der Spiegel a "סוכנות ידיעות", a news agency, is both factually wrong, it is a magazine, and forces incorrect feminine agreement since "סוכנות" is a feminine noun), if a sentence's grammar would require that kind of workaround, restructure the sentence instead.

German: topic_label_de and comparison_text_de must read as if written natively in German by a professional journalist, in the same formal-but-readable register (Hochsprache) as this real excerpt of the project's established German house style: "{_GERMAN_STYLE_ANCHOR}", match that register and, where it fits naturally, its established terms (e.g. "Meinungsbeitrag(e)" for an opinion piece, "Vergleich" for the cross-source comparison, "Quelle"/"Zeitung" for a source). topic_label_de is a natural German label for this topic, not a translation of topic_label_en or topic_label_he, use those two only as context for what the topic is. Pay particular attention to German article/adjective/case agreement (der/die/das and declension) and noun-number agreement; reread each German sentence for this kind of agreement error before finalizing it.

Character set: every output field may contain ONLY Hebrew letters (in Hebrew text), Latin letters (including accented ones such as ä ö ü ß é), digits and standard punctuation, never Cyrillic, Arabic, Devanagari, Thai, CJK or any other script, not even as a by-product of trying to phonetically transcribe a non-English name. When you are not certain of the exact Hebrew transliteration of a name (Russian names, German names with umlauts, etc.), keep the name in its original Latin spelling instead of transliterating it.

Punctuation in the Hebrew text: do not use a spaced hyphen (" - "), an en dash or an em dash as a separator inside a sentence, in comparison_text_he or in any Hebrew label. Use a comma, a colon, parentheses, or end the sentence and start a new one. Hyphens that belong to the words themselves stay as normal Hebrew usage: a prefix before a number or a Latin name (ב-2028, ה-Guardian), compound names (רוסיה-אוקראינה) and ranges written without spaces (3-4 בספטמבר).

Call record_topic_comparison exactly once with topic_label_de, comparison_text_he, comparison_text_en, and comparison_text_de."""

COMPARE_TOOL = {
    "name": "record_topic_comparison",
    "description": "Record the cross-source comparison for this one topic, in all three languages.",
    "input_schema": {
        "type": "object",
        "properties": {
            "topic_label_de": {"type": "string"},
            "comparison_text_he": {"type": "string"},
            "comparison_text_en": {"type": "string"},
            "comparison_text_de": {"type": "string"},
        },
        "required": ["topic_label_de", "comparison_text_he", "comparison_text_en", "comparison_text_de"],
        "additionalProperties": False,
    },
    "strict": True,
}


def format_articles_for_prompt(articles) -> str:
    blocks = []
    for a in articles:
        author = (a["author"] or "").strip()
        author_line = f"  author (byline): {author}\n" if author else ""
        blocks.append(
            f"id={a['id']} | newspaper={a['newspaper']} | headline: {a['headline']}\n"
            f"{author_line}"
            f"  original topic tag: {a['region_topic']}\n"
            f"  stance: {a['stance_summary']}\n"
            f'  excerpt: "{a["key_excerpt"]}"'
        )
    return "\n\n".join(blocks)


def build_stage2_params(topic: dict, topic_articles, feedback: str | None = None) -> dict:
    """The one definition of a stage-2 request - used by write_topic_comparison() and, unchanged, by the batch path."""
    articles_text = format_articles_for_prompt(topic_articles)
    return dict(
        model=MODEL,
        max_tokens=6000,  # was 4096 for he/en; headroom raised for the added de fields (2026-09-22)
        system=[
            {
                "type": "text",
                "text": STAGE2_SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        tools=[COMPARE_TOOL],
        tool_choice={"type": "tool", "name": "record_topic_comparison"},
        messages=[
            {
                "role": "user",
                "content": (
                    f"Topic: {topic['topic_label_en']} / {topic['topic_label_he']}\n\n"
                    f"Articles ({len(topic_articles)} total):\n\n{articles_text}"
                    + (f"\n\n{feedback}" if feedback else "")
                ),
            }
        ],
    )


def write_topic_comparison(client: anthropic.Anthropic, topic: dict, topic_articles, feedback: str | None = None) -> tuple[dict, dict]:
    """Returns (usage, comparison). Raises on failure - caller handles retry/fallback."""
    response = client.messages.create(**build_stage2_params(topic, topic_articles, feedback))
    record_api_usage("synthesize_stage2", MODEL, response.usage, ref=topic["topic_label_en"][:60])
    tool_use = next(b for b in response.content if b.type == "tool_use")
    comparison = {
        "topic_label_de": tool_use.input["topic_label_de"],
        "comparison_text_he": tool_use.input["comparison_text_he"],
        "comparison_text_en": tool_use.input["comparison_text_en"],
        "comparison_text_de": tool_use.input["comparison_text_de"],
    }
    usage = {
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
        "cache_creation_input_tokens": getattr(response.usage, "cache_creation_input_tokens", 0) or 0,
        "cache_read_input_tokens": getattr(response.usage, "cache_read_input_tokens", 0) or 0,
    }
    return usage, comparison


# Cheap symptom-catching guard (2026-09-24, PROJECT_LOG action item 45) - NOT
# full content-quality validation, and not a claim about root cause (still
# unknown, and only two real data points exist - see PROJECT_LOG). Catches
# the two concrete failure shapes actually observed in the wild: a
# comparison_text field that's suspiciously short (a single word or a bare
# number, e.g. "0" or "only"), or one carrying a leftover HTML/XML tag
# fragment (e.g. "</ant") - both look like truncated/malformed model output,
# not a legitimate short-but-complete sentence (the shortest real comparisons
# seen in production run well over 100 characters).
SUSPICIOUS_OUTPUT_MIN_LENGTH = 50
_SUSPICIOUS_TAG_FRAGMENT = re.compile(r"</\w+")
_SUSPICIOUS_BARE_NUMBER = re.compile(r"^\d+$")


def _looks_suspicious(text: str) -> bool:
    if not text or len(text) < SUSPICIOUS_OUTPUT_MIN_LENGTH:
        return True
    return bool(_SUSPICIOUS_TAG_FRAGMENT.search(text) or _SUSPICIOUS_BARE_NUMBER.match(text.strip()))


# ---------------------------------------------------------------------------
# Final-text audit (2026-10-19, PROJECT_LOG 4.102). Cross-model proofreading of
# the published 18.10/19.10 PDFs found text that no prompt rule had prevented:
# characters from other scripts leaking into Hebrew words (Cyrillic inside a
# surname, Arabic inside "Frankfurter Allgemeine Zeitung") and a prose number
# ("four newspapers") that disagreed with the sources actually cited. A scan
# of the whole archive showed the script leak is systemic (99 stray characters
# on 19 dates), not two isolated cases. So, per the project's rule of preferring
# a generic code-level net over case-by-case prompt fixes:
#   * foreign-script characters make a topic's comparison count as "suspicious"
#     in the existing per-topic retry gate (retry once, then per-article fallback);
#   * audit_sections() then checks every field of the final sections - including
#     the stage-1 labels that the retry gate cannot re-ask - and reports flags.
# ---------------------------------------------------------------------------
# (the allowed-character whitelist and foreign_script_chars() now live in text_checks.py, shared with the biweekly writer)


# A digit 1 wedged between two names/words by a hyphen or space ("X-1 Y", "X 1-Y") - the
# shape reviewers reported for a Hebrew vav-hyphen ("X ו-Y"). Narrowed to a Latin name on both
# sides after the first archive-wide run flagged only legitimate text (the B-1 bomber, "ב-1 באוגוסט").
# Flag-only, never blocks.
_VAV_AS_ONE = re.compile(
    r"(?<=[a-z])-1(?=[ \u00A0][A-Z])"
    r"|(?<=[a-z])[ \u00A0]1-(?=[A-Z])"
)

_NUMBER_WORDS = {
    "he": {"שניים": 2, "שני": 2, "שלושה": 3, "ארבעה": 4, "חמישה": 5, "שישה": 6, "שבעה": 7, "שמונה": 8, "תשעה": 9, "עשרה": 10},
    "en": {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10},
    "de": {"zwei": 2, "drei": 3, "vier": 4, "fünf": 5, "sechs": 6, "sieben": 7, "acht": 8, "neun": 9, "zehn": 10},
}
_NEWSPAPER_COUNT = {
    "he": re.compile(r"(\d+|" + "|".join(_NUMBER_WORDS["he"]) + r")\s+עיתונ(?:ים|י)"),
    "en": re.compile(r"\b(\d+|" + "|".join(_NUMBER_WORDS["en"]) + r")\s+(?:\w+\s+)?(?:newspapers|papers|dailies|outlets)\b", re.I),
    "de": re.compile(r"\b(\d+|" + "|".join(_NUMBER_WORDS["de"]) + r")\s+(?:\w+\s+)?(?:Zeitungen|Blätter|Medien)\b", re.I),
}


MAX_PLAUSIBLE_SOURCES = 15  # the source list has 15 entries; claims above this are not about it


def claimed_newspaper_counts(text: str, lang: str) -> list[int]:
    out = []
    for m in _NEWSPAPER_COUNT[lang].finditer(text or ""):
        token = m.group(1)
        out.append(int(token) if token.isdigit() else _NUMBER_WORDS[lang][token.lower()])
    return out


# (the Hebrew-letter newspaper-name tells and hebrew_newspaper_name_tells() now live in text_checks.py: one merged list)


# --- Opening-sentence framing gate (PROJECT_LOG 4.112) ---------------------------------------------------------
# Stage 2 is a forced tool call (no thinking), so the framing sentence that opens each comparison is written before
# the model has laid out the individual sources. 2026-10-26 section 4990 opened "splits clearly between the British
# and the German-language press" while its body put the Telegraph against the Guardian (both British). The gate below
# is deterministic: it fires only when the opening divides the coverage by country/language AND at least one country
# is represented by two or more of the topic's newspapers (otherwise no internal contradiction is possible).
_ORIGIN_ADJECTIVE = {  # adjectives naming the press's origin; topic nouns ("Germany", "Canada") deliberately excluded
    "en": [(r"brit(?:ish|ain's)", "UK"), (r"german(?:-language|-speaking)?", "DE"), (r"american", "US"), (r"swiss", "CH"),
           (r"canadian", "CA"), (r"european", "EU"), (r"anglo-?(?:american|saxon|phone)|english-language", "ANGLO")],
    "he": [("בריט", "UK"), ("גרמנ", "DE"), ("אמריק", "US"), ("שוויצר", "CH"), ("קנד", "CA"), ("אירופ", "EU"), ("אנגל", "ANGLO")],
    "de": [(r"britisch", "UK"), (r"deutsch", "DE"), (r"amerikanisch", "US"), (r"schweiz", "CH"), (r"kanadisch", "CA"),
           (r"europäisch", "EU"), (r"angelsächsisch|englischsprachig", "ANGLO")],
}
_ORIGIN_CASE_SENSITIVE = {"en": [("UK", "UK"), ("US", "US")], "he": [], "de": [("UK", "UK"), ("US", "US"), ("USA", "US")]}
# nouns that make an origin adjective describe a press, not a topic: "British press", "הדיווח הבריטי", "britischen Presse"
_ORIGIN_NOUN = {
    "en": r"press|outlets?|papers?|newspapers?|media|coverage|reporting|accounts?|commentary|journalism|angles?|perspectives?|lens|framing|stance|readings?|views?|voices?",
    "he": r"סיקור|דיווח|עיתונות|עיתונים|עיתון|תקשורת|מקורות|כיסוי|זווית|זוויות|עמדות|עמדה|גישה|גישות|מסגור",
    "de": r"Berichterstattung|Presse|Medien|Zeitungen|Blätter|Quellen|Darstellung|Berichte|Blickwinkel|Perspektiven?|Sichtweisen?",
}
_NATIONAL_PHRASES = {  # explicit "split by nationality" phrasing, no origin-noun needed
    "en": r"\bnational (?:lines|divide|split|framing|lens|vantage|and \w+ lines)|\balong (?:\w+ )?(?:national|linguistic|geographic|country|language) |\bby (?:country|nationality|language)\b|\bgeographic lines",
    "he": r"(?:קווים|קו|זירות|זירה|זוויות|זווית|חלוקה|נקודות מבט|פרספקטיבה|פרספקטיבות|מסגור|ממד|הקשר)\s+(?:לאומי|לאומית|לאומיים|לאומיות)|(?<!\w)לפי (?:מדינ|שפה|לאום)",
    "de": r"\bnationale[nr]? (?:Linien|Grenzen|Perspektiven?|Blickwinkel|Lesarten?|Rahmen)|entlang (?:nationaler|der Länder)|nach Ländern|nach Nationalität|nach Sprach",
}
_DIVISION_WORD = {
    "en": r"split|divid|diverg|differ|contrast|between|along|polari|gap|fall|versus|\bvs",
    "he": r"מתחלק|מתפצל|נחלק|חלוקה|שונ|פער|בין|לעומת|מול|נבדל|מתפלג",
    "de": r"spaltet|teilt|fällt|auseinander|unterscheid|zwischen|gegenüber|entlang|verläuft|Gegensatz",
}
_NEGATORS = {  # whole words only: "statt" must not match inside "Berichterstattung"
    "en": r"(?<!\w)(?:less|not|rather than|instead of|beyond|no longer|than along)(?!\w)",
    "he": r"(?<!\w)(?:פחות|ולא|במקום|מאשר|לא רק|אין)(?!\w)",
    "de": r"(?<!\w)(?:weniger|nicht|statt|anstatt|jenseits)(?!\w)",
}


def opening_sentence(text: str) -> str:
    flat = (text or "").strip().replace("U.S.", "US")
    m = re.match(r"(.+?[.!?])(?:\s|$)", flat, re.S)
    return m.group(1) if m else flat[:300]


def _origin_groups(sentence: str, lang: str) -> set[str]:
    """Origin groups the sentence attaches to a press/angle noun ("British press", "הדיווח הבריטי", "britischen
    Presse"); a country merely named as the subject matter ("US-Canada friction") does not count."""
    tokens = re.findall(r"[\w'’-]+", sentence)
    noun = re.compile(_ORIGIN_NOUN[lang], re.I)
    found = set()
    for i, token in enumerate(tokens):
        labels = {label for stem, label in _ORIGIN_ADJECTIVE[lang] if re.search(stem, token, re.I)}
        labels |= {label for word, label in _ORIGIN_CASE_SENSITIVE[lang] if token == word}
        if not labels:
            continue
        # Hebrew puts the noun before the adjective ("הדיווח הבריטי"); English and German put it after
        window = tokens[max(0, i - 3):i] if lang == "he" else tokens[i + 1:i + 6]
        if any(noun.search(t) for t in window):
            found |= labels
    return found


def frames_by_nationality(text: str, lang: str) -> bool:
    """True when the opening sentence of `text` divides the coverage by country, nationality or language group.
    A negated mention ("less along national lines than over ...") does not count."""
    sentence = opening_sentence(text)
    if not sentence:
        return False
    for m in re.finditer(_NATIONAL_PHRASES[lang], sentence, re.I):
        before = sentence[max(0, m.start() - 40):m.start()]
        if not re.search(_NEGATORS[lang], before, re.I):
            return True
    return (
        len(_origin_groups(sentence, lang)) >= 2
        and bool(re.search(_DIVISION_WORD[lang], sentence, re.I))
        and not re.search(_NEGATORS[lang], sentence, re.I)
    )


def same_country_groups(newspapers) -> dict[str, list[str]]:
    """{country: [display names]} for every country represented by two or more of the given newspapers.
    'International' (The Economist) never forms a group."""
    by_country: dict[str, set[str]] = {}
    for n in newspapers:
        country = NEWSPAPER_COUNTRIES.get(n)
        if country and country != "International":
            by_country.setdefault(country, set()).add(n)
    return {c: sorted(NEWSPAPER_DISPLAY_NAMES.get(n, n) for n in ns) for c, ns in by_country.items() if len(ns) >= 2}


def national_framing_conflict(comparison: dict, newspapers) -> dict | None:
    """Gate decision: {"languages": [...], "groups": {country: [names]}} when the opening divides the coverage by
    country/language in any of the three texts AND some country has two or more of the topic's newspapers; else None."""
    groups = same_country_groups(newspapers)
    if not groups:
        return None
    langs = [lang for lang in ("he", "en", "de") if frames_by_nationality(comparison.get(f"comparison_text_{lang}") or "", lang)]
    return {"languages": langs, "groups": groups} if langs else None


# Appended to EVERY retry feedback of the daily writer. A retry that names only the rule that failed let the model break a
# different one in the rewrite (biweekly period 10, 12.11: attempt 1 over the word ceiling, attempt 2 a newspaper name in
# Hebrew letters, topic dropped), so each retry restates all the rules, including the text checks of PROJECT_LOG 4.144.
DAILY_RULES_REMINDER = (
    " FULL REMINDER OF ALL RULES (every rule applies to the rewrite, not only the one that failed): "
    "(1) newspaper names: only these exact Latin-script forms, verbatim, never in Hebrew letters or transliterated, also when the "
    f"newspaper is itself the subject of the story: {_NEWSPAPER_NAME_LIST}; any other outlet keeps its original Latin name too; "
    "(2) characters: Hebrew text only in Hebrew letters, other text in Latin letters; never a letter of any other writing system; "
    "never a Latin letter inside a Hebrew word or a Hebrew letter inside a Latin word (a Hebrew prefix goes before a Latin name "
    "with a hyphen, for example ב-The Guardian); "
    "(3) fields: each field holds only its own plain text in its own language, with no markup, tags or field names; "
    "(4) punctuation: no spaced hyphen, en dash or em dash as a separator in the Hebrew text; "
    "(5) framing: the opening sentence must not divide the sources by country or language when newspapers of the same country "
    "are in the topic; "
    "(6) natural Hebrew, English and German, absolute dates only, newspaper names take masculine agreement in Hebrew."
)


def framing_retry_feedback(conflict: dict) -> str:
    pairs = "; ".join(f"{country}: {' and '.join(names)}" for country, names in conflict["groups"].items())
    return (
        "FEEDBACK ON YOUR PREVIOUS ANSWER: your opening framing sentence divided the coverage by country or language "
        f"({', '.join(conflict['languages'])}), but this topic contains several newspapers from the same country ({pairs}), "
        "and newspapers from the same country can take different positions. Rewrite all three comparison texts so that "
        "the opening framing sentence groups the sources by what they actually argue about THIS event (their position), "
        "not by country or language of the press. Mention a country or language as the dividing line only if every "
        "newspaper of each named country takes the same position and the countries' positions differ. Keep the rest of "
        "the analysis as it was."
        + DAILY_RULES_REMINDER
    )


_WRITER_FIELDS = ("topic_label_de", "comparison_text_he", "comparison_text_en", "comparison_text_de")


def _writer_problems(comparison: dict | None) -> dict[str, dict]:
    """Retry-worthy defects of a freshly written comparison (text_checks.writer_problems): characters outside Hebrew/Latin,
    Hebrew and Latin letters fused in one word, markup or field names inside the text, a Hebrew field that is mostly not
    Hebrew. A Hebrew prefix glued to a Latin name is NOT one of them - it is repaired afterwards without a retry."""
    c = comparison or {}
    return writer_problems({f: c.get(f, "") for f in _WRITER_FIELDS}, hebrew_fields=("comparison_text_he",))


def _suspicious_langs(comparison: dict) -> list[str]:
    langs = [lang for lang in ("he", "en", "de") if _looks_suspicious(comparison[f"comparison_text_{lang}"])]
    for by_field in _writer_problems(comparison).values():
        for field in by_field:
            tag = field.replace("comparison_text_", "") if field.startswith("comparison_text_") else "label_de"
            if tag not in langs:
                langs.append(tag)
    return langs


def _suspicious_kind(comparison: dict | None) -> str:
    """The most specific log reason for a suspicious comparison: foreign_script_chars, mixed_script, tag_fragment,
    low_hebrew_ratio, else the generic suspicious (too short / bare number)."""
    return problem_kind(_writer_problems(comparison))


def _suspicious_retry_feedback(comparison: dict | None) -> str:
    """Feedback for the one retry of a suspicious answer: names exactly what was found, or empty (blind retry as before)."""
    found = problems_feedback(_writer_problems(comparison))
    return ("FEEDBACK ON YOUR PREVIOUS ANSWER: " + found + ". Rewrite all the fields and keep everything else as it was."
            + DAILY_RULES_REMINDER) if found else ""


# --- Mixed-script rescue for topics that would otherwise split into per-article fallback sections -----------------
# 2026-12-12: one corrupted word ("פארid") survived the retry and turned a 23-article topic into 23 separate sections.
# 12.12, 13.12 and 14.12 each lost a comparison this way. When fused Hebrew/Latin letters are the ONLY defect left,
# first repair just those words with a small call; if that fails, allow one more full rewrite. Per-article fallback
# stays the last resort. Applies from MIXED_SCRIPT_RESCUE_MIN_ARTICLES articles up (1 = every topic).
MIXED_SCRIPT_RESCUE_MIN_ARTICLES = 1
MIXED_SCRIPT_REPAIR_MAX_WORDS = 8  # more than this is not a stray typo; rewrite instead
_REPAIR_CONTEXT = 60
# Cost cap for the whole rescue path in one process (= one daily run). Observed 4.12-15.12: 4 topics needed it, a repair
# costs ~$0.003 and a failed rescue incl. one full rewrite ~$0.08. Once the cap is reached the rescue is skipped and
# the old behaviour (per-article fallback) applies.
MIXED_SCRIPT_RESCUE_MAX_COST_USD = 0.50
_RESCUE_SPENT_USD = 0.0
_RESCUE_LOCK = threading.Lock()


def _usage_cost_usd(usage) -> float:
    """Estimated Sonnet cost of one usage record (object or dict); never raises."""
    try:
        get = (lambda k: usage.get(k, 0)) if isinstance(usage, dict) else (lambda k: getattr(usage, k, 0))
        return ((get("input_tokens") or 0) * 2e-6 + (get("output_tokens") or 0) * 10e-6
                + (get("cache_creation_input_tokens") or 0) * 2.5e-6 + (get("cache_read_input_tokens") or 0) * 0.2e-6)
    except Exception:  # noqa: BLE001
        return 0.0


def _rescue_budget_left() -> bool:
    with _RESCUE_LOCK:
        return _RESCUE_SPENT_USD < MIXED_SCRIPT_RESCUE_MAX_COST_USD


def _rescue_add_cost(usage) -> None:
    global _RESCUE_SPENT_USD
    with _RESCUE_LOCK:
        _RESCUE_SPENT_USD += _usage_cost_usd(usage)

REPAIR_TOOL = {
    "name": "record_word_repairs",
    "description": "Record the corrected form of each broken fragment.",
    "strict": True,  # without it the model once returned the list as a string holding a code expression
    "input_schema": {
        "type": "object",
        "properties": {
            "repairs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"broken": {"type": "string"}, "fixed": {"type": "string"}},
                    "required": ["broken", "fixed"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["repairs"],
        "additionalProperties": False,
    },
}


def _only_mixed_script(comparison: dict) -> bool:
    """True when fused Hebrew/Latin letters are the one and only reason the comparison is rejected."""
    if set(_writer_problems(comparison)) != {"mixed_script"}:
        return False
    return not any(_looks_suspicious(comparison.get(f"comparison_text_{lang}", "")) for lang in ("he", "en", "de"))


def repair_mixed_script(client, topic, comparison: dict) -> tuple[dict, dict] | None:
    """(usage, repaired comparison), or None when the repair cannot be trusted. Only the broken fragments change."""
    by_field = _writer_problems(comparison).get("mixed_script", {})
    broken: dict[str, str] = {}
    for field, words in by_field.items():
        for word in words:
            at = comparison[field].find(word)
            broken.setdefault(word, comparison[field][max(0, at - _REPAIR_CONTEXT): at + len(word) + _REPAIR_CONTEXT])
    if not broken or len(broken) > MIXED_SCRIPT_REPAIR_MAX_WORDS:
        return None
    listing = "\n".join(f'- broken fragment: "{w}" | context: "{c}"' for w, c in broken.items())
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=600,
            tools=[REPAIR_TOOL],
            tool_choice={"type": "tool", "name": "record_word_repairs"},
            messages=[{"role": "user", "content": (
                "Each fragment below, taken from a Hebrew or German text, wrongly fuses Hebrew and Latin letters inside "
                "one word. For each one give the replacement for exactly that fragment (not the surrounding characters), "
                "written entirely in one script and matching the language of its context. A foreign personal name inside "
                "Hebrew text is written in Hebrew letters. Each replacement is the corrected text itself, never code or "
                "an explanation. Use only Hebrew letters or only Latin letters: never Arabic, Persian, Cyrillic or any other "
                "script, also not for a name of Arabic or Persian origin. If you are not sure of the Hebrew spelling of a "
                "name, write the whole fragment in Latin letters.\n\n" + listing)}],
        )
        record_api_usage("synthesize_stage2_repair", MODEL, response.usage, ref=topic["topic_label_en"][:60])
        _rescue_add_cost(response.usage)
        repairs = next(b for b in response.content if b.type == "tool_use").input["repairs"]
        fixes = {r["broken"]: r["fixed"] for r in repairs}
        if set(fixes) != set(broken):
            return None
        for word, fixed in fixes.items():
            if not fixed.strip() or "\n" in fixed or abs(len(fixed) - len(word)) > 6 or mixed_script_words(fixed):
                return None
        repaired = dict(comparison)
        for field, words in by_field.items():
            for word in sorted(words, key=len, reverse=True):
                repaired[field] = repaired[field].replace(word, fixes[word])
        if _suspicious_langs(repaired):
            return None
        usage = {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "cache_creation_input_tokens": getattr(response.usage, "cache_creation_input_tokens", 0) or 0,
            "cache_read_input_tokens": getattr(response.usage, "cache_read_input_tokens", 0) or 0,
        }
    except Exception as exc:  # noqa: BLE001 - a failed repair just means the next step is tried
        print(f"  word repair for '{topic['topic_label_en']}' failed ({exc}).")
        return None
    print(f"  topic '{topic['topic_label_en']}': repaired " + ", ".join(f"{w} -> {f}" for w, f in fixes.items()))
    return usage, repaired


def _rescue_mixed_script(client, topic, topic_articles, comparison) -> tuple[dict, dict] | None:
    """Targeted repair (two tries, it costs a fraction of a cent), then one more full rewrite (repaired too if
    needed). None = give up, fall back per article."""
    repaired = repair_mixed_script(client, topic, comparison) or repair_mixed_script(client, topic, comparison)
    if repaired:
        return repaired
    try:
        usage, rewritten = write_topic_comparison(
            client, topic, topic_articles, feedback=_suspicious_retry_feedback(comparison))
    except Exception as exc:  # noqa: BLE001
        print(f"  extra rewrite for '{topic['topic_label_en']}' failed ({exc}).")
        return None
    _rescue_add_cost(usage)
    if not _suspicious_langs(rewritten):
        return usage, rewritten
    return repair_mixed_script(client, topic, rewritten) if _only_mixed_script(rewritten) else None


def _safe_rescue(client, topic, topic_articles, comparison, first_rejected):
    """The rescue is an add-on: any exception, or an exhausted cost cap, means None = the previous behaviour
    (per-article fallback). It can never fail the run."""
    try:
        if not _rescue_budget_left():
            print(f"  rescue skipped for '{topic['topic_label_en']}': cost cap ${MIXED_SCRIPT_RESCUE_MAX_COST_USD} reached.")
            return None
        # repair whichever of the two answers has nothing wrong but fused letters, the newer one first
        candidate = next((c for c in (comparison, first_rejected) if c is not None and _only_mixed_script(c)), None)
        return _rescue_mixed_script(client, topic, topic_articles, candidate) if candidate else None
    except Exception as exc:  # noqa: BLE001
        print(f"  rescue for '{topic['topic_label_en']}' crashed ({type(exc).__name__}: {exc}); falling back as before.")
        return None


# --- Targeted repair of foreign-script characters that survive the retry (same idea as repair_mixed_script) ------------
# 21-24.12: a person's name written in Hebrew letters came back with Arabic/Persian/Devanagari letters inside it
# ("Weidmann" -> "וایدمן"; "प", "ادرني" elsewhere). The one rewrite normally clears it; on 22.12 (section 22336) and 24.12
# (22785, twice) it did not and the whole topic fell to per-article fallback. When the foreign characters are the ONLY
# defect left after that retry, a small strict call replaces just the damaged word(s). Rules: runs only after the retry
# failed; touches only the damaged field(s) and only the damaged word; never deletes characters automatically; the
# result must be free of foreign script and identical to the original everywhere else, else the old behaviour applies
# (per-article fallback) and the failure is an ATTENTION line in the log and the daily email. Costs count against the
# same per-run cap as the mixed-script rescue. Never blocks a run.
FOREIGN_REPAIR_MAX_ITEMS = 4
_TOKEN_EDGE = " \t\r\n.,;:!?()[]{}\"'\u201c\u201d\u201e\u201f\u00ab\u00bb\u2018\u2019\u201a\u2014\u2013"

FOREIGN_REPAIR_TOOL = {
    "name": "record_foreign_script_repairs",
    "description": "Record the exact replacement for each word that contains letters of a foreign writing system.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "repairs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"broken": {"type": "string"}, "fixed": {"type": "string"}, "latin": {"type": "string"}},
                    "required": ["broken", "fixed", "latin"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["repairs"],
        "additionalProperties": False,
    },
}
# Script rules for `fixed` (decided 24.12): in a Hebrew field attempt 1 must answer in Hebrew letters only, attempt 2 in
# Latin letters (an optional Hebrew prefix letter + hyphen first); in the English/German fields always Latin letters only.
_HEBREW_FIX = re.compile(r"[א-ת][א-ת'\u05f3\"\u05f4\u05be-]+\Z")
_LATIN_WORD = r"[A-Za-z\u00c0-\u024f][A-Za-z\u00c0-\u024f'\u2019.-]*"
_LATIN_FIX_HE = re.compile(rf"(?:[א-ת]{{1,3}}-)?({_LATIN_WORD})\Z")
_LATIN_FIX = re.compile(rf"({_LATIN_WORD})\Z")


def _only_foreign_script(comparison: dict) -> bool:
    """True when foreign-script characters are the one and only reason the comparison is rejected."""
    if set(_writer_problems(comparison)) != {"foreign_chars"}:
        return False
    return not any(_looks_suspicious(comparison.get(f"comparison_text_{lang}", "")) for lang in ("he", "en", "de"))


def _foreign_tokens(comparison: dict) -> dict[str, dict[str, str]]:
    """{field: {damaged word: context}} - every whitespace-delimited word that holds a foreign-script character, with the
    surrounding punctuation stripped."""
    found: dict[str, dict[str, str]] = {}
    for field, bad in _writer_problems(comparison).get("foreign_chars", {}).items():
        text, bad_set = comparison.get(field) or "", set(bad)
        for m in re.finditer(r"\S+", text):
            broken = m.group(0).strip(_TOKEN_EDGE)
            if broken and bad_set & set(broken):
                found.setdefault(field, {}).setdefault(
                    broken, text[max(0, m.start() - _REPAIR_CONTEXT): m.end() + _REPAIR_CONTEXT])
    return found


def _apply_foreign_fixes(text: str, bad_set: set, fixes: dict[str, str]) -> str:
    def sub(m):
        tok = m.group(0)
        if not (bad_set & set(tok)):
            return tok
        broken = tok.strip(_TOKEN_EDGE)
        return tok.replace(broken, fixes[broken], 1) if broken in fixes else tok
    return re.sub(r"\S+", sub, text)


def _differs_only_in_damaged_words(original: str, repaired: str, bad_set: set) -> bool:
    """Same number of words and separators, and every changed word is one that held a foreign-script character."""
    a, b = re.split(r"(\s+)", original), re.split(r"(\s+)", repaired)
    return len(a) == len(b) and all(x == y or (bad_set & set(x)) for x, y in zip(a, b))


def _name_is_known(name: str, comparison: dict, topic_articles) -> bool:
    """Cross-check: a Latin-script name must appear (case-insensitive, whole word) in the topic's English or German text,
    or in a headline or byline of one of the topic's articles."""
    reference = " ".join([comparison.get("comparison_text_en") or "", comparison.get("comparison_text_de") or ""]
                         + [f"{a.get('headline') or ''} {a.get('author') or ''}" for a in topic_articles]).casefold()
    return bool(name) and re.search(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", reference) is not None


def repair_foreign_script(client, topic, topic_articles, comparison: dict, attempt: int = 2) -> tuple[dict, dict, list[str]] | None:
    """(usage, repaired comparison, ["broken->fixed", ...]), or None when the repair cannot be trusted. `attempt` 1 asks for
    Hebrew letters in a Hebrew field, attempt 2 for Latin letters; English/German fields always get Latin letters."""
    found = _foreign_tokens(comparison)
    contexts: dict[str, str] = {}
    hebrew_word: dict[str, bool] = {}
    for field, by_word in found.items():
        for word, ctx in by_word.items():
            contexts.setdefault(word, ctx)
            if hebrew_word.setdefault(word, field == "comparison_text_he") != (field == "comparison_text_he"):
                return None  # the same damaged word in a Hebrew and a non-Hebrew field: needs two different scripts
    if not contexts or len(contexts) > FOREIGN_REPAIR_MAX_ITEMS:
        return None
    reference = "; ".join(f"{a.get('headline') or ''} ({a.get('author') or 'no byline'})" for a in topic_articles[:6])
    listing = "\n".join(f'- damaged word: "{w}" | context: "{c}"' for w, c in contexts.items())
    script = ("in a Hebrew text give `fixed` in HEBREW LETTERS ONLY (no Latin letters, no other script, no spaces)" if attempt == 1
              else "give `fixed` in LATIN LETTERS (with a hyphen after an attached Hebrew prefix letter when `broken` began "
                   "with one, for example ו-Weidmann)")
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=600,
            tools=[FOREIGN_REPAIR_TOOL],
            tool_choice={"type": "tool", "name": "record_foreign_script_repairs"},
            messages=[{"role": "user", "content": (
                "Each word below, taken from a Hebrew, English or German text, contains letters of a writing system that "
                "does not belong there (Arabic, Persian, Devanagari or similar), almost always a foreign person's name that "
                "was corrupted while being written. For each word give three fields. `broken`: the word exactly as listed. "
                f"`fixed`: the replacement for exactly that word, one single word written entirely in one script; {script}. "
                "In an English or German text `fixed` is always in Latin letters. `latin`: the same word spelled in Latin "
                "letters exactly as in the source (for a name that is written in Hebrew letters in `fixed`, still give its "
                "Latin spelling here); it is checked against the English and German texts and the articles. Never answer "
                "with Arabic, Persian, Devanagari, Cyrillic or any other script. Never delete the word or only its foreign "
                "letters. The articles of this topic, for the spelling of names: " + reference + "\n\n" + listing)}],
        )
        record_api_usage("synthesize_stage2_foreign_repair", MODEL, response.usage, ref=topic["topic_label_en"][:60])
        _rescue_add_cost(response.usage)
        repairs = next(b for b in response.content if b.type == "tool_use").input["repairs"]
        fixes: dict[str, str] = {}
        latins: dict[str, str] = {}
        for r in repairs or []:
            if fixes.setdefault(r["broken"], r["fixed"]) != r["fixed"] or latins.setdefault(r["broken"], r["latin"]) != r["latin"]:
                return None  # two different replacements for one word
        if set(fixes) != set(contexts):
            return None
        for broken, fixed in fixes.items():
            bad_in_word = set(foreign_script_chars(broken))
            stripped = "".join(ch for ch in broken if ch not in bad_in_word)
            latin = latins[broken].strip()
            if (not fixed or re.search(r"\s", fixed) or foreign_script_chars(fixed) or mixed_script_words(fixed)
                    or not any(ch.isalpha() for ch in fixed)
                    or fixed == stripped            # that would be deleting the foreign letters, not repairing the word
                    or len(fixed) < max(2, len(broken) // 2) or len(fixed) > len(broken) + 15):
                return None
            if hebrew_word[broken] and attempt == 1:
                if not _HEBREW_FIX.match(fixed):
                    return None
                fixed_latin = None
            else:
                m = (_LATIN_FIX_HE if hebrew_word[broken] else _LATIN_FIX).match(fixed)
                if not m:
                    return None
                fixed_latin = m.group(1)
            # cross-check: every Latin-script name, also the separate `latin` field when `fixed` itself is Hebrew
            if (not _LATIN_FIX.match(latin) or not _name_is_known(latin, comparison, topic_articles)
                    or (fixed_latin is not None and fixed_latin.casefold() != latin.casefold())):
                return None
        repaired = dict(comparison)
        for field in found:
            bad_set = set(foreign_script_chars(comparison.get(field) or ""))
            repaired[field] = _apply_foreign_fixes(comparison.get(field) or "", bad_set, fixes)
            if (repaired[field] == comparison.get(field)
                    or not _differs_only_in_damaged_words(comparison.get(field) or "", repaired[field], bad_set)):
                return None
        if (any(repaired.get(f) != comparison.get(f) for f in _WRITER_FIELDS if f not in found)
                or any(foreign_script_chars(repaired.get(f) or "") for f in _WRITER_FIELDS) or _suspicious_langs(repaired)):
            return None
        usage = {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "cache_creation_input_tokens": getattr(response.usage, "cache_creation_input_tokens", 0) or 0,
            "cache_read_input_tokens": getattr(response.usage, "cache_read_input_tokens", 0) or 0,
        }
    except Exception as exc:  # noqa: BLE001 - a failed repair just means the topic falls back as before
        print(f"  foreign-script repair for '{topic['topic_label_en']}' failed ({exc}).")
        return None
    pairs = [f"{w}->{f}" for w, f in fixes.items()]
    print(f"  topic '{topic['topic_label_en']}': repaired foreign-script word(s): " + ", ".join(pairs))
    return usage, repaired, pairs


def _annotate_foreign_repair(topic, pairs: list[str]) -> None:
    """Adds the broken->fixed pairs to the detail of this topic's open foreign-script events and prints the one INFO line.
    Never raises."""
    try:
        print(f"  INFO: foreign-script word(s) repaired in '{topic.get('topic_label_en', '?')}' "
              f"(article_ids={list(topic.get('article_ids') or [])}): " + ", ".join(pairs), flush=True)
        ids = list(topic.get("article_ids") or [])
        with _STAGE2_LOCK:
            for e in STAGE2_EVENT_LOG:
                if (e["outcome"] is None and e["kind"] == "foreign_script_chars" and e["article_ids"] == ids
                        and e["topic"] == topic.get("topic_label_en", "?")):
                    e["detail"] = (e.get("detail") or "") + " | repaired: " + "; ".join(pairs)
    except Exception:  # noqa: BLE001
        pass


def _record_foreign_repair_failed(topic, detail: str) -> None:
    """Own outcome in the stage-2 events file (foreign_repair_failed) plus an ATTENTION line; the daily wrapper repeats it
    in its log and email. Never raises."""
    try:
        print(f"  ATTENTION: foreign-script repair FAILED for '{topic.get('topic_label_en', '?')}' "
              f"(article_ids={list(topic.get('article_ids') or [])}): {detail} - the topic falls back per article.", flush=True)
        with _STAGE2_LOCK:
            STAGE2_EVENT_LOG.append({"topic": topic.get("topic_label_en", "?"), "article_ids": list(topic.get("article_ids") or []),
                                     "kind": "foreign_repair", "attempt": None, "detail": detail, "foreign_chars": {},
                                     "final": False, "outcome": "foreign_repair_failed"})
    except Exception:  # noqa: BLE001
        pass


def _safe_foreign_repair(client, topic, topic_articles, comparison, first_rejected):
    """Add-on after a failed retry. None = the previous behaviour (per-article fallback). Not attempted (the text has some
    other defect too) is silent; attempted and failed is recorded as foreign_repair_failed. Never fails the run."""
    try:
        candidate = next((c for c in (comparison, first_rejected) if c is not None and _only_foreign_script(c)), None)
        if candidate is None:
            return None
        if not _rescue_budget_left():
            _record_foreign_repair_failed(topic, f"cost cap ${MIXED_SCRIPT_RESCUE_MAX_COST_USD} reached")
            return None
        repaired = (repair_foreign_script(client, topic, topic_articles, candidate, attempt=1)
                    or repair_foreign_script(client, topic, topic_articles, candidate, attempt=2))
        if not repaired:
            _record_foreign_repair_failed(topic, "no trustworthy fix after two tries")
        return repaired
    except Exception as exc:  # noqa: BLE001
        _record_foreign_repair_failed(topic, f"crashed ({type(exc).__name__}: {exc})")
        return None


# --- Nationality-label audit (PROJECT_LOG 4.131) -------------------------------------------------------------------
# 2026-11-07 section 6139 called "The Guardian, Los Angeles Times and The Washington Post" "all three major American
# papers", in all three languages. The check below is deliberately narrow: it only reads a LIST of newspaper names that
# directly follows a nationality label ("American papers - A, B and C", "..., especially A and B", "deutschen Zeitungen,
# darunter A"), because a contrast ("where the German paper ... the Telegraph ...") is legitimate and a wider window
# produced mostly false positives on the archive. Flag only - never blocks publication.
_NATION_ADJ = {  # label -> countries that make the label true (German-language / "Germany" also covers Switzerland)
    "en": [(r"american|u\.?s\.?", {"US"}), (r"british|uk", {"UK"}), (r"german(?:-language|-speaking)?", {"Germany", "Switzerland"}),
           (r"swiss", {"Switzerland"}), (r"canadian", {"Canada"})],
    "he": [("אמריק", {"US"}), ("בריט", {"UK"}), ("גרמנ", {"Germany", "Switzerland"}), ("שוויצר", {"Switzerland"}), ("קנד", {"Canada"})],
    "de": [(r"amerikanisch\w*", {"US"}), (r"britisch\w*", {"UK"}), (r"(?<!Süd)deutsch\w*", {"Germany", "Switzerland"}),
           (r"schweizer\w*", {"Switzerland"}), (r"kanadisch\w*", {"Canada"})],
}
_GROUP_NOUN = {
    "en": r"(?:major |leading |main |mainstream |national )?(?:papers|newspapers|outlets|dailies|press|titles|publications)",
    "he": r"(?:עיתונים|עיתונות|מקורות|עיתוני)",
    "de": r"(?:Zeitungen|Tageszeitungen|Blätter|Medien|Presse|Titel)",
}
_FILLER = r"(?:,?\s+[^\s.;:()–—-]{2,}){0,6}?"  # up to six plain words ("covering this event", "המרכזיים") before the list
_LIST_LEAD = {  # what may sit between the label and the list of names
    "en": _FILLER + r"\s*(?:[-–—:(]\s*)(?:(?:such as|including|especially|namely|notably|particularly)\s+)?(?:the\s+)?"
          r"|\s*,?\s*(?:such as|including|especially|namely|notably|particularly)\s+(?:the\s+)?",
    "he": _FILLER + r"\s*(?:[-–—:(]\s*)(?:(?:כגון|ובהם|ביניהם|במיוחד)\s+)?"
          r"|\s*,?\s*(?:כגון|ובהם|ביניהם|במיוחד)\s+",
    "de": _FILLER + r"\s*(?:[-–—:(]\s*)(?:(?:wie|darunter|insbesondere|besonders)\s+(?:bei\s+)?)?(?:die |der |das )?"
          r"|\s*,?\s*(?:wie|darunter|insbesondere|besonders)\s+(?:bei\s+)?(?:die |der |das )?",
}
_NAME_PATTERNS = None


def _name_patterns():
    """(name, country) for every display name and key, longest first; built lazily from the canonical mappings."""
    global _NAME_PATTERNS
    if _NAME_PATTERNS is None:
        names = {}
        for key, disp in NEWSPAPER_DISPLAY_NAMES.items():
            country = NEWSPAPER_COUNTRIES.get(key)
            if country:
                names[disp] = country
                names[key] = country
                # German declension of the three names that change form after "der/die" ("der Süddeutschen Zeitung")
                for plain, declined in (("Süddeutsche Zeitung", "Süddeutschen Zeitung"), ("Neue Zürcher Zeitung", "Neuen Zürcher Zeitung"),
                                        ("Frankfurter Allgemeine Zeitung", "Frankfurter Allgemeinen Zeitung")):
                    if key == plain:
                        names[declined] = country
        _NAME_PATTERNS = sorted(names.items(), key=lambda kv: -len(kv[0]))
    return _NAME_PATTERNS


def newspaper_nationality_conflicts(text: str, lang: str) -> list[dict]:
    """Nationality labels directly followed by a list of newspapers where a listed paper's country is not covered by
    the label. Returns [{label, wrong: [(name, country)]}]; empty when every listed paper matches."""
    found = []
    text = text or ""
    for adj, countries in _NATION_ADJ[lang]:
        if lang == "he":
            label_re = re.compile(rf"{_GROUP_NOUN[lang]}\s+ה?(?:{adj})\w*")
        else:
            label_re = re.compile(rf"\b(?:{adj})\s+{_GROUP_NOUN[lang]}", re.IGNORECASE)
        for m in label_re.finditer(text):
            lead = re.match(_LIST_LEAD[lang], text[m.end():], re.IGNORECASE)
            pos = m.end() + (lead.end() if lead else 0)
            names = []
            while True:  # consume "A, B and C" / "A, B ו-C" / "A, B und C"
                prefix = re.match(r"(?:ו?ב-|ו-|ל-)", text[pos:])  # Hebrew attached prepositions: ב-Guardian, וב-Guardian
                if prefix:
                    pos += prefix.end()
                for name, country in _name_patterns():
                    if text.startswith(name, pos):
                        names.append((name, country))
                        pos += len(name)
                        break
                else:
                    break
                sep = re.match(r"\s*(?:,|ו-|ו|&|and|und)?\s*(?:and |und |the |die |der |das |bei )?", text[pos:], re.IGNORECASE)
                if not sep or sep.end() == 0:
                    break
                pos += sep.end()
            wrong = [(n, c) for n, c in names if c not in countries and c != "International"]
            if wrong:
                found.append({"label": m.group(0), "wrong": wrong})
    return found


def audit_sections(sections: list[dict], articles: list[dict]) -> list[str]:
    """Read-only checks over the final model-written sections. Returns human-readable flags."""
    newspaper_by_id = {a["id"]: a["newspaper"] for a in articles}
    flags = []
    for sec in sections:
        name = sec.get("topic_label_en", "?")
        for field in ("topic_label_he", "topic_label_en", "topic_label_de",
                      "comparison_text_he", "comparison_text_en", "comparison_text_de"):
            bad = foreign_script_chars(sec.get(field) or "")
            if bad:
                flags.append(f"FOREIGN SCRIPT in {field} of '{name}': " + " ".join(f"U+{ord(c):04X}" for c in bad))
        for field in ("topic_label_he", "comparison_text_he"):
            tells = hebrew_newspaper_name_tells(sec.get(field))
            if tells:
                flags.append(f"NEWSPAPER NAME IN HEBREW LETTERS in {field} of '{name}': "
                             + ", ".join(f"{t} (= {n})" for t, n in tells.items()))
        for field in ("topic_label_he", "topic_label_en", "topic_label_de", "comparison_text_he", "comparison_text_en", "comparison_text_de"):
            words = mixed_script_words(sec.get(field) or "")
            if words:
                flags.append(f"MIXED SCRIPT WORD in {field} of '{name}': " + ", ".join(words[:5]))
            frags = tag_fragments(sec.get(field) or "")
            if frags:
                flags.append(f"MARKUP OR FIELD NAME IN TEXT in {field} of '{name}': " + ", ".join(frags[:5]))
        if sec.get("category") != FALLBACK_CATEGORY:
            ratio = low_hebrew_ratio(sec.get("comparison_text_he") or "")
            if ratio is not None:
                flags.append(f"LOW HEBREW SHARE in comparison_text_he of '{name}': {ratio:.0%} of its letters are Hebrew")
        if _VAV_AS_ONE.search(sec.get("comparison_text_he") or ""):
            flags.append(f"DIGIT-1 BETWEEN NAMES (possible garbled 'ו-') in comparison_text_he of '{name}'")
        real = len({newspaper_by_id[i] for i in sec.get("article_ids", []) if i in newspaper_by_id})
        for lang in ("he", "en", "de"):
            for claimed in claimed_newspaper_counts(sec.get(f"comparison_text_{lang}"), lang):
                # a number above the size of the whole source list ("about 20 news outlets" in a story about a
                # disinformation campaign) is an external fact, not a claim about the sections's own sources
                if real < claimed <= MAX_PLAUSIBLE_SOURCES:
                    flags.append(f"NEWSPAPER COUNT: comparison_text_{lang} of '{name}' says {claimed} newspapers, "
                                 f"but its articles come from {real}")
        for lang in ("he", "en", "de"):
            for hit in newspaper_nationality_conflicts(sec.get(f"comparison_text_{lang}"), lang):
                flags.append(
                    f"NEWSPAPER NATIONALITY in comparison_text_{lang} of '{name}': '{hit['label']}' is followed by "
                    + ", ".join(f"{n} ({c})" for n, c in hit["wrong"])
                )
        conflict = national_framing_conflict(
            sec, [newspaper_by_id[i] for i in sec.get("article_ids", []) if i in newspaper_by_id]
        )
        if conflict:
            flags.append(
                f"OPENING DIVIDES BY COUNTRY/LANGUAGE ({', '.join(conflict['languages'])}) in '{name}', but sources of the same "
                f"country are in it ({'; '.join(f'{c}: ' + ' and '.join(ns) for c, ns in conflict['groups'].items())}) - "
                f"check that the opening matches the body"
            )
    return flags


# One-line stage-2 summary at the end of a run (PROJECT_LOG 4.139): retries by kind are counted where they happen
# (stage 2 runs in threads, hence the lock); the batch figures are set by synthesize_day_two_stage.
STAGE2_EVENTS: Counter = Counter()
STAGE2_RUN_INFO: dict = {}
STAGE2_REJECTED_LOG: list[dict] = []  # rejected texts, written to <date>.stage2_rejected.json (git-ignored; layer 2)
STAGE2_EVENT_LOG: list[dict] = []  # one dict per stage-2 problem, with its outcome (PROJECT_LOG 4.143)
_STAGE2_LOCK = threading.Lock()
STAGE2_EVENTS_BLOCK_MAX_LINES = 10  # keeps the block inside the 40-line stdout tail the daily log keeps


def _count_stage2_event(kind: str) -> None:
    with _STAGE2_LOCK:
        STAGE2_EVENTS[kind] += 1


def format_stage2_summary(info: dict, events: Counter, cost: float | None) -> str:
    """One line: topics, how many the batch answered, how many fell to regular calls, retries by kind, failed topics,
    batch wait, stage-2 cost. With the batch off it says so instead of showing batch figures."""
    topics = info.get("topics", 0)
    if info.get("batch_enabled"):
        answered = info.get("answered", 0)
        batch_part = (f"batch={answered} | fell_to_regular={topics - answered} | batch_wait={info.get('wait_seconds', 0):.0f}s")
    else:
        batch_part = "batch=off"
    retries = " ".join(f"{k}={events.get(k, 0)}" for k in ("error", "suspicious", "framing", "hebrew_names"))
    cost_part = f"${cost:.2f}" if cost is not None else "n/a"
    return (f"Stage 2 summary: topics={topics} | {batch_part} | retries: {retries} | "
            f"failed_topics={events.get('failed_topic', 0)} | stage2_cost={cost_part}")


def _foreign_chars_by_field(comparison: dict | None) -> dict[str, list[str]]:
    """Which output field carried which out-of-alphabet characters (logging only; same test as _suspicious_langs)."""
    found: dict[str, list[str]] = {}
    for key in ("comparison_text_he", "comparison_text_en", "comparison_text_de", "topic_label_de"):
        chars = foreign_script_chars((comparison or {}).get(key, ""))
        if chars:
            found[key] = chars
    return found


def format_stage2_failure_line(topic: dict, reason: str, attempt: int | None = None, detail: str = "",
                               comparison: dict | None = None, final: bool = False) -> str:
    """One greppable line per stage-2 problem (PROJECT_LOG 4.141): topic, article ids, reason, foreign characters.
    Reasons: error, suspicious, framing, hebrew_names, foreign_script_chars, failed_topic (final: falls back)."""
    ids = list(topic.get("article_ids") or [])
    parts = [f"STAGE2 {'FAILED_TOPIC' if final else 'PROBLEM'}", f"topic='{topic.get('topic_label_en', '?')}'",
             f"article_ids={ids}", f"reason={reason}"]
    if attempt is not None:
        parts.append(f"attempt={attempt}")
    if detail:
        parts.append(f"detail={detail}")
    chars = _foreign_chars_by_field(comparison)
    if chars:
        parts.append("foreign_chars=" + "; ".join(
            f"{field}:{''.join(cs)} ({' '.join('U+%04X' % ord(c) for c in cs)})" for field, cs in chars.items()))
    if final:
        parts.append("-> per-article fallback")
    return " | ".join(parts)


def _log_stage2_failure(topic, reason, attempt=None, detail="", comparison=None, final=False) -> None:
    """Logging only - never raises, never changes retry/fallback handling. Also records the event for the end-of-run
    block and the <date>.stage2_events.json file (the daily log keeps only the last 40 stdout lines, so a line printed
    mid-run is cut; PROJECT_LOG 4.143)."""
    try:
        print("  " + format_stage2_failure_line(topic, reason, attempt, detail, comparison, final), flush=True)
    except Exception:
        pass
    try:
        event = {"topic": topic.get("topic_label_en", "?"), "article_ids": list(topic.get("article_ids") or []),
                 "kind": reason, "attempt": attempt, "detail": detail,
                 "foreign_chars": {f: "".join(cs) for f, cs in _foreign_chars_by_field(comparison).items()},
                 "final": final, "outcome": "fell_to_fallback" if final else None}
        with _STAGE2_LOCK:
            STAGE2_EVENT_LOG.append(event)
            if comparison:  # the rejected text goes to its own git-ignored file, never into stage2_events.json (tracked, pushed)
                STAGE2_REJECTED_LOG.append({"topic": event["topic"], "article_ids": event["article_ids"], "kind": reason,
                                            "attempt": attempt, "rejected": {f: comparison.get(f) for f in _WRITER_FIELDS}})
    except Exception:
        pass


def _close_stage2_events(topic, outcome, kinds=None) -> None:
    """Set the outcome of this topic's still-open events (optionally only the given kinds). Never raises."""
    try:
        ids = list(topic.get("article_ids") or [])
        with _STAGE2_LOCK:
            for e in STAGE2_EVENT_LOG:
                if (e["outcome"] is None and e["topic"] == topic.get("topic_label_en", "?") and e["article_ids"] == ids
                        and (kinds is None or e["kind"] in kinds)):
                    e["outcome"] = outcome
    except Exception:
        pass


def format_stage2_events_block(events: list[dict], max_lines: int = STAGE2_EVENTS_BLOCK_MAX_LINES) -> list[str]:
    """Compact block of all stage-2 events, printed just before the summary line so it survives the log tail cut."""
    if not events:
        return []
    ordered = sorted(events, key=lambda e: (e["topic"], e["attempt"] or 0))
    lines = [f"Stage 2 events ({len(ordered)}):"]
    for e in ordered[:max_lines]:
        chars = "; ".join(f"{f}:{c}" for f, c in e["foreign_chars"].items())
        lines.append(f"  - topic='{e['topic']}' | article_ids={e['article_ids']} | {e['kind']}"
                     + (f" attempt={e['attempt']}" if e["attempt"] else "")
                     + (f" | foreign_chars={chars}" if chars else "")
                     + f" | outcome={e['outcome'] or 'unknown'}")
    if len(ordered) > max_lines:
        lines.append(f"  ... and {len(ordered) - max_lines} more (see data/processed/review_flags/<date>.stage2_events.json)")
    return lines


def write_stage2_events(report_date: str, events: list[dict]) -> None:
    """data/processed/review_flags/<date>.stage2_events.json. Never raises."""
    try:
        flag_dir = PROJECT_ROOT / "data" / "processed" / "review_flags"
        flag_dir.mkdir(parents=True, exist_ok=True)
        (flag_dir / f"{report_date}.stage2_events.json").write_text(
            json.dumps({"report_date": report_date, "events": events}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - recording must never stop a run
        print(f"  warning: could not write the stage-2 events file ({exc}) - continuing.")
    try:
        with _STAGE2_LOCK:
            rejected = list(STAGE2_REJECTED_LOG)
        if rejected:
            (flag_dir / f"{report_date}.stage2_rejected.json").write_text(
                json.dumps({"report_date": report_date, "rejected": rejected}, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"  warning: could not write the stage-2 rejected-text file ({exc}) - continuing.")


def _problem_summary(comparison: dict | None) -> str:
    """Short, bounded description of the new text checks' findings for the event detail (words, tags, ratio)."""
    try:
        bits = []
        for kind, by_field in _writer_problems(comparison).items():
            if kind == "foreign_chars":
                continue  # already shown as foreign_chars={...} by the failure line itself
            for field, v in by_field.items():
                bits.append(f"{kind}:{field.replace('comparison_text_', '')}=" + (",".join(v[:3]) if isinstance(v, list) else str(v)))
        return (" | " + "; ".join(bits))[:200] if bits else ""
    except Exception:  # noqa: BLE001 - logging only
        return ""


# Clean-up that never needs a retry and never rejects a topic (counted in the log): a Hebrew prefix glued to a Latin name
# gets its hyphen ("בSüddeutsche" -> "ב-Süddeutsche"), and the Latin name forms we deliberately do not check (a missing
# "The", FAZ/NZZ/SZ) are only counted, decided 2026-11-15.
STAGE2_LOG_ONLY: Counter = Counter()
REVIEW_FLAGS_DIR = PROJECT_ROOT / "data" / "processed" / "review_flags"   # (the older writers below still build this path inline)
STAGE2_PREFIX_FIXES: list[str] = []   # one "before -> after" line per hyphen repair, printed in the stage 2 summary block


def _finish_comparison(topic: dict, comparison: dict) -> dict:
    try:
        original_he = comparison.get("comparison_text_he", "")
        fixed, n = fix_attached_prefixes(original_he)
        if n:
            comparison = {**comparison, "comparison_text_he": fixed}
            print(f"  prefix hyphen added {n} time(s) in the Hebrew text of '{topic.get('topic_label_en', '?')}' (no retry)")
            try:   # diagnostics only: never affects the repair above or the clean-up below
                with _STAGE2_LOCK:
                    for before, after in attached_prefix_repairs(original_he):
                        STAGE2_PREFIX_FIXES.append(f"[{topic.get('topic_label_en', '?')}] \"{before}\" -> \"{after}\"")
            except Exception:  # noqa: BLE001
                pass
        forms = Counter()
        for lang in ("he", "en", "de"):
            forms.update(latin_name_form_counts(comparison.get(f"comparison_text_{lang}", "")))
        with _STAGE2_LOCK:
            STAGE2_LOG_ONLY["prefix_hyphen"] += n
            STAGE2_LOG_ONLY["missing_the"] += forms["missing_the"]
            STAGE2_LOG_ONLY["abbreviations"] += forms["abbreviations"]
    except Exception:  # noqa: BLE001 - clean-up and logging must never fail a topic
        pass
    return comparison


def write_topic_comparison_with_retry(client, topic, topic_articles, first=None):
    """One quick retry on failure; returns None (not an exception) if both attempts fail -
    the caller treats that topic's articles as needing individual fallback, exactly like
    any article stage 1 never assigned. A single topic's failure must never block the rest.

    Retries once (not just on exceptions, since 2026-09-24) when the response
    came back successfully but comparison_text_he/en/de looks suspicious per
    _looks_suspicious() - a single automatic retry, per the explicit scope
    given for this guard. If the retry is ALSO suspicious (or throws), this
    still returns None rather than accepting known-bad content into a real
    section - falling through to the same existing per-article fallback any
    other kind of stage-2 failure already uses, not a new failure path.

    `first` ((usage, comparison) from the Batches API, SYNTH_USE_BATCH) replaces only the first regular call."""
    retry_feedback = ""
    first_rejected = None  # kept for the rescue: on 14.12 the retry was worse than the first answer ("placeholder" texts)
    for attempt in range(2):
        try:
            if attempt == 0 and first is not None:
                usage, comparison = first  # the batch answer stands in for the first regular call; the rest is unchanged
            elif retry_feedback:
                usage, comparison = write_topic_comparison(client, topic, topic_articles, feedback=retry_feedback)
            else:
                usage, comparison = write_topic_comparison(client, topic, topic_articles)
        except Exception as exc:
            print(f"  topic '{topic['topic_label_en']}' attempt {attempt + 1} failed: {exc}")
            if attempt == 0:
                _count_stage2_event("error")
            _log_stage2_failure(topic, "error", attempt + 1, detail=f"{type(exc).__name__}: {str(exc)[:200]}")
            continue
        suspicious_langs = _suspicious_langs(comparison)
        if suspicious_langs and attempt == 0:
            _count_stage2_event("suspicious")
            print(
                f"  topic '{topic['topic_label_en']}' attempt {attempt + 1} produced suspicious "
                f"output in: {', '.join(suspicious_langs)} - retrying once."
            )
            _log_stage2_failure(topic, _suspicious_kind(comparison), attempt + 1,
                                detail="langs=" + ",".join(suspicious_langs) + _problem_summary(comparison), comparison=comparison)
            retry_feedback = _suspicious_retry_feedback(comparison)
            first_rejected = comparison
            continue
        rescued = False
        if suspicious_langs and len(topic_articles) >= MIXED_SCRIPT_RESCUE_MIN_ARTICLES:
            # repair whichever of the two answers has nothing wrong but fused letters, the newer one first
            rescue = _safe_rescue(client, topic, topic_articles, comparison, first_rejected)
            if rescue:
                usage, comparison = rescue
                suspicious_langs, rescued = [], True
                _close_stage2_events(topic, "resolved_by_rescue")
        if suspicious_langs:  # foreign-script characters that survived the retry: repair just the damaged word(s)
            foreign_fix = _safe_foreign_repair(client, topic, topic_articles, comparison, first_rejected)
            if foreign_fix:
                usage, comparison, repair_pairs = foreign_fix
                suspicious_langs, rescued = [], True
                _annotate_foreign_repair(topic, repair_pairs)
                _close_stage2_events(topic, "resolved_by_foreign_repair")
        if suspicious_langs:
            print(
                f"  topic '{topic['topic_label_en']}' still suspicious after retry "
                f"({', '.join(suspicious_langs)}) - treating as failed, falling back per-article."
            )
            _count_stage2_event("failed_topic")
            _close_stage2_events(topic, "fell_to_fallback")
            _log_stage2_failure(topic, _suspicious_kind(comparison),
                                detail="langs=" + ",".join(suspicious_langs) + _problem_summary(comparison) + " (still bad after retry)",
                                comparison=comparison, final=True)
            return None
        if not rescued:
            _close_stage2_events(topic, "resolved_by_retry")  # open events here are the failed first attempt only
        usage, comparison = _retry_for_national_framing(client, topic, topic_articles, usage, comparison)
        usage, comparison = _retry_for_hebrew_newspaper_names(client, topic, topic_articles, usage, comparison)
        return usage, _finish_comparison(topic, comparison)
    _count_stage2_event("failed_topic")
    _close_stage2_events(topic, "fell_to_fallback")
    _log_stage2_failure(topic, "error", detail="no usable answer from either attempt", final=True)
    return None


def _retry_for_national_framing(client, topic, topic_articles, usage, comparison):
    """The opening-sentence gate: when the first sentence divides the coverage by country/language although some
    country has two or more of this topic's newspapers, rewrite once with explicit feedback. A failed or suspicious
    rewrite keeps the original; a rewrite that still frames by nationality is kept and flagged by audit_sections()
    (flag only, never blocks). One extra call, only for the ~0.6% of topics where the gate fires."""
    newspapers = [a["newspaper"] for a in topic_articles]
    conflict = national_framing_conflict(comparison, newspapers)
    if not conflict:
        return usage, comparison
    print(f"  topic '{topic['topic_label_en']}': opening divides by country/language ({', '.join(conflict['languages'])}) "
          f"but same-country sources are present - rewriting once with feedback.")
    _count_stage2_event("framing")
    _log_stage2_failure(topic, "framing", detail="opening divides by " + "/".join(conflict["languages"]), comparison=comparison)
    try:
        retry_usage, retry_comparison = write_topic_comparison(
            client, topic, topic_articles, feedback=framing_retry_feedback(conflict)
        )
    except Exception as exc:
        print(f"  framing retry for '{topic['topic_label_en']}' failed ({exc}) - keeping the original; audit will flag it.")
        _close_stage2_events(topic, "kept_original_flagged", {"framing"})
        return usage, comparison
    if _suspicious_langs(retry_comparison):
        print(f"  framing retry for '{topic['topic_label_en']}' came back suspicious - keeping the original; audit will flag it.")
        _close_stage2_events(topic, "kept_original_flagged", {"framing"})
        return usage, comparison
    if national_framing_conflict(retry_comparison, newspapers):
        print(f"  framing retry for '{topic['topic_label_en']}' still divides by country/language - kept, flagged by audit.")
        _close_stage2_events(topic, "kept_retry_still_flagged", {"framing"})
    else:
        _close_stage2_events(topic, "resolved_by_retry", {"framing"})
    return retry_usage, retry_comparison


def _hebrew_name_tells_in(comparison: dict) -> dict[str, str]:
    """Hebrew-letter newspaper names in the two Hebrew fields audit_sections() checks."""
    tells: dict[str, str] = {}
    for field in ("topic_label_he", "comparison_text_he"):
        tells.update(hebrew_newspaper_name_tells(comparison.get(field)))
    return tells


def hebrew_name_retry_feedback(tells: dict[str, str]) -> str:
    found = "; ".join(f"{tell} (this is {name})" for tell, name in tells.items())
    return (
        "FEEDBACK ON YOUR PREVIOUS ANSWER: the Hebrew text wrote a newspaper name in Hebrew letters: "
        f"{found}. A newspaper name must always stay in its exact Latin spelling, even inside Hebrew text. "
        f"Use only these forms: {_NEWSPAPER_NAME_LIST}. Rewrite all the fields, replacing every Hebrew-letter "
        "rendering of a newspaper name with its exact Latin name, and keep everything else as it was."
        + DAILY_RULES_REMINDER
    )


# --- Targeted repair of a Hebrew-letter newspaper name that survives the rewrite (same idea as repair_mixed_script) ----
# 19.12 section 9941: "בפרנקפורטר אלגמיינה צייטונג" survived the one rewrite and was published as is (flag only). A small
# call now fixes just those words; the cost goes against the same per-run cap as the mixed-script rescue. Any failure
# means the previous behaviour: publish as is, flag in review_flags, ATTENTION in the daily email. Never blocks, no fallback.
HEBREW_NAME_REPAIR_MAX_ITEMS = 4
_HEBREW_NAME_FIELDS = ("topic_label_he", "comparison_text_he")
_NAME_REPAIR_PREFIX = r"(?:[א-ת]{1,3}-)?"

NAME_REPAIR_TOOL = {
    "name": "record_name_repairs",
    "description": "Record the exact replacement for each newspaper name written in Hebrew letters.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "repairs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"broken": {"type": "string"}, "fixed": {"type": "string"}},
                    "required": ["broken", "fixed"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["repairs"],
        "additionalProperties": False,
    },
}


def _allowed_repair_names(topic_articles) -> set[str]:
    """Display names of the newspapers that wrote this topic's articles - the only names a repair may insert."""
    return {NEWSPAPER_DISPLAY_NAMES[a["newspaper"]] for a in topic_articles if a.get("newspaper") in NEWSPAPER_DISPLAY_NAMES}


def repair_hebrew_newspaper_names(client, topic, topic_articles, comparison: dict) -> tuple[dict, dict] | None:
    """(usage, repaired comparison) or None when the repair cannot be trusted. Only the broken phrases change, in the
    two Hebrew fields; every replacement must be [Hebrew prefix + hyphen +] the exact display name of one of the topic's
    own newspapers, and the repaired text must pass the name, mixed-script, foreign-script and suspicious checks."""
    allowed = _allowed_repair_names(topic_articles)
    contexts: dict[str, str] = {}
    for field in _HEBREW_NAME_FIELDS:
        text = comparison.get(field) or ""
        for tell in hebrew_newspaper_name_tells(text):
            at = text.replace("׳", "'").replace("’", "'").find(tell)
            if at >= 0:
                contexts.setdefault(tell, text[max(0, at - _REPAIR_CONTEXT): at + len(tell) + _REPAIR_CONTEXT])
    if not contexts or not allowed:
        return None
    listing = "\n".join(f'- Hebrew-letter newspaper name near: "{tell}" | context: "{c}"' for tell, c in contexts.items())
    names = ", ".join(f'"{n}"' for n in sorted(allowed))
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=600,
            tools=[NAME_REPAIR_TOOL],
            tool_choice={"type": "tool", "name": "record_name_repairs"},
            messages=[{"role": "user", "content": (
                "Each context below, from a Hebrew text, writes a newspaper name in Hebrew letters. A newspaper name must "
                "stay in its exact Latin spelling. For each context give `broken`: the complete run of consecutive "
                "Hebrew words that spells the name, copied exactly from the context, including an attached prefix letter "
                "such as ב; and `fixed`: its replacement, which is the exact Latin name, with a hyphen after a Hebrew "
                "prefix letter when `broken` began with one (for example ב-Frankfurter Allgemeine Zeitung). Use only these "
                f"names: {names}. If one run covers several tells, give one repair for the whole run.\n\n" + listing)}],
        )
        record_api_usage("synthesize_stage2_name_repair", MODEL, response.usage, ref=topic["topic_label_en"][:60])
        _rescue_add_cost(response.usage)
        repairs = next(b for b in response.content if b.type == "tool_use").input["repairs"]
        # the model may list one phrase several times (one entry per tell); keep one entry per `broken`, and refuse
        # an answer that gives two different replacements for the same phrase
        by_broken: dict[str, dict] = {}
        for r in repairs or []:
            if by_broken.setdefault(r["broken"], r)["fixed"] != r["fixed"]:
                return None
        repairs = list(by_broken.values())
        if not repairs or len(repairs) > HEBREW_NAME_REPAIR_MAX_ITEMS:
            return None
        name_alt = "|".join(re.escape(n) for n in sorted(allowed, key=len, reverse=True))
        fixed_re = re.compile(rf"{_NAME_REPAIR_PREFIX}(?:{name_alt})")
        repaired = dict(comparison)
        for r in repairs:
            broken, fixed = r["broken"], r["fixed"]
            if (not broken or "\n" in broken or "\n" in fixed or not fixed_re.fullmatch(fixed)
                    or not hebrew_newspaper_name_tells(broken)
                    or abs(len(fixed) - len(broken)) > 40
                    or not any(broken in (comparison.get(f) or "") for f in _HEBREW_NAME_FIELDS)):
                return None
            # the Hebrew prefix of `broken`, if any, must survive as the prefix of `fixed`
            first = broken.split(" ", 1)[0]
            if "-" in fixed and not first.startswith(fixed.split("-", 1)[0]):
                return None
            for field in _HEBREW_NAME_FIELDS:
                repaired[field] = (repaired.get(field) or "").replace(broken, fixed)
        if (_hebrew_name_tells_in(repaired) or _suspicious_langs(repaired)
                or any(mixed_script_words(repaired.get(f) or "") or foreign_script_chars(repaired.get(f) or "")
                       for f in _HEBREW_NAME_FIELDS)):
            return None
        usage = {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "cache_creation_input_tokens": getattr(response.usage, "cache_creation_input_tokens", 0) or 0,
            "cache_read_input_tokens": getattr(response.usage, "cache_read_input_tokens", 0) or 0,
        }
    except Exception as exc:  # noqa: BLE001 - a failed repair just means the text stays flagged
        print(f"  name repair for '{topic['topic_label_en']}' failed ({exc}).")
        return None
    print(f"  topic '{topic['topic_label_en']}': repaired Hebrew-letter newspaper name(s): "
          + ", ".join(f"{r['broken']} -> {r['fixed']}" for r in repairs))
    return usage, repaired


def _set_stage2_outcome(topic, kind: str, outcome: str) -> None:
    """Overwrite the outcome of this topic's events of one kind (the rewrite already closed them). Never raises."""
    try:
        ids = list(topic.get("article_ids") or [])
        with _STAGE2_LOCK:
            for e in STAGE2_EVENT_LOG:
                if e["kind"] == kind and e["topic"] == topic.get("topic_label_en", "?") and e["article_ids"] == ids:
                    e["outcome"] = outcome
    except Exception:
        pass


def _repair_leftover_hebrew_names(client, topic, topic_articles, usage, comparison):
    """After the one rewrite: if a Hebrew-letter newspaper name is still there, try the small targeted repair (two tries,
    a fraction of a cent each). None of it can fail the run; the leftover then stays published and flagged as before."""
    try:
        if not _hebrew_name_tells_in(comparison):
            return usage, comparison
        if not _rescue_budget_left():
            print(f"  name repair skipped for '{topic['topic_label_en']}': cost cap ${MIXED_SCRIPT_RESCUE_MAX_COST_USD} reached.")
            return usage, comparison
        repaired = (repair_hebrew_newspaper_names(client, topic, topic_articles, comparison)
                    or repair_hebrew_newspaper_names(client, topic, topic_articles, comparison))
        if not repaired:
            print(f"  name repair for '{topic['topic_label_en']}' did not produce a trustworthy fix - published as is, flagged.")
            return usage, comparison
        _set_stage2_outcome(topic, "hebrew_names", "resolved_by_repair")
        return usage, repaired[1]
    except Exception as exc:  # noqa: BLE001
        print(f"  name repair for '{topic['topic_label_en']}' crashed ({type(exc).__name__}: {exc}); published as is, flagged.")
        return usage, comparison


def _retry_for_hebrew_newspaper_names(client, topic, topic_articles, usage, comparison):
    usage, comparison = _rewrite_once_for_hebrew_newspaper_names(client, topic, topic_articles, usage, comparison)
    return _repair_leftover_hebrew_names(client, topic, topic_articles, usage, comparison)


def _rewrite_once_for_hebrew_newspaper_names(client, topic, topic_articles, usage, comparison):
    """A newspaper name rendered in Hebrew letters ("טלגרף" for The Daily Telegraph) is the most frequent defect left in
    the Hebrew text: 49 of 2,338 October sections, flagged on each of the last 11 days (PROJECT_LOG 4.113). Same shape as
    the framing gate: one rewrite with explicit feedback, only when the deterministic check fires. A failed, suspicious or
    no-better rewrite keeps the original (audit_sections() still flags it); a rewrite that brings back a national-framing
    conflict the original did not have is also dropped. Applies to newly written sections only."""
    tells = _hebrew_name_tells_in(comparison)
    if not tells:
        return usage, comparison
    print(f"  topic '{topic['topic_label_en']}': newspaper name in Hebrew letters ({', '.join(tells)}) - rewriting once with feedback.")
    _count_stage2_event("hebrew_names")
    _log_stage2_failure(topic, "hebrew_names", detail="tells=" + ",".join(tells), comparison=comparison)
    try:
        retry_usage, retry_comparison = write_topic_comparison(
            client, topic, topic_articles, feedback=hebrew_name_retry_feedback(tells)
        )
    except Exception as exc:
        print(f"  name retry for '{topic['topic_label_en']}' failed ({exc}) - keeping the original; audit will flag it.")
        _close_stage2_events(topic, "kept_original_flagged", {"hebrew_names"})
        return usage, comparison
    if _suspicious_langs(retry_comparison):
        print(f"  name retry for '{topic['topic_label_en']}' came back suspicious - keeping the original; audit will flag it.")
        _close_stage2_events(topic, "kept_original_flagged", {"hebrew_names"})
        return usage, comparison
    remaining = _hebrew_name_tells_in(retry_comparison)
    if len(remaining) >= len(tells):
        print(f"  name retry for '{topic['topic_label_en']}' did not remove the Hebrew-letter name(s) - keeping the original; audit will flag it.")
        _close_stage2_events(topic, "kept_original_flagged", {"hebrew_names"})
        return usage, comparison
    newspapers = [a["newspaper"] for a in topic_articles]
    if national_framing_conflict(retry_comparison, newspapers) and not national_framing_conflict(comparison, newspapers):
        print(f"  name retry for '{topic['topic_label_en']}' reintroduced a country-based opening - keeping the original; audit will flag it.")
        _close_stage2_events(topic, "kept_original_flagged", {"hebrew_names"})
        return usage, comparison
    if remaining:
        print(f"  name retry for '{topic['topic_label_en']}' removed some but not all ({', '.join(remaining)}) - kept, flagged by audit.")
        _close_stage2_events(topic, "kept_retry_still_flagged", {"hebrew_names"})
    else:
        _close_stage2_events(topic, "resolved_by_retry", {"hebrew_names"})
    return retry_usage, retry_comparison


def build_fallback_section(article) -> dict:
    return {
        "topic_label_he": article["region_topic"],
        "topic_label_en": article["region_topic"],
        "topic_label_de": article["region_topic"],
        "comparison_text_he": (
            f'{FALLBACK_PREFIX_HE}{article["stance_summary"]} ציטוט מרכזי: "{article["key_excerpt"]}"'
        ),
        "comparison_text_en": (
            f'{FALLBACK_PREFIX_EN}{article["stance_summary"]} Key excerpt: "{article["key_excerpt"]}"'
        ),
        "comparison_text_de": (
            f'{FALLBACK_PREFIX_DE}{article["stance_summary"]} Wichtiges Zitat: "{article["key_excerpt"]}"'
        ),
        "category": FALLBACK_CATEGORY,
    }


def compute_missing_ids(sections, valid_ids: set, key: str = "article_ids") -> set:
    seen = set()
    for section in sections:
        seen.update(a for a in section[key] if a in valid_ids)
    return valid_ids - seen


def compute_duplicate_ids(topics, key: str = "article_ids") -> set:
    """Ids present in more than one topic's id-list within the SAME stage-1
    grouping call - a distinct failure mode from compute_missing_ids() above
    (which only catches ids absent from every topic; a duplicated id is never
    "missing", so that check alone can't see this). Confirmed happening in
    production (2026-10-07 diagnostic, see PROJECT_LOG): 116 duplicate-article
    instances across 20/45 archived dates, concentrated on high-volume days -
    one 2026-09-18 article ended up cited under three unrelated published
    topics. Not retroactively fixed in the existing archive - see "Known
    limitations" on the site and PROJECT_LOG for that decision.

    `key` defaults to "article_ids" (this module's own topic/section shape)
    but is overridable - scripts/biweekly_stage1_dryrun.py reuses this same
    function with key="section_ids" for its cross-day map step rather than
    re-implementing the same three lines."""
    seen = set()
    dupes = set()
    for topic in topics:
        for item_id in topic.get(key, []):
            if item_id in seen:
                dupes.add(item_id)
            seen.add(item_id)
    return dupes


def compute_stage1_problem_ratio(topics, valid_ids: set, key: str = "article_ids") -> tuple[set, set, float]:
    """Combines both known stage-1 grouping failure modes into the single
    ratio that already drives GROUPING_RATIO_THRESHOLD's retry-once policy -
    missing ids and duplicate-assigned ids are different problems, but they
    share one retry mechanism, not two separate ones (duplication was simply
    invisible to it before this existed). An id can't be both at once, so the
    union's size is just their sum."""
    missing = compute_missing_ids(topics, valid_ids, key=key)
    duplicated = compute_duplicate_ids(topics, key=key)
    ratio = ((len(missing) + len(duplicated)) / len(valid_ids)) if valid_ids else 0
    return missing, duplicated, ratio


# --- Stage-1 grouping audit (2026-11-05, PROJECT_LOG 4.126) -------------------------------------------------
# 5.11 left 14 of 224 articles without a topic and nothing on disk said why (stage-1 output is not persisted, the
# log keeps only its tail, stop_reason was never stored). The audit below is RECORD-ONLY: it never changes a
# grouping, a threshold, a prompt or a return value, and a failure to build or write it never stops a run.

def _stage1_attempt_record(topics, usage, valid_ids: set) -> dict:
    """One stage-1 call: token counts, stop_reason, unassigned ids, ids placed in more than one topic."""
    stop = usage.get("stop_reason")
    where: dict[int, list[str]] = {}
    for t in topics:
        for i in t.get("article_ids", []):
            if i in valid_ids:
                where.setdefault(i, []).append(str(t.get("topic_label_en", "?")))
    missing, duplicated, ratio = compute_stage1_problem_ratio(topics, valid_ids)
    return {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "stop_reason": stop if isinstance(stop, str) else None,
        "max_tokens": STAGE1_MAX_TOKENS,
        "topic_count": len(topics),
        "unassigned_ids": sorted(missing),
        "multi_assigned": {str(i): where[i] for i in sorted(duplicated) if i in where},
        "problem_ratio": round(ratio, 4),
        "topics": [
            {"label": str(t.get("topic_label_en", "")), "article_ids": [i for i in t.get("article_ids", []) if i in valid_ids]}
            for t in topics
        ],
    }


def write_stage1_audit(report_date: str, audit: dict) -> None:
    """data/processed/review_flags/<date>.stage1.json (committed with the day's other flags). Never raises."""
    try:
        flag_dir = PROJECT_ROOT / "data" / "processed" / "review_flags"
        flag_dir.mkdir(parents=True, exist_ok=True)
        (flag_dir / f"{report_date}.stage1.json").write_text(
            json.dumps(audit, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001 - recording must never stop a run
        print(f"  warning: could not write the stage-1 audit ({exc}) - continuing.")


# --- Stage-1 assignment pass (switch OFF by default; PROJECT_LOG 4.126) -----------------------------------------
# Articles that stage 1 left without a topic become single-article "additional coverage" sections (5.11: 14 of 224,
# 12 of them central US-midterm commentary, shown without any comparison). When STAGE1_ASSIGN_PASS is on, ONE small
# extra call looks at just those articles next to the topic list stage 1 already produced and either places each in
# an existing topic or leaves it alone. It never creates a topic, never moves an article that already has a topic,
# and never changes the stage-1 prompt, model, ceiling or retry threshold. Off, or on with nothing unassigned, the
# pipeline is byte-for-byte what it was.
STAGE1_ASSIGN_PASS = False
ASSIGN_MAX_TOKENS = 4000

ASSIGN_SYSTEM_PROMPT = """You are completing a grouping of newspaper articles into topics.

An earlier step grouped today's articles into numbered topics but left some articles without a topic. For each
unassigned article below, decide whether it belongs in one of the EXISTING topics (listed by number and label).

Place an article in a topic only when it is clearly about the same specific story or event as that topic, so that
a reader comparing how different newspapers cover that topic would want this article in the comparison. If no
existing topic fits well, answer 0 (none): that article stays on its own. Do NOT invent topics and do NOT pick
the nearest topic just to place the article - 0 is a normal, correct answer. Call record_assignments exactly once
with one entry per unassigned article."""

ASSIGN_TOOL = {
    "name": "record_assignments",
    "description": "For each unassigned article, the number of the existing topic it belongs to, or 0 for none.",
    "input_schema": {
        "type": "object",
        "properties": {
            "assignments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "article_id": {"type": "integer"},
                        "topic_number": {"type": "integer"},
                    },
                    "required": ["article_id", "topic_number"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["assignments"],
        "additionalProperties": False,
    },
    "strict": True,
}


def format_topics_compact(topics) -> str:
    return "\n".join(
        f"{n}. {t.get('topic_label_en', '')} ({len(t.get('article_ids', []))} articles)" for n, t in enumerate(topics, 1)
    )


def parse_assignments(raw, unassigned_ids: set, topic_count: int) -> dict[int, int]:
    """{article_id: topic_number (1-based)} for valid entries only: the article must be one of the unassigned ones,
    the topic number must exist (0 = none, anything else is dropped), and the first entry for an article wins."""
    out: dict[int, int] = {}
    if not isinstance(raw, list):
        return out
    for entry in raw:
        try:
            article_id, number = int(entry["article_id"]), int(entry["topic_number"])
        except (TypeError, KeyError, ValueError):
            continue
        if article_id not in unassigned_ids or article_id in out:
            continue
        if 1 <= number <= topic_count:
            out[article_id] = number
    return out


def assign_unassigned_to_topics(client: anthropic.Anthropic, unassigned_articles, topics, model: str = MODEL):
    """One call. Returns ({article_id: 1-based topic number}, usage). Raises on API errors (the caller catches)."""
    user_content = (
        f"Existing topics ({len(topics)}):\n{format_topics_compact(topics)}\n\n"
        f"Unassigned articles ({len(unassigned_articles)}):\n\n{format_articles_compact(unassigned_articles)}"
    )
    response = client.messages.create(
        model=model,
        max_tokens=ASSIGN_MAX_TOKENS,
        thinking={"type": "adaptive"},
        output_config={"effort": "medium"},
        system=ASSIGN_SYSTEM_PROMPT,
        tools=[ASSIGN_TOOL],
        tool_choice={"type": "tool", "name": "record_assignments"},
        messages=[{"role": "user", "content": user_content}],
    )
    record_api_usage("synthesize_stage1_assign", model, response.usage)
    usage = {
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
        "cache_creation_input_tokens": getattr(response.usage, "cache_creation_input_tokens", 0) or 0,
        "cache_read_input_tokens": getattr(response.usage, "cache_read_input_tokens", 0) or 0,
        "stop_reason": getattr(response, "stop_reason", None),
    }
    tool_use = next((b for b in response.content if b.type == "tool_use"), None)
    if tool_use is None:
        return {}, usage
    ids = {a["id"] for a in unassigned_articles}
    return parse_assignments(tool_use.input.get("assignments"), ids, len(topics)), usage


def run_assign_pass(client, articles_by_id: dict, topics: list[dict], valid_ids: set, usage_log: list, model: str = MODEL) -> dict:
    """Applies the pass to `topics` in place (appends ids to existing topics only). Never raises; returns a report."""
    report: dict = {"enabled": True, "ran": False}
    try:
        placed = {i for t in topics for i in t["article_ids"] if i in valid_ids}
        unassigned = sorted(valid_ids - placed)
        report["unassigned_before"] = unassigned
        if not unassigned:
            return report
        mapping, usage = assign_unassigned_to_topics(client, [articles_by_id[i] for i in unassigned], topics, model=model)
        usage_log.append({**usage, "stage": 1})
        for article_id, number in mapping.items():
            topics[number - 1]["article_ids"].append(article_id)
        report.update({
            "ran": True,
            "assigned": {str(i): topics[n - 1].get("topic_label_en", "") for i, n in mapping.items()},
            "left_unassigned": [i for i in unassigned if i not in mapping],
            "output_tokens": usage.get("output_tokens"),
        })
        print(f"  stage 1 assignment pass: {len(mapping)} of {len(unassigned)} unassigned article(s) placed in existing topics.")
    except Exception as exc:  # noqa: BLE001 - the pass is optional; a failure leaves today's behaviour
        report["error"] = str(exc)[:200]
        print(f"  warning: stage-1 assignment pass failed ({exc}) - those articles fall back individually as before.")
    return report


_COMPARISON_KEYS = ("topic_label_de", "comparison_text_he", "comparison_text_en", "comparison_text_de")


def stage2_custom_id(index: int) -> str:
    return f"s2-{index}"


def _batch_answer(result) -> tuple[dict, dict] | None:
    """(usage, comparison) of a usable batch result, else None (that topic then takes the regular call)."""
    if not result.usable or not all(isinstance(result.tool_input.get(k), str) for k in _COMPARISON_KEYS):
        return None
    u = result.usage
    usage = {
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "cache_creation_input_tokens": u.cache_creation_input_tokens,
        "cache_read_input_tokens": u.cache_read_input_tokens,
    }
    return usage, {k: result.tool_input[k] for k in _COMPARISON_KEYS}


def _finish_stage2_batch(conn, client, batch_id, ids, topics, elapsed, timeout_seconds, poll_seconds, sleep, monotonic, answers, stats):
    """Waits for the batch (timeout counted from its creation), cancels it on timeout, collects what it returned and
    closes its api_batches row. A batch that cannot be read is abandoned: all its topics take regular calls."""
    try:
        outcome = batch_runner.wait_for_batch(client, batch_id, timeout_seconds, poll_seconds, already_elapsed=elapsed,
                                              sleep=sleep, monotonic=monotonic)
        note = "ended"
        if outcome == "timeout":
            print(f"  [batch] {batch_id}: not finished after {timeout_seconds / 60:.0f} min - canceling; topics without a "
                  f"result take regular calls")
            batch_runner.cancel_batch(client, batch_id, poll_seconds, sleep=sleep, monotonic=monotonic)
            note = "timeout, canceled"
        results = batch_runner.fetch_results(client, batch_id)
    except Exception as exc:  # noqa: BLE001 - never lose a topic because the batch could not be read
        print(f"  [batch] {batch_id}: could not be read ({type(exc).__name__}: {exc}) - abandoned, its topics fall back")
        try:
            batch_runner.cancel_batch(client, batch_id, poll_seconds, max_wait=0, sleep=sleep, monotonic=monotonic)
        except Exception:  # noqa: BLE001
            pass
        close_api_batch(conn, batch_id, "abandoned", f"{type(exc).__name__}: {exc}"[:300])
        stats["abandoned"] += 1
        return
    kinds: dict[str, int] = {}
    for custom_id, result in results.items():
        kinds[result.kind] = kinds.get(result.kind, 0) + 1
        index = int(custom_id[3:]) if custom_id.startswith("s2-") and custom_id[3:].isdigit() else None
        in_range = index is not None and index < len(topics)
        if result.usage is not None:  # succeeded requests are billed even if their content is unusable
            record_api_usage(SYNTH_BATCH_STAGE + "_stage2" + BATCH_STAGE_SUFFIX, MODEL, result.usage,
                             ref=topics[index]["topic_label_en"][:60] if in_range else custom_id)
        answer = _batch_answer(result)
        if in_range and answer is not None:
            answers[index] = answer
    stats["returned"] += len(results)
    usable = sum(1 for i in ids if int(i[3:]) in answers)
    print(f"  [batch] {batch_id}: {note} - {len(results)} of {len(ids)} result(s) returned, {usable} usable "
          f"({', '.join(f'{k} {v}' for k, v in sorted(kinds.items())) or 'none'})")
    close_api_batch(conn, batch_id, "collected", note)


def run_stage2_batch_phase(conn, client, topics, topic_articles_for, timeout_seconds: float = SYNTH_BATCH_TIMEOUT_SECONDS,
                           poll_seconds: float | None = None, sleep=time.sleep, monotonic=time.monotonic):
    """Returns ({topic index: (usage, comparison)}, stats). Never raises for an API/network problem: a topic missing
    from the result takes the regular path. A batch left open by a run that died is canceled and closed first: stage 1's
    grouping is not stored, so its answers cannot be attached to this run's topics (they would only keep billing)."""
    poll_seconds = SYNTH_BATCH_POLL_SECONDS if poll_seconds is None else poll_seconds
    stats = {"batches": 0, "requests": 0, "returned": 0, "abandoned": 0, "wait_seconds": 0.0}
    answers: dict[int, tuple[dict, dict]] = {}
    started = monotonic()
    try:
        for row in get_open_api_batches(conn, SYNTH_BATCH_STAGE):
            print(f"  [batch] canceling {row['batch_id']} left open by an earlier run (its grouping was not stored)")
            try:
                batch_runner.cancel_batch(client, row["batch_id"], poll_seconds, sleep=sleep, monotonic=monotonic)
            except Exception:  # noqa: BLE001
                pass
            close_api_batch(conn, row["batch_id"], "abandoned", "left open by an earlier run; stage-1 grouping not stored")
        requests = [{"custom_id": stage2_custom_id(i), "params": build_stage2_params(t, topic_articles_for(t))}
                    for i, t in enumerate(topics)]
        submitted = []
        for chunk in batch_runner.split_into_batches(requests):
            batch_id = batch_runner.create_batch(client, chunk)
            ids = [r["custom_id"] for r in chunk]
            insert_api_batch(conn, batch_id, SYNTH_BATCH_STAGE, MODEL, ids)  # committed before any waiting starts
            print(f"  [batch] submitted {batch_id}: {len(chunk)} stage-2 request(s)")
            stats["batches"] += 1
            stats["requests"] += len(chunk)
            submitted.append((batch_id, ids, monotonic()))
        for batch_id, ids, created in submitted:
            _finish_stage2_batch(conn, client, batch_id, ids, topics, monotonic() - created, timeout_seconds, poll_seconds,
                                 sleep, monotonic, answers, stats)
    except Exception as exc:  # noqa: BLE001 - see docstring
        print(f"  [batch] batch phase failed ({type(exc).__name__}: {exc}) - remaining topics use regular calls")
    stats["wait_seconds"] = monotonic() - started
    return answers, stats


def synthesize_day_two_stage(
    client: anthropic.Anthropic, articles, stage1_model: str = MODEL, audit_out: dict | None = None,
    batch_conn=None, batch_timeout_seconds: float = SYNTH_BATCH_TIMEOUT_SECONDS,
) -> tuple[list[dict], list[dict]]:
    """Returns (sections, usage_log). sections omits any article stage 1 didn't assign,
    or whose topic failed stage 2 twice - run()'s existing fallback loop covers those,
    unchanged, exactly as it already does for any other gap.

    stage1_model only ever affects the two group_articles_into_topics() calls
    below (initial attempt + retry) - Stage 2 (write_topic_comparison) always
    uses MODEL regardless, per the 2026-09-23 experiment's explicit scope."""
    valid_ids = {a["id"] for a in articles}
    articles_by_id = {a["id"]: a for a in articles}
    usage_log: list[dict] = []
    with _STAGE2_LOCK:
        STAGE2_EVENTS.clear()
        STAGE2_EVENT_LOG.clear()
        STAGE2_LOG_ONLY.clear()
        STAGE2_PREFIX_FIXES.clear()
        STAGE2_RUN_INFO.clear()
        STAGE2_RUN_INFO.update(topics=0, batch_enabled=batch_conn is not None, answered=0, wait_seconds=0.0)

    topics, stage1_usage = group_articles_into_topics(client, articles, model=stage1_model)
    usage_log.append({**stage1_usage, "stage": 1})
    missing, duplicated, ratio = compute_stage1_problem_ratio(topics, valid_ids)
    audit_attempts: list[dict] = []
    audit_chosen = 0
    try:
        audit_attempts.append(_stage1_attempt_record(topics, stage1_usage, valid_ids))
    except Exception as exc:  # noqa: BLE001 - record-only
        print(f"  warning: stage-1 audit record failed ({exc}) - continuing.")

    if ratio > GROUPING_RATIO_THRESHOLD:
        print(
            f"  stage 1: {len(missing)} unassigned + {len(duplicated)} duplicate-assigned "
            f"({ratio:.0%} of articles) exceeds {GROUPING_RATIO_THRESHOLD:.0%} - retrying grouping once."
        )
        retry_topics, retry_usage = group_articles_into_topics(client, articles, model=stage1_model)
        usage_log.append({**retry_usage, "stage": 1})
        retry_missing, retry_duplicated, retry_ratio = compute_stage1_problem_ratio(retry_topics, valid_ids)
        try:
            audit_attempts.append(_stage1_attempt_record(retry_topics, retry_usage, valid_ids))
        except Exception as exc:  # noqa: BLE001 - record-only
            print(f"  warning: stage-1 audit record failed ({exc}) - continuing.")
        if retry_ratio < ratio:
            audit_chosen = len(audit_attempts) - 1 if len(audit_attempts) > 1 else 0
            print(f"  stage 1 retry improved coverage ({ratio:.0%} -> {retry_ratio:.0%}) - using the retry result.")
            topics, missing, duplicated, ratio = retry_topics, retry_missing, retry_duplicated, retry_ratio
        else:
            print(f"  stage 1 retry did not improve coverage ({ratio:.0%} -> {retry_ratio:.0%}) - keeping the original grouping.")
        if ratio > GROUPING_RATIO_THRESHOLD:
            print(
                f"  *** QUALITY WARNING ***: stage-1 unassigned+duplicated ratio {ratio:.0%} still exceeds "
                f"{GROUPING_RATIO_THRESHOLD:.0%} after retry ({len(missing)} missing, {len(duplicated)} duplicated) "
                f"- accepting as-is, needs human review."
            )
    elif duplicated:
        # Below retry threshold overall, but still worth a visible trace in the
        # log - duplicates were silently invisible before compute_duplicate_ids()
        # existed, so even a quiet case shouldn't pass with zero mention.
        print(f"  stage 1: {len(duplicated)} article(s) duplicate-assigned across topics (below retry threshold).")
    print(f"  stage 1: {len(topics)} topic(s) grouped from {len(articles)} article(s).")

    # A topic with no valid article id has nothing to compare: stage 2 then writes "No articles were provided
    # for this topic" - sometimes under a junk heading ("placeholder", "duplicate remove"). 15 such sections
    # (no linked article) reached published reports between 25.8 and 16.10, PROJECT_LOG 4.105. Drop them first.
    empty = [t for t in topics if not [i for i in t["article_ids"] if i in valid_ids]]
    if audit_out is not None and audit_attempts:
        try:
            audit_out.update({
                "article_count": len(valid_ids),
                "threshold": GROUPING_RATIO_THRESHOLD,
                "stage1_model": stage1_model,
                "retried": len(audit_attempts) > 1,
                "chosen_attempt": audit_chosen,
                "dropped_empty_topics": [str(t.get("topic_label_en", "")) for t in empty],
                "attempts": audit_attempts,
            })
        except Exception as exc:  # noqa: BLE001 - record-only
            print(f"  warning: stage-1 audit record failed ({exc}) - continuing.")
    if empty:
        print(f"  stage 1: dropping {len(empty)} topic(s) with no valid article: "
              + "; ".join(repr(t["topic_label_en"]) for t in empty))
        topics = [t for t in topics if t not in empty]

    if STAGE1_ASSIGN_PASS and topics:
        assign_report = run_assign_pass(client, articles_by_id, topics, valid_ids, usage_log)
        if audit_out is not None:
            audit_out["assign_pass"] = assign_report

    STAGE2_RUN_INFO["topics"] = len(topics)
    if not topics:
        return [], usage_log

    def topic_articles_for(topic):
        return [articles_by_id[i] for i in topic["article_ids"] if i in articles_by_id]

    sections: list[dict] = []

    # Batch path (SYNTH_USE_BATCH, batch_conn given): first attempts come back from one batch; the per-topic checks and
    # retries below are the same code as the regular path. Topics without a usable answer continue as before.
    if batch_conn is not None:
        answers, batch_stats = run_stage2_batch_phase(batch_conn, client, topics, topic_articles_for, batch_timeout_seconds)
        print(f"  stage 2 batch: {len(answers)} of {len(topics)} topic(s) answered by the batch in {batch_stats['wait_seconds']:.0f}s; "
              f"{len(topics) - len(answers)} take regular calls")
        STAGE2_RUN_INFO.update(answered=len(answers), wait_seconds=batch_stats["wait_seconds"])
        if audit_out is not None:
            audit_out["stage2_batch"] = {**batch_stats, "answered": len(answers), "topics": len(topics)}
        batched = [(t, answers[i]) for i, t in enumerate(topics) if i in answers]
        topics = [t for i, t in enumerate(topics) if i not in answers]
        if batched:
            with ThreadPoolExecutor(max_workers=STAGE2_CONCURRENCY) as executor:
                futures = {executor.submit(write_topic_comparison_with_retry, client, t, topic_articles_for(t), first): t
                           for t, first in batched}
                for future in as_completed(futures):
                    topic = futures[future]
                    result = future.result()
                    if result is not None:
                        usage, comparison = result
                        usage_log.append({**usage, "stage": 2})
                        sections.append({**topic, **comparison})
                    else:
                        print(f"  topic '{topic['topic_label_en']}' failed after retry - its articles will fall back individually.")
        if not topics:
            return sections, usage_log

    # Cache-warming: fire the first topic alone and let it fully complete before
    # fanning out the rest - concurrent identical-prefix requests can't read a
    # cache still being written by another in-flight request.
    first_topic = topics[0]
    result = write_topic_comparison_with_retry(client, first_topic, topic_articles_for(first_topic))
    if result is not None:
        usage, comparison = result
        usage_log.append({**usage, "stage": 2})
        sections.append({**first_topic, **comparison})
    else:
        print(f"  topic '{first_topic['topic_label_en']}' failed after retry - its articles will fall back individually.")

    remaining = topics[1:]
    if remaining:
        with ThreadPoolExecutor(max_workers=STAGE2_CONCURRENCY) as executor:
            future_to_topic = {
                executor.submit(write_topic_comparison_with_retry, client, topic, topic_articles_for(topic)): topic
                for topic in remaining
            }
            for future in as_completed(future_to_topic):
                topic = future_to_topic[future]
                result = future.result()
                if result is not None:
                    usage, comparison = result
                    usage_log.append({**usage, "stage": 2})
                    sections.append({**topic, **comparison})
                else:
                    print(f"  topic '{topic['topic_label_en']}' failed after retry - its articles will fall back individually.")

    return sections, usage_log


def run(report_date: str, force: bool = False, dry_run: bool = False, stage1_model: str = MODEL,
        use_batch: bool | None = None, batch_timeout_seconds: float | None = None) -> None:
    load_dotenv()
    stage2_since = usage_marker()

    conn = get_connection()
    init_db(conn)

    # Captured BEFORE delete_report() wipes the row - preserves the original
    # first-publish timestamp across a --force rebuild (see TABLE_COLUMNS note
    # on reports.updated_at). None for a date that has never been built before.
    original_created_at: str | None = None
    if not dry_run and report_exists(conn, report_date):
        if not force:
            print(f"Report for {report_date} already exists - skipping (use --force to rebuild).")
            conn.close()
            return
        print(f"Report for {report_date} already exists - deleting and rebuilding (--force).")
        original_created_at = get_report(conn, report_date)["created_at"]
        delete_report(conn, report_date)
    elif not dry_run and report_row_exists(conn, report_date):
        # A header row with no sections = a write that was interrupted before the
        # single-transaction fix (or by a hard kill mid-commit). report_exists()
        # no longer counts it as a report, but the PK would collide on insert.
        print(f"Found an incomplete report row for {report_date} (no sections) - removing it and rebuilding.")
        delete_report(conn, report_date)

    sources = get_sources_for_date(conn, report_date)
    if not sources:
        print(f"No downloaded files found for {report_date} - nothing to synthesize.")
        conn.close()
        return
    if len(sources) < 4:
        print(f"Warning: only {len(sources)} source(s) available for {report_date}: {', '.join(sources)}")

    articles = get_articles_for_date(conn, report_date)
    if not articles:
        print(f"No articles found for {report_date} - nothing to synthesize.")
        conn.close()
        return

    print(
        f"Synthesizing {report_date}{' (DRY RUN - no DB writes)' if dry_run else ''}: "
        f"{len(articles)} article(s) from {len(sources)} source(s) ({', '.join(sources)})."
    )
    if stage1_model != MODEL:
        print(f"  *** EXPERIMENT: stage 1 running with model={stage1_model} instead of the production default ({MODEL}) ***")

    client = anthropic.Anthropic()
    valid_ids = {a["id"] for a in articles}

    stage1_audit: dict = {}
    batch_enabled = SYNTH_USE_BATCH if use_batch is None else use_batch
    if batch_enabled and dry_run:
        print("  stage 2 batch: skipped in a dry run (a batch row would be a DB write).")
        batch_enabled = False
    sections, usage_log = synthesize_day_two_stage(
        client, articles, stage1_model=stage1_model, audit_out=stage1_audit,
        batch_conn=conn if batch_enabled else None,
        batch_timeout_seconds=SYNTH_BATCH_TIMEOUT_SECONDS if batch_timeout_seconds is None else batch_timeout_seconds,
    )
    missing = compute_missing_ids(sections, valid_ids)
    if stage1_audit and not dry_run:
        try:
            chosen = stage1_audit["attempts"][stage1_audit["chosen_attempt"]]
            stage1_audit["report_date"] = report_date
            stage1_audit["final_fallback_ids"] = sorted(missing)
            # a fallback id that stage 1 did place in a topic = that topic failed stage 2 twice
            placed_by_pass = {int(i) for i in (stage1_audit.get("assign_pass") or {}).get("assigned", {})}
            stage1_audit["stage2_failed_ids"] = sorted(set(missing) - (set(chosen["unassigned_ids"]) - placed_by_pass))
        except Exception as exc:  # noqa: BLE001 - record-only
            print(f"  warning: stage-1 audit summary failed ({exc}) - writing what exists.")
        write_stage1_audit(report_date, stage1_audit)
    coverage_ratio = 1 - ((len(missing) / len(valid_ids)) if valid_ids else 0)
    print(
        f"  coverage: {len(sections)} topic(s) with a real comparison, {len(missing)} article(s) "
        f"falling back individually ({coverage_ratio:.0%} of articles covered by a real comparison)."
    )

    flags = audit_sections(sections, articles)
    # the stage-1 ceiling warning travels with the other review flags (written to review_flags/, committed)
    flags += [w for w in dict.fromkeys(u["ceiling_warning"] for u in usage_log if u.get("ceiling_warning"))]
    if flags:
        print(f"  REVIEW FLAGS ({len(flags)}) - written text needs a manual look before relying on it:")
        for f in flags:
            print(f"    - {f}")
        if not dry_run:
            flag_dir = PROJECT_ROOT / "data" / "processed" / "review_flags"
            flag_dir.mkdir(parents=True, exist_ok=True)
            (flag_dir / f"{report_date}.txt").write_text("\n".join(flags) + "\n", encoding="utf-8")
    else:
        print("  audit: no foreign-script characters, garbled-vav patterns or newspaper-count mismatches.")

    for stage_num in (1, 2):
        stage_usage = [u for u in usage_log if u["stage"] == stage_num]
        if not stage_usage:
            continue
        total_input = sum(u["input_tokens"] for u in stage_usage)
        total_output = sum(u["output_tokens"] for u in stage_usage)
        total_cache_write = sum(u["cache_creation_input_tokens"] for u in stage_usage)
        total_cache_read = sum(u["cache_read_input_tokens"] for u in stage_usage)
        print(
            f"  stage {stage_num} usage across {len(stage_usage)} call(s): input={total_input}, output={total_output}, "
            f"cache_write={total_cache_write}, cache_read={total_cache_read}"
        )

    if dry_run:
        articles_per_topic = (len(valid_ids) - len(missing)) / len(sections) if sections else 0
        print(f"  articles/topic ratio: {articles_per_topic:.2f} ({len(valid_ids) - len(missing)} articles / {len(sections)} topics)")
        print("\n  --- sample sections (first 4) ---")
        for section in sections[:4]:
            print(f"\n  [{section['category']}] {section['topic_label_en']} / {section['topic_label_he']} / {section['topic_label_de']}")
            print(f"    {len(section['article_ids'])} article(s): {section['article_ids']}")
            print(f"    EN: {section['comparison_text_en']}")
            print(f"    HE: {section['comparison_text_he']}")
            print(f"    DE: {section['comparison_text_de']}")
        print(
            f"\nDry run complete for {report_date}: {len(sections)} section(s) would be written, "
            f"{len(missing)} article(s) would fall back individually. No DB writes performed."
        )
        print_stage2_summary(stage2_since)  # dry run: block only, no file
        conn.close()
        return

    now = datetime.now(timezone.utc).isoformat()
    # Everything below is ONE transaction (commit=False on every helper, a single
    # commit at the end): the `reports` header row must never be durable without
    # its sections, or report_exists() would let a half-written day look done.
    # All API work has already finished by this point, so the window is local
    # DB writes only. Any exception rolls the whole report back.
    try:
        _write_report(conn, report_date, sources, sections, articles, valid_ids, now, original_created_at)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

    print_stage2_summary(stage2_since, report_date)
    conn.close()


def _write_report(conn, report_date, sources, sections, articles, valid_ids, now, original_created_at) -> None:
    insert_report(
        conn,
        report_date,
        json.dumps(sources, ensure_ascii=False),
        created_at=original_created_at or now,
        updated_at=now if original_created_at else None,
        commit=False,
    )

    seen_ids = set()
    for section in sections:
        section_id = insert_report_section(
            conn,
            report_date,
            section["topic_label_he"],
            section["topic_label_en"],
            section["comparison_text_he"],
            section["comparison_text_en"],
            section["category"],
            now,
            section["topic_label_de"],
            section["comparison_text_de"],
            commit=False,
        )
        for article_id in dict.fromkeys(section["article_ids"]):
            if article_id not in valid_ids:
                print(
                    f"  warning: section '{section['topic_label_en']}' references unknown "
                    f"article_id={article_id} - skipping link."
                )
                continue
            link_section_article(conn, section_id, article_id, commit=False)
            seen_ids.add(article_id)
        print(f"  section: {section['topic_label_en']} ({len(section['article_ids'])} article(s))")

    missing = valid_ids - seen_ids
    if missing:
        articles_by_id = {a["id"]: a for a in articles}
        for article_id in sorted(missing):
            fallback = build_fallback_section(articles_by_id[article_id])
            section_id = insert_report_section(
                conn,
                report_date,
                fallback["topic_label_he"],
                fallback["topic_label_en"],
                fallback["comparison_text_he"],
                fallback["comparison_text_en"],
                fallback["category"],
                now,
                fallback["topic_label_de"],
                fallback["comparison_text_de"],
                commit=False,
            )
            link_section_article(conn, section_id, article_id, commit=False)
            print(f"  fallback section created for article_id={article_id}: {fallback['topic_label_en']}")

    print(
        f"\nSynthesis complete: {len(sections)} model section(s) + {len(missing)} fallback section(s) "
        f"= {len(sections) + len(missing)} total for {report_date}."
    )


def print_prefix_fixes(report_date: str | None, max_lines: int = 10) -> None:
    """Diagnostics for the hyphen repairs: the first `max_lines` before/after snippets in the log (the daily log keeps only its
    last lines) and all of them in review_flags/<date>.prefix_fixes.json (git-ignored). Never raises."""
    try:
        with _STAGE2_LOCK:
            fixes = list(STAGE2_PREFIX_FIXES)
        for line in fixes[:max_lines]:
            print(f"  prefix hyphen fix {line}")
        if len(fixes) > max_lines:
            print(f"  prefix hyphen fix: {len(fixes) - max_lines} more in review_flags/{report_date}.prefix_fixes.json")
        if fixes and report_date:
            REVIEW_FLAGS_DIR.mkdir(parents=True, exist_ok=True)
            (REVIEW_FLAGS_DIR / f"{report_date}.prefix_fixes.json").write_text(
                json.dumps({"report_date": report_date, "fixes": fixes}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - diagnostics must never fail the summary
        print(f"  (prefix hyphen snippets not saved: {exc!r})", file=sys.stderr)


def print_stage2_summary(since: str, report_date: str | None = None) -> None:
    """The stage-2 events block (also saved to <date>.stage2_events.json when report_date is given) and one summary
    line for the log and the verification script; never affects the run."""
    try:
        with _STAGE2_LOCK:
            events = [dict(e) for e in STAGE2_EVENT_LOG]
            log_only = dict(STAGE2_LOG_ONLY)
        print("Stage 2 text fixes (no retry): prefix_hyphen=%d | name forms (counted, never checked): missing_the=%d abbreviations=%d"
              % (log_only.get("prefix_hyphen", 0), log_only.get("missing_the", 0), log_only.get("abbreviations", 0)))
        for line in format_stage2_events_block(events):
            print(line)
        print_prefix_fixes(report_date)
        if report_date:
            write_stage2_events(report_date, events)
    except Exception as exc:  # noqa: BLE001
        print(f"  (stage 2 events block skipped: {exc!r})", file=sys.stderr)
    try:
        cost = summarize_api_usage(since, "synthesize_stage2")["cost"]
        print(format_stage2_summary(STAGE2_RUN_INFO, STAGE2_EVENTS, cost))
    except Exception as exc:  # noqa: BLE001
        print(f"  (stage 2 summary skipped: {exc!r})", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    """The CLI parser, separate from main so a test can build it (a bad help string fails at add_argument time)."""
    parser = argparse.ArgumentParser(
        description="Reporting stage 1: synthesize cross-source topic sections for one report date."
    )
    parser.add_argument("--date", required=True, help="Report date to synthesize, format YYYY-MM-DD.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Delete and rebuild an already-synthesized report for this date.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run both stages and print results/usage stats without writing to the DB at all.",
    )
    parser.add_argument(
        "--stage1-model",
        default=MODEL,
        help=(
            "Model for stage 1 (topic grouping) only - stage 2 always uses the production "
            f"model ({MODEL}) regardless. Defaults to the production model, so omitting this "
            "flag changes nothing. For controlled experiments only - see PROJECT_LOG 2026-09-23."
        ),
    )
    parser.add_argument(
        "--batch", action=argparse.BooleanOptionalAction, default=None,
        help=f"Send the stage-2 topic requests as one Message Batch (50%% price) instead of regular calls. Default: SYNTH_USE_BATCH = {SYNTH_USE_BATCH}.",
    )
    parser.add_argument(
        "--batch-timeout", type=float, default=None, metavar="MINUTES",
        help=f"How long to wait for the batch before canceling it and falling back (default {SYNTH_BATCH_TIMEOUT_SECONDS / 60:.0f}).",
    )
    return parser


if __name__ == "__main__":
    args = build_parser().parse_args()
    started = usage_marker()
    try:
        run(report_date=args.date, force=args.force, dry_run=args.dry_run, stage1_model=args.stage1_model,
            use_batch=args.batch, batch_timeout_seconds=args.batch_timeout * 60 if args.batch_timeout else None)
    finally:
        print_usage_summary("synthesize", started, "synthesize_stage")
