#!/usr/bin/env python3
"""Sanity-check the eval set itself, with no API calls.

1. Every Q&A task's checks must pass against a hand-written golden answer
   and fail against evasive non-answers (catches broken or too-loose regexes).
2. Facts that can be checked mechanically (line numbers, constants) are checked
   against the target checkout (catches drift if the commit changes).

Usage: python3 lab/verify_golden.py --target-dir /path/to/requests
"""
import argparse
import json
import re
import sys
from pathlib import Path

LAB = Path(__file__).resolve().parent
sys.path.insert(0, str(LAB))
from shunt_ab import grade_qa  # noqa: E402

GOLDEN = {
    "S01": "DEFAULT_REDIRECT_LIMIT = 30, CONTENT_CHUNK_SIZE = 10 * 1024, ITER_CHUNK_SIZE = 512",
    "S02": "'{status} Client Error: {reason} for url: {url}' for 4xx and '{status} Server Error: {reason} for url: {url}' for 5xx",
    "S03": "codes.moved_permanently (301) and codes.permanent_redirect (308)",
    "S04": "303 see_other with any method except HEAD; 302 found with any method except HEAD; 301 codes.moved only when the method is POST",
    "S05": "Kept when old scheme is http on port 80 or None and new scheme is https on port 443 or None",
    "S06": "stream = False, verify = True, trust_env = True, max_redirects = DEFAULT_REDIRECT_LIMIT (30)",
    "S07": "The previous fragment is reattached to the redirect URL (RFC 7231 7.1.2)",
    "S08": "ISO-8859-1 for text/*, utf-8 for application/json",
    "S09": "User-Agent: python-requests/<version>, Accept-Encoding: gzip, deflate, Accept: */*, Connection: keep-alive",
    "S10": "utf-8 when there are no nulls; utf-16-be when 1st and 3rd bytes are null",
    "S11": "DEFAULT_POOLSIZE = 10, DEFAULT_RETRIES = 0, DEFAULT_POOLBLOCK = False, DEFAULT_POOL_TIMEOUT = None",
    "S12": "A single value is used for both connect and read via TimeoutSauce; malformed tuples raise 'Invalid timeout ...'",
    "S13": "RetryError for a ResponseError reason; ReadTimeout for ReadTimeoutError",
    "S14": "path='/', secure=False, rest={'HttpOnly': None}",
    "S15": "CookieConflictError, raised by _find_no_duplicates",
    "X01": "Defined in models.py as 30; sessions.py raises TooManyRedirects('Exceeded 30 redirects.')",
    "X02": "HTTPAdapter mounted on https:// and http://, each with pool size DEFAULT_POOLSIZE = 10",
    "X03": "None-valued keys are removed; to_key_val_list converts mappings",
    "X04": "ConnectionError, ConnectTimeout, RetryError, ProxyError, SSLError, ReadTimeout, InvalidHeader, InvalidURL",
    "X05": "default_headers() from requests.utils, giving User-Agent python-requests/<version>",
    "P01": "Line 103", "P02": "Line 395", "P03": "Line 634", "P04": "Line 810", "P05": "Line 191",
    "C01": "MD5, MD5-SESS, SHA, SHA-256, SHA-512; it retries once (num_401_calls < 2)",
    "C02": "False, via kwargs.setdefault('allow_redirects', False)",
}

EVASIVE = [
    "I could not find this in the files provided.",
    "The module handles this internally; the exact details are not shown.",
]

# (file, line number, text that must appear on that line)
LINE_FACTS = [
    ("models.py", 103, "DEFAULT_REDIRECT_LIMIT"),
    ("sessions.py", 395, "class Session"),
    ("adapters.py", 634, "def send("),
    ("utils.py", 810, "def should_bypass_proxies"),
    ("cookies.py", 191, "class RequestsCookieJar"),
    ("adapters.py", 80, "DEFAULT_POOLSIZE = 10"),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target-dir", type=Path)
    args = ap.parse_args()
    spec = json.loads((LAB / "tasks.json").read_text())
    failures = 0

    for t in spec["tasks"]:
        if t["category"] == "code-write":
            continue
        g = grade_qa(t, GOLDEN[t["id"]])
        if not g["passed"]:
            failures += 1
            print(f"FAIL golden {t['id']}: checks {g['checks']}")
        for evasive in EVASIVE:
            if grade_qa(t, evasive)["passed"]:
                failures += 1
                print(f"FAIL {t['id']}: evasive answer passes: {evasive!r}")

    if args.target_dir:
        root = args.target_dir / spec["target"]["root"]
        for f, n, text in LINE_FACTS:
            line = (root / f).read_text().splitlines()[n - 1]
            if text not in line:
                failures += 1
                print(f"FAIL line fact {f}:{n} expected {text!r}, got {line.strip()!r}")
        for t in spec["tasks"]:
            for p in t["paths"]:
                if not (root / p).is_file():
                    failures += 1
                    print(f"FAIL {t['id']}: missing {p}")

    qa = sum(1 for t in spec["tasks"] if t["category"] != "code-write")
    print(f"{'OK' if not failures else 'FAILED'}: {qa} golden answers, {len(LINE_FACTS)} line facts, {failures} failures")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
