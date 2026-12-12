"""Discover and replay a state graph of the local WebArena Postmill site."""

import argparse
from collections import deque
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright


FORUM_PATH = r"/f/[^/]+/?"
THREAD_PATH = r"/f/[^/]+/\d+(?:/[^/]+)?/?"
PROFILE_PATH = r"/user/[\w-]+/?"
DIRECTORY_PATH = r"/forums(?:/by_submissions(?:/\d+)?)?/?"
SEARCH_FIELD = "form[action='/search'] #site-nav-search"
EXAMPLES_PER_STATE = 3


@dataclass(frozen=True)
class StateType:
    name: str
    markers: tuple[str, ...]


STATE_TYPES = {
    "search_results": StateType("Search results", (
        'main h1.page-heading:text-is("Search")', 'main form[action="/search"]', 'main h2',
    )),
    "forum_directory": StateType("Forum directory", (
        'main h1:text-is("List of forums")', 'main article a[href^="/f/"]',
    )),
    "forum_feed": StateType("Forum feed", (
        "main .forum-name-heading", 'main > nav a:text-is("Submissions")',
    )),
    "post_thread": StateType("Post thread", (
        'main > nav a[href^="/f/"]', "main .submission__title", 'main h2:text-is("Comments")',
    )),
    "user_profile": StateType("User profile", (
        'main .user-nav a:text-is("Overview")', 'main .user-nav a:text-is("Submissions")',
    )),
    "home_feed": StateType("Home feed", (
        'main > nav a[href="/"]:text-is("Submissions")', 'aside h1:text-is("Featured forums")',
    )),
}


@dataclass(frozen=True)
class LinkRule:
    action: str
    selector: str
    destination: str
    samples: int = 1


OPEN_DIRECTORY = LinkRule("open_directory", '.site-nav__link[href="/forums"]', r"/forums")
LINK_RULES = {
    "home_feed": (OPEN_DIRECTORY,),
    "forum_directory": (
        LinkRule("open_forum", 'main article a[href^="/f/"]', FORUM_PATH, 2),
        LinkRule("next_directory_page", 'main .pagination a:text-is("Next")', DIRECTORY_PATH),
        LinkRule("previous_directory_page", 'main .pagination a:text-is("Previous")', DIRECTORY_PATH),
        LinkRule("return_home", 'header a[href="/"]', r"/"),
    ),
    "forum_feed": (
        LinkRule(
            "open_thread_comments",
            'main .submission__nav a[href^="/f/"]',
            THREAD_PATH,
            samples=2,
        ),
        LinkRule("open_thread_title", "main .submission__title a", THREAD_PATH),
        OPEN_DIRECTORY,
    ),
    "post_thread": (
        LinkRule("open_author_profile", "main .submission__submitter", PROFILE_PATH),
        LinkRule("return_to_forum", 'main > nav a[href^="/f/"]', FORUM_PATH),
    ),
    "user_profile": (LinkRule("open_profile_submission", "main .submission__title a", THREAD_PATH),),
    "search_results": (LinkRule("open_search_result", "main .submission__title a", THREAD_PATH),),
}


@dataclass(frozen=True)
class Control:
    action: str
    selector: str
    label: str
    address: str
    href: str | None = None
    query: str | None = None


def location(url):
    parts = urlsplit(url)
    return parts.path or "/", sorted(parse_qsl(parts.query, keep_blank_values=True))


def local_path(url):
    parts = urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.netloc


def classify(page):
    page.locator("main#main").wait_for()
    for state, definition in STATE_TYPES.items():
        if all(page.locator(marker).first.is_visible() for marker in definition.markers):
            return state
    raise ValueError(f"Unrecognized Postmill layout at {page.url}")


def inspect_controls(page, state, query):
    for rule in LINK_RULES[state]:
        addresses = set()
        for link in page.locator(rule.selector).all():
            if not link.is_visible():
                continue
            href = link.get_attribute("href")
            if not href:
                continue
            address = urljoin(page.url, href)
            if origin(address) != origin(page.url) or not re.fullmatch(rule.destination, urlsplit(address).path):
                continue
            if address in addresses:
                continue
            addresses.add(address)
            label = link.get_attribute("aria-label") or " ".join(link.inner_text().split())
            yield Control(rule.action, rule.selector, label, address, href=href)
            if len(addresses) == rule.samples:
                break
    if state == "home_feed" and page.locator(SEARCH_FIELD).is_visible():
        address = urljoin(page.url, "/search?" + urlencode({"q": query}))
        yield Control("submit_search", SEARCH_FIELD, "Search query", address, query=query)


def open_source(page, address):
    if page.url != address:
        response = page.goto(address, wait_until="domcontentloaded")
        if response is None or not response.ok or page.url != address:
            raise ValueError(f"Could not restore {address}")
    return classify(page)


