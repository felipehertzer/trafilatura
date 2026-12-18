# pylint:disable-msg=E0611,I1101
"""
Extraction configuration and processing functions.
"""

import json
import logging
import re
import warnings
from collections.abc import Iterator
from configparser import ConfigParser
from copy import copy
from html import unescape
from typing import Any, Literal

from lxml.etree import Element, SubElement, XPath, _Element, strip_tags
from lxml.html import HtmlElement

# own
from .baseline import baseline, html2txt, json_paragraphs
from .deduplication import LRUCache, content_fingerprint, duplicate_test
from .external import compare_extraction, justext_rescue
from .htmlprocessing import (
    build_html_output,
    convert_tags,
    link_text_share,
    page_link_texts,
    prune_unwanted_nodes,
    tree_cleaning,
)
from .json_metadata import JSON_ARTICLE_SCHEMA
from .main_extractor import DEFERRED_ATTR, _elem_text, extract_comments, extract_content
from .metadata import Document, extract_metadata
from .settings import DEFAULT_CONFIG, ESCALATION_MAX_LENGTH, Extractor, sanitize_source, use_config
from .utils import (
    LANGID_FLAG,
    HtmlInput,
    as_list,
    check_html_lang,
    copy_clean_tree,
    document_base_url,
    language_classifier,
    language_filter,
    load_html,
    normalize_unicode,
    trim,
)
from .xml import (
    META_ATTRIBUTES,
    build_json_output,
    control_xml_output,
    delete_element,
    format_references,
    keeps_empty,
    xmltocsv,
    xmltotxt,
)
from .xpaths import (
    APPENDED_ARTICLES_XPATH,
    RAW_TREE_PRUNE_NO_CONTAINER_XPATH,
    RAW_TREE_PRUNE_XPATH,
    REMOVE_COMMENTS_AND_LISTS_XPATH,
    REMOVE_COMMENTS_XPATH,
)

LOGGER = logging.getLogger(__name__)

# recall escalation (see trafilatura_sequence, stage 5): retry a short balanced extraction
# in recall mode. Calibrated as a set against the benchmark suite (own-bench/WMB/WCXB/AEB) —
# don't tune one value in isolation, and re-run the full suite after any change.
# ESCALATION_MAX_LENGTH (settings): only consider extractions below this size
ESCALATION_PAGE_SHARE = 0.2  # ... covering less than this share of the page text
ESCALATION_ACCEPT_RATIO = 1.5  # accept the retry if it is this much longer
# justext tends to over-include (whole pricing tables, unrelated sections) rather than stop at
# page boundaries the way the rule-based retry does, so it needs a stricter bar than the
# retry's own 1.5x: swept 1.5-10x, 2.0x is the best balance across the full suite. Re-checked
# on the built-in jusText without the retry-length gate: 1.5x fails the gate, 3.0x loses on WCXB/WMB.
ESCALATION_JUSTEXT_RATIO = 2.0

TXT_FORMATS = {"markdown", "txt"}

# Metadata is emitted as a YAML-style Markdown header; values such as a title
# containing ": " (or a leading indicator, or a reserved word) otherwise produce
# invalid YAML or get reinterpreted as a non-string. See GH #814.
_YAML_RESERVED = frozenset({"true", "false", "yes", "no", "on", "off", "y", "n", "null", "none", "~"})


def _yaml_scalar(value: str) -> str:
    "Render a metadata string as a plain or double-quoted YAML-safe scalar."
    if (
        value
        and value == value.strip()
        and value[0].isalpha()
        and ": " not in value
        and " #" not in value
        and not value.endswith(":")
        and value.lower() not in _YAML_RESERVED
        and all(ch >= " " and ch != "\x7f" for ch in value)
    ):
        return value
    # a JSON string is always a valid, exactly round-tripping YAML double-quoted scalar
    return json.dumps(value, ensure_ascii=False)


def determine_returnstring(document: Document, options: Extractor) -> str:
    """Convert XML tree to chosen format, clean the result and output it as a string"""
    # XML (TEI) steps
    if "xml" in options.format:
        # last cleaning
        for element in document.body.iter("*"):
            if len(element) == 0 and not element.text and not element.tail and not keeps_empty(element):
                delete_element(element, keep_tail=False)
        # build output tree
        returnstring = control_xml_output(document, options)
    # CSV
    elif options.format == "csv":
        returnstring = xmltocsv(document, options.formatting)
    # JSON
    elif options.format == "json":
        returnstring = build_json_output(document, options.with_metadata)
    # HTML
    elif options.format == "html":
        returnstring = build_html_output(document, options.with_metadata)
    # Markdown and TXT
    else:
        header = ""
        if options.with_metadata:
            # categories/tags are lists: a JSON array is a valid flow sequence, their repr is not
            # if a value holds a backslash or both kinds of quotes
            fields = "".join(
                f"{attr}: {_yaml_scalar(value) if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}\n"
                for attr in META_ATTRIBUTES
                if (value := getattr(document, attr))
            )
            header = f"---\n{fields}---\n"
        references: dict[str, int] | None = {} if options.links == "reference" else None
        returnstring = f"{header}{xmltotxt(document.body, options.formatting, references=references)}"
        if document.commentsbody is not None:
            returnstring = (
                f"{returnstring}\n{xmltotxt(document.commentsbody, options.formatting, references=references)}".strip()
            )
        if references:
            defs = format_references(references)
            returnstring = f"{returnstring}\n\n{defs}" if returnstring else defs
    # normalize Unicode format (defaults to NFC)
    return normalize_unicode(returnstring)


