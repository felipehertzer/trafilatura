"""
Module bundling all functions needed to scrape metadata from webpages.
"""

import json
import logging
import re
from collections.abc import Callable, Sequence
from copy import deepcopy
from datetime import date, datetime, time
from html import unescape
from typing import Any
from urllib.parse import urljoin, urlsplit

from courlan import (
    extract_domain,
    get_base_url,
    is_valid_url,
    normalize_url,
    validate_url,
)
from htmldate import find_date
from lxml.etree import XPath
from lxml.html import HtmlElement, tostring

from .baseline import block_text
from .json_metadata import (
    AUTHOR_LEGAL_FORMS,
    NAME_PARTICLES,
    extract_json,
    extract_json_breadcrumbs,
    extract_json_parse_error,
    normalize_authors,
    normalize_json,
    normalize_json_values,
)
from .settings import Document, set_date_params
from .utils import HTML_STRIP_TAGS, language_code, load_html, trim
from .xml import delete_element
from .xpaths import (
    AUTHOR_DISCARD_XPATHS,
    AUTHOR_XPATHS,
    CATEGORIES_XPATHS,
    TAGS_XPATHS,
    TITLE_XPATHS,
)

__all__ = ["Document"]

LOGGER = logging.getLogger(__name__)
logging.getLogger("htmldate").setLevel(logging.WARNING)

META_URL = re.compile(r"https?://(?:www\.|w[0-9]+\.)?([^/]+)")

JSON_MINIFY = re.compile(r'("(?:\\.|[^"\\])*")|\s')
# \s* only after an anchor or a comment marker, else long whitespace runs take quadratic time
JSON_WRAPPER = re.compile(
    r"^\s*(?:(?://|/\*)\s*)?(?:<!\[CDATA\[|<!--)(?:\s*\*/)?|(?:(?://|/\*)\s*)?(?:\]\]>|--!?>)(?:\s*\*/)?\s*$"
)

TITLE_SEPARATORS = "–•·—|⁄*⋆~‹«<›»>:-"
TITLE_SPLIT = re.compile(rf"(?:\s+[{TITLE_SEPARATORS}])+\s+")
NON_WORD = re.compile(r"\W+")
GENERIC_HOST_LABELS = {"blog", "blogs", "home", "info", "news", "online", "shop", "store", "web"}
# names of breadcrumb entries leading to the home page
HOME_ENTRIES = {
    "accueil",
    "ana sayfa",
    "anasayfa",
    "home",
    "home page",
    "homepage",
    "inicio",
    "pagina iniziale",
    "portada",
    "startseite",
    "strona główna",
    "главная",
    "главная страница",
}
# host name: dot-separated labels ending in a top-level domain of letters (or a punycode one)
HOSTNAME_REGEX = re.compile(r"(?:[\w-]+\.)+(?:[^\W\d_]{2,}|xn--[a-z\d-]+)")

CLEAN_META_TAGS = re.compile(r'["\']')

LICENSE_REGEX = re.compile(r"/(by-nc-nd|by-nc-sa|by-nc|by-nd|by-sa|by|zero)/([1-9]\.[0-9])")
TEXT_LICENSE_REGEX = re.compile(
    r"(cc|creative commons) (by-nc-nd|by-nc-sa|by-nc|by-nd|by-sa|by|zero) ?([1-9]\.[0-9])?",
    re.IGNORECASE,
)

METANAME_AUTHOR = {
    "article:author",
    "atc-metaauthor",
    "author",
    "authors",
    "byl",
    "citation_author",
    "creator",
    "dc.creator",
    "dc.creator.aut",
    "dc:creator",
    "dcterms.creator",
    "dcterms.creator.aut",
    "dcsext.author",
    "parsely-author",
    "rbauthors",
    "sailthru.author",
    "shareaholic:article_author_name",
}  # questionable: twitter:creator
METANAME_DESCRIPTION = {
    "dc.description",
    "dc:description",
    "dcterms.abstract",
    "dcterms.description",
    "description",
    "sailthru.description",
    "twitter:description",
}
METANAME_PUBLISHER = {
    "article:publisher",
    "citation_journal_title",
    "copyright",
    "dc.publisher",
    "dc:publisher",
    "dcterms.publisher",
    "publisher",
    "sailthru.publisher",
    "rbpubname",
}  # questionable: citation_publisher
METANAME_TAG = {
    "citation_keywords",
    "dcterms.subject",
    "keywords",
    "parsely-tags",
    "shareaholic:keywords",
    "tags",
}
METANAME_TITLE = {
    "citation_title",
    "dc.title",
    "dcterms.title",
    "fb_title",
    "headline",
    "parsely-title",
    "sailthru.title",
    "shareaholic:title",
    "rbtitle",
    "title",
    "twitter:title",
}
METANAME_IMAGE = {
    "image",
    "og:image",
    "og:image:url",
    "og:image:secure_url",
    "twitter:image",
    "twitter:image:src",
}
PROPERTY_AUTHOR = {"author", "article:author"}

# also interesting: article:section