def perform(page, control):
    def is_destination(url):
        return origin(url) == origin(control.address) and location(url) == location(control.address)

    with page.expect_response(lambda response: (
        response.request.is_navigation_request()
        and response.frame == page.main_frame
        and is_destination(response.url)
    )) as navigation:
        if control.query is None:
            href = json.dumps(control.href, ensure_ascii=False)
            link = page.locator(control.selector).and_(page.locator(f"a[href={href}]:visible"))
            link.first.click()
        else:
            field = page.locator(control.selector)
            field.fill(control.query)
            field.press("Enter")
    response = navigation.value
    if not response.ok:
        raise ValueError(f"Destination returned HTTP {response.status}: {response.url}")
    page.wait_for_url(is_destination, wait_until="domcontentloaded")
    state = classify(page)
    markers = {
        selector: " ".join(page.locator(selector).first.inner_text().split())[:160]
        for selector in STATE_TYPES[state].markers
    }
    return state, {"after": local_path(page.url), "status": response.status, "markers": markers}


def crawl(page, start_url, query):
    frontier = deque()
    examples = {}
    edges = {}
    skipped = []

    def remember(state, address):
        paths = examples.setdefault(state, [])
        if address in paths:
            return
        paths.append(address)
        if len(paths) <= EXAMPLES_PER_STATE:
            frontier.append((state, address))

    start_state = open_source(page, start_url)
    remember(start_state, start_url)
    while frontier:
        source, address = frontier.popleft()
        open_source(page, address)
        for control in list(inspect_controls(page, source, query)):
            try:
                if open_source(page, address) != source:
                    raise ValueError("Source layout changed")
                target, observed = perform(page, control)
            except (PlaywrightError, ValueError) as exc:
                skipped.append({
                    "source": local_path(address),
                    "action": control.action,
                    "reason": str(exc).splitlines()[0],
                })
                continue
            if local_path(address) == observed["after"]:
                continue
            remember(target, page.url)
            key = source, control.action, target
            edges.setdefault(key, {
                "id": f"{source}.{control.action}.{target}",
                "source": source,
                "target": target,
                "control": {field: value for field, value in asdict(control).items() if value is not None},
                "observation": {"before": local_path(address), **observed},
            })
    states = [
        {"id": state, "name": STATE_TYPES[state].name, "example_paths": [local_path(url) for url in urls]}
        for state, urls in examples.items()
    ]
    return start_state, states, list(edges.values()), skipped


def replay(page, base_url, edges):
    for edge in edges:
        first_run = edge["observation"]
        source = open_source(page, urljoin(base_url, first_run["before"]))
        if source != edge["source"]:
            raise ValueError(f"Replay source did not match for {edge['id']}")
        target, observation = perform(page, Control(**edge["control"]))
        if target != edge["target"] or observation["after"] != first_run["after"]:
            raise ValueError(f"Replay destination did not match for {edge['id']}")


def browser_context(browser, base_url):
    context = browser.new_context(service_workers="block")
    context.set_default_timeout(6000)

    def handle(route):
        request = route.request
        if origin(request.url) == origin(base_url) and request.method in {"GET", "HEAD"}:
            route.continue_()
        else:
            route.abort()

    context.route("**/*", handle)
    return context


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:9999")
    parser.add_argument("--query", default="AskReddit", help="Search query used during exploration")
    parser.add_argument(
        "--browser-channel", default="msedge", help="Installed Chromium channel, or chromium for Playwright's browser",
    )
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("crawl-graph.json"))
    args = parser.parse_args()
    address = urlsplit(args.base_url)
    if (address.scheme != "http" or address.hostname not in {"localhost", "127.0.0.1", "::1"}
            or address.path not in {"", "/"} or address.query or address.fragment or address.username is not None):
        parser.error("--base-url must be an HTTP origin on loopback, for example http://localhost:9999")
    if not args.query.strip():
        parser.error("--query must be nonempty")
    base_url = args.base_url.rstrip("/")
    channel = None if args.browser_channel == "chromium" else args.browser_channel
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=channel)
        try:
            with browser_context(browser, base_url) as discovery:
                start, states, edges, skipped = crawl(discovery.new_page(), base_url + "/", args.query)
            with browser_context(browser, base_url) as verification:
                replay(verification.new_page(), base_url, edges)
        finally:
            browser.close()

    graph = {
        "application": "WebArena-Verified Reddit (Postmill)",
        "base_url": base_url,
        "start_state": start,
        "state_rule": "Classify by visible DOM markers. Different content or directory pages can share one state.",
        "verification": {
            "method": (
                "Replayed each edge in a fresh signed-out browser context and checked the destination URL, "
                "HTTP response, and visible state markers."
            ),
            "state_count": len(states),
            "replayed_edges": len(edges),
            "edges_between_distinct_states": sum(edge["source"] != edge["target"] for edge in edges),
        },
        "states": states,
        "edges": edges,
        "skipped_actions": skipped,
    }
    args.output.write_text(json.dumps(graph, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(states)} distinct states, {len(edges)} verified actions, {len(skipped)} skipped attempts")
    print(args.output.resolve())
    if len(states) < 5 or len(edges) < 10:
        raise SystemExit("Coverage is below the required 5 states and 10 actions.")


if __name__ == "__main__":
    main()
