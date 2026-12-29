#!/usr/bin/env python3
"""
erp_drafts.py - collects new ERP news and creates DRAFT posts on erp-news.com.

  1. Reads the sources in config.yaml (RSS feed first, web page as a fallback).
  2. Skips anything handled before (state/seen.json) or already in WordPress.
  3. Asks OpenAI for an ORIGINAL summary in its own words + the best category.
  4. Checks the summary doesn't reuse long word-for-word phrases from the source.
  5. Creates a WordPress draft with a unique featured image.

Secrets come from environment variables; everything else from config.yaml.
"""
from __future__ import annotations

import datetime as dt
import base64
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from urllib import robotparser
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo

import feedparser
import openai
import requests
import trafilatura
import yaml
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.yaml")
STATE_PATH = os.path.join(ROOT, "state", "seen.json")
PREVIEW_PATH = os.path.join(ROOT, "preview", "preview.html")

USER_AGENT = "ERPNewsDraftBot/1.0 (+https://erp-news.com)"
TRACKING_PARAM = re.compile(r"^(utm_\w+|fbclid|gclid|mc_cid|mc_eid|ref|cmp)$", re.I)

# Once an article reaches one of these, it is never looked at again.
FINAL_STATUSES = {"drafted", "exists_in_wp", "too_old", "no_date", "duplicate_story",
                  "not_relevant", "blocked_by_robots", "failed"}
MAX_ATTEMPTS = 3        # give up on an article after this many errors
STATE_KEEP_DAYS = 365   # forget very old entries so seen.json stays small
COPY_CHECK_WORDS = 8    # flag any run of 8+ identical words shared with the source

log = logging.getLogger("erp-drafts")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en"})


class WPError(Exception):
    """A WordPress problem that would affect every article, so the run stops."""


# ---------------------------------------------------------------- helpers
def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def env_flag(name, default):
    value = os.environ.get(name, "").strip().lower()
    return default if not value else value in ("1", "true", "yes", "on")


def short_err(exc):
    lines = str(exc).strip().splitlines()
    return (lines[0] if lines else exc.__class__.__name__)[:250]


def clean_text(value):
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


def norm_title(title):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (title or "").lower())).strip()


def clean_url(url):
    p = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not TRACKING_PARAM.match(k)]
    return urlunparse((p.scheme.lower() or "https", p.netloc.lower(), p.path or "/",
                       "", urlencode(query), ""))


def url_key(url):
    """Same article = same key, whatever tracking codes or trailing slash it has."""
    p = urlparse(clean_url(url))
    host = p.netloc[4:] if p.netloc.startswith("www.") else p.netloc
    key = host + (p.path.rstrip("/") or "/")
    if p.query:
        key += "?" + p.query
    return key.lower()


def parse_date(value):
    if not value:
        return None
    try:
        d = dateparser.parse(value)
    except (ValueError, OverflowError, TypeError):
        return None
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def round_robin(lists):
    """Interleave sources so one busy site can't use up every slot."""
    out, i = [], 0
    while any(i < len(lst) for lst in lists):
        out.extend(lst[i] for lst in lists if i < len(lst))
        i += 1
    return out


# ---------------------------------------------------------------- config & memory

EDITORIAL_TZ = ZoneInfo("Asia/Kolkata")


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except yaml.YAMLError as exc:
        sys.exit(f"ERROR: config.yaml has a formatting mistake: {exc}")
    if not cfg.get("sources"):
        sys.exit("ERROR: config.yaml lists no sources.")
    if not cfg.get("categories"):
        sys.exit("ERROR: config.yaml lists no categories.")
    cfg["categories"] = {str(k): (v or {}) for k, v in cfg["categories"].items()}
    cfg["settings"] = cfg.get("settings") or {}
    return cfg


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    except json.JSONDecodeError:
        sys.exit("ERROR: state/seen.json is damaged. Restore it from its GitHub history.")
    state.setdefault("items", {})
    return state


def save_state(state):
    cutoff = now_utc() - dt.timedelta(days=STATE_KEEP_DAYS)
    for key in list(state["items"]):
        if state["items"][key].get("status") not in ("retry", "failed"):
            state["items"][key].pop("error", None)  # tidy entries saved by older versions
            state["items"][key].pop("attempts", None)
        try:
            if dt.datetime.fromisoformat(state["items"][key]["updated"]) < cutoff:
                del state["items"][key]
        except (KeyError, ValueError):
            pass
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def mark(state, key, cand, status, persist, **extra):
    rec = state["items"].setdefault(key, {})
    rec.update({"status": status, "title": cand.get("title", ""), "source": cand.get("source", ""),
                "url": cand.get("url", ""), "updated": now_utc().isoformat(timespec="seconds")})
    rec.update(extra)
    if status not in ("retry", "failed"):
        # An earlier error no longer applies once the article moves on.
        rec.pop("error", None)
        rec.pop("attempts", None)
    if persist:
        save_state(state)


def record_failure(state, key, cand, exc, persist):
    attempts = int(state["items"].get(key, {}).get("attempts", 0)) + 1
    status = "failed" if attempts >= MAX_ATTEMPTS else "retry"
    mark(state, key, cand, status, persist, attempts=attempts, error=short_err(exc))
    log.warning("  problem: %s (attempt %d of %d)", short_err(exc), attempts, MAX_ATTEMPTS)


def similar_recent_story(state, title, days=14, threshold=0.9):
    target = norm_title(title)
    if len(target) < 25:
        return None
    cutoff = now_utc() - dt.timedelta(days=days)
    for item in state["items"].values():
        if item.get("status") != "drafted":
            continue
        try:
            if dt.datetime.fromisoformat(item["updated"]) < cutoff:
                continue
        except (KeyError, ValueError):
            continue
        if SequenceMatcher(None, target, norm_title(item.get("title", ""))).ratio() >= threshold:
            return item.get("url") or item.get("title")
    return None


# ---------------------------------------------------------------- reading sources
_ROBOTS = {}


def allowed_by_robots(url):
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _ROBOTS:
        rp = robotparser.RobotFileParser()
        try:
            r = SESSION.get(base + "/robots.txt", timeout=20)
            if r.status_code in (401, 403):
                rp.parse(["User-agent: *", "Disallow: /"])
            elif r.ok:
                rp.parse(r.text.splitlines())
            else:
                rp.parse([])
        except requests.RequestException:
            rp.parse([])
        _ROBOTS[base] = rp
    return _ROBOTS[base].can_fetch(USER_AGENT, url)