# matches "@type": "DiscussionForumPosting" or an @type array containing it, anchored to the
# key so it can't fire on the words appearing in ordinary prose (e.g. a description field)
_DISCUSSION_FORUM_POSTING_RE = re.compile(
    r'"@type"\s*:\s*"DiscussionForumPosting"|"@type"\s*:\s*\[[^\]]*"DiscussionForumPosting"'
)


def _forum_thread_page(tree: HtmlElement) -> bool:
    """Detect a thread-forum page where posts live in the same containers
    REMOVE_COMMENTS_XPATH would otherwise prune -- comments are content here, unlike on
    a blog or article. Seeded by schema.org DiscussionForumPosting alone. Q&A forums
    (StackExchange, schema.org QAPage) are deliberately not matched: their answers live
    outside comment containers. Misses forums that don't emit DiscussionForumPosting
    (e.g. old Reddit) -- an accepted gap. Meant as a reusable seed for a future page-type
    router, not a one-off check.
    """
    return any(
        script.text and _DISCUSSION_FORUM_POSTING_RE.search(script.text)
        for script in tree.iterfind('.//script[@type="application/ld+json"]')
    )


_PERMALINK_ATTRS = ("rel", "data-url", "data-permalink", "data-href", "data-link", "data-post-url")


def _url_key(value: str | None) -> str:
    if not value:
        return ""
    value = value.strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")
    return re.sub(r"^https?://(?:www\.)?", "", value, flags=re.IGNORECASE).casefold()


def find_appended_containers(tree: HtmlElement) -> list[HtmlElement]:
    "The infinite-scroll containers of a page. Most pages have none, and then nothing here concerns them."
    return [container for expression in APPENDED_ARTICLES_XPATH for container in expression(tree)]


def prune_appended_articles(tree: HtmlElement, url: str | None, containers: list[HtmlElement] | None = None) -> HtmlElement:
    """Keep the current article of an infinite-scroll container, dropping the follow-ups.

    Some themes append later stories after the article (``mvp-post-add``); others
    render the current article inside the same infinite-scroll container, marked
    with its own permalink. The marked article survives; its appended siblings go.
    The emptied container is unwrapped so that RAW_TREE_PRUNE_XPATH, which decides
    on the containers without such a mark, does not prune the current article.
    """
    keys = {_url_key(url)} | {_url_key(href) for href in tree.xpath('//link[@rel="canonical"]/@href')}
    keys.discard("")
    if containers is None:
        containers = find_appended_containers(tree)
    for container in containers:
        if container.getparent() is not None:
            current = next(
                (
                    element
                    for element in container.iterdescendants()
                    if isinstance(element.tag, str)
                    and any(_url_key(element.get(attr)) in keys for attr in _PERMALINK_ATTRS if element.get(attr))
                ),
                None,
            )
            if current is None:
                continue
            while (parent := current.getparent()) is not None and parent is not container:
                current = parent
            for child in list(container):
                if child is not current and isinstance(child.tag, str):
                    child.drop_tree()
            container.drop_tag()
    return tree


def _prepare_tree(tree: HtmlElement, options: Extractor, url: str | None) -> HtmlElement:
    "Clean and convert a copy of the raw tree."
    return convert_tags(tree_cleaning(copy(tree), options), options, url)


def _extract_and_compare(cleaned_tree: HtmlElement, tree: HtmlElement, options: Extractor) -> tuple[_Element, str]:
    "Cascade stages 1-2: main extractor, then the external comparison unless in fast mode."
    postbody, temp_text = extract_content(cleaned_tree, options)
    if not options.fast:
        postbody, temp_text = compare_extraction(tree, postbody, temp_text, options)
    return postbody, temp_text


def _recall_retry(esc_tree: HtmlElement, r_options: Extractor, url: str | None) -> tuple[_Element, str]:
    """Stage-5 retry: re-run cascade stages 1-2 in recall mode on the escalation input
    (arrives comment-pruned, or intact on a thread-forum where posts are content).
    Deliberately no comment capture, no baseline (it already ran on the full page; on a
    comment-pruned tree it only yields an indistinguishable boilerplate dump), no escalation."""
    return _extract_and_compare(_prepare_tree(esc_tree, r_options, url), esc_tree, r_options)


# the baseline rescue dumps the page's text: what it adds is the story when the frames missed it, but
# a page of menus, "you might also like" lists and video carousels when the story is short
LINKED_RESCUE_SHARE = 0.5


def _adds_link_list(rescue: str, current: str, tree: HtmlElement, url: str | None) -> bool:
    "The lines a rescue adds to the current extraction are mostly the text of links to other pages."
    current = trim(current)
    added = [line for line in map(trim, rescue.splitlines()) if line and line not in current]
    return bool(added) and link_text_share(added, page_link_texts(tree, url)) >= LINKED_RESCUE_SHARE