EXTRA_META = {"charset", "http-equiv", "property"}

OG_PROPERTIES = {
    "og:title": "title",
    "og:description": "description",
    "og:site_name": "sitename",
    "og:image": "image",
    "og:image:url": "image",
    "og:image:secure_url": "image",
}

OG_AUTHOR = {"og:author", "og:article:author"}

URL_SELECTORS = ['.//head//link[@rel="canonical"]', ".//head//base", './/head//link[@rel="alternate"][@hreflang="x-default"]']


def normalize_tags(tags: str) -> str:
    """Remove special characters of tags"""
    trimmed = trim(unescape(tags))
    if not trimmed:
        return ""
    return CLEAN_META_TAGS.sub(r"", trimmed)


def invert_citation_name(name: str) -> str:
    "citation_author holds one name per tag, often as 'Last, First': turn it into 'First Last'."
    last, sep, first = (part.strip() for part in name.partition(","))
    # leave lists of full names ("Jane Doe, John Roe") to the regular splitting
    if sep and last and first and "," not in first and (" " not in last or " " not in first):
        return f"{first} {last}"
    return name


def check_authors(authors: str, author_blacklist: set[str]) -> str | None:
    "Check if the authors string correspond to expected values."
    author_blacklist = {a.lower() for a in author_blacklist}
    new_authors = [author.strip() for author in authors.split(";") if author.strip().lower() not in author_blacklist]
    if new_authors:
        return "; ".join(new_authors).strip("; ")
    return None


def extract_meta_json(
    tree: HtmlElement,
    metadata: Document,
    backup_sitename: str | None = None,
    *,
    include_organization_authors: bool = True,
) -> Document:
    """Parse and extract metadata from JSON-LD data"""
    # the headlines the page itself shows: is_branded_headline() tells a branded title from a full one by them
    page_headlines = {" ".join(h1.text_content().split()).casefold() for h1 in tree.iter("h1")}
    for elem in tree.xpath('.//script[@type="application/ld+json" or @type="application/settings+json"]'):
        if not elem.text:
            continue
        # strip CDATA or comment wrappers, then whitespace outside strings
        element_text = JSON_MINIFY.sub(r"\1", JSON_WRAPPER.sub("", elem.text))
        try:
            # strict=False: trim() handles \n\r\t, but strict JSON rejects the full 0x00-0x1F
            # range; rarer control chars (from encoding issues) would otherwise raise here
            # parse before normalizing: decoding the escapes in the raw text would turn an escaped
            # quote into a string delimiter and escaped angle brackets into tags spanning fields
            schema = normalize_json_values(json.loads(element_text, strict=False))
        except json.JSONDecodeError:
            element_text = normalize_json(element_text)
            try:
                schema = json.loads(element_text, strict=False)
            except json.JSONDecodeError:
                metadata = extract_json_parse_error(element_text, metadata)
                continue
        metadata = extract_json(
            schema,
            metadata,
            backup_sitename,
            include_organization_authors=include_organization_authors,
            page_headlines=page_headlines,
        )
    return metadata


def extract_opengraph(tree: HtmlElement) -> dict[str, str | None]:
    """Search meta tags following the OpenGraph guidelines (https://ogp.me/)"""
    result = dict.fromkeys(("title", "author", "url", "description", "sitename", "image", "pagetype"))

    # detect OpenGraph schema
    for elem in tree.xpath('.//head/meta[starts-with(@property, "og:")]'):
        property_name, content = elem.get("property"), elem.get("content")
        # safeguard
        if content and not content.isspace():
            if property_name == "og:type":
                result["pagetype"] = content.lower()
            elif property_name == "og:description":
                result["description"] = HTML_STRIP_TAGS.sub("", content)
            elif property_name in OG_PROPERTIES:
                result[OG_PROPERTIES[property_name]] = content
            elif property_name == "og:url" and not result["url"] and is_valid_url(content):
                result["url"] = content
            elif property_name in OG_AUTHOR:
                result["author"] = normalize_authors(None, content)
        # og:locale
        # elif elem.get('property') == 'og:locale':
        #    pagelocale = elem.get('content')
    return result


def split_title(title: str) -> tuple[str, str] | None:
    "Split a title before its last separator run, e.g. 'Article | Site'."
    matches = list(TITLE_SPLIT.finditer(title))
    if not matches or matches[-1].end() == len(title):
        return None
    return title[: matches[-1].start()], title[matches[-1].end() :]


def names_site(name: str, segment: str, max_extra: int) -> bool:
    "Tell if a squashed title segment names the site."
    name = NON_WORD.sub("", name.lower())
    if not name or not segment:
        return False
    return segment == name or (
        len(name) > 3
        and ((len(segment) > 3 and segment in name) or (name in segment and len(segment) - len(name) <= max_extra))
    )