def http_get(url):
    r = SESSION.get(url, timeout=30)
    r.raise_for_status()
    return r


def candidates_from_feed(src):
    if not src.get("feed"):
        return []
    parsed = feedparser.parse(http_get(src["feed"]).content)
    out = []
    for e in parsed.entries:
        link, title = e.get("link"), clean_text(e.get("title"))
        if not link or not title:
            continue
        published = None
        for k in ("published_parsed", "updated_parsed"):
            if e.get(k):
                published = dt.datetime(*e[k][:6], tzinfo=dt.timezone.utc)
                break
        body = e["content"][0].get("value", "") if e.get("content") else ""
        body = body or e.get("summary", "")
        out.append({"url": clean_url(link), "title": title, "published": published,
                    "feed_text": BeautifulSoup(body, "html.parser").get_text(" ", strip=True),
                    "source": src["name"]})
    return out


def candidates_from_listing(src):
    listing, pattern = src.get("listing"), src.get("link_pattern")
    if not listing or not pattern:
        return []
    rx = re.compile(pattern, re.I)
    soup = BeautifulSoup(http_get(listing).text, "html.parser")
    area = soup.select_one(src["link_area"]) if src.get("link_area") else soup
    found, order = {}, []
    for a in (area or soup).find_all("a", href=True):
        href = urljoin(listing, a["href"].strip()).split("#")[0]
        if not rx.search(href):
            continue
        key, text = url_key(href), clean_text(a.get_text(" ", strip=True))
        if key not in found:
            found[key] = {"url": clean_url(href), "title": text, "published": None,
                          "feed_text": "", "source": src["name"]}
            order.append(key)
        elif len(text) > len(found[key]["title"]):
            found[key]["title"] = text
    return [found[k] for k in order[: int(src.get("max_links", 30))]]


def get_candidates(src):
    for label, fn in (("feed", candidates_from_feed), ("web page", candidates_from_listing)):
        try:
            items = fn(src)
        except Exception as exc:  # noqa: BLE001 - any failure means "try the next method"
            log.warning("  %s: could not read the %s (%s)", src["name"], label, short_err(exc))
            continue
        if items:
            log.info("  %s: %d articles listed (from the %s)", src["name"], len(items), label)
            return items
    log.warning("  %s: nothing found - check its feed/listing address in config.yaml", src["name"])
    return []


def search_category(source, category, cfg):
    query = cfg["categories"][category].get("search_query", category)
    feed_url = source["category_search"] + "?" + urlencode({"s": query, "feed": "rss2"})
    try:
        articles = candidates_from_feed({"name": source["name"], "feed": feed_url})
    except (ValueError, requests.RequestException) as exc:
        log.warning("  %s search for %s failed (%s)", source["name"], category, short_err(exc))
        return [], "unavailable"
    cutoff = now_utc() - dt.timedelta(days=float(cfg["settings"].get("max_age_days", 3)))
    fresh = [article for article in articles if article["published"] and article["published"] >= cutoff]
    return fresh, f"{len(fresh)} fresh results"