# The page's own schema.org article can carry the whole story while the page shows its beginning: a
# paywall serves the opening and the subscription offers, and the data the publisher writes for search
# engines holds the rest. Its articleBody is the story once the extraction shows less than this share
# of its words, with at least this much of it (characters of the words not shown) missing. Measured on
# the scraper corpus: a teaser shows up to half of the story (Gladstone News cuts it at about half),
# and a short regional story behind a gate misses 250 to 500 characters of it.
OWN_BODY_SHOWN_SHARE = 0.6
OWN_BODY_MIN_MISSING = 200
# words are compared in runs this long: the data's own punctuation, its cells run together
# ("62Prime:") or a caption between two paragraphs on the page break a run, not the comparison
_OWN_BODY_RUN = 5
# the schema.org types whose articleBody is a story; a forum thread's, a social post's or a live
# blog's is a post or a summary
_OWN_BODY_TYPES = JSON_ARTICLE_SCHEMA - {"discussionforumposting", "socialmediaposting", "liveblogposting"}
# a headline that short ("News", "Home") names no one story
_OWN_TITLE_MIN_LENGTH = 15
_NOT_WORD = re.compile(r"\W+")
# a paragraph with this share of code punctuation, a statement's ";" and a block's "{" or an "=",
# is a script's text the CMS left in the body when it took the <script> tags out: such a body is
# not the publisher's story alone
_CODE_SYMBOLS = frozenset("{}();=[]")
_CODE_SHARE = 0.05


def _is_code(paragraph: str) -> bool:
    "A paragraph that reads as a script statement rather than prose."
    share = sum(char in _CODE_SYMBOLS for char in paragraph) / len(paragraph)
    return share >= _CODE_SHARE and ";" in paragraph and ("{" in paragraph or "=" in paragraph)


def _words(text: str) -> str:
    "Text compared by its words alone: case, punctuation and quote styles set aside."
    return " ".join(_NOT_WORD.sub(" ", text).split()).casefold()


def _json_nodes(value: Any) -> Iterator[dict[str, Any]]:
    """Every object in parsed JSON-LD, @graph and nested ones included, but a live blog's updates:
    each is a post of the page, not its article."""
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
        elif isinstance(node, dict):
            yield node
            stack.extend(item for key, item in node.items() if key != "liveBlogUpdate" and isinstance(item, (dict, list)))


def _shown_words(body: list[str], shown: list[str]) -> list[bool]:
    "For each word of the body, whether the extraction shows it, within a run of _OWN_BODY_RUN words."
    run = _OWN_BODY_RUN
    runs = {tuple(shown[i : i + run]) for i in range(len(shown) - run + 1)}
    covered = [False] * len(body)
    for i in range(len(body) - run + 1):
        if tuple(body[i : i + run]) in runs:
            covered[i : i + run] = [True] * run
    return covered


def _node_url_keys(node: dict[str, Any]) -> set[str]:
    "The page a schema.org node says it describes: its url, its @id, its mainEntityOfPage."
    main = node.get("mainEntityOfPage")
    values = [node.get("url"), node.get("@id"), *([main.get("@id"), main.get("url")] if isinstance(main, dict) else [main])]
    return {_url_key(value) for value in values if isinstance(value, str)} - {""}


def _page_title_keys(tree: HtmlElement) -> set[str]:
    "The page's titles by their words: its <h1> headings, its og:/twitter: titles, its <title>."
    titles = [" ".join(h1.text_content().split()) for h1 in tree.iter("h1")]
    titles += tree.xpath('//meta[@property="og:title" or @name="twitter:title"]/@content|//title/text()')
    return {key for key in map(_words, titles) if len(key) >= _OWN_TITLE_MIN_LENGTH}


def own_article_body(tree: HtmlElement, url: str | None) -> list[str]:
    """The paragraphs of the page's own schema.org article body: an article node whose URL is the
    page's (its canonical link or the given URL), or whose headline is one of the page's titles.
    The longest when several qualify; an empty list when none does. Another story's data (a page
    that embeds a wire story's schema) names neither. A body that carries a script's text is not
    taken."""
    page_keys = {_url_key(url)} | {_url_key(href) for href in tree.xpath('//link[@rel="canonical"]/@href')}
    page_keys.discard("")
    titles: set[str] | None = None
    best: list[str] = []
    for script in tree.iterfind('.//script[@type="application/ld+json"]'):
        if not script.text or "articleBody" not in script.text:
            continue
        try:
            data = json.loads(script.text, strict=False)
        except ValueError:
            continue
        for node in _json_nodes(data):
            body = node.get("articleBody")
            kinds = {str(kind).casefold() for kind in as_list(node.get("@type"))}
            if not isinstance(body, str) or not kinds & _OWN_BODY_TYPES:
                continue
            own = bool(_node_url_keys(node) & page_keys)
            if not own:
                if titles is None:
                    titles = _page_title_keys(tree)
                # a headline written with character references ("US&#39;s") reads as the page's title
                own = _words(unescape(str(node.get("headline") or node.get("name") or ""))) in titles
            if own and len(body) > sum(map(len, best)):
                paragraphs = json_paragraphs(body)
                if not any(map(_is_code, paragraphs)):
                    best = paragraphs
    return best