# after the page's headline: a separator (a colon only with a space before it, else it opens a
# subtitle) followed by more or ending the title
TITLE_AFTER_HEADLINE = re.compile(r"\s*(?:[|–—•·~»›«‹-]|\s:)(?:\s+|$)")
# a kicker or rubric before the headline ends with a separator or a colon ("Chronik: Headline")
TITLE_BEFORE_HEADLINE = re.compile(r"(?:\s[|–—•·~:»›/-]|:)\s*$")
# typographic and plain quotes and dashes, and soft hyphens, read alike
TITLE_TYPOGRAPHY = str.maketrans(
    {"„": '"', "“": '"', "”": '"', "«": '"', "»": '"', "‘": "'", "’": "'", "‚": "'", "–": "-", "—": "-", "\u00ad": None}
)


# itemprop="headline" content, found on the attribute axis: an element predicate tests every node
HEADLINE_CONTENT = XPath('//@itemprop[.="headline"]/../@content')


def title_from_headline(title: str, tree: HtmlElement, sitename: str | None = None) -> str:
    """The page's own headline, when the title holds it whole with more around it.

    The h1 or itemprop="headline" of the page is the headline. A title that starts with it and
    goes on after a separator ("Headline | Section | Site", "Headline : 31.10.2023"), that ends
    with it after a shorter kicker ("Chronik: Headline"), or that differs from it only in quotes
    and dashes, is the headline. Headlines under ten characters and a heading that is the site
    name (a logo) are not used, the longest headline is tried first, and a title that is one of
    the headlines stays. Words that follow the headline without a separator may be the rest of a
    longer headline: they are not cut.
    """
    normalized = " ".join(unescape(title).split())
    site = NON_WORD.sub("", (sitename or "").lower())
    candidates = [block_text(h1) for h1 in tree.iter("h1")]
    candidates += HEADLINE_CONTENT(tree)
    headlines = sorted(
        {h for h in (" ".join((c or "").split()) for c in candidates) if len(h) >= 10 and NON_WORD.sub("", h.lower()) != site},
        key=len,
        reverse=True,
    )
    if not headlines or normalized in headlines:
        return title
    folded = normalized.translate(TITLE_TYPOGRAPHY)
    for headline in headlines:
        rest = normalized.removesuffix(headline)
        if (
            (normalized.startswith(headline) and TITLE_AFTER_HEADLINE.match(normalized, len(headline)))
            or (rest != normalized and TITLE_BEFORE_HEADLINE.search(rest) and len(rest.strip()) < len(headline))
            or headline.translate(TITLE_TYPOGRAPHY) == folded
        ):
            return headline
    return title


def strip_site_suffix(title: str, sitename: str | None, hostname: str | None) -> str:
    "Remove the last title segment if it names the site, e.g. 'Article | Site'."
    parts = split_title(title)
    if not parts:
        return title
    last = NON_WORD.sub("", parts[1].lower())
    host = (hostname or "").lower().removeprefix("www.")
    # first host label (unless generic) and registered domain, e.g. 'edition' and 'cnn' for edition.cnn.com
    first = host.split(".")[0]
    labels = ("" if first in GENERIC_HOST_LABELS else first, (extract_domain("http://" + host) or "").split(".")[0])
    # the site name allows a short extra word ('Site Blog'), host labels match at any length
    if names_site(sitename or "", last, 4) or any(names_site(label, last, len(last)) for label in labels):
        return parts[0]
    return title


# a separator between title segments; a headline may hold one itself ("X - and Y - Site")
TITLE_SEGMENT_SEPARATOR = re.compile(r"\s[|–—•·-]\s+")
# a publisher's legal name: "The North Central Review Pty Ltd" brands its pages without the form
SITENAME_LEGAL_FORM = re.compile(rf"(?:[\s,]+(?:{'|'.join(sorted(AUTHOR_LEGAL_FORMS))})\.?)+$", flags=re.IGNORECASE)


def _site_key(value: str) -> str:
    value = re.sub(r"^the\s+", "", value.strip(), flags=re.IGNORECASE)
    return re.sub(r"[^0-9a-z]+", "", value.casefold())


def strip_site_section(title: str, sitename: str | None, hostname: str | None) -> str:
    """Remove a last title segment that starts with the site's name and goes on.

    strip_site_suffix() takes a segment that names the site, with a short word at most ("Site
    Blog"). A section or a slogan after the name is branding too: "Senate passes the budget bill |
    CNN Politics" for the site "CNN", "Game Changer | GRAZIA Fashion Editorial", and "Inner Range
    adds cameras | SEN.news - No. 1", where the slogan holds a separator of its own. The title is
    cut at the first separator whose remainder starts with the site or host name; earlier ones
    belong to the headline, which keeps ten characters at least.
    """
    owners = [_site_key(SITENAME_LEGAL_FORM.sub("", sitename or ""))]
    if hostname:
        owners.append(_site_key(hostname.removeprefix("www.").split(".", 1)[0]))
        owners.append(_site_key(hostname.removeprefix("www.")))
    owners = [owner for owner in owners if len(owner) >= 3]
    stripped = title.strip()
    for separator in TITLE_SEGMENT_SEPARATOR.finditer(stripped):
        head, rest = stripped[: separator.start()], stripped[separator.end() :]
        if len(head) < 10 or not 3 <= len(rest) <= 40 or any(char in rest for char in "|–—•·"):
            continue
        if any(_site_key(rest).startswith(owner) for owner in owners):
            return head.strip()
    return title