def discover_articles(cfg):
    sources = cfg["sources"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        batches = list(pool.map(get_candidates, sources))

    categories = cfg["categories"]
    checks = {name: {} for name in categories}
    for source, articles in zip(sources, batches):
        umbrella = source.get("category")
        if umbrella:
            for name, category in categories.items():
                if name == umbrella or category.get("parent") == umbrella:
                    checks[name][source["name"]] = "read" if articles else "unavailable or empty"

    for search_source in sources:
        if not search_source.get("category_search"):
            continue
        with ThreadPoolExecutor(max_workers=3) as pool:
            searches = pool.map(lambda name: search_category(search_source, name, cfg), categories)
            for category, (articles, status) in zip(categories, searches):
                checks[category][f"{search_source['name']} search"] = status
                if articles:
                    for article in articles:
                        article["search_hint"] = category
                    batches.append(articles)

    candidates = {}
    for article in round_robin(batches):
        candidates.setdefault(url_key(article["url"]), article)
    return list(candidates.values()), checks


DATE_META = [("property", "article:published_time"), ("name", "article:published_time"),
             ("property", "og:published_time"), ("name", "publicationDate"),
             ("name", "publication_date"), ("itemprop", "datePublished"),
             ("name", "parsely-pub-date"), ("name", "date")]


def fetch_article(url):
    page = http_get(url).text
    soup = BeautifulSoup(page, "html.parser")

    def meta(attr, name):
        tag = soup.find("meta", attrs={attr: name})
        return (tag.get("content") or "").strip() if tag else ""

    title = meta("property", "og:title") or (soup.title.get_text(strip=True) if soup.title else "")
    title = re.sub(r"\s+\|\s+[^|]{2,40}$", "", title)  # drop " | Site Name"
    published = None
    for attr, name in DATE_META:
        published = parse_date(meta(attr, name))
        if published:
            break
    if not published:
        m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', page)
        published = parse_date(m.group(1)) if m else None
    if not published:
        t = soup.find("time", attrs={"datetime": True})
        published = parse_date(t["datetime"]) if t else None
    text = trafilatura.extract(page, url=url, include_comments=False,
                               include_tables=False, favor_precision=True) or ""
    desc = meta("property", "og:description") or meta("name", "description")
    return {"title": clean_text(title), "published": published,
            "text": text.strip(), "description": clean_text(desc)}


def gather_source_text(cand, article):
    text = article["text"]
    if len(text) < 600:  # short or paywalled page: add what the feed/description says
        extras = [cand.get("feed_text", ""), article.get("description", "")]
        text = "\n\n".join(t for t in [text] + extras if t and t not in text)
    return text.strip()


# ---------------------------------------------------------------- OpenAI
SYSTEM_PROMPT = """You are a news editor at erp-news.com, a website about ERP software.
You write an original ERP News article for a human editor to review.

Strict rules:
- Write everything in your own words and your own sentence structure. Never copy sentences
  or distinctive phrases from the source.
- No direct quotations. If someone is quoted, paraphrase and attribute it
  (for example: Infor's CEO said the company plans to ...).
- Use only facts stated in the source. Add no outside facts, figures, dates or opinions,
  and do not speculate.
- Keep names of people, companies and products exactly as in the source.
- Write like an experienced human trade journalist: plain, direct, specific. Vary sentence
  length. No hype, filler, stock phrases, rhetorical questions in the body, or editorial notes.
- Never use these words or phrases: {banned}. Do not use em dashes.
- Never name the publication or website you are rewriting from, and include no source lists,
  links or URLs. The article is published as ERP News's own report. Attribute claims to the
  company or person who made them when needed for accuracy.
- Never add labels, flags or notes such as [CHECK WORDING] to any field.
- Reply with a single JSON object and nothing else."""

# Words and phrases that make copy read as machine-written. Checked after every answer.
AI_PHRASES = [
    "delve", "delves", "delving", "in today's", "fast-paced", "ever-evolving", "ever-changing",
    "landscape", "game-changer", "game changer", "game-changing", "cutting-edge", "seamless",
    "seamlessly", "robust", "leverage", "leverages", "leveraging", "unlock", "unlocks",
    "unlocking", "unleash", "harness", "harnessing", "empower", "empowers", "empowering",
    "revolutionize", "revolutionise", "revolutionizing", "transformative", "paradigm",
    "synergy", "synergies", "holistic", "pivotal", "testament", "realm", "tapestry",
    "navigate the complexities", "navigating the complexities", "it's worth noting",
    "it is worth noting", "it is important to note", "in conclusion", "in summary",
    "moreover", "furthermore", "additionally", "elevate", "elevates", "underscores",
    "underscore", "in the realm of", "a new era", "next-generation", "plays a crucial role",
    "crucial role", "stands out", "embark", "journey", "foster", "fosters", "bustling",
    "vibrant", "meticulous", "commendable", "intricate", "check wording", "check category",
    "short source", "as an ai",
]
SYSTEM_PROMPT = SYSTEM_PROMPT.replace("{banned}", ", ".join(f'"{p}"' for p in AI_PHRASES))
FLAG_RX = re.compile(r"\s*\[(?:check[^\]]*|short source[^\]]*)\]\s*", re.I)


def build_prompt(cand, source_text, categories_cfg, words, reused, ai_words=(), themes=()):
    category_lines = "\n".join(
        f"- {name}: {c.get('description', '')}" if c.get("description") else f"- {name}"
        for name, c in categories_cfg.items())
    published = cand["published"].strftime("%d %B %Y") if cand.get("published") else "unknown"
    retry_note = ""
    if reused:
        retry_note += ("\nYour previous attempt reused these exact phrases from the source. "
                       "Rewrite so none of them appear:\n"
                       + "\n".join(f"- {p}" for p in reused[:10]) + "\n")
    if ai_words:
        retry_note += ("\nYour previous attempt used these banned words or phrases. "
                       "Rewrite so none of them appear:\n"
                       + "\n".join(f"- {p}" for p in ai_words[:20]) + "\n")
    theme_line = ""
    if themes:
        theme_line = ('- "image_theme": the one theme from this list that best matches the story: '
                      + ", ".join(themes) + ".\n")
    return f"""Original headline: {cand['title']}
Published: {published}

Allowed categories (use these exact names):
{category_lines}

Return a JSON object with these keys:
- "headline": a new factual headline in your own words, at most 90 characters. Do not reuse the original headline's wording.
- "paragraphs": a list of 7 to 11 paragraphs of 2 to 4 sentences each, {words} words in total. Open with the news in one strong paragraph, then cover the details, who is affected, what changes in practice, and what ERP teams should watch or do next, using only facts provided. Use a shorter length when the available facts do not support the target; never pad or repeat.
{theme_line}- "call_to_action": two sentences that close the article and get readers talking. First, a specific, thought-provoking question tied to this story that an ERP practitioner can answer from experience. Second, a short invitation to share their view in the comments. No sales pitch, no unsupported premise.
- "excerpt": one sentence summarising the story, at most 160 characters.
- "categories": 1 or 2 names from the list, most relevant first. Prefer a vendor category when a listed vendor is central to the story. Use "AI" for standalone enterprise AI stories. For a vendor product update, use the vendor or product category even if it uses AI. If nothing fits well, still pick the closest.
- "category_confidence": "high", "medium" or "low".
- "editorial_value": "major" for unusually consequential releases, implementations, migrations,
  compliance or cost changes, or enterprise AI advances with a documented business effect.
  Use "standard" for other concrete, useful news in those areas, including credible customer
  wins. Use "skip" for general tech news with no business software or enterprise AI angle,
  promotion with no substantive change, or thin coverage without a verifiable development.
- "erp_relevant": true if the story is about ERP or business software, its vendors, customers, partners or market; false for general IT, consumer or security news with no business-software angle.
{retry_note}
SOURCE ARTICLE (reference only - do not copy its wording):
<<<
{source_text[:15000]}
>>>"""


def ask_ai(client, model, prompt):
    resp = client.responses.create(model=model, instructions=SYSTEM_PROMPT,
                                   input=prompt, max_output_tokens=4000)
    text = resp.output_text or ""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("the AI did not return the expected JSON")
    data = json.loads(m.group(0))
    data["paragraphs"] = [clean_text(p) for p in (data.get("paragraphs") or []) if clean_text(p)]
    data["call_to_action"] = clean_text(data.get("call_to_action", ""))
    if isinstance(data.get("categories"), str):
        data["categories"] = [data["categories"]]
    if not clean_text(data.get("headline")) or not data["paragraphs"] or not data["call_to_action"]:
        raise ValueError("the AI's answer was missing a headline, article text or call to action")
    return data


WORD = re.compile(r"[a-z0-9]+(?:['’][a-z]+)?")


def copied_phrases(new_text, source_text, n=COPY_CHECK_WORDS):
    src, new = WORD.findall(source_text.lower()), WORD.findall(new_text.lower())
    src_grams = {tuple(src[i:i + n]) for i in range(len(src) - n + 1)}
    hits, i = [], 0
    while i <= len(new) - n:
        if tuple(new[i:i + n]) in src_grams:
            hits.append(" ".join(new[i:i + n]))
            i += n
        else:
            i += 1
    return hits


def ai_phrases_in(text, extra=()):
    lower = text.lower().replace("’", "'")
    hits = [p for p in [*AI_PHRASES, *extra]
            if re.search(r"(?<![a-z0-9])" + re.escape(p.lower()) + r"(?![a-z0-9])", lower)]
    if "—" in text:
        hits.append("em dash (—)")
    if re.search(r"https?://|www\.", lower):
        hits.append("links or URLs")
    return hits


def write_summary(client, model, cand, source_text, cfg):
    words = cfg["settings"].get("summary_words", "550-800")
    themes = list((cfg.get("images") or {}).get("themes") or {})
    # Source publication names must never appear in the article (our own site name excepted).
    source_names = [s["name"] for s in cfg["sources"] if s["name"].lower() != "erp news"]
    reused, banned = [], []
    for attempt in (1, 2, 3):
        data = ask_ai(client, model,
                      build_prompt(cand, source_text, cfg["categories"], words, reused,
                                   banned, themes))
        data["headline"] = FLAG_RX.sub(" ", data["headline"]).strip()
        full = " ".join([data["headline"], *data["paragraphs"], data["call_to_action"]])
        banned = ai_phrases_in(full, source_names)
        reused = copied_phrases(full, source_text + " " + cand["title"])
        if not reused and not banned:
            return data, [], []
        if attempt < 3:
            log.info("  draft reused source wording or banned phrases - asking for a rewrite")
    return data, reused, banned


def resolve_categories(data, cand, source_text, categories_cfg):
    by_lower = {name.lower(): name for name in categories_cfg}
    chosen, guessed = [], False
    for c in data.get("categories") or []:
        name = by_lower.get(str(c).strip().lower())
        if name and name not in chosen:
            chosen.append(name)
    chosen = chosen[:2]
    if not chosen:
        # Fallback: keyword match (subcategories first, then vendors, broad categories last)
        guessed = True
        haystack = f"{cand['title']} {source_text[:4000]}".lower()
        ordered = sorted(categories_cfg.items(),
                         key=lambda kv: (bool(kv[1].get("fallback_last")), not kv[1].get("parent")))
        for name, c in ordered:
            if any(re.search(r"(?<![a-z0-9])" + re.escape(str(k).lower()) + r"(?![a-z0-9])", haystack)
                   for k in c.get("keywords") or []):
                chosen.append(name)
            if len(chosen) == 2:
                break
    # Always file a subcategory under its parent too (e.g. SAP S/4HANA -> also SAP)
    final = []
    for name in chosen:
        parent = by_lower.get(str(categories_cfg[name].get("parent", "")).strip().lower())
        if parent and parent not in final:
            final.append(parent)
        if name not in final:
            final.append(name)
    return final, guessed


def build_content(paragraphs, call_to_action, source_url):
    blocks = [f"<!-- wp:paragraph -->\n<p>{html.escape(p, quote=False)}</p>\n<!-- /wp:paragraph -->"
              for p in paragraphs]
    blocks.append('<!-- wp:separator -->\n<hr class="wp-block-separator has-alpha-channel-opacity"/>'
                  "\n<!-- /wp:separator -->")
    # The anchor is the hidden duplicate-check fingerprint: keep it on this closing paragraph.
    anchor = source_fingerprint(source_url)
    blocks.append(f'<!-- wp:paragraph {{"anchor":"{anchor}"}} -->\n'
                  f'<p id="{anchor}"><strong>{html.escape(call_to_action, quote=False)}'
                  "</strong></p>\n<!-- /wp:paragraph -->")
    return "\n\n".join(blocks)


def source_fingerprint(url):
    fingerprint = hashlib.sha256(url_key(url).encode()).hexdigest()[:24]
    return f"erp-news-{fingerprint}"


def remove_legacy_image(content, base_url):
    if not base_url:
        return content
    pattern = re.compile(r"<!-- wp:image\b[^>]*-->\s*<figure\b.*?</figure>\s*<!-- /wp:image -->\s*",
                         re.DOTALL)
    prefix = base_url.rstrip("/") + "/"
    return pattern.sub(lambda match: "" if f'src="{prefix}' in match[0] else match[0], content)


def choose_featured(ctx, slug, headline, excerpt, notes):
    import photography
    wp = ctx["wp"]
    history = ctx["state"].setdefault("image_history", {})
    existing = wp.find_image(slug)
    if existing:
        return existing
    cfg = ctx["cfg"]["images"]

    def generate(scene):
        result = ctx["ai"].images.generate(
            model=cfg["model"], size=cfg.get("size", "1536x1024"), n=1,
            output_format="jpeg", output_compression=82,
            prompt=f"Original editorial illustration. {scene}. No text, logos or watermarks. "
                   "Avoid fake documentary evidence, named people or real events.")
        return base64.b64decode(result.data[0].b64_json, validate=True)

    content, record = photography.select(ctx["ai"], ctx["model"], headline, excerpt,
                                         history, generate)
    credit = record.get("credit", "")
    media_title = f"{headline} — Photo by {credit} via {record['provider']}" if credit else headline
    media_id = wp.upload_image(slug, content, media_title, record["alt"])
    history[slug] = dict(record, media_id=media_id)
    save_state(ctx["state"])
    message = "Featured image: " + record["provider"] + " " + record.get("page", "")
    log.info(message)
    notes.append(message)
    return media_id


def featured_image(wp, ai, image_config, slug, headline, theme):
    existing = wp.find_image(slug)
    if existing:
        return existing
    theme_config = (image_config.get("themes") or {}).get(str(theme or "").strip().lower(), {})
    prompt = (f"Create an original editorial illustration for this ERP news story: {headline}. "
              "Depict the technology or working environment in a generic, realistic scene. "
              "Do not imply it is a photograph of the actual event. "
              f"{theme_config.get('prompt', '')} {image_config.get('style', '')}")
    result = ai.images.generate(model=image_config["model"], prompt=prompt,
                                size=image_config.get("size", "1536x1024"),
                                n=1, output_format="jpeg", output_compression=82)
    content = base64.b64decode(result.data[0].b64_json, validate=True)
    if not content.startswith(b"\xff\xd8"):
        raise ValueError("Image generation returned an invalid JPEG.")
    alt = theme_config.get("alt") or "Editorial illustration for an enterprise technology story"
    return wp.upload_image(slug, content, headline, alt)


# ---------------------------------------------------------------- WordPress
class WordPress:
    def __init__(self, base_url, user, app_password):
        self.base = base_url.rstrip("/")
        self.pretty = True  # /wp-json/... ; falls back to /?rest_route=...
        self.s = requests.Session()
        self.s.auth = (user, app_password.replace(" ", ""))
        self.s.headers.update({"User-Agent": USER_AGENT})

    def _request(self, method, route, **kw):
        url = (self.base + "/wp-json" + route) if self.pretty else (self.base + "/?rest_route=" + route)
        response = self.s.request(method, url, timeout=40, allow_redirects=False, **kw)
        if response.is_redirect:
            raise WPError("WordPress redirected the API request. Set WP_URL to the site's canonical HTTPS address.")
        return response

    @staticmethod
    def _json(r):
        try:
            return r.json()
        except ValueError:
            raise WPError("WordPress sent back a web page instead of data. A security plugin, "
                          "firewall or maintenance mode is probably in the way.") from None

    def connect(self):
        r = self._request("GET", "/wp/v2/users/me", params={"context": "edit"})
        if r.status_code == 404:
            self.pretty = False
            r = self._request("GET", "/wp/v2/users/me", params={"context": "edit"})
        if r.status_code == 401:
            try:
                reason = r.json().get("code", "")
            except (ValueError, AttributeError):
                reason = ""
            reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]+", reason) else "no_rest_code"
            raise WPError(f"login rejected (401, {reason}). Check Application Password availability, "
                          "the WP_USER and WP_APP_PASSWORD secrets, and Authorization header forwarding.")
        if r.status_code == 403:
            raise WPError("access forbidden (403). A security plugin, firewall or Cloudflare is "
                          "probably blocking the request (see Troubleshooting).")
        if r.status_code == 404:
            raise WPError("REST API not found (404). Check WP_URL and that no plugin disables the REST API.")
        if not r.ok:
            raise WPError(f"unexpected reply {r.status_code}: {r.text[:200]}")
        me = self._json(r)
        self.user_id = me["id"]
        return me

    def categories(self):
        out, page = {}, 1
        while True:
            r = self._request("GET", "/wp/v2/categories", params={"per_page": 100, "page": page})
            r.raise_for_status()
            for c in self._json(r):
                out[html.unescape(c["name"]).strip().lower()] = c["id"]
            if page >= int(r.headers.get("X-WP-TotalPages", 1)):
                return out
            page += 1

    def post_categories(self, post_id):
        response = self._request("GET", f"/wp/v2/posts/{post_id}",
                                 params={"_fields": "categories"})
        if response.status_code in (401, 403):
            response = self._request("GET", f"/wp/v2/posts/{post_id}",
                                     params={"context": "edit", "_fields": "categories"})
        if response.status_code == 404:
            return []
        response.raise_for_status()
        return self._json(response).get("categories", [])

    def find_existing(self, url):
        """Check the hidden source fingerprint and the footer used by older drafts."""
        for query in (source_fingerprint(url), url_key(url)):
            params = {"search": query, "per_page": 1, "_fields": "id"}
            r = self._request("GET", "/wp/v2/posts", params=params)
            r.raise_for_status()
            items = self._json(r)
            if items:
                return items[0]["id"]
            params.update(context="edit", status="draft", per_page=100, _fields="id,author")
            r = self._request("GET", "/wp/v2/posts", params=params)
            if not r.ok:
                raise WPError(f"Could not check for existing WordPress drafts ({r.status_code}).")
            items = [post for post in self._json(r) if post.get("author") == self.user_id]
            if items:
                return items[0]["id"]
        return None

    def find_image(self, slug):
        response = self._request("GET", "/wp/v2/media", params={"slug": slug, "_fields": "id,slug"})
        response.raise_for_status()
        return next((item["id"] for item in self._json(response) if item["slug"] == slug), None)

    def upload_image(self, slug, content, title, alt):
        response = self._request("POST", "/wp/v2/media",
                                 data={"slug": slug, "title": title, "alt_text": alt},
                                 files={"file": (f"{slug}.jpg", content, "image/jpeg")})
        if response.status_code in (401, 403):
            raise WPError("WordPress denied featured image upload. The draft account needs upload_files.")
        response.raise_for_status()
        return self._json(response)["id"]

    def own_drafts(self):
        page = 1
        while True:
            response = self._request("GET", "/wp/v2/posts", params={
                "context": "edit", "status": "draft", "per_page": 100, "page": page,
                "_fields": "id,author,status,title,content,featured_media",
            })
            response.raise_for_status()
            yield from (post for post in self._json(response)
                        if post["author"] == self.user_id and post["status"] == "draft")
            if page >= int(response.headers.get("X-WP-TotalPages", 1)):
                return
            page += 1

    def update_draft_image(self, post_id, image_id, legacy_prefix):
        route = f"/wp/v2/posts/{post_id}"
        response = self._request("GET", route, params={"context": "edit"})
        response.raise_for_status()
        post = self._json(response)
        if post["status"] != "draft" or post["author"] != self.user_id:
            raise WPError(f"Post {post_id} is no longer an editable scraper draft.")
        original = post["content"]["raw"]
        content = remove_legacy_image(original, legacy_prefix)
        payload = {"featured_media": image_id}
        if content != original:
            payload["content"] = content
        response = self._request("POST", route, json=payload)
        response.raise_for_status()
        saved = self._json(response)
        if saved["status"] != "draft" or saved["featured_media"] != image_id:
            raise WPError(f"WordPress did not confirm the featured image on draft {post_id}.")

    def create_draft(self, title, content, excerpt, category_ids, image_id):
        payload = {"title": title, "content": content, "excerpt": excerpt,
                   "status": "draft", "featured_media": image_id}
        if category_ids:
            payload["categories"] = category_ids
        r = self._request("POST", "/wp/v2/posts", json=payload)
        if r.status_code in (401, 403):
            raise WPError(f"WordPress refused to create the draft ({r.status_code}): {r.text[:200]}")
        r.raise_for_status()
        post = self._json(r)
        if post.get("status") != "draft" or post.get("author") != self.user_id:
            raise WPError(f"WordPress returned an unexpected status or author for post {post.get('id')}. "
                          "Inspect the post before retrying.")
        if post.get("featured_media") != image_id:
            raise WPError(f"WordPress did not confirm the featured image on draft {post['id']}.")
        return post["id"]

    def edit_link(self, post_id):
        return f"{self.base}/wp-admin/post.php?post={post_id}&action=edit"