def own_body_for_beginning(
    postbody: _Element, temp_text: str, tree: HtmlElement, url: str | None
) -> tuple[_Element, str] | None:
    """The page's own article body in place of an extraction that holds only its beginning.

    The body must be longer than the extraction, which must show less than OWN_BODY_SHOWN_SHARE
    of its words and miss at least OWN_BODY_MIN_MISSING characters of them. A full extraction is
    left alone, whatever the data's own wording. What the extraction shows before the body's
    opening (a picture's caption, a summary box) stays; the opening and everything after it (the
    gate, the offers) give way to the body. An extraction that shows no part of the story (the
    subscription offer itself) gives way whole. None when the page has no such body.
    """
    paragraphs = own_article_body(tree, url)
    if not paragraphs or len(" ".join(paragraphs)) <= len(temp_text):
        return None
    words = _words(" ".join(paragraphs)).split()
    covered = _shown_words(words, _words(temp_text).split())
    missing = sum(len(word) + 1 for word, shown in zip(words, covered, strict=True) if not shown)
    if sum(covered) >= OWN_BODY_SHOWN_SHARE * len(words) or missing < OWN_BODY_MIN_MISSING:
        return None
    opening = " ".join(words)[:80]
    kept: list[_Element] = []
    for child in postbody:
        if opening in _words(" ".join(child.itertext())):
            break
        kept.append(child)
    else:
        kept = []
    body = Element("body")
    body.extend(copy(child) for child in kept)
    for paragraph in paragraphs:
        SubElement(body, "p").text = paragraph
    LOGGER.debug("own article body: %s of %s words shown", sum(covered), len(words))
    return body, " ".join(body.itertext()).strip()