META_FIELDS = {
    "property": {
        "article:tag": "tags",
        "article:publisher": "sitename",
        **dict.fromkeys(PROPERTY_AUTHOR, "author"),
        **{name: "image" for name in METANAME_IMAGE if not name.startswith("og:")},
    },
    "name": {
        **dict.fromkeys(METANAME_TAG, "tags"),
        "twitter:url": "url",
        "twitter:site": "backup",
        "application-name": "backup",
        **dict.fromkeys(METANAME_IMAGE, "image"),
        **dict.fromkeys(METANAME_PUBLISHER, "sitename"),
        **dict.fromkeys(METANAME_DESCRIPTION, "description"),
        **dict.fromkeys(METANAME_TITLE, "title"),
        **dict.fromkeys(METANAME_AUTHOR, "author"),
    },
    "itemprop": {"author": "author", "description": "description", "headline": "title"},
}
BACKUP_ORDER = ("application-name", "twitter:site")


def extract_language(tree: HtmlElement) -> str | None:
    "Language declared in the markup: <html lang>, then the content-language meta tag, then og:locale."
    candidates = [elem.get("lang") for elem in tree.iter("html")]
    metas = list(tree.iter("meta"))
    candidates += [m.get("content") for m in metas if (m.get("http-equiv") or "").lower() == "content-language"]
    candidates += [m.get("content") for m in metas if (m.get("property") or "").lower() == "og:locale"]
    return next((code for code in map(language_code, candidates) if code), None)


def examine_meta(tree: HtmlElement) -> tuple[Document, str | None]:
    """Search meta tags for relevant information, return a backup sitename separately"""
    # bootstrap from potential OpenGraph tags
    metadata = Document().from_dict(extract_opengraph(tree))
    tags: list[str] = []
    article_tags: list[int] = []  # positions in tags
    backups: dict[str, str] = {}

    for elem in tree.iterfind(".//head/meta[@content]"):
        content = HTML_STRIP_TAGS.sub("", elem.get("content", "")).strip()
        attr = next((a for a in META_FIELDS if a in elem.attrib), None)
        if not content or attr is None:
            if content and all(key not in elem.attrib for key in EXTRA_META):
                LOGGER.debug("unknown attribute: %s", tostring(elem, encoding="unicode").strip())
            continue
        key = elem.get(attr, "").lower()
        field = META_FIELDS[attr].get(key)
        if field is None and attr == "name" and "twitter:app:name" in key:
            field = "backup"
        if field == "author":
            if key == "citation_author":
                content = invert_citation_name(content)
            metadata.author = normalize_authors(metadata.author, content)
        elif field == "tags":
            # keyword lists hold several tags, article:tag usually one
            content = normalize_tags(content)
            if attr == "name":
                tags.extend(content.split(","))
            else:
                article_tags.append(len(tags))
                tags.append(content)
        elif field == "backup":
            backups.setdefault(key, content)
        elif field and not getattr(metadata, field) and (field != "url" or is_valid_url(content)):
            setattr(metadata, field, content)

    # a single article:tag may hold the whole list, two parts can be a name ("Smith, John")
    if len(article_tags) == 1 and tags[(pos := article_tags[0])].count(",") > 1:
        tags[pos : pos + 1] = tags[pos].split(",")
    metadata.tags = [tag for tag in tags if tag.strip()]
    # twitter:app:name variants come last, in document order
    return metadata, next((backups[k] for k in (*BACKUP_ORDER, *backups) if k in backups), None)


def extract_metainfo(
    tree: HtmlElement, expressions: Sequence[Callable[[HtmlElement], Any]], len_limit: int = 200
) -> str | None:
    """Extract meta information"""
    # try all XPath expressions
    for expression in expressions:
        # examine all results
        results = expression(tree)
        for elem in results:
            content = trim(" ".join(elem.itertext()))
            if content and 2 < len(content) < len_limit:
                return content
        if len(results) > 1:
            LOGGER.debug("more than one invalid result: %s %s", expression, len(results))
    return None


def examine_title_element(
    tree: HtmlElement,
) -> tuple[str, str | None, str | None]:
    """Extract text segments out of main <title> element."""
    title = ""
    title_element = tree.find(".//head//title")
    if title_element is not None:
        title = trim(title_element.text_content())
        if parts := split_title(title):
            return title, *parts
    LOGGER.debug("no main title found")
    return title, None, None


QUOTE_CHARS = frozenset('"“”')


def restore_quote_truncated_title(tree: HtmlElement, title: str) -> str:
    """Use <title> when a meta title stops where the headline opens a quotation.

    ``content="He was "pulled from rubble""`` ends the attribute at the inner
    quote; the <title> element still holds the complete headline.
    """
    head = " ".join(title.split())
    for element in tree.xpath(".//head/title"):
        full = " ".join(element.text_content().split())
        if len(head) >= 10 and full.startswith(head) and full[len(head) :].lstrip()[:1] in QUOTE_CHARS:
            return full
    return title