def connect_wordpress(cfg, dry_run, check_connections):
    url = os.environ.get("WP_URL", "").strip()
    user = os.environ.get("WP_USER", "").strip()
    password = os.environ.get("WP_APP_PASSWORD", "").strip()
    if not (url and user and password):
        if dry_run and not check_connections and not (url or user or password):
            log.info("WordPress secrets not set - the dry run will skip WordPress checks.")
            return None, {}
        sys.exit("ERROR: Set all three GitHub secrets: WP_URL, WP_USER and WP_APP_PASSWORD.")
    site = urlparse(url)
    if site.scheme != "https" or not site.hostname or site.username or site.query or site.fragment:
        sys.exit("ERROR: WP_URL must be the canonical HTTPS site address.")
    wp = WordPress(url, user, password)
    try:
        me = wp.connect()
        wp.can_upload_images = bool((me.get("capabilities") or {}).get("upload_files"))
        if not dry_run or check_connections:
            roles = set(me.get("roles", []))
            caps = me.get("capabilities") or {}
            if (roles != {"contributor"} or not caps.get("edit_posts")
                    or any(caps.get(capability) for capability in
                           ("publish_posts", "edit_published_posts", "edit_others_posts"))):
                raise WPError("Use a dedicated WordPress Contributor that can edit its own drafts "
                              "and cannot publish or edit published posts or other authors' posts.")
        wp_cats = wp.categories()
        if check_connections:
            wp.find_existing("https://erp-drafts-connection-check.invalid/")
    except (WPError, requests.RequestException) as exc:
        sys.exit(f"ERROR: could not connect to WordPress: {exc}")
    roles = me.get("roles", [])
    log.info("Connected to WordPress as '%s' (role: %s)", me.get("name"), ", ".join(roles) or "unknown")
    missing = [n for n in cfg["categories"] if n.lower() not in wp_cats]
    if missing:
        log.warning("WARNING: these categories are not on your site: %s. Create them in "
                    "Posts > Categories, or fix the spelling in config.yaml.", ", ".join(missing))
    return wp, wp_cats