def trafilatura_sequence(
    tree: HtmlElement,
    options: Extractor,
    url: str | None = None,
) -> tuple[_Element, str, _Element, str]:
    """Prepare the raw tree (cleaning, tag conversion, comment handling), then execute the
    standard cascade of extractors used by Trafilatura, each stage only engaging if the
    previous one under-delivered:
    1. main extractor (includes wild-text recovery for short documents)
    2. comparison with external extractors (readability/justext), skipped in fast mode
    3. the page's own schema.org article body, when the extraction holds only its beginning;
       the stages below then do not engage
    4. baseline rescue on the original, uncleaned tree
    5. recall escalation in balanced or recall mode, if the result still covers little of the
       page: try justext first (except in fast mode), which can reach content the rule-based
       retry misses. If rejected, re-run stages 1-2 only in balanced mode, using recall settings
       (_recall_retry). Recall mode has already run these stages with the same settings.
    Returns the body and comments elements with their text.

    Internal helper: its signature and 4-tuple return are not a stable API — call
    ``bare_extraction``/``extract`` instead.
    """
    is_forum = _forum_thread_page(tree)
    # raw-tree prune so the external extractors inherit it too: readability would otherwise
    # pick the longest appended article over the real one
    containers = find_appended_containers(tree)
    if containers:
        tree = prune_appended_articles(tree, url, containers)
    tree = prune_unwanted_nodes(tree, RAW_TREE_PRUNE_XPATH if containers else RAW_TREE_PRUNE_NO_CONTAINER_XPATH)
    # comments off: prune the raw tree so all stages inherit it, lists are still ol/ul here
    if not options.comments and (options.focus == "precision" or not is_forum):
        tree = prune_unwanted_nodes(tree, REMOVE_COMMENTS_AND_LISTS_XPATH)
    cleaned_tree = _prepare_tree(tree, options, url)

    commentsbody, temp_comments = Element("body"), ""
    forum_posts = None
    if options.comments:
        commentsbody, temp_comments, cleaned_tree = extract_comments(cleaned_tree, options)
        if temp_comments and is_forum:
            # thread-forum: the "comments" are the posts -> rebuild the body from the raw tree;
            # keep the capture aside, salvaged below if the cascade drops the posts
            forum_posts = commentsbody
            commentsbody, temp_comments = Element("body"), ""
            cleaned_tree = _prepare_tree(tree, options, url)
    if options.focus == "precision" and not is_forum:
        # NOT redundant with the raw-tree prune above: this runs POST-conversion, where lists are <list>
        # and match the xpath's self::list (dl lists, disqus ids, and all lists if comments are on)
        cleaned_tree = prune_unwanted_nodes(cleaned_tree, REMOVE_COMMENTS_XPATH)

    postbody, temp_text = _extract_and_compare(cleaned_tree, tree, options)

    # 3. the page's own article body, when the extraction shows only its beginning (a paywall): it is
    # the story, so the rescues below, which look for more of the page, have nothing to add
    own = own_body_for_beginning(postbody, temp_text, tree, url or options.url)
    if own is not None:
        (postbody, temp_text), forum_posts = own, None

    # 4. rescue: baseline on the original tree, accepted only if it adds text (#896)
    if own is None and len(temp_text) < options.min_extracted_size and options.focus != "precision":
        # captured comments are output separately, keep them out of the dump (comments off: already pruned)
        b_tree = prune_unwanted_nodes(copy(tree), REMOVE_COMMENTS_AND_LISTS_XPATH) if temp_comments else tree
        b_body, b_text, b_len = baseline(b_tree)  # baseline copies element inputs
        LOGGER.debug("non-clean extracted length: %s (extraction)", b_len)
        if b_len > len(temp_text) and not _adds_link_list(b_text, temp_text, b_tree, url or options.url):
            postbody, temp_text = b_body, b_text
            forum_posts = None  # the dump saw the whole page: missing posts are boilerplate, not lost

    # 5. recall escalation: a short extraction covering little of the page suggests
    # under-extraction (non-article layout). Try justext, then a recall retry in balanced mode.
    # NOTE: the page measure html2txt(tree) is coupled to BASIC_CLEAN_XPATH — see settings.py.
    if (
        own is None
        and options.focus != "precision"
        and (options.focus == "balanced" or not options.fast)
        and 0 < len(temp_text) < ESCALATION_MAX_LENGTH
        and len(temp_text) < ESCALATION_PAGE_SHARE * len(html2txt(tree))
    ):
        # a copy so a shared Extractor never leaks the "recall" focus back to the caller
        r_options = copy(options)
        r_options.focus = "recall"
        # strip comment containers from the escalation input (dup risk if captured, reader comments if not),
        # ol/ul comment lists only if captured (#881). Not on a thread-forum, where the retry rescues the posts.
        # Comments off: already pruned
        esc_tree = (
            tree
            if is_forum or not options.comments
            else prune_unwanted_nodes(copy(tree), REMOVE_COMMENTS_AND_LISTS_XPATH if temp_comments else REMOVE_COMMENTS_XPATH)
        )
        # justext reaches div-buried content the rule retry misses, accepted when it clearly
        # outgrows the main text. No region scoping of its own -> esc_tree is comment-pruned above
        j_text = ""
        if not options.fast:
            j_body, j_text = justext_rescue(esc_tree, options)

        # floor on the retry: a result below the pipeline's own minimum is noise (the retry's
        # former internal baseline used to displace such outputs). cookie/consent banners justext
        # could pick up are skipped by its walker (BASIC_CLEAN_XPATH). An accepted candidate saw the
        # full page, so its exclusions are deliberate -> drop the forum-post salvage.
        len_text = len(temp_text)
        if len(j_text) > ESCALATION_JUSTEXT_RATIO * len_text:
            postbody, temp_text, forum_posts = j_body, j_text, None
        elif options.focus != "recall":
            r_text = ""
            try:
                r_body, r_text = _recall_retry(esc_tree, r_options, url)
            except Exception as err:  # pragma: no cover
                LOGGER.warning("recall retry failed: %s %s", err, url)
            if len(r_text) >= options.min_extracted_size and len(r_text) > ESCALATION_ACCEPT_RATIO * len_text:
                postbody, temp_text, forum_posts = r_body, r_text, None

    # lists recovered after a colon (#431) stayed out of the lengths above, count them now
    deferred = postbody.findall(f"list[@{DEFERRED_ATTR}]")
    if deferred:
        for elem in deferred:
            del elem.attrib[DEFERRED_ATTR]
        temp_text = " ".join(postbody.itertext()).strip()

    if forum_posts is not None:
        # a gate (escalation length, precision) blocked the cascade from restoring the posts:
        # append the ones missing from the body
        existing = "\n".join(filter(None, (_elem_text(el) for el in postbody)))
        salvaged = [el for el in forum_posts if (t := _elem_text(el)) and t not in existing]
        if salvaged:
            LOGGER.debug("thread-forum salvage: %s captured posts appended to the body", len(salvaged))
            postbody.extend(salvaged)
            temp_text = " ".join(postbody.itertext()).strip()

    return postbody, temp_text, commentsbody, temp_comments