def extract_title(tree: HtmlElement) -> str | None:
    """Extract the document title"""
    # only one h1-element: take it
    h1_results = tree.findall(".//h1")
    if len(h1_results) == 1 and (title := block_text(h1_results[0])):
        return title
    # extract using x-paths
    title = extract_metainfo(tree, TITLE_XPATHS) or ""
    if title:
        return title
    # extract using title tag
    title, first, second = examine_title_element(tree)
    for t in (first, second, title):
        if t and "." not in t:
            return t
    # take first non-empty h1-title
    for h1_result in h1_results:
        if title := block_text(h1_result):
            return title
    # take first h2-title
    if h2_results := tree.xpath(".//h2"):
        title = block_text(h2_results[0])
    else:
        LOGGER.debug("no h2 title found")
    return title or None


def byline_discards(tree: HtmlElement) -> set[HtmlElement]:
    "The elements a byline is not read from. Evaluated once per page: the byline and the story credit share them."
    return {elem for expression in AUTHOR_DISCARD_XPATHS for elem in expression(tree)}


def extract_author(tree: HtmlElement, discarded: set[HtmlElement] | None = None) -> str | None:
    """Extract the document author(s)"""
    if discarded is None:
        discarded = byline_discards(tree)
    # a copy holds its elements in the order of the original: the discarded ones leave the copy
    subtree = deepcopy(tree)
    for elem in [copy for original, copy in zip(tree.iter(), subtree.iter(), strict=True) if original in discarded]:
        delete_element(elem)  # the tail text is preserved
    author = extract_metainfo(subtree, AUTHOR_XPATHS, len_limit=120)
    if author:
        author = normalize_authors(None, author)
    # copyright?
    return author


# The credit a story opens with, between its headline and its first sentence: a "By" line ("By: Adriana Wales"
# in the text of 929voice.fm, "By Rachel Williams" in North Eastern Advertiser's), or a full name over the dateline
# in the same block ("Anabelle Colaco<br>09 Nov 2026, 04:06 GMT+10" under Sydney Sun's headline).
STORY_BY_LINE = re.compile(
    r"^(?:by|written by|words by|story by|words and pictures by|reported by|report by)\s*:?\s+(?=\S)", re.IGNORECASE
)
STORY_DATELINE = re.compile(r"\b(?:19|20)\d{2}\b|\b\d{1,2}:\d{2}\b")
# a dateline opens with the date: a number, or a month or weekday before the day ("Sep 12, 2025"); a label before
# a date ("Datum 28.01.2022" under "Ort Saarbrücken") makes the line above a label too
STORY_DATELINE_START = re.compile(r"^(?:\d|[^\W\d_]+\.?,?\s+\d{1,2}(?:st|nd|rd|th)?\b(?![.:/]\d))")
STORY_SENTENCE_END = re.compile(r"[.!?…][\"'’”)]?$")
STORY_SENTENCE_WORDS = 15
STORY_CREDIT_LINES = 12
# a name's word: a capital and letters, with apostrophes, hyphens or an initial's dot ("O'Neil", "J.")
NAME_WORD = re.compile(r"^[^\W\d_][^\W\d_'’.\-]*(?:['’.\-][^\W\d_]*)*\.?$")
NAMES_JOIN = re.compile(r"\s+(?:and|&)\s+|,\s+")
INLINE_TAGS = frozenset(
    {"a", "abbr", "b", "bdi", "bdo", "cite", "data", "del", "em", "font", "i", "img", "ins", "label", "mark", "q", "s",
     "small", "span", "strong", "sub", "sup", "time", "u", "wbr"}
)  # fmt: skip
STORY_SKIP_TAGS = frozenset(
    {"button", "figcaption", "figure", "form", "head", "iframe", "input", "link", "meta", "nav", "noscript", "option",
     "script", "select", "style", "svg", "template", "textarea", "title"}
)  # fmt: skip
HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


def _normalize_space(text: str) -> str:
    return " ".join(text.replace(" ", " ").split())


def _is_story_sentence(line: str) -> bool:
    "Prose: a line that ends a sentence or runs long."
    return bool(STORY_SENTENCE_END.search(line)) or len(line.split()) >= STORY_SENTENCE_WORDS


def _is_dateline(line: str) -> bool:
    return (
        STORY_DATELINE_START.match(line) is not None
        and STORY_DATELINE.search(line) is not None
        and len(line.split()) <= 8
        and not _is_story_sentence(line)
    )


def _is_full_name(text: str) -> bool:
    "Two to five capitalised words (particles aside): a full name, not a label, a brand or a phrase."
    words = text.split()
    return 2 <= len(words) <= 5 and all(
        word.casefold() in NAME_PARTICLES or (NAME_WORD.match(word) is not None and word[0].isupper()) for word in words
    )