# ---------------------------------------------------------------- editorial selection
def balanced_queue(articles, cfg, state, today, covered):
    """Rotate by recent primary coverage. Hints affect order only, never WP tagging."""
    categories = cfg["categories"]
    sources = {s["name"]: s.get("category") for s in cfg["sources"]}
    def family(name):
        return categories.get(name, {}).get("parent", name)

    recent = {}
    for item in state["items"].values():
        name = item.get("primary_category")
        if name not in categories or item.get("status") != "drafted":
            continue
        stamp = parse_date(item.get("updated", ""))
        if stamp:
            day = stamp.astimezone(EDITORIAL_TZ).date()
            for group in {name, family(name)}:
                recent[group] = max(day, recent.get(group, dt.date.min))

    names = sorted(categories, key=lambda n: (bool(categories[n].get("fallback_last")),
                                                not categories[n].get("parent")))
    patterns = {n: re.compile(r"(?<![a-z0-9])(?:" + "|".join(
        re.escape(str(k)) for k in [n, *categories[n].get("keywords", [])]) +
        r")(?![a-z0-9])", re.I) for n in names}
    buckets = {}
    for article in articles:
        hint = next((n for n in names if patterns[n].search(article["title"])), None)
        hint = hint or sources.get(article["source"]) or article.get("search_hint")
        buckets.setdefault(hint, []).append(article)

    rotation = {n: (i - today.toordinal()) % len(names) for i, n in enumerate(names)}
    def rank(name):
        return (name in covered, recent.get(name, dt.date.min), rotation.get(name, len(names)))
    groups = {}
    for name in sorted(buckets, key=rank):
        groups.setdefault(family(name), []).append(buckets[name])
    used = {family(n) for n in covered}
    order = sorted(groups, key=lambda n: (n in used, *rank(n)))
    return round_robin([round_robin(groups[n]) for n in order])