def bare_extraction(
    filecontent: HtmlInput,
    url: str | None = None,
    fast: bool = False,
    no_fallback: bool = False,
    favor_precision: bool = False,
    favor_recall: bool = False,
    include_comments: bool = True,
    output_format: str = "python",
    target_language: str | None = None,
    include_tables: bool = True,
    include_images: bool = False,
    include_formatting: bool | None = None,
    include_links: bool | Literal["reference"] = False,
    deduplicate: bool | LRUCache = False,
    date_extraction_params: dict[str, Any] | None = None,
    with_metadata: bool = False,
    only_with_metadata: bool = False,
    max_tree_size: int | None = None,
    url_blacklist: set[str] | None = None,
    author_blacklist: set[str] | None = None,
    as_dict: bool = False,
    prune_xpath: str | list[str] | None = None,
    config: ConfigParser = DEFAULT_CONFIG,
    options: Extractor | None = None,
) -> Document | dict[str, Any] | None:
    """Text extraction returning bare Python variables.

    Args:
        filecontent: HTML code as string.
        url: URL of the webpage.
        fast: Use faster heuristics and skip backup extraction.
        no_fallback: Deprecated, use "fast" instead.
        favor_precision: prefer less text but correct extraction.
        favor_recall: prefer more text even when unsure.
        include_comments: Extract comments along with the main text.
        output_format: Define an output format, Python being the default
            and the interest of this internal function.
            Other values: "csv", "html", "json", "markdown", "txt", "xml", and "xmltei".
        target_language: Define a language to discard invalid documents (ISO 639-1 format).
        include_tables: Take into account information within the HTML <table> element.
        include_images: Take images into account.
        include_formatting: Keep structural elements related to formatting
            (kept in XML, rendered as markdown for text formats; ignored for JSON).
        include_links: Keep links along with their targets (pass ``"reference"`` for numbered links).
        deduplicate: Remove duplicate segments and documents.
            Accepts an LRUCache instance as dedicated, scoped cache.
        date_extraction_params: Provide extraction parameters to htmldate as dict().
        with_metadata: Extract metadata fields and add them to the output.
        only_with_metadata: Only keep documents featuring all essential metadata
            (date, title, url).
        url_blacklist: Provide a blacklist of URLs as set() to filter out documents.
        author_blacklist: Provide a blacklist of Author Names as set() to filter out authors.
        as_dict: Deprecated, use the .as_dict() method instead.
        prune_xpath: Provide an XPath expression to prune the tree before extraction.
            can be str or list of str.
        config: Directly provide a configparser configuration.
        options: Directly provide a whole extractor configuration.

    Returns:
        A Document containing all the extracted information or None.

    Raises:
        ValueError: Unknown output format.

    Note:
        Low-level primitive: returns a Document with an unserialized .body tree; tei_validation only applies when serializing via extract().
        In the default balanced mode, a short extraction covering little of the page is automatically retried with recall settings.
    """

    # deprecations: stacklevel=3 → user → bare_extraction → _check_deprecation
    fast = _check_deprecation(
        fast,
        no_fallback=no_fallback,
        as_dict=as_dict,
        max_tree_size=max_tree_size,
        stacklevel=3,
    )

    # regroup extraction options
    if not options or not isinstance(options, Extractor):
        options = Extractor(
            config=config,
            output_format=output_format,
            fast=fast,
            precision=favor_precision,
            recall=favor_recall,
            comments=include_comments,
            formatting=include_formatting,
            links=include_links,
            images=include_images,
            tables=include_tables,
            dedup=deduplicate,
            lang=target_language,
            url=url,
            with_metadata=with_metadata,
            only_with_metadata=only_with_metadata,
            author_blacklist=author_blacklist,
            url_blacklist=url_blacklist,
            date_params=date_extraction_params,
        )

    # apply the url argument on a copy of the options
    if url and url != options.url:
        options = copy(options)
        # keep a source set by the caller
        if not options.source or options.source == sanitize_source(options.url):
            options.source = sanitize_source(url)
        options.url = url
    url = options.url

    # count each text only once per extraction, on a copy to leave the caller's options untouched
    if options.dedup:
        options = copy(options)
        options.dedup_seen = set()

    try:
        # load the HTML tree
        tree = load_html(filecontent, options.max_file_size)
        if tree is None:
            LOGGER.error("empty HTML tree: %s", url)
            raise ValueError
        if tree is filecontent:
            tree = copy_clean_tree(tree)

        # quick and dirty HTML lang check
        if options.lang and (options.fast or not LANGID_FLAG):
            if check_html_lang(tree, options.lang) is False:
                LOGGER.error("wrong HTML meta language: %s", options.source)
                raise ValueError

        # extract metadata if necessary
        if options.with_metadata:
            document = extract_metadata(
                tree,
                url,
                options.date_params,
                options.fast,
                options.author_blacklist,
            )

            # cut short if the given or extracted URL is in the blacklist
            if blacklisted := {url, document.url} & options.url_blacklist:
                LOGGER.warning("blacklisted URL: %s", blacklisted.pop())
                raise ValueError

            # cut short if core elements are missing
            if options.only_with_metadata and not (document.date and document.title and document.url):
                LOGGER.error("no metadata: %s", options.source)
                raise ValueError

        else:
            document = Document()

        # resolve links and images against <base href> joined with the page URL, else the page URL (#382)
        base_url = document_base_url(tree, url or document.url)
        if base_url != options.url:
            options = copy(options)
            options.url = base_url

        # prune all xpath expressions that user specified
        # no backup as this is unetre full control of the user
        if prune_xpath is not None:
            if isinstance(prune_xpath, str):
                prune_xpath = [prune_xpath]
            tree = prune_unwanted_nodes(tree, [XPath(x) for x in prune_xpath])

        postbody, temp_text, commentsbody, temp_comments = trafilatura_sequence(tree, options, base_url)
        len_text, len_comments = len(temp_text), len(temp_comments)

        # tree size sanity check
        if options.max_tree_size:
            # strip tags
            if len(postbody) > options.max_tree_size:
                LOGGER.debug("output tree too long: %s", len(postbody))
                strip_tags(postbody, "hi")
            # still too long, raise an error
            if len(postbody) > options.max_tree_size:
                LOGGER.debug(
                    "output tree too long: %s, discarding %s",
                    len(postbody),
                    options.source,
                )
                raise ValueError
        # size checks
        if len_text < options.min_output_size and len_comments < options.min_output_comm_size:
            LOGGER.debug(
                "text and comments not long enough: %s %s %s",
                len_text,
                len_comments,
                options.source,
            )
            raise ValueError

        # check duplicates at body level
        if options.dedup and duplicate_test(postbody, options) is True:
            LOGGER.debug("discarding duplicate document: %s", options.source)
            raise ValueError

        # sanity check on language
        if options.lang:
            is_not_target_lang, document = language_filter(temp_text, temp_comments, options.lang, document)
            if is_not_target_lang is True:
                LOGGER.debug("wrong language: %s", options.source)
                raise ValueError
        # pass the detected language along with the metadata
        elif options.with_metadata and LANGID_FLAG:
            document.language = language_classifier(temp_text, temp_comments)

    except (TypeError, ValueError):
        LOGGER.warning("discarding data: %s", options.source)
        return None

    # special case: python variables
    if options.format == "python":
        document.text = xmltotxt(postbody, options.formatting)
        if options.comments:
            document.comments = xmltotxt(commentsbody, options.formatting)
            document.commentsbody = commentsbody
        document.raw_text = document.text
    else:
        document.raw_text, document.commentsbody = temp_text, commentsbody
    document.body = postbody

    return document if not as_dict else document.as_dict()


