"""One-process read-only rehearsal. No production client, datastore or API credentials.

Use the exact collector functions. Substitute the candidate source, cached parser
responses and an in-memory sink in this QA process only. Never log article content.
"""
from collections import Counter
from contextlib import redirect_stdout
from datetime import datetime
import io
import ipaddress
import socket
import time
from unittest.mock import patch
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
import requests

from collector import main as collector
from naver_web.adapter import labeled_time, prepare, timestamp
from naver_web.core import KST, SearchError, original_key
from qa.test_collector_run_reliability import FakeDB


class PublicSession(requests.Session):
    """Restrict parser requests, including redirects, to the public web."""
    def __init__(self):
        super().__init__()
        self.headers.update(collector.session.headers)
        self.trust_env = False
        self.responses = []
        self.blocked = False
        self.hooks["response"].append(self.observe)

    def send(self, request, **kwargs):
        u = urlsplit(request.url)
        host = u.hostname or ""
        if (request.method != "GET" or u.scheme not in ("http", "https")
                or u.port not in (None, 80, 443) or u.username or u.password
                or host.endswith((".googleapis.com", ".ntruss.com", ".internal"))
                or host in ("search.naver.com", "metadata.google.internal")
                or self.blocked):
            raise requests.RequestException("unapproved destination")
        answers = socket.getaddrinfo(host, u.port or 443, type=socket.SOCK_STREAM)
        if not answers or any(not ipaddress.ip_address(a[4][0]).is_global for a in answers):
            raise requests.RequestException("nonpublic destination")
        return super().send(request, **kwargs)

    def observe(self, response, **_):
        host = urlsplit(response.url).hostname or ""
        if host == "naver.com" or host.endswith(".naver.com"):
            if (response.status_code in (401, 403, 429) or host == "nid.naver.com"
                    or b"captcha.naver.com" in response.content[:20000].lower()):
                self.blocked = True
                raise requests.RequestException("access restricted")
        if response.status_code == 200:
            self.responses.append(response)

    def publication(self, parsed, naver=False):
        metadata = parsed.get("published_at")
        if not self.responses:
            return metadata
        response = self.responses[-1]
        if (not naver and timestamp(metadata)
                and urlsplit(response.url).hostname not in ("www.chosun.com", "chosun.com",
                                                             "www.kukinews.com", "kukinews.com")):
            return metadata
        soup = BeautifulSoup(response.text, "html.parser")
        shown = labeled_time(soup, response.url)
        if shown:
            return shown
        if timestamp(metadata):
            return metadata
        if naver:
            stamp = soup.select_one("._ARTICLE_DATE_TIME[data-date-time]")
            if stamp:
                return stamp["data-date-time"]
        for selector, attr in (('meta[property="article:published_time"]', "content"),
                               ('meta[name="datePublished"]', "content"),
                               ('meta[property="og:article:published_time"]', "content"),
                               ('time[itemprop="datePublished"]', "datetime")):
            node = soup.select_one(selector)
            if node and timestamp(node.get(attr)):
                return node.get(attr)
        return None


def replay(candidates, day, originals, copies):
    # This function has no live DB argument or persistence mode. A second call
    # to either parser during the replay can only read from the local caches.
    db = FakeDB()
    def skip(*_args):
        pass

    with patch.multiple(collector,
                        backfill_subjectless_once=skip,
                        backfill_subjectless_candidates_batch=skip,
                        repair_etoday_reporters_once=skip,
                        collect_target_candidates=lambda *_: (candidates, list(collector.TARGET_SEARCH_QUERIES)),
                        parse_original=originals.__getitem__, parse_naver=copies.__getitem__), \
            patch.object(collector.firestore, "Client", side_effect=AssertionError("No cloud writes")), \
            patch.object(collector, "fetch_candidates", side_effect=AssertionError("No API")), \
            redirect_stdout(io.StringIO()):
        collector.collect_job(db, db.run_ref, datetime.combine(day, datetime.min.time(), KST),
                              None, None, True, len(candidates))
    docs = [x.data for x in db.docs.values() if x.data is not None]
    if len(docs) != len(candidates):
        raise SearchError("legacy_document_id_collision")
    accepted = [d for d in docs if d["status"] == "accepted"]
    return dict(processed=len(docs), accepted=len(accepted),
                rejected=len(docs)-len(accepted),
                reporters_found=sum(bool(d["reporters_resolved"]) for d in accepted),
                missing_reporter_indices=[c["observation_index"] for c in candidates
                                          if not db.docs[collector.doc_id(c["original_url"])].data["reporters_resolved"]],
                by_source=dict(Counter(d["final_source"] for d in docs)),
                phrase_totals=[sum(d["phrase_counts"][p] for d in accepted)
                               for p in collector.TARGET_PHRASES])


def verify(report, groups, day):
    started = time.monotonic()
    originals, copies = {}, {}
    with PublicSession() as session, patch.object(collector, "session", session):
        def parse(fn, url, is_naver=False):
            session.responses.clear()
            result = fn(url)
            if session.blocked:
                raise SearchError("access_restricted")
            return result, session.publication(result, is_naver)

        def resolve(url, nav):
            source, published = parse(collector.parse_original, url)
            originals[original_key(url)] = source
            sent = None
            if nav:
                copy, sent = parse(collector.parse_naver, nav, True)
                copies[nav] = copy
            time.sleep(0.5)
            return published, sent

        candidates, pending = prepare(report, groups, day, resolve)
    result = replay(candidates, day, originals, copies)
    result.update(state="needs_review" if pending or result["rejected"] else "complete",
                  pending=dict(Counter(reason for _, reason in pending)),
                  pending_indices=[i for i, _ in pending],
                  clock_sources=dict(Counter(c["time_source"] for c in candidates)),
                  seconds=round(time.monotonic()-started, 2))
    return result


if __name__ == "__main__":
    from naver_web.__main__ import main
    raise SystemExit(main(verify))