def primary_category(categories, categories_cfg):
    """Use the lead topic's product category when it is more specific."""
    if not categories:
        return None
    lead = categories[0]
    return next((name for name in categories[1:]
                 if categories_cfg[name].get("parent") == lead), lead)


# ---------------------------------------------------------------- one article
def process_article(cand, key, ctx):
    state, persist = ctx["state"], ctx["persist"]
    log.info("\n- [%s] %s", cand["source"], cand["title"] or cand["url"])

    if not allowed_by_robots(cand["url"]):
        log.info("  skipped: the site's robots.txt asks bots not to read this page")
        return mark(state, key, cand, "blocked_by_robots", persist)

    time.sleep(ctx["delay"])
    article = fetch_article(cand["url"])
    cand["title"] = cand["title"] or article["title"]
    cand["published"] = cand["published"] or article["published"]

    if cand["published"] is None:
        if ctx["settings"].get("skip_undated", True):
            log.info("  skipped: no publication date found on the page")
            return mark(state, key, cand, "no_date", persist)
    elif now_utc() - cand["published"] > ctx["max_age"]:
        log.info("  skipped: published %s, older than the age limit", cand["published"].date())
        return mark(state, key, cand, "too_old", persist)

    twin = similar_recent_story(state, cand["title"])
    if twin:
        log.info("  skipped: same story as a recent draft (%s)", twin)
        return mark(state, key, cand, "duplicate_story", persist)

    if ctx["wp"]:
        existing = ctx["wp"].find_existing(cand["url"])
        if existing:
            log.info("  skipped: already on your site (post ID %s)", existing)
            return mark(state, key, cand, "exists_in_wp", persist, wp_id=existing)

    source_text = gather_source_text(cand, article)
    cached = state["items"].get(key, {}).get("draft")
    if cached:
        # Written on an earlier run and set aside: reuse it instead of paying OpenAI again.
        log.info("  using the article written on an earlier run")
        data = cached["data"]
        reused, banned = cached.get("reused", []), cached.get("banned", [])
    else:
        data, reused, banned = write_summary(ctx["ai"], ctx["model"], cand, source_text, ctx["cfg"])

    if ctx["sources"].get(cand["source"], {}).get("require_erp_relevance") and data.get("erp_relevant") is False:
        log.info("  skipped: not about ERP or business software")
        return mark(state, key, cand, "not_relevant", persist)

    categories, guessed = resolve_categories(data, cand, source_text, ctx["cfg"]["categories"])
    editorial_value = data.get("editorial_value")
    if editorial_value == "skip":
        log.info("  skipped: no substantive development for ERP News readers")
        return mark(state, key, cand, "not_relevant", persist)
    if editorial_value not in ("major", "standard"):
        raise ValueError("The model did not return a valid editorial_value.")
    if "AI" in categories and categories[0] != "AI":
        categories.remove("AI")
    if ctx["wp"]:
        categories = [category for category in categories if category.lower() in ctx["wp_cats"]]
    primary = primary_category(categories, ctx["cfg"]["categories"])
    if primary is None:
        log.info("  skipped: no configured WordPress category matches the story")
        return mark(state, key, cand, "not_relevant", persist)
    if primary in ctx["drafted_categories"]:
        log.info("  deferred: %s already has a draft today - saved for a later day", primary)
        published = cand["published"].isoformat() if cand.get("published") else None
        mark(state, key, cand, "deferred", persist, primary_category=primary, published=published,
             draft={"data": data, "reused": reused, "banned": banned})
        return None
    notes = []
    if not categories or guessed or str(data.get("category_confidence", "")).lower() == "low":
        notes.append("Category needs review")
    if len(source_text) < 600:
        notes.append("Limited source material")
    title = clean_text(data["headline"])
    content = build_content(data["paragraphs"], data["call_to_action"], cand["url"])
    excerpt = clean_text(data.get("excerpt", ""))[:300]

    log.info("  new headline: %s", title)
    log.info("  categories:   %s", ", ".join(categories) or "(none - WordPress default)")
    # Notes go only to the GitHub run summary, never into the WordPress post.
    if reused:
        notes.append("Wording needs review")
    if banned:
        notes.append("Style needs review: " + ", ".join(banned[:5]))
    for note in notes:
        log.info("  editorial review: %s", note)

    entry = {"title": title, "categories": categories, "excerpt": excerpt, "content": content,
             "source": cand["source"], "url": cand["url"], "edit": "", "primary_category": primary,
             "review_notes": notes}
    if ctx["dry_run"]:
        mark(state, key, cand, "drafted", persist)  # in memory only: dry runs never save
        log.info("  (dry run - not sent to WordPress)")
        return entry

    cat_ids = [ctx["wp_cats"][c.lower()] for c in categories if c.lower() in ctx["wp_cats"]]
    image_id = choose_featured(ctx, f"{source_fingerprint(cand['url'])}-featured",
                               title, excerpt, notes)
    post_id = ctx["wp"].create_draft(title, content, excerpt, cat_ids, image_id)
    entry["edit"] = ctx["wp"].edit_link(post_id)
    state["items"].get(key, {}).pop("draft", None)
    mark(state, key, cand, "drafted", persist, wp_id=post_id, headline=title,
         primary_category=primary)
    log.info("  ✔ draft created: %s", entry["edit"])
    return entry