def extract(
    filecontent: HtmlInput,
    url: str | None = None,
    record_id: str | None = None,
    fast: bool = False,
    no_fallback: bool = False,
    favor_precision: bool = False,
    favor_recall: bool = False,
    include_comments: bool = True,
    output_format: str = "txt",
    tei_validation: bool = False,
    target_language: str | None = None,
    include_tables: bool = True,
    include_images: bool = False,
    include_formatting: bool | None = None,
    include_links: bool | Literal["reference"] = False,
    deduplicate: bool | LRUCache = False,
    date_extraction_params: dict[str, Any] | None = None,
    with_metadata: bool = False,
    only_with_metadata: bool = False,
    max_tree_size: int | None = None,
    url_blacklist: set[str] | None = None,
    author_blacklist: set[str] | None = None,
    settingsfile: str | None = None,
    prune_xpath: str | list[str] | None = None,
    config: ConfigParser = DEFAULT_CONFIG,
    options: Extractor | None = None,
) -> str | None:
    """Main function exposed by the package:
       Wrapper for text extraction and conversion to chosen output format.

    Args:
        filecontent: HTML code as string.
        url: URL of the webpage.
        record_id: Add an ID to the metadata.
        fast: Use faster heuristics and skip backup extraction.
        no_fallback: Deprecated, use "fast" instead.
        favor_precision: prefer less text but correct extraction.
        favor_recall: when unsure, prefer more text.
        include_comments: Extract comments along with the main text.
        output_format: Define an output format:
            "csv", "html", "json", "markdown", "txt", "xml", and "xmltei".
        tei_validation: Validate the XML-TEI output with respect to the TEI standard.
        target_language: Define a language to discard invalid documents (ISO 639-1 format).
        include_tables: Take into account information within the HTML <table> element.
        include_images: Take images into account.
        include_formatting: Keep structural elements related to formatting
            (kept in XML, rendered as markdown for text formats; ignored for JSON).
        include_links: Keep links along with their targets (pass ``"reference"`` for numbered links).
        deduplicate: Remove duplicate segments and documents.
            Accepts an LRUCache instance as dedicated, scoped cache.
        date_extraction_params: Provide extraction parameters to htmldate as dict().
        with_metadata: Extract metadata fields and add them to the output.
        only_with_metadata: Only keep documents featuring all essential metadata
            (date, title, url).
        url_blacklist: Provide a blacklist of URLs as set() to filter out documents.
        author_blacklist: Provide a blacklist of Author Names as set() to filter out authors.
        settingsfile: Use a configuration file to override the standard settings.
        prune_xpath: Provide an XPath expression to prune the tree before extraction.
            can be str or list of str.
        config: Directly provide a configparser configuration.
        options: Directly provide a whole extractor configuration.

    Returns:
        A string in the desired format or None.

    Raises:
        ValueError: Unknown output format.

    """
    # must stay the first statement: a signature drift raises TypeError
    document = _internal_extraction(**locals())
    return document.text if document is not None else None


