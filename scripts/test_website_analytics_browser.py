#!/usr/bin/env python3
"""Optional Edge acceptance using generated pages and locally intercepted GA hits.

python scripts/test_website_analytics_browser.py --measurement-id G-...
Only the Google gtag/js library is fetched remotely. All measurement requests
receive a local 204; this cannot demonstrate GA4 ingestion or production state.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import parse_qs, parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / ".build" / "website-analytics-browser"
EVIDENCE = ROOT / "test-results" / "website-analytics"
EU = "https://ogygia.vargajoe.eu"
HU = "https://ogygia.vargajoe.hu"
PREVIEW = "https://ogygia.netlify.app"
CONSENT_KEY = "vj_analytics_consent"
COLLECT_HOSTS = {"www.google-analytics.com", "region1.google-analytics.com",
                 "www.googletagmanager.com"}
PROBE = """(() => {
  window.__analyticsProbe = {initialUrl: location.href, referrer: document.referrer,
    replacements: [], csp: []};
  const original = history.replaceState;
  history.replaceState = function(state, title, url) {
    window.__analyticsProbe.replacements.push(String(url));
    return original.apply(this, arguments);
  };
  document.addEventListener('securitypolicyviolation', event => {
    window.__analyticsProbe.csp.push({directive:event.effectiveDirective,
      blocked:event.blockedURI, source:event.sourceFile, line:event.lineNumber});
  });
  // Use genuine pointer/auxclick dispatch while preventing disposable download
  // navigation. The site's normal bubbling listeners still receive the event.
  function keepTestDocument(event) {
    const anchor = event.target.closest?.('a[href]');
    if (anchor?.hasAttribute('data-download')) event.preventDefault();
  }
  document.addEventListener('click', keepTestDocument, true);
  document.addEventListener('auxclick', keepTestDocument, true);
})();"""


def check(condition, message):
    if not condition:
        raise AssertionError(message)


class TagTransportBlocked(RuntimeError):
    """The permitted actual Google library could not load on this host."""


def flat_query(query):
    return dict(parse_qsl(query, keep_blank_values=True))


class Network:
    def __init__(self):
        self.tags = []
        self.events = []
        self.collect_requests = 0
        self.external_aborts = []
        self.documents = []
        self.tag_responses = []
        self.request_failures = []
        routes = json.loads((FIXTURE / "language-routes.json").read_text(encoding="utf-8"))
        self.routes = {(entry["origin"], entry["path"]): entry["target"] for entry in routes["routes"]}

    def route(self, route, request):
        parts = urlsplit(request.url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin in {EU, HU, PREVIEW}:
            target = self.routes.get((origin, parts.path), parts.path)
            if target in {"", "/"}:
                target = "/en/index.html"
            if target.endswith("/"):
                target += "index.html"
            if target in {"/en", "/hu"}:
                target += "/index.html"
            candidate = (FIXTURE / target.lstrip("/")).resolve()
            check(candidate.is_relative_to(FIXTURE.resolve()), "Fixture route escaped the fixture directory")
            if request.resource_type == "document":
                self.documents.append({"url": request.url, "referrer": request.headers.get("referer", "")})
            if candidate.is_file():
                content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
                route.fulfill(status=200, body=candidate.read_bytes(), content_type=content_type)
            else:
                route.fulfill(status=404, body="Local fixture path not found", content_type="text/plain")
            return
        if parts.scheme == "https" and parts.hostname == "www.googletagmanager.com" and parts.path == "/gtag/js":
            self.tags.append(request.url)
            route.continue_()
            return
        if parts.scheme == "https" and parts.hostname in COLLECT_HOSTS and parts.path.endswith("/collect"):
            self.collect_requests += 1
            shared = flat_query(parts.query)
            lines = (request.post_data or "").splitlines() or [""]
            for line in lines:
                event = {**shared, **flat_query(line)}
                if event.get("en"):
                    self.events.append(event)
            route.fulfill(status=204, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
            return
        self.external_aborts.append({"host": parts.hostname, "path": parts.path,
                                     "resource": request.resource_type})
        route.abort("blockedbyclient")

    def views(self, start=0):
        return [event for event in self.events[start:] if event.get("en") == "page_view"]

    def engagement(self, start=0):
        return [event for event in self.events[start:]
                if event.get("en") in {"download_click", "outbound_click"}]

    def tag_failures(self):
        return [item for item in self.request_failures
                if urlsplit(item["url"]).hostname == "www.googletagmanager.com"
                and urlsplit(item["url"]).path == "/gtag/js"]


def snapshot(page, label, receipt):
    state = page.evaluate("""() => ({...window.__analyticsProbe, url:location.href,
      consent:window.OgygiaAnalytics ? window.VJConsent?.get() : null, initialized:!!window.OgygiaAnalytics,
      bannerHidden:document.getElementById('analytics-consent')?.hidden,
      queued:JSON.parse(JSON.stringify(Array.from(window.dataLayer || [], value => Array.from(value))))})""")
    check(not state.get("csp"), f"CSP violations on {label}: {state.get('csp')}")
    receipt["pages"].append({"label": label, **state})
    (EVIDENCE / "browser-receipt.json").write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"phase": label, "runtimeInitialized": state["initialized"],
                      "storedConsent": state["consent"]}), flush=True)
    return state


def wait_until(page, predicate, message, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        page.wait_for_timeout(150)
    raise AssertionError(message)


def assert_view(network, start, origin, path, measurement_id, cid=None):
    views = network.views(start)
    check(len(views) == 1, f"Expected one page_view for {origin}{path}; got {len(views)}")
    view = views[0]
    check(view.get("tid") == measurement_id, "Unexpected measurement ID")
    check(view.get("gcs") == "G101", "Actual page_view did not retain denied advertising consent")
    check(view.get("dl") == origin + path, f"Unsanitized page location: {view.get('dl')}")
    check(view.get("dt") == ("Home" if path == "/" else "Privacy"), "Unexpected page title")
    check(view.get("ep.app_name") == "ogygia", "Missing Ogygia app_name")
    check(view.get("ep.lang") == ("hu" if origin == HU else "en"), "Unexpected page language")
    if view.get("dr"):
        referrer = urlsplit(view["dr"])
        check(referrer.path in {"", "/"} and not referrer.query and not referrer.fragment,
              "Referrer included private path/query/fragment")
    check(bool(view.get("cid")), "The actual tag did not produce a client ID")
    if cid:
        check(view["cid"] == cid, "Client ID changed across a same-app language switch")
    return view["cid"]


def actual_link(page, selector, middle=False):
    page.locator(selector).click(button="middle" if middle else "left")


def transferred(page, network, target, path, language, receipt, cid, measurement_id):
    start = len(network.events)
    page.locator(f'nav [data-language="{language}"]').click()
    page.wait_for_url(re.compile(re.escape(target + path) + r"(?:[?#].*)?$"))
    state = snapshot(page, f"switch-{language}-{path}", receipt)
    initial = parse_qs(urlsplit(state["initialUrl"]).query)
    check("vj_consent" not in initial, "Language activation exported consent between parent domains")
    if state["consent"] != "granted":
        check(not network.views(start), "Separate target-domain choice was bypassed")
        if state["bannerHidden"]:
            page.locator('#analytics-preferences').click()
        page.locator('[data-consent="granted"]').click()
    wait_until(page, lambda: len(network.views(start)) >= 1, "Explicitly consented page did not send page_view")
    check(state["referrer"] == (EU if target == HU else HU) + "/", "Unexpected actual cross-origin referrer")
    check(not network.engagement(start), "Language activation emitted an engagement event")
    return assert_view(network, start, target, path, measurement_id, cid)


def run(args, receipt):
    from playwright.sync_api import sync_playwright

    network = Network()
    errors = []
    receipt["pages"] = []
    receipt["checks"] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=args.channel, headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 1050}, service_workers="block")
        context.add_init_script(PROBE)
        context.route("**/*", network.route)
        context.on("response", lambda response: network.tag_responses.append(response.status)
                   if urlsplit(response.url).hostname == "www.googletagmanager.com"
                   and urlsplit(response.url).path == "/gtag/js" else None)
        context.on("requestfailed", lambda request: network.request_failures.append(
            {"url": request.url, "failure": request.failure}))
        context.on("page", lambda page: page.on("pageerror", lambda error: errors.append(str(error))))
        page = context.new_page()
        try:
            # Seed a saved decline on HU before the EU grant. Its later real
            # language navigation must explicitly override this target denial.
            page.goto(HU + "/?vj_consent=granted&_gl=SYNTHETIC-untrusted-linker")
            page.locator('#analytics-consent:not([hidden])').wait_for()
            state = snapshot(page, "hu-untrusted-transfer-pending", receipt)
            check("vj_consent" not in urlsplit(state["url"]).query, "Unverified marker was not stripped")
            check(state["consent"] is None, "An unverified transfer was accepted")
            page.screenshot(path=str(EVIDENCE / "hu-desktop-banner.png"), full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            page.screenshot(path=str(EVIDENCE / "hu-mobile-banner.png"), full_page=True)
            page.locator('[data-consent="denied"]').click()
            page.reload()
            snapshot(page, "hu-persisted-denial", receipt)
            for middle in (False, True):
                actual_link(page, "[data-download] >> nth=0", middle)
            page.wait_for_timeout(1500)
            check(not network.tags and not network.events and network.collect_requests == 0,
                  "Pending/declined document contacted Google")
            receipt["checks"].append("preconsent/decline: zero Google tag loads and zero collect requests")

            # These checks have no dependency on an available Google library.
            # A declined source must leave a fresh target asking independently.
            page.set_viewport_size({"width": 1440, "height": 1050})
            page.locator('nav [data-language="en"]').click()
            page.wait_for_url(EU + "/")
            page.locator('#analytics-consent:not([hidden])').wait_for()
            state = snapshot(page, "declined-hu-to-eu-target-asks", receipt)
            check(state["consent"] is None and not state["bannerHidden"], "Decline was incorrectly transferred")
            check("vj_consent" not in parse_qs(urlsplit(state["initialUrl"]).query), "Decline decorated the target URL")
            check(not network.tags and network.collect_requests == 0, "Declined language switch contacted Google")
            receipt["checks"].append("actual declined language switch: target asks; no transfer marker or Google request")
            page.locator('[data-consent="denied"]').click()
            page.locator('footer a[href="/privacy"]').click()
            page.wait_for_url(EU + "/privacy")
            snapshot(page, "eu-privacy-denied", receipt)
            page.locator('nav [data-language="hu"]').click()
            page.wait_for_url(HU + "/privacy")
            state = snapshot(page, "hu-privacy-denied", receipt)
            check(state["consent"] == "denied", "HU denial was unexpectedly overwritten")
            page.set_viewport_size({"width": 390, "height": 844})
            page.screenshot(path=str(EVIDENCE / "hu-mobile-privacy.png"), full_page=True)
            check(page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "390px privacy page overflows horizontally")
            receipt["checks"].append("generated HU/EN privacy navigation and 390px HU privacy screenshot: no consent, no horizontal overflow")
            page.goto(EU + "/privacy")
            page.evaluate("""() => { for (const name of ['vj-consent', 'vj-consent-explicit']) {
                document.cookie = name + '=; Path=/; Max-Age=0; Secure; Domain=.vargajoe.eu';
            } window.VJConsent.get(); }""")
            for url in (EU + "/en/", HU + "/hu/index.html", PREVIEW + "/"):
                tag_start, event_start, collect_start = len(network.tags), len(network.events), network.collect_requests
                page.goto(url)
                previous = page.evaluate("key => localStorage.getItem(key)", CONSENT_KEY)
                page.evaluate("key => localStorage.setItem(key, 'granted')", CONSENT_KEY)
                page.reload()
                page.wait_for_timeout(1000)
                state = snapshot(page, "excluded-" + urlsplit(url).netloc + urlsplit(url).path, receipt)
                check(not state["initialized"], "Excluded physical/preview URL initialized analytics")
                check(len(network.tags) == tag_start and len(network.events) == event_start
                      and network.collect_requests == collect_start, "Excluded URL contacted Google")
                page.evaluate("""({key, previous}) => previous === null ? localStorage.removeItem(key) :
                  localStorage.setItem(key, previous)""", {"key": CONSENT_KEY, "previous": previous})
            receipt["checks"].append("physical /en/ and /hu/index.html plus ogygia.netlify.app: excluded even with saved grant")
            check(not errors, f"Browser page errors: {errors}")
            receipt["independentChecksComplete"] = True
            receipt["cspViolations"] = 0
            page.set_viewport_size({"width": 1440, "height": 1050})
            page.goto(EU + "/?email=SYNTHETIC-private-email#SYNTHETIC-private-fragment")
            page.locator('#analytics-consent:not([hidden])').wait_for()
            start = len(network.events)
            page.locator('[data-consent="granted"]').click()
            snapshot(page, "eu-accepted-waiting-for-actual-tag", receipt)
            wait_until(page, lambda: bool(network.views(start) or network.tag_failures()),
                       "Accept did not produce an actual-tag page_view", 30)
            if network.tag_failures():
                raise TagTransportBlocked(json.dumps(network.tag_failures(), ensure_ascii=False))
            # Long enough to detect the delayed automatic duplicate observed in
            # the original integration, rather than inspecting the queue alone.
            page.wait_for_timeout(22000)
            cid = assert_view(network, start, EU, "/", args.measurement_id)
            check(len(network.tags) == 1, "Accept must load the actual Google tag once")
            check(network.tag_responses == [200], "Actual Google library response was not HTTP 200")
            snapshot(page, "eu-accepted-after-22-seconds", receipt)
            receipt["checks"].append("actual Google tag: one sanitized page_view across 22 seconds")

            transferred(page, network, HU, "/", "hu", receipt, cid, args.measurement_id)
            page.screenshot(path=str(EVIDENCE / "hu-desktop-granted.png"), full_page=True)
            transferred(page, network, EU, "/", "en", receipt, cid, args.measurement_id)
            start = len(network.events)
            page.locator('footer a[href="/privacy"]').click()
            page.wait_for_url(EU + "/privacy")
            wait_until(page, lambda: len(network.views(start)) >= 1, "Privacy page_view missing")
            assert_view(network, start, EU, "/privacy", args.measurement_id, cid)
            snapshot(page, "eu-privacy", receipt)
            transferred(page, network, HU, "/privacy", "hu", receipt, cid, args.measurement_id)
            page.set_viewport_size({"width": 390, "height": 844})
            page.screenshot(path=str(EVIDENCE / "hu-mobile-privacy.png"), full_page=True)
            check(page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "390px privacy page overflows horizontally")
            transferred(page, network, EU, "/privacy", "en", receipt, cid, args.measurement_id)
            start = len(network.events)
            page.locator('footer a[href="/"]').click()
            page.wait_for_url(EU + "/")
            wait_until(page, lambda: len(network.views(start)) >= 1, "Returning home page_view missing")
            assert_view(network, start, EU, "/", args.measurement_id, cid)
            snapshot(page, "eu-home-return", receipt)
            receipt["checks"].append("actual bidirectional home/privacy links: separate parent-domain choices; explicit acceptance; no consent export")

            check(page.locator('[data-download]').count() == 5, "Generated page did not contain all five download CTAs")
            metadata = page.locator('[data-download]').evaluate_all("""anchors => anchors.map(a =>
              ({host:new URL(a.href).hostname, platform:a.dataset.platform, version:a.dataset.version}))""")
            for index, item in enumerate(metadata):
                check(item["host"] == "github.com", "Expected a GitHub release download")
                for middle in (False, True):
                    start = len(network.events)
                    actual_link(page, f"[data-download] >> nth={index}", middle)
                    wait_until(page, lambda: len(network.engagement(start)) >= 1, f"Missing download CTA {index} event")
                    events = network.engagement(start)
                    check(len(events) == 1 and events[0]["en"] == "download_click", "Activation did not emit one exact download event")
                    event = events[0]
                    public = {key.removeprefix("ep."): value for key, value in event.items() if key.startswith("ep.")}
                    expected = {"app_name": "ogygia", "lang": "en", "link_host": item["host"]}
                    if item.get("platform"):
                        expected.update(platform=item["platform"], version=item["version"])
                    check(public == expected, f"Unexpected download metadata: {public}")
                    check(not any("SYNTHETIC" in value or ".zip" in value or "SHA256SUMS" in value
                                  for value in event.values()), "A download URL/key/filename leaked into collection")
            receipt["checks"].append("all five generated download CTAs: left and middle click; exact sanitized metadata")

            start = len(network.events)
            page.locator('[data-copy]').first.click()
            page.locator('a[href="../release.json"]').click()
            page.wait_for_url(EU + "/release.json")
            page.go_back()
            page.wait_for_url(EU + "/")
            page.wait_for_timeout(1800)
            check(not network.engagement(start), "Copy/release metadata activation emitted engagement")
            snapshot(page, "eu-copy-release-quiet", receipt)
            receipt["checks"].append("copy/release.json/language links: no engagement events")

            check(not errors, f"Browser page errors: {errors}")
            check(not any("SYNTHETIC" in value or ".zip" in value or "SHA256SUMS" in value
                          for event in network.events for value in event.values()),
                  "A private fixture value, query/fragment, filename or key leaked into collection")
            unexpected = [item for item in network.external_aborts
                          if item["host"] != "github.com" or item["resource"] != "document"]
            check(not unexpected, f"Unexpected external requests: {unexpected}")
            receipt.update(status="passed", actualGoogleTagLoads=len(network.tags),
                           locallyInterceptedCollectRequests=network.collect_requests,
                           collectedEventNames={name: sum(item.get("en") == name for item in network.events)
                                                for name in sorted({event["en"] for event in network.events})},
                           clientIdSha256=hashlib.sha256(cid.encode()).hexdigest(),
                           clientIdPreserved=True, cspViolations=0, pageErrors=errors,
                           allCollectRequestsFulfilledLocally=True, actualTagDependentChecks="passed")
        except Exception as error:
            receipt["failure"] = f"{type(error).__name__}: {error}"
            if isinstance(error, TagTransportBlocked):
                receipt["status"] = "blocked"
                receipt["actualTagDependentChecks"] = "blocked: actual tag page_view/cid/accepted transfer/download payloads"
            raise
        finally:
            try:
                receipt["lastPageOnExit"] = page.evaluate("""() => ({...window.__analyticsProbe,
                  url:location.href, queued:JSON.parse(JSON.stringify(Array.from(window.dataLayer || [], value => Array.from(value))))})""")
            except Exception:
                pass
            receipt["networkOnExit"] = {"tagLoads": len(network.tags), "collectRequests": network.collect_requests,
                                        "events": network.events, "abortedExternal": network.external_aborts,
                                        "tagResponses": network.tag_responses,
                                        "requestFailures": network.request_failures}
            receipt["pageErrors"] = errors
            receipt["actualGoogleTagAttempts"] = len(network.tags)
            receipt["actualGoogleTagLoads"] = sum(status == 200 for status in network.tag_responses)
            receipt["locallyInterceptedCollectRequests"] = network.collect_requests
            (EVIDENCE / "browser-receipt.json").write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(json.dumps({"phase": "closing-disposable-browser", "events": len(network.events)}), flush=True)
            # Closing through CDP also handles Edge instances whose failed
            # subresource requests can leave context.close waiting indefinitely.
            try:
                browser.new_browser_cdp_session().send("Browser.close")
            except Exception:
                if browser.is_connected():
                    raise
            receipt["browserShutdown"] = "closed via CDP"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--measurement-id", default=os.environ.get("GA4_MEASUREMENT_ID"))
    parser.add_argument("--channel", default="msedge")
    args = parser.parse_args()
    if not re.fullmatch(r"G-[A-Z0-9]{4,20}", args.measurement_id or ""):
        parser.error("Pass the authorized measurement ID via --measurement-id or GA4_MEASUREMENT_ID")
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    receipt = {"status": "failed", "measurementId": args.measurement_id,
               "browser": args.channel, "generatedFixture": str(FIXTURE),
               "publicDeployment": False, "productionVerified": False, "ga4IngestionVerified": False,
               "tagTransport": "ordinary browser HTTPS", "collectRequestsForwarded": 0,
               "actualTagDependentChecks": "pending: page_view/cid/accepted transfer/download payloads"}
    try:
        subprocess.run(["node", str(ROOT / "scripts" / "prepare_website_analytics_fixture.mjs"),
                        "--measurement-id", args.measurement_id], cwd=ROOT, check=True,
                       stdout=subprocess.PIPE, text=True)
        run(args, receipt)
    except Exception as error:
        receipt["failure"] = f"{type(error).__name__}: {error}"
    destination = EVIDENCE / "browser-receipt.json"
    destination.write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in receipt.items() if key not in {"pages", "networkOnExit", "lastPageOnExit"}},
                     ensure_ascii=False))
    print(f"Receipt: {destination}")
    return 0 if receipt["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