# ---------------------------------------------------------------- reports
def write_preview(results, dry_run):
    if not results:
        return
    os.makedirs(os.path.dirname(PREVIEW_PATH), exist_ok=True)
    heading = "Dry run preview - nothing was sent to WordPress" if dry_run else "Drafts created in this run"
    body = []
    for e in results:
        edit = f' · <a href="{html.escape(e["edit"])}">Open in WordPress</a>' if e["edit"] else ""
        body.append(f"<article><h2>{html.escape(e['title'])}</h2><p class='meta'>Categories: "
                    f"{html.escape(', '.join(e['categories']) or '(none)')}{edit}<br>Excerpt: "
                    f"{html.escape(e['excerpt'])}</p>{e['content']}</article>")
    page = ("<!doctype html><meta charset='utf-8'><title>ERP drafts preview</title><style>"
            "body{font-family:system-ui,sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem;"
            "line-height:1.55}article{border-bottom:1px solid #ddd;padding:1rem 0}"
            ".meta{color:#666;font-size:.9rem}article img{max-width:100%;height:auto}</style>"
            f"<h1>{heading}</h1>" + "".join(body))
    with open(PREVIEW_PATH, "w", encoding="utf-8") as f:
        f.write(page)


def write_step_summary(results, dry_run, fatal, ctx):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [f"## ERP news drafts - {'dry run (preview only)' if dry_run else 'live run'}", ""]
    if fatal:
        lines += [f"**Stopped early:** {fatal}", ""]
    if results:
        lines += ["| Draft | Categories | Editorial review | Original |", "|---|---|---|---|"]
        for e in results:
            t = e["title"].replace("|", "/")
            t = f"[{t}]({e['edit']})" if e["edit"] else t
            review = ", ".join(e["review_notes"]) or "—"
            lines.append(f"| {t} | {', '.join(e['categories']) or '-'} | {review} | "
                         f"[{e['source']}]({e['url']}) |")
        if dry_run:
            lines += ["", "Private repositories also provide a **drafts-preview** download."]
    else:
        lines.append("No new articles this time.")
    created = {entry["primary_category"] for entry in results}
    daily = ctx["drafted_categories"]
    minimum = int(ctx["settings"].get("daily_category_minimum", 10))
    target = ctx["daily_target"]
    lines += ["", f"**{ctx['editorial_date']} IST:** {len(daily)} distinct automation categories "
              f"{'including previews' if dry_run else 'so far today'} (target {minimum}–{target})."]
    if len(daily) < minimum:
        lines.append(f"**Daily shortfall:** {minimum - len(daily)} categories below the minimum.")
    lines += ["", "| Category | Daily coverage | Dedicated source checks |", "|---|---|---|"]
    for category, checks in ctx["source_checks"].items():
        if category in created:
            status = "Previewed" if dry_run else "Draft created"
        elif category in daily:
            status = "Covered earlier today"
        elif ctx["wp"] and category.lower() not in ctx["wp_cats"]:
            status = "Missing in WordPress"
        elif fatal or len(results) >= ctx["run_limit"] or len(daily) >= target:
            status = "No draft before collection ended"
        else:
            status = "No qualifying draft found"
        sources = ", ".join(f"{name} ({result})" for name, result in checks.items()) or "General sources only"
        lines.append(f"| {category} | {status} | {sources} |")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def daily_coverage(state, editorial_date, categories, wp, wp_cats):
    covered = set()
    names_by_id = {wp_cats[name.lower()]: name for name in categories
                   if name.lower() in wp_cats}
    for item in state["items"].values():
        if item.get("status") != "drafted":
            continue
        drafted_at = parse_date(item.get("updated", ""))
        if not drafted_at or drafted_at.astimezone(EDITORIAL_TZ).date() != editorial_date:
            continue
        primary = item.get("primary_category")
        if not primary and wp and item.get("wp_id"):
            assigned = [names_by_id[category_id] for category_id in wp.post_categories(item["wp_id"])
                        if category_id in names_by_id]
            primary = next((name for name in assigned if categories[name].get("parent")),
                           assigned[0] if assigned else None)
        if primary in categories:
            covered.add(primary)
    return covered