def extract_with_metadata(
    filecontent: HtmlInput,
    url: str | None = None,
    record_id: str | None = None,
    fast: bool = False,
    favor_precision: bool = False,
    favor_recall: bool = False,
    include_comments: bool = True,
    output_format: str = "txt",
    tei_validation: bool = False,
    target_language: str | None = None,
    include_tables: bool = True,
    include_images: bool = False,
    include_formatting: bool | None = None,
    include_links: bool | Literal["reference"] = False,
    deduplicate: bool | LRUCache = False,
    date_extraction_params: dict[str, Any] | None = None,
    url_blacklist: set[str] | None = None,
    author_blacklist: set[str] | None = None,
    settingsfile: str | None = None,
    prune_xpath: str | list[str] | None = None,
    config: ConfigParser = DEFAULT_CONFIG,
    options: Extractor | None = None,
) -> Document | None:
    """Main function exposed by the package:
       Wrapper for text extraction and conversion to chosen output format.
       This method also returns document metadata.

    Args:
        filecontent: HTML code as string.
        url: URL of the webpage.
        record_id: Add an ID to the metadata.
        fast: Use faster heuristics and skip backup extraction.
        favor_precision: prefer less text but correct extraction.
        favor_recall: when unsure, prefer more text.
        include_comments: Extract comments along with the main text.
        output_format: Define an output format:
            "csv", "html", "json", "markdown", "txt", "xml", and "xmltei".
        tei_validation: Validate the XML-TEI output with respect to the TEI standard.
        target_language: Define a language to discard invalid documents (ISO 639-1 format).
        include_tables: Take into account information within the HTML <table> element.
        include_images: Take images into account.
        include_formatting: Keep structural elements related to formatting
            (kept in XML, rendered as markdown for text formats; ignored for JSON).
        include_links: Keep links along with their targets (pass ``"reference"`` for numbered links).
        deduplicate: Remove duplicate segments and documents.
            Accepts an LRUCache instance as dedicated, scoped cache.
        date_extraction_params: Provide extraction parameters to htmldate as dict().
        url_blacklist: Provide a blacklist of URLs as set() to filter out documents.
        author_blacklist: Provide a blacklist of Author Names as set() to filter out authors.
        settingsfile: Use a configuration file to override the standard settings.
        prune_xpath: Provide an XPath expression to prune the tree before extraction.
            can be str or list of str.
        config: Directly provide a configparser configuration.
        options: Directly provide a whole extractor configuration.

    Returns:
        Document metadata with content string in the desired format or None.

    Raises:
        ValueError: Unknown output format.
    """
    return _internal_extraction(**locals(), with_metadata=True)


def _check_deprecation(
    fast: bool = False,
    *,
    no_fallback: bool = False,
    as_dict: bool = False,
    max_tree_size: int | None = None,
    stacklevel: int = 2,
) -> bool:
    """Check deprecated params and return the effective "fast" flag."""
    if no_fallback:
        warnings.warn(
            '"no_fallback" will be removed, use "fast" instead',
            DeprecationWarning,
            stacklevel=stacklevel,
        )
    if as_dict:
        warnings.warn(
            '"as_dict" will be removed, use the .as_dict() method instead',
            DeprecationWarning,
            stacklevel=stacklevel,
        )
    if max_tree_size:
        raise ValueError('"max_tree_size" will be removed, use settings.cfg instead')
    return fast or no_fallback


def _internal_extraction(
    filecontent: HtmlInput,
    url: str | None = None,
    record_id: str | None = None,
    fast: bool = False,
    no_fallback: bool = False,
    favor_precision: bool = False,
    favor_recall: bool = False,
    include_comments: bool = True,
    output_format: str = "txt",
    tei_validation: bool = False,
    target_language: str | None = None,
    include_tables: bool = True,
    include_images: bool = False,
    include_formatting: bool | None = None,
    include_links: bool | Literal["reference"] = False,
    deduplicate: bool | LRUCache = False,
    date_extraction_params: dict[str, Any] | None = None,
    with_metadata: bool = False,
    only_with_metadata: bool = False,
    max_tree_size: int | None = None,
    url_blacklist: set[str] | None = None,
    author_blacklist: set[str] | None = None,
    settingsfile: str | None = None,
    prune_xpath: str | list[str] | None = None,
    config: ConfigParser = DEFAULT_CONFIG,
    options: Extractor | None = None,
) -> Document | None:
    """Internal method to do the extraction"""
    # stacklevel=4 → user → extract → _internal_extraction → _check_deprecation
    fast = _check_deprecation(
        fast,
        no_fallback=no_fallback,
        as_dict=False,
        max_tree_size=max_tree_size,
        stacklevel=4,
    )

    # regroup extraction options
    if not options or not isinstance(options, Extractor):
        options = Extractor(
            config=use_config(settingsfile) if settingsfile else config,
            output_format=output_format,
            fast=fast,
            precision=favor_precision,
            recall=favor_recall,
            comments=include_comments,
            formatting=include_formatting,
            links=include_links,
            images=include_images,
            tables=include_tables,
            dedup=deduplicate,
            lang=target_language,
            url=url,
            with_metadata=with_metadata,
            only_with_metadata=only_with_metadata,
            tei_validation=tei_validation,
            author_blacklist=author_blacklist,
            url_blacklist=url_blacklist,
            date_params=date_extraction_params,
        )

    # extraction
    document = bare_extraction(
        filecontent,
        url=url,
        options=options,
        as_dict=False,
        prune_xpath=prune_xpath,
    )

    # post-processing
    if not document or not isinstance(document, Document):
        return None

    # TXT formats only output the ID and fingerprint in their metadata header
    if options.format not in TXT_FORMATS or options.with_metadata:
        # control output
        if options.format == "python":
            raise ValueError("'python' format only usable in bare_extraction() function")
        # add record ID to metadata
        document.id = record_id
        # calculate fingerprint
        if document.raw_text is not None:
            document.fingerprint = content_fingerprint(str(document.title) + " " + str(document.raw_text))

    document.text = determine_returnstring(document, options)
    return document
