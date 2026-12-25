"""Generic reader for official listing pages (one page, many schemes). Pure: no I/O.

An official listing (for example the National Scholarship Portal's scheme list) is
described as data in ``data/official_listings.json``; this module turns its HTML into
rows with declarative rules only, never per-site code:

``row``     which element is one scheme block: ``{"tag", "class": [...], "innermost", "within"}``.
            ``class`` lists class tokens the element must all carry; ``innermost`` keeps
            only blocks that contain no other matching block; ``within`` (a tag/class rule)
            keeps only blocks inside such an element (one table of a page);
            ``through_next`` is for a scheme that starts at a heading: the block is the
            element and its following siblings, up to the next one that matches.
``group``   optional enclosing element whose label names the organiser of the rows in it
            (an accordion per ministry): ``{"tag", "class", "label": {"tag", "class"}}``.
            For tabs, where the labels sit apart from the panels, ``{"tag", "class", "tabs":
            {"tag", "class"}, "labels": {"tag", "class"}}``: inside each ``tabs`` element the
            n-th child of ``labels`` names the n-th panel. Unequal counts, or a row with no
            label, give no row.
``fields``  per field, one rule:
            element rule  ``{"tag", "class"}``: text of the first matching element in the row
                          (``"nth": 2`` the second, for a table cell);
            label rule    ``{"label": ["Open till", ...]}``: the date right after
                          "<label> :" in the row text (no date is ever inferred);
                          ``"colon": "optional"`` also reads "<label> <date>";
                          ``"date_first": true`` reads "<date> : <label>" instead;
            date element  ``{"tag", "class", "label_before": "Deadline"}``: the first matching
                          element's text when it is exactly one full date; the quote is
                          "<label_before> <date>" when the row text says so, else the date;
            anchor rule   ``{"anchor_text": ["Specifications"], "skip_href_suffix": [...]}``:
                          href of the first link whose text is one of these (``{"first_link": true}``:
                          the row's first link);
            group label   ``{"from": "group_label"}``;
            closed rule   ``{"text": ["..."]}``: the row says in these words that applications
                          are over (closed without a date; a current deadline wins).
            Fields: ``name`` (required), ``organiser``, ``deadline``, ``opens``,
            ``scheme_link``, ``guidelines``, ``amount`` (element rule: the award amount as stated),
            ``closed``.
``pagination``          a list spread over pages: ``{"page_url": "/?page={n}", "count_regex": ...}``;
                        the first page is ``official_url``, the page count is the largest number the
                        regex finds on it (``page_urls``), capped by the spec's ``max_pages``.
``name_drop_suffixes``  literal suffixes removed from names ("(Merit Based Scheme)").
``name_drop_pattern``   a regex removed from the end of names, after the suffixes (a cycle year).
``name_prefix``         put before a name that does not say whose programme it is ("Goa 11th Program");
                        a name that already starts with the prefix's first word is left as it is.
``label_names``         {group label: the body the scheme's own page names}, where a menu files schemes under another.
``application_portal``  where to apply when that is another site (``official_listings.stated_portal``).
``organiser_suffix``    appended to a group label that names only the department.
``date_order``          "dmy" reads 01/06/2026 as 1 June (dashes are already day-first).

``judge_read`` is the one rule for a failed read: too few rows (``min_rows``, never 0)
or a sharp drop against the last good read (more than ``max_drop``, default 50%).
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from itertools import islice
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from core.opportunity_text import parse_dates

QUOTE_MAX = 300
DEFAULT_MAX_DROP = 0.5
FIELD_NAMES = ("name", "organiser", "deadline", "opens", "scheme_link", "guidelines", "amount", "closed")
_SKIP_TEXT = frozenset(("script", "style", "noscript", "template", "head", "svg"))
_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img", "input", "link",
                   "meta", "param", "source", "track", "wbr"))
_WS = re.compile(r"\s+")


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: Dict[str, str], parent: Optional["Node"]):
        self.tag, self.attrs, self.children, self.parent = tag, attrs, [], parent

    def classes(self) -> set:
        return set((self.attrs.get("class") or "").split())

    def walk(self):
        for child in self.children:
            if isinstance(child, Node):
                yield child
                yield from child.walk()

    def text(self) -> str:
        parts: List[str] = []

        def visit(node):
            if node.tag in _SKIP_TEXT:
                return
            for child in node.children:
                if isinstance(child, Node):
                    visit(child)
                else:
                    parts.append(child)
        visit(self)
        return _WS.sub(" ", " ".join(parts)).strip()


class _TreeBuilder(HTMLParser):
    """Lenient DOM: an end tag closes up to its matching open tag; a stray one is ignored.
    Comments are dropped (commented-out markup is not on the page)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", {}, None)
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag.lower(), {k.lower(): (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        if node.tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = Node(tag.lower(), {k.lower(): (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        if data.strip():
            self.stack[-1].children.append(data)


def parse_tree(html: str) -> Node:
    builder = _TreeBuilder()
    try:
        builder.feed(html or "")
        builder.close()
    except (TypeError, ValueError, AssertionError):
        pass
    return builder.root


def _matches(node: Node, rule: Dict) -> bool:
    if rule.get("tag") and node.tag != str(rule["tag"]).lower():
        return False
    wanted = rule.get("class") or []
    if isinstance(wanted, str):
        wanted = wanted.split()
    return set(wanted) <= node.classes()


def _first(node: Node, rule: Dict) -> Optional[Node]:
    """The first element matching ``rule`` (the ``nth`` one when the rule says so)."""
    found = (n for n in node.walk() if _matches(n, rule))
    return next(islice(found, int(rule.get("nth") or 1) - 1, None), None)


def _through_next(node: Node, rule: Dict) -> Node:
    """``node`` and its following siblings up to the next match, as one block."""
    siblings = node.parent.children
    start = next(i for i, child in enumerate(siblings) if child is node)
    block = Node("#block", {}, node.parent)
    block.children.append(node)
    for child in siblings[start + 1:]:
        if isinstance(child, Node) and _matches(child, rule):
            break
        block.children.append(child)
    return block


def _clean(text: str) -> str:
    return _WS.sub(" ", text or "").strip()


def _drop_suffixes(name: str, suffixes) -> str:
    changed = True
    while changed:
        changed = False
        for suffix in suffixes or ():
            suffix = _clean(suffix)
            if suffix and name.casefold().endswith(suffix.casefold()):
                name, changed = name[:-len(suffix)].rstrip(" -–:"), True
    return name


def _label_date(text: str, rule: Dict, today=None, date_order: str = "") -> Tuple[Optional[str], Optional[str]]:
    """(ISO date, verbatim quote) for the first "<label> : <date>" in ``text`` (or
    "<date> : <label>" for a ``date_first`` rule)."""
    colon = r"\s*:?\s*" if rule.get("colon") == "optional" else r"\s*:\s*"
    for label in rule.get("label") or ():
        words = [re.escape(w) for w in _clean(label).split()]
        if not words:
            continue
        pattern = r"\b" + r"\s+".join(words)
        if rule.get("date_first"):
            found = _date_before(text, pattern, today, date_order)
            if found[0]:
                return found
            continue
        for match in re.finditer(pattern + colon, text, re.I):
            tail = text[match.end():match.end() + 40]
            probe = tail.replace("/", "-") if date_order == "dmy" else tail
            dates = parse_dates(probe, today=today)
            if not dates or dates[0]["span"][0] > 1 or not dates[0].get("exact"):
                continue
            end = match.end() + dates[0]["span"][1]
            return dates[0]["end"].isoformat(), _clean(text[match.start():end])
    return None, None


def _date_before(text: str, label: str, today=None, date_order: str = "") -> Tuple[Optional[str], Optional[str]]:
    for match in re.finditer(r"\s*:\s*" + label, text, re.I):
        offset = max(0, match.start() - 40)
        head = text[offset:match.start()]
        probe = head.replace("/", "-") if date_order == "dmy" else head
        dates = parse_dates(probe, today=today)
        if dates and dates[-1]["span"][1] == len(probe) and dates[-1].get("exact"):
            return dates[-1]["end"].isoformat(), _clean(text[offset + dates[-1]["span"][0]:match.end()])
    return None, None


def _element_date(row: Node, text: str, rule: Dict, today=None,
                  date_order: str = "") -> Tuple[Optional[str], Optional[str]]:
    """(ISO date, quote) from the first element matching ``rule`` whose whole text is one full date."""
    node = _first(row, rule)
    value = _clean(node.text()) if node is not None else ""
    if not value:
        return None, None
    probe = value.replace("/", "-") if date_order == "dmy" else value
    dates = parse_dates(probe, today=today)
    if len(dates) != 1 or not dates[0].get("exact") or dates[0]["span"] != (0, len(probe)):
        return None, None
    label = _clean(rule.get("label_before") or "")
    quoted = "{} {}".format(label, value) if label else value
    return dates[0]["end"].isoformat(), (quoted if quoted in text else value)


def _inside(node: Node, rule: Optional[Dict]) -> bool:
    if not rule:
        return True
    parent = node.parent
    while parent is not None:
        if _matches(parent, rule):
            return True
        parent = parent.parent
    return False


def _anchor(row: Node, rule: Dict, base_url: str) -> Optional[str]:
    texts = {_clean(t).casefold() for t in rule.get("anchor_text") or ()}
    skip = tuple(rule.get("skip_href_suffix") or ())
    for node in row.walk():
        if node.tag != "a" or not node.attrs.get("href"):
            continue
        if texts and node.text().casefold() not in texts:
            continue
        href = node.attrs["href"].strip()
        if skip and href.endswith(skip):
            continue
        url = urljoin(base_url, href.replace(" ", "%20"))
        if urlsplit(url).scheme in ("http", "https"):
            return url
    return None


def _group_label(row: Node, group: Optional[Dict]) -> Optional[str]:
    if not group:
        return None
    node = row.parent
    while node is not None and not _matches(node, group):
        node = node.parent
    if node is None:
        return None
    label = _first(node, group.get("label") or {})
    return _clean(label.text()) if label is not None else None


def _tab_labels(root: Node, group: Dict) -> Dict[int, str]:
    """{id(panel): label} for tab groups: the n-th label names the n-th panel."""
    found: Dict[int, str] = {}
    for tabs in (n for n in root.walk() if _matches(n, group["tabs"])):
        holder = _first(tabs, group["labels"])
        labels = [c for c in holder.children if isinstance(c, Node)] if holder is not None else []
        panels = [n for n in tabs.walk() if _matches(n, group)]
        if len(labels) == len(panels):
            found.update({id(p): _clean(label.text()) for p, label in zip(panels, labels)})
    return found


def _closed_quote(text: str, rule: Dict) -> Optional[str]:
    for phrase in rule.get("text") or ():
        match = re.search(r"\s+".join(re.escape(w) for w in _clean(phrase).split()), text, re.I)
        if match:
            return match.group(0)
    return None


def page_text(html: str) -> str:
    """The visible text of a page, in one line."""
    return _clean(parse_tree(html).text())


def parse_listing(html: str, spec: Dict, today=None) -> List[Dict]:
    """Rows of one listing page by ``spec``'s rules. Each row: name, organiser,
    deadline (+ deadline_quote), opens (+ opens_quote), scheme_url, guidelines_url and
    text (the row's visible text, at most 300 characters). Rows without a name are skipped."""
    root = parse_tree(html)
    row_rule, fields = spec.get("row") or {}, spec.get("fields") or {}
    blocks = [n for n in root.walk() if _matches(n, row_rule) and _inside(n, row_rule.get("within"))]
    if row_rule.get("innermost"):
        blocks = [b for b in blocks if not any(_matches(n, row_rule) for n in b.walk())]
    if row_rule.get("through_next"):
        blocks = [_through_next(b, row_rule) for b in blocks]
    group = spec.get("group") or {}
    tab_labels = _tab_labels(root, group) if group.get("tabs") else None
    base = spec.get("official_url") or ""
    rows = []
    for block in blocks:
        name_node = _first(block, fields.get("name") or {"tag": "h6"})
        raw_name = _clean(name_node.text()) if name_node is not None else ""
        name = _drop_suffixes(raw_name, spec.get("name_drop_suffixes"))
        if spec.get("name_drop_pattern"):
            name = re.sub("(?:{})$".format(spec["name_drop_pattern"]), "", name).rstrip(" -–:")
        if not name:
            continue
        prefix = spec.get("name_prefix") or ""
        if prefix and not name.lower().startswith(prefix.split()[0].lower()):
            name = prefix + name
        text = block.text()
        row = {"name": name, "name_quote": raw_name, "text": text[:QUOTE_MAX]}
        org_rule = fields.get("organiser") or {}
        if org_rule.get("from") == "group_label":
            if tab_labels is None:
                label = _group_label(block, group)
            else:
                node = block
                while node is not None and id(node) not in tab_labels:
                    node = node.parent
                label = tab_labels[id(node)] if node is not None else None
                if not label:
                    continue
            label = (spec.get("label_names") or {}).get(label, label)
            row["organiser"] = label + spec.get("organiser_suffix", "") if label else None
        elif org_rule.get("tag"):
            node = _first(block, org_rule)
            row["organiser"] = _clean(node.text()) if node is not None else None
        for field in ("deadline", "opens"):
            rule = fields.get(field) or {}
            if rule.get("tag"):
                value, quote = _element_date(block, text, rule, today, spec.get("date_order", ""))
            else:
                value, quote = _label_date(text, rule, today, spec.get("date_order", ""))
            row[field], row[field + "_quote"] = value, quote
        if fields.get("amount"):
            node = _first(block, fields["amount"])
            row["amount"] = _clean(node.text())[:80] if node is not None else None
        if fields.get("closed"):
            row["closed_quote"] = _closed_quote(text, fields["closed"])
        for field, key in (("scheme_link", "scheme_url"), ("guidelines", "guidelines_url")):
            rule = fields.get(field)
            row[key] = _anchor(block, rule, base) if rule else None
        rows.append(row)
    return rows


def page_urls(first_page_html: str, spec: Dict) -> Tuple[List[str], int]:
    """(URLs of pages 2..N to read, N = the page count the first page states). Only ``max_pages`` pages
    are read in all (default 1); a list with more pages is read in part (``N`` > pages read)."""
    rule = spec.get("pagination")
    if not rule:
        return [], 1
    found = [int(n) for n in re.findall(rule["count_regex"], first_page_html or "")]
    total = max(found + [1])
    cap = max(1, int(spec.get("max_pages") or 1))
    base = spec["official_url"]
    return [urljoin(base, rule["page_url"].format(n=n)) for n in range(2, min(total, cap) + 1)], total


def judge_read(row_count: int, last_good: Optional[int], spec: Dict) -> Tuple[bool, str]:
    """(ok, reason). A read with fewer than ``min_rows`` (at least 1) rows, or that
    dropped more than ``max_drop`` against the last good read, is a failed read."""
    floor = max(1, int(spec.get("min_rows") or 1))
    if row_count < floor:
        return False, "too_few_rows" if row_count else "zero_rows"
    max_drop = float(spec.get("max_drop") or DEFAULT_MAX_DROP)
    if last_good and row_count < last_good * (1 - max_drop):
        return False, "sharp_drop"
    return True, "ok"


REQUIRED_SPEC_FIELDS = ("listing_id", "category", "official_url", "organiser", "id_prefix", "row", "fields")


def validate_spec(spec: Dict) -> List[str]:
    """Problems with one listing spec (empty when valid)."""
    problems = ["missing " + k for k in REQUIRED_SPEC_FIELDS if not spec.get(k)]
    fields = spec.get("fields") or {}
    problems += ["unknown field " + k for k in fields if k not in FIELD_NAMES]
    if "name" not in fields:
        problems.append("fields.name is required")
    if (fields.get("organiser") or {}).get("from") == "group_label" and not spec.get("group"):
        problems.append("organiser from group_label needs a group rule")
    if urlsplit(str(spec.get("official_url") or "")).scheme != "https":
        problems.append("official_url must be https")
    pagination = spec.get("pagination")
    if pagination is not None and not (isinstance(pagination, dict) and "{n}" in str(pagination.get("page_url"))
                                       and pagination.get("count_regex")):
        problems.append("pagination needs page_url with {n} and count_regex")
    return problems
