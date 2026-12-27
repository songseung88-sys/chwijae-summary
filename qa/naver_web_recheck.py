"""Focused read-only regression for previously flagged public web results.

The keys are from the pilot's own public search logs (52032826571, 52033581153).
No archive records, article text, author names, private hashes or target URLs.
Use a case only if it is independently rediscovered by the normal search.
"""
from datetime import date
import re
from unittest.mock import patch
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from naver_web.core import SearchError
from naver_web.rolling import emit, search
from qa.naver_web_shadow import PublicSession, verify

CASES = {
    "2026-12-23": {
        "2": "u:45d5c7e7636b40f7d63f2241a3bc01cc",
        "27": "u:b2fa227ac9b21bece5776f7145874052",
        "39": "u:5c2c7876569cfbe3a5dcf3517005c1a6",
        "44": "u:f6ed84772bfc397ae0ad3c29ed1cde4f",
        "46": "u:3654279e76a8755c54e2f484624c3153",
        "49": "u:db45bb086785407ad02d733f4b3da120",
        "60": "u:fb86bd97f11605ff83c7c7b7186969b3",
        "62": "u:2dd6ecd1c88aa1a4d046f2f587841c80",
        "85": "u:87993b886ee0beac19e47181c1a4a280",
        "96": "u:1c7a22740bac2de91128ad379efa7d42",
        "98": "u:cff72f4aa3b705e8e8e6b66b2dd922d3",
        "103": "u:36196bf55bc2a7f633a074bfa4ff38ae",
        "104": "u:3e567bde486a6c1d0a260ff1dd99d2f7",
        "149": "u:cc93ef9da226f26262732b349c0b863d",
        "158": "u:35e29554d6fba7024d9fa684abf71824",
        "173": "u:a3ff1d29cb2c14b11ada9dbbb9c3aa0c",
        "177": "u:c29e1453d280c1616068c71606439bf0",
        "179": "u:315f6a649fc1f14e1c32a9d47efa7c4b",
        "184": "u:82e2a13a1bcf68247b1580cefd0250c8",
        "185": "u:5769e095490eea2fd883a3f6ca294f96"
    },
    "2026-12-27": {
        "1": "u:905c23ef79492940419f0e27c7274ec7",
        "9": "u:575b8ffb95f6058109b3d8d19e7df988",
        "11": "u:4759f5ab542dda9728109cbf555c207c",
        "12": "u:cfa6724995b64e051202f5bf769375ea",
        "13": "u:6166a483ebd0f073875349baa40cc4e8",
        "18": "u:1ba8ab1648b49d0ac270407bfc557948",
        "19": "u:bde0420750c08bc7b42561bf3fdef2ab",
        "20": "u:1273381a5062fb05c5cbc99d393e7fae"
    }
}


def clues(response):
    """Return CSS locations and signal types, never values from an article."""
    soup = BeautifulSoup(response.text, "html.parser")
    out = {"date": [], "author": []}
    for node in soup.find_all(["div", "span", "em", "a", "p", "small", "strong",
                               "time", "dd", "dt", "li", "b", "td"]):
        if node.find_parent(["script", "template", "noscript", "footer", "aside", "nav"]):
            continue
        if node.find_parent(id="gnb_lst"):
            continue
        text = " ".join(node.stripped_strings)
        if not text or len(text) > 120:
            continue
        if re.search(r"20\d\d[./년 -]\s*\d{1,2}[./월 -]\s*\d{1,2}.{0,12}\d{1,2}:\d\d", text):
            kind = "date"
        elif re.search(r"[가-힣]{2,4}\s*기자|@[a-z.]+\.", text):
            kind = "author"
        else:
            continue
        if len(out[kind]) >= 5 or any(" ".join(n.stripped_strings) == text for n in node.find_all(recursive=False)):
            continue
        def css(tag):
            names = [c for c in tag.get("class", []) if re.fullmatch("[a-zA-Z_-]{2,48}", c)]
            ident = tag.get("id", "")
            return tag.name + ("#"+ident if re.fullmatch("[a-zA-Z_-]{2,48}", ident) else "") + "".join("."+s for s in names[:1])
        label = next((s for s in ("입력","승인","등록","수정","발행","기자명","기자","@") if s in text), "-")
        shape = re.sub(r"[\w.+-]+@[\w.-]+", "@", text[:80])
        shape = re.sub(r"[가-힣]", "K", re.sub(r"\d", "d", shape))
        shape = re.sub(r"[^Kd@. /:()|-]", "_", shape)
        out[kind].append([css(node.parent), css(node), label, shape])
    return out


def recheck(day):
    report, groups = search(day)
    if report["state"] != "complete":
        raise SearchError("incomplete_search")
    cases = CASES[str(day)]
    indices = {i: name for name, key in cases.items() for i, keys in enumerate(report["union_keys"]) if key in keys}
    if not indices:
        raise SearchError("sample_missing")
    details = []
    base = PublicSession.publication
    def observe(session, parsed, naver=False):
        stamp = base(session, parsed, naver)
        if session.responses:
            resp = session.responses[-1]
            source = "naver" if naver else "original"
            trace = {"source": source, "time": bool(stamp), "reporter": bool(parsed.get("reporters")),
                     "body": bool(parsed.get("phrase_count"))}
            if naver and not parsed.get("reporters"):
                lead = parsed.get("signed_lead", "")
                trace["signature"] = dict(
                    dateline=bool(re.search(r"뉴스1\s*\)", lead)),
                    byline=bool(re.search(r"[가-힣]{2,4}\s*기자", lead)),
                    before_equals=bool(re.search(r"기자\s*=", lead)),
                    header="media_end_head_journalist_name" in resp.text,
                    email=bool(re.search(r"@news1\.kr", resp.text)),
                    position=next((i for i, s in enumerate(lead.splitlines()) if "뉴스1" in s), None))
            if not stamp or not parsed.get("reporters") or "newstomato.com" in (urlsplit(resp.url).hostname or ""):
                trace["clues"] = clues(resp)
            details.append(trace)
        return stamp
    with patch.object(PublicSession, "publication", observe):
        for i, name in indices.items():
            details.clear()
            result = verify(report, groups, day, selected=[i])
            emit("CASE", dict(day=str(day), index=name, accepted=result["accepted"],
                              reporter=result["reporters_found"], pending=result["pending"],
                              source=result["body_sources"], checks=details,
                              pub=result["publisher_checks"], nav=result["naver_checks"],
                              retry=result["transport_retries"], recovered=result["recovered_after_retry"],
                              render=result["render_counts"]))
    emit("RECHECK", dict(day=str(day), recovered=len(indices), planned=len(cases),
                         missing=sorted(set(cases)-set(indices.values()))))


if __name__ == "__main__":
    for key in CASES:
        recheck(date.fromisoformat(key))