def _line_parts(elem: HtmlElement, discarded: set[HtmlElement], lines: list[tuple[list[str], list[str]]]) -> None:
    "Add the inline text of elem to the current line; a line break or a child block starts a new one."
    for child in elem:
        if not isinstance(child.tag, str) or child in discarded:
            lines[-1][0].append(child.tail or "")
        elif child.tag == "br":
            lines.append(([child.tail or ""], []))
        elif child.tag in INLINE_TAGS:
            # a profile link names the author; an in-page link ("#respond": "No Comments") does not
            if child.tag == "a":
                lines[-1][1].append(_normalize_space(child.text_content()) if "#" not in child.get("href", "#") else "")
            lines[-1][0].append(" " + (child.text or ""))
            _line_parts(child, discarded, lines)
            lines[-1][0].append(" " + (child.tail or ""))
        else:
            lines.append(([child.tail or ""], []))


def _story_lines(
    tree: HtmlElement, headline: HtmlElement, discarded: set[HtmlElement]
) -> list[tuple[str, int, str, list[str], bool]]:
    "The text lines after the headline, block by block: tag, block number, text, linked names, any links at all."
    result: list[tuple[str, int, str, list[str], bool]] = []
    started, block = False, 0
    for elem in tree.iter():
        if elem is headline:
            started = True
            continue
        if not started or not isinstance(elem.tag, str) or elem.tag in INLINE_TAGS or elem.tag in STORY_SKIP_TAGS:
            continue
        if elem in discarded or any(
            parent is headline or parent in discarded or parent.tag in STORY_SKIP_TAGS for parent in elem.iterancestors()
        ):
            continue
        lines: list[tuple[list[str], list[str]]] = [([elem.text or ""], [])]
        _line_parts(elem, discarded, lines)
        block += 1
        for parts, links in lines:
            text = _normalize_space("".join(parts))
            if text:
                result.append((elem.tag, block, text, [link for link in links if link], bool(links)))
        if len(result) >= STORY_CREDIT_LINES:
            break
    return result[:STORY_CREDIT_LINES]


def extract_story_credit(tree: HtmlElement, title: str | None, discarded: set[HtmlElement] | None = None) -> str | None:
    """The names a story's own credit gives, between its headline (the h1 or h2 that is its title) and its first
    sentence, read as extract_author reads the page (AUTHOR_DISCARD_XPATHS left out)."""
    # a JSON-LD headline can be a list until clean_and_trim()
    if not title or not isinstance(title, str):
        return None
    wanted = _normalize_space(title).casefold()
    # no heading is the title: nothing to read, and no need to look for what to leave out
    if not any(_normalize_space(elem.text_content()).casefold() == wanted for elem in tree.iter("h1", "h2")):
        return None
    if discarded is None:
        discarded = byline_discards(tree)
    headline = next(
        (
            elem
            for elem in tree.iter("h1", "h2")
            if _normalize_space(elem.text_content()).casefold() == wanted and elem not in discarded
        ),
        None,
    )
    if headline is None:
        return None
    lines = _story_lines(tree, headline, discarded)
    for index, (tag, block, line, links, linked) in enumerate(lines):
        if _is_story_sentence(line):
            return None
        if tag in HEADING_TAGS or line.casefold() == wanted:
            continue
        if match := STORY_BY_LINE.match(line):
            # a linked by-line names the people it links to, not what sits beside them ("Elanii Community
            # Contributor"); one linking only within the page names no one
            names = links if linked else [part for part in NAMES_JOIN.split(line[match.end() :]) if part]
            if names and all(_is_full_name(name) for name in names):
                return "; ".join(links) if linked else line[match.end() :]
            continue
        if index + 1 < len(lines):
            _, next_block, next_line, _, _ = lines[index + 1]
            if next_block == block and _is_full_name(line) and _is_dateline(next_line):
                return line
    return None


def _holds_names(credit: str, names: str) -> bool:
    "Whether a credit holds every word of the names."
    held = {word.casefold() for word in re.findall(r"[^\W\d_]+", credit)}
    return all(word.casefold() in held for word in re.findall(r"[^\W\d_]+", names))


def extract_url(tree: HtmlElement, default_url: str | None = None) -> str | None:
    """Extract the URL from the canonical link"""
    for selector in URL_SELECTORS:
        element = tree.find(selector)
        url = element.attrib.get("href") if element is not None else None
        if url:
            break

    # protocol-relative URL: only the scheme is missing
    if url and url.startswith("//"):
        url = f"https:{url}"
    # fix relative URLs
    elif url and url.startswith("/"):
        for element in tree.iterfind(".//head//meta[@content]"):
            attrtype = element.get("name") or element.get("property") or ""
            if attrtype.startswith(("og:", "twitter:")):
                base_url = get_base_url(element.attrib["content"])
                if base_url:
                    # prepend URL
                    url = base_url + url
                    break

    # do not return invalid URLs
    if url:
        validation_result, parsed_url = validate_url(url)
        url = normalize_url(parsed_url) if validation_result and parsed_url else None

    return url or default_url