# ---------------------------------------------------------------- main
def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = load_config()
    settings = cfg["settings"]
    dry_run = env_flag("DRY_RUN", True)  # safe default
    check_connections = env_flag("CHECK_CONNECTIONS", False)
    backfill_images = env_flag("BACKFILL_FEATURED_IMAGES", False)
    state = load_state()
    editorial_date = now_utc().astimezone(EDITORIAL_TZ).date()
    if (not dry_run and not check_connections and not backfill_images and env_flag("SKIP_COMPLETED_DAY", False)
            and state.get("last_completed_live_date") == editorial_date.isoformat()):
        message = f"ERP News already completed a live run on {editorial_date} IST."
        log.info(message)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(f"{message}\n")
        return
    daily_target = int(settings.get("daily_category_target", 12))
    try:
        max_new = int(os.environ.get("MAX_NEW") or daily_target)
    except ValueError:
        sys.exit("ERROR: MAX_NEW must be a positive integer.")
    if max_new < 1:
        sys.exit("ERROR: MAX_NEW must be a positive integer.")
    model = os.environ.get("OPENAI_MODEL") or settings.get("model", "gpt-6.1-terra")

    log.info("ERP news drafts | %s | model %s | up to %d new | %s UTC",
             "DRY RUN - nothing will be sent to WordPress" if dry_run else "LIVE - new articles become drafts",
             model, max_new, now_utc().strftime("%Y-%m-%d %H:%M"))

    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        sys.exit("ERROR: the OPENAI_API_KEY secret is missing.")
    wp, wp_cats = connect_wordpress(cfg, dry_run, check_connections)
    ai = openai.OpenAI(api_key=api_key, max_retries=3, timeout=120)
    if check_connections:
        try:
            ai.models.retrieve(model)
        except openai.APIError as exc:
            sys.exit(f"ERROR: OpenAI model check failed: {short_err(exc)}")
        drafts = list(wp.own_drafts())
        missing = sum(not post["featured_media"] for post in drafts)
        upload_access = "granted" if wp.can_upload_images else "missing"
        message = (f"WordPress and OpenAI access verified. Media upload permission: {upload_access}. "
                   f"Scraper drafts: {len(drafts)}. Without a featured image: {missing}.")
        log.info(message)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(f"## Connection check\n\n{message}\n")
        return
    if not dry_run and not wp.can_upload_images:
        sys.exit("ERROR: The WordPress Contributor needs upload_files to add unique featured images.")

    if backfill_images:
        if not wp:
            sys.exit("ERROR: WordPress credentials are required to inspect existing drafts.")
        images = cfg["images"]
        legacy_url = images.get("base_url")
        used = set()
        updated = 0
        for post in sorted(wp.own_drafts(), key=lambda post: post["id"]):
            image_id = post["featured_media"]
            needs_image = not image_id or image_id in used
            has_inline = remove_legacy_image(post["content"]["raw"], legacy_url) != post["content"]["raw"]
            if image_id:
                used.add(image_id)
            if not (needs_image or has_inline):
                continue
            if not dry_run:
                if needs_image:
                    image_id = featured_image(wp, ai, images, f"erp-news-draft-{post['id']}-featured",
                                              clean_text(post["title"]["raw"]), None)
                    used.add(image_id)
                wp.update_draft_image(post["id"], image_id, legacy_url)
            updated += 1
            log.info("Draft %s %s.", post["id"], "would be updated" if dry_run else "updated")
        log.info("%d scraper drafts %s.", updated, "would be updated" if dry_run else "updated")
        if not dry_run:
            drafts = list(wp.own_drafts())
            image_ids = {post["featured_media"] for post in drafts if post["featured_media"]}
            inline = sum(remove_legacy_image(post["content"]["raw"], legacy_url)
                         != post["content"]["raw"] for post in drafts)
            log.info("Verified %d scraper drafts, %d unique featured images, %d old inline images.",
                     len(drafts), len(image_ids), inline)
            if len(image_ids) != len(drafts) or inline:
                sys.exit("ERROR: Some scraper drafts still need featured image cleanup.")
        return

    covered_today = daily_coverage(state, editorial_date, cfg["categories"], wp, wp_cats)
    ctx = {"cfg": cfg, "settings": settings, "state": state, "persist": not dry_run,
           "dry_run": dry_run, "wp": wp, "wp_cats": wp_cats, "model": model,
           "ai": ai, "drafted_categories": covered_today, "editorial_date": editorial_date,
           "daily_target": daily_target, "run_limit": max_new,
           "max_age": dt.timedelta(days=float(settings.get("max_age_days", 3))),
           "delay": float(settings.get("request_delay_seconds", 2)),
           "sources": {s["name"]: s for s in cfg["sources"]}}

    log.info("\nLooking for articles...")
    queue, ctx["source_checks"] = discover_articles(cfg)
    queue = balanced_queue(queue, cfg, state, editorial_date, covered_today)

    covered_sources = {url_key(url) for url in settings.get("already_covered_sources", [])}
    results, fatal = [], None
    for cand in queue:
        if len(results) >= max_new or len(ctx["drafted_categories"]) >= daily_target:
            log.info("\nReached the run limit or daily category target.")
            break
        key = url_key(cand["url"])
        if key in covered_sources:
            log.info("  skipped: this source is already covered by an editorial draft (%s)", cand["url"])
            continue
        record = state["items"].get(key, {})
        if record.get("status") in FINAL_STATUSES:
            continue
        if record.get("status") == "deferred":
            # Set aside earlier because its category was already covered: no fetch, no AI call
            # while that is still true, and drop it once it is too old.
            published = parse_date(record.get("published") or "")
            if published and now_utc() - published > ctx["max_age"]:
                record.pop("draft", None)
                mark(state, key, cand, "too_old", ctx["persist"])
                continue
            if record.get("primary_category") in ctx["drafted_categories"]:
                continue
        if cand["published"] and now_utc() - cand["published"] > ctx["max_age"]:
            mark(state, key, cand, "too_old", ctx["persist"])
            continue
        try:
            entry = process_article(cand, key, ctx)
        except WPError as exc:
            fatal = f"WordPress problem: {exc}"
            break
        except openai.APIStatusError as exc:
            # Key, credit, model-name and rate-limit problems affect every article:
            # stop now and try again next run, without counting it against the article.
            if exc.status_code in (400, 401, 403, 404, 429):
                fatal = (f"OpenAI refused the request ({exc.status_code}): {short_err(exc)}. "
                         "Check the API key, your credit balance/limits and the model name.")
                break
            record_failure(state, key, cand, exc, ctx["persist"])
            entry = None
        except Exception as exc:  # noqa: BLE001 - one bad article must not stop the others
            record_failure(state, key, cand, exc, ctx["persist"])
            entry = None
        if entry:
            results.append(entry)
            ctx["drafted_categories"].add(entry["primary_category"])

    if fatal:
        log.error("\nSTOPPED: %s", fatal)
    log.info("\nDone: %d %s.", len(results), "previewed" if dry_run else "drafts created")
    write_preview(results, dry_run)
    write_step_summary(results, dry_run, fatal, ctx)
    if fatal:
        sys.exit(1)
    if not dry_run:
        state["last_completed_live_date"] = editorial_date.isoformat()
        save_state(state)


if __name__ == "__main__":
    main()
