"""The employer name an Ashby, Lever or Gem board states on its own public board.

Their posting feeds carry no employer name, so without this a board is shown under its token. Each reader
returns ``(name, kind)``, or ``(None, "unresolved")`` when the board states no usable name, which changes
nothing."""
import html
import json
import re
import urllib.parse

from core import jobmeta

UNRESOLVED = (None, "unresolved")
GEM_GRAPHQL = "https://jobs.gem.com/api/public/graphql/batch"
_GEM_QUERY = ("query JobBoardList($boardId: String!) "
              "{ jobBoardExternal(vanityUrlPath: $boardId) { teamDisplayName pageTitle } }")
_TITLE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
_DOMAIN = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}$", re.IGNORECASE)
_GEM_ATS = re.compile(r"\s*\(ats\)$", re.IGNORECASE)  # Gem's mark on an imported board
_GEM_PAGE = (re.compile(r"^Careers\s*\|\s*(.+)$", re.IGNORECASE),
             re.compile(r"^(.+?)\s*(?:-\s*)?Careers$", re.IGNORECASE))


def _usable(name, token) -> str:
    """A stated name through the one employer-name rule; a domain or a token-shaped one is made readable."""
    text = jobmeta.real_company(" ".join(str(name or "").split()), labels=(token,))
    if len(text) > 80:
        return ""
    return jobmeta.token_name(text) if _DOMAIN.match(text) and text.islower() else text


def _compact(text) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _token_key(token) -> str:
    return _compact(re.sub(r"(?:-com|-ats|-+)$", "", token.lower()))


def _page_title(url, request_fn) -> str:
    status, body, _error = request_fn(url, want_json=False)
    m = _TITLE.search(body) if status == 200 and isinstance(body, str) else None
    return " ".join(html.unescape(m.group(1)).split()) if m else ""


def fetch_ashby_name(token, request_fn):
    """Ashby titles a board "<Name> Jobs"."""
    title = _page_title("https://jobs.ashbyhq.com/{}".format(urllib.parse.quote(token)), request_fn)
    m = re.match(r"^(.+?)\s+Jobs$", title)
    name = _usable(m.group(1), token) if m else ""
    return (name, "ashby-board-title") if name else UNRESOLVED


def fetch_lever_name(token, request_fn):
    """Lever titles a board with the employer's name."""
    title = _page_title("https://jobs.lever.co/{}".format(urllib.parse.quote(token)), request_fn)
    if title.lower().startswith(("not found", "404")):
        return UNRESOLVED
    name = _usable(re.sub(r"\s+jobs$", "", title), token)
    return (name, "lever-board-title") if name else UNRESOLVED


def _gem_page_name(title) -> str:
    for pattern in _GEM_PAGE:
        m = pattern.match(_GEM_ATS.sub("", " ".join(str(title or "").split()).replace(" (Ats)", "")))
        if m:
            return m.group(1).strip()
    return ""


def gem_name(team, title, token):
    """``(name, kind)`` from a Gem board's team display name and page title. The team name stands, unless the
    title spells the whole token where the team name is only part of it. A team name that is a domain gives
    way to a title naming the same thing, else to the domain without its ending, when that is the token's
    own word; an internal key ("acme_preview") gives way to the title."""
    team = _GEM_ATS.sub("", " ".join(str(team or "").split()))
    page = _gem_page_name(title)
    key = _token_key(token)
    stem = team.rsplit(".", 1)[0] if _DOMAIN.match(team) else ""
    if stem:
        if page and not _DOMAIN.match(page) and _compact(page) in (_compact(team), _compact(stem)):
            return _usable(page, token), "gem-board-title"
        if _compact(stem) and key in (_compact(stem), _compact(team)):
            return jobmeta.token_name(stem), "gem-board-domain"
        return UNRESOLVED
    if "_" in team or not team:
        name = _usable(page, token) if page and _compact(page) == key else ""
        return (name, "gem-board-title") if name else UNRESOLVED
    if page and _compact(page) == key and _compact(team) != key and _compact(team) in key:
        return _usable(page, token), "gem-board-title"
    name = _usable(team, token)
    return (name, "gem-board-name") if name else UNRESOLVED


def fetch_gem_name(token, request_fn):
    """The query the public Gem board page itself runs for its heading."""
    body = json.dumps([{"operationName": "JobBoardList", "variables": {"boardId": token},
                        "query": _GEM_QUERY}]).encode()
    status, data, _error = request_fn(GEM_GRAPHQL, body=body)
    try:
        board = data[0]["data"]["jobBoardExternal"] if status == 200 else None
    except (IndexError, KeyError, TypeError):
        board = None
    if not isinstance(board, dict):
        return UNRESOLVED
    return gem_name(board.get("teamDisplayName"), board.get("pageTitle"), token)


NAME_KINDS = ("ashby-board-title", "lever-board-title", "gem-board-name", "gem-board-title",
              "gem-board-domain")
FETCHERS = {"ashby": fetch_ashby_name, "lever": fetch_lever_name, "gem": fetch_gem_name}