def extract_catstags(metatype: str, tree: HtmlElement) -> list[str]:
    """Find category and tag information"""
    results: list[str] = []
    regexpr = "/" + metatype.rstrip("y") + "(?:y|ies|s)?/"
    xpath_expression = CATEGORIES_XPATHS if metatype == "category" else TAGS_XPATHS
    # search using custom expressions
    for catexpr in xpath_expression:
        results.extend(block_text(elem) for elem in catexpr(tree) if re.search(regexpr, elem.attrib["href"]))
        if results:
            break
    # category fallback
    if metatype == "category" and not results:
        results.extend(
            element.attrib["content"]
            for element in tree.xpath('.//head//meta[@property="article:section" or contains(@name, "subject")][@content]')
        )
        # optional: search through links
        # if not results:
        #    for elem in tree.xpath('.//a[@href]'):
        #        search for 'category'
    # rel links, WordPress marks category links "category tag": no tags
    if not results:
        for elem in tree.iterfind(".//a[@rel][@href]"):
            rel = elem.get("rel", "").lower().split()
            if metatype in rel and (metatype == "category" or "category" not in rel) and (text := block_text(elem)):
                results.append(text)
    return results


def extract_breadcrumbs(tree: HtmlElement, metadata: Document) -> list[str]:
    "Categories from the first JSON-LD BreadcrumbList, without the home page, the site and the page itself."
    crumbs = None
    for elem in tree.iterfind('.//script[@type="application/ld+json"]'):
        if elem.text and "BreadcrumbList" in elem.text:
            try:
                schema = json.loads(JSON_WRAPPER.sub("", elem.text), strict=False)
            except json.JSONDecodeError:
                continue
            crumbs = extract_json_breadcrumbs(normalize_json_values(schema))
            if crumbs is not None:
                break
    if not crumbs:
        return []
    title = (metadata.title or "").casefold()
    skipped = HOME_ENTRIES | {title} | {name.casefold() for name in (metadata.sitename, metadata.hostname) if name}
    page = (metadata.url or "").rstrip("/")
    results = []
    for i, (name, link) in enumerate(crumbs, 1):
        try:
            url = urljoin(metadata.url or "", link) if link else None
            own = url is not None and (urlsplit(url).path in ("", "/") or url.rstrip("/") == page)
        except ValueError:  # malformed link
            continue
        # links to the root path or to the page, the last entry without a link or in the title is the page itself
        if own or name.casefold() in skipped or (i == len(crumbs) and (url is None or name.casefold() in title)):
            continue
        results.append(name)
    return results


def parse_license_element(element: HtmlElement, strict: bool = False) -> str | None:
    """Probe a link for identifiable free license cues.
    Parse the href attribute first and then the link text."""
    # look for Creative Commons elements
    match = LICENSE_REGEX.search(element.get("href", ""))
    if match:
        return f"CC {match[1].upper()} {match[2]}"
    text = block_text(element)
    if text:
        # check if it could be a CC license
        if strict:
            match = TEXT_LICENSE_REGEX.search(text)
            return match[0] if match else None
        return text
    return None


def extract_license(tree: HtmlElement) -> str | None:
    """Search the HTML code for license information and parse it."""
    # look for links labeled as license
    for element in tree.findall(".//a[@rel][@href]"):
        if "license" not in element.get("rel", "").lower().split():
            continue
        result = parse_license_element(element, strict=False)
        if result is not None:
            return result
    # probe footer elements for CC links
    for element in tree.xpath('.//footer//a[@href]|.//div[contains(@class, "footer") or contains(@id, "footer")]//a[@href]'):
        result = parse_license_element(element, strict=True)
        if result is not None:
            return result
    return None


def end_of_day(max_date: Any) -> Any:
    "Turn a date-only max_date into the end of that day, as htmldate does for its own default."
    if isinstance(max_date, str):
        try:
            return datetime.combine(date.fromisoformat(max_date), time.max)
        except ValueError:
            pass
    return max_date


def extract_metadata(
    filecontent: HtmlElement | str,
    default_url: str | None = None,
    date_config: dict[str, Any] | None = None,
    extensive: bool = True,
    author_blacklist: set[str] | None = None,
) -> Document:
    """Main process for metadata extraction.

    Args:
        filecontent: HTML code as string or parsed tree.
        default_url: Previously known URL of the downloaded document.
        date_config: Provide extraction parameters to htmldate as dict().
        extensive: Use extensive search for date extraction.
        author_blacklist: Provide a blacklist of Author Names as set() to filter out authors.

    Returns:
        A trafilatura.settings.Document containing the extracted metadata information.
        The Document class has .as_dict() method that will return a copy as a dict.
    """
    # init
    author_blacklist = author_blacklist or set()
    date_config = {**set_date_params(extensive), **(date_config or {})}

    # load contents
    tree = load_html(filecontent)
    if tree is None:
        return Document()

    # initialize dict and try to strip meta tags
    metadata, backup_sitename = examine_meta(tree)
    if not metadata.url:
        metadata.url = extract_url(tree, default_url)
    # declared language, JSON-LD comes next and py3langid has the last word in bare_extraction()
    metadata.language = extract_language(tree)

    # tag links come before JSON-LD keywords, the last resort
    if not metadata.tags:
        metadata.tags = extract_catstags("tag", tree)

    # to check: remove it and replace with author_blacklist in test case
    if metadata.author and " " not in metadata.author:
        metadata.author = None

    # fix: try json-ld metadata and override
    try:
        metadata = extract_meta_json(tree, metadata, backup_sitename, include_organization_authors=False)
    except Exception as err:  # bugs in json_metadata.py
        LOGGER.warning("error in JSON metadata extraction: %s", err)
    # Twitter and app names rank below meta tags and JSON-LD, above a WebPage name
    metadata.sitename = metadata.sitename or backup_sitename

    # title
    if not metadata.title:
        metadata.title = extract_title(tree)

    # check author in blacklist
    if metadata.author and author_blacklist:
        metadata.author = check_authors(metadata.author, author_blacklist)
    # author
    byline_author = None
    discarded = None
    if not metadata.author:
        discarded = byline_discards(tree)
        byline_author = extract_author(tree, discarded)
        # a blacklisted byline is none ("Production North-Eastern Advertiser" over "By Rachel Williams")
        if byline_author and author_blacklist:
            byline_author = check_authors(byline_author, author_blacklist)
        metadata.author = byline_author
    # The credit a story opens with names its writer. It fills a page without a byline, and it outranks a meta
    # or JSON-LD author naming someone else, the CMS account ("92.9 Voice FM Contributors" for "By: Adriana
    # Wales", "Christo" for "By Rebecca Dakin"); a byline the page marks as one stays.
    if not byline_author and (credit := extract_story_credit(tree, metadata.title, discarded)):
        # normalize_authors must keep the whole credit: what it cuts was no name ("Whats On Australia")
        names = normalize_authors(None, credit)
        credit = names if names and _holds_names(names, credit.replace(" and ", " ")) else None
        if credit and author_blacklist:
            credit = check_authors(credit, author_blacklist)
        # an author and a credit where one holds the other's names keep the author (co-authors the meta adds)
        if credit and not (
            metadata.author and (_holds_names(metadata.author, credit) or _holds_names(credit, metadata.author))
        ):
            metadata.author = credit
    # Preserve human byline precedence; an explicit organization author is a
    # fallback when neither standard metadata nor article markup names a person.
    if not metadata.author:
        try:
            metadata.author = extract_meta_json(tree, Document(url=metadata.url)).author
        except Exception as err:
            LOGGER.warning("error in organization author extraction: %s", err)
    # recheck author in blacklist
    if metadata.author and author_blacklist:
        metadata.author = check_authors(metadata.author, author_blacklist)

    # url
    if not metadata.url:
        metadata.url = extract_url(tree, default_url)

    # hostname
    if metadata.url:
        metadata.hostname = extract_domain(metadata.url, fast=True)

    # extract date with external module htmldate
    date_config["url"] = metadata.url
    metadata.date = find_date(tree, **{**date_config, "max_date": end_of_day(date_config.get("max_date"))})

    # sitename, URLs (e.g. Facebook pages) fall back to the hostname
    if metadata.sitename and metadata.sitename.lower().startswith(("http://", "https://", "www.")):
        metadata.sitename = None
    if not metadata.sitename:
        metadata.sitename = next((p for p in examine_title_element(tree)[1:] if p and HOSTNAME_REGEX.fullmatch(p)), None)
    if metadata.sitename:
        # scrap Twitter ID
        metadata.sitename = metadata.sitename.lstrip("@")
        # capitalize
        if "." not in metadata.sitename and metadata.sitename.islower():
            metadata.sitename = metadata.sitename.title()
    # use URL
    elif metadata.url:
        mymatch = META_URL.match(metadata.url)
        if mymatch:
            metadata.sitename = mymatch[1]

    # categories, JSON-LD breadcrumbs come last
    if not metadata.categories:
        metadata.categories = extract_catstags("category", tree) or extract_breadcrumbs(tree, metadata)

    # license
    metadata.license = extract_license(tree)

    # safety checks
    metadata.filedate = date_config.get("max_date")
    metadata.clean_and_trim()

    if metadata.title:
        # an unescaped quote in a meta attribute cuts the headline short
        metadata.title = restore_quote_truncated_title(tree, metadata.title)
        # the page's own headline is the whole title: no site name is left to strip from it
        headline = title_from_headline(metadata.title, tree, metadata.sitename)
        if headline != metadata.title:
            metadata.title = headline
        else:
            metadata.title = strip_site_suffix(metadata.title, metadata.sitename, metadata.hostname)
            metadata.title = strip_site_section(metadata.title, metadata.sitename, metadata.hostname)
    # a dot in the first segment means a host or junk, e.g. 'cdn.org/i.jpg'
    image = metadata.image
    if image and metadata.url and not image.startswith(("http://", "https://")):
        if "." not in image.split("/")[0].strip("."):
            metadata.image = urljoin(metadata.url, image)

    return metadata
