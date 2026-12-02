#!/usr/bin/env python3
"""recollfox — Export Firefox browsing history for Recoll web indexing.
Runs from cron every minute; only exports new entries since last run.
Silent unless --verbose is given (or something goes wrong), so cron stays quiet.
"""

import argparse
import configparser
import fcntl
import hashlib
import html
import ipaddress
import os
import re
import signal
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

RECOLL_WEBQUEUE = os.environ.get("RECOLL_WEBQUEUE", os.path.expanduser("~/.recollweb/ToIndex"))
STATE_FILE = os.path.expanduser("~/.local/share/recollfox/last_visit_date")
# Page fetching: cron runs every minute, so keep each run small.
FETCH_LIMIT = int(os.environ.get("RECOLLFOX_FETCH_MAX", "20"))  # page fetches per run, 0 = never fetch
FETCH_TIMEOUT = 5  # seconds a server may stay silent
FETCH_DEADLINE = 20  # seconds per page in total
FETCH_MAX_BYTES = 512 * 1024  # read at most this much of each page
META_CHARSET = re.compile(rb"<meta[^>]+charset", re.I)
# Put in front of every stored page: opened in a browser, the copy runs no scripts,
# shows no frames and makes no requests.
CSP = (
    b'<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
    b"style-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'\">"
)
# Ignore history older than this many days (0 = no limit); keeps the first backfill short.
MAX_AGE_DAYS = int(os.environ.get("RECOLLFOX_DAYS", "0"))
FIREFOX_DIRS = [
    os.path.expanduser("~/Library/Application Support/Firefox"),  # macOS
    os.path.expanduser("~/.mozilla/firefox"),  # Linux
    os.path.expanduser("~/snap/firefox/common/.mozilla/firefox"),  # Ubuntu snap
    os.path.expanduser("~/.var/app/org.mozilla.firefox/.mozilla/firefox"),  # Flatpak
    os.path.expanduser("~/.var/app/org.mozilla.firefox/config/mozilla/firefox"),  # Flatpak
]


def find_default_profile():
    """Find Firefox's default profile by parsing profiles.ini."""
    for firefox_dir in FIREFOX_DIRS:
        ini_path = os.path.join(firefox_dir, "profiles.ini")
        if not os.path.isfile(ini_path):
            continue

        cfg = configparser.ConfigParser()
        cfg.read(ini_path)

        # Install* sections have the actively used default profile
        for section in cfg.sections():
            if section.startswith("Install") and cfg.has_option(section, "Default"):
                path = cfg.get(section, "Default")
                if not os.path.isabs(path):
                    path = os.path.join(firefox_dir, path)
                db = os.path.join(path, "places.sqlite")
                if os.path.isfile(db):
                    return db

        # Fallback: look for a Profile section with Default=1
        for section in cfg.sections():
            if section.startswith("Profile") and cfg.get(section, "Default", fallback="") == "1":
                path = cfg.get(section, "Path")
                if not os.path.isabs(path):
                    path = os.path.join(firefox_dir, path)
                db = os.path.join(path, "places.sqlite")
                if os.path.isfile(db):
                    return db

    return None


def online():
    """True if there is a route to the internet. Connecting a UDP socket sends nothing,
    it only asks the kernel for a route."""
    for family, addr in ((socket.AF_INET, "1.1.1.1"), (socket.AF_INET6, "2606:4700:4700::1111")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect((addr, 53))
            return True
        except OSError:
            pass
    return False


def is_fetchable(url):
    """True for an http(s) URL whose host resolves exclusively to public addresses,
    False for any other URL, None if the host does not resolve."""
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith((".local", ".localhost", ".internal")):
        return False
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except UnicodeError:  # not a valid host name
        return False
    except OSError:
        return None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:  # private, loopback, link-local, multicast, reserved, ...
            return False
    return bool(infos)


class PublicOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """Re-check every redirect target, so a public URL cannot bounce into the LAN."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_fetchable(newurl):
            raise urllib.error.URLError(f"redirect to non-public address refused: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(PublicOnlyRedirect)


def _deadline(signum, frame):
    raise TimeoutError("page took too long")


def fetch_html(url):
    """Download a page and return its HTML as bytes, or None on any failure.
    The page is kept as-is behind a Content-Security-Policy tag: Recoll extracts the text
    itself and shows the HTML in previews.
    The caller must check is_fetchable(url) first."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; recollfox)", "Accept": "text/html"},
    )
    signal.signal(signal.SIGALRM, _deadline)
    try:
        signal.alarm(FETCH_DEADLINE)  # FETCH_TIMEOUT alone lets a slow trickle go on forever
        with OPENER.open(req, timeout=FETCH_TIMEOUT) as resp:
            if "html" not in resp.headers.get_content_type():
                return None
            if resp.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
                return None  # compressed although we did not ask for it
            raw = resp.read(FETCH_MAX_BYTES)
            charset = resp.headers.get_content_charset()
    except Exception:
        return None
    finally:
        signal.alarm(0)
    if not raw.strip():
        return None
    # A charset that is only in the HTTP header would get lost: store such a page as UTF-8.
    if charset and not META_CHARSET.search(raw):
        try:
            raw = b'<meta charset="utf-8">' + raw.decode(charset, "replace").encode()
        except LookupError:
            pass
    return CSP + raw


def parse_args():
    ap = argparse.ArgumentParser(description="Export Firefox history into Recoll's web queue.")
    ap.add_argument("-v", "--verbose", action="store_true", help="print a summary of each run")
    ap.add_argument(
        "-d", "--days", type=int, default=MAX_AGE_DAYS, metavar="N",
        help="skip history older than N days, 0 = no limit (default: $RECOLLFOX_DAYS or 0)",
    )
    return ap.parse_args()


def main():
    args = parse_args()
    places_db = find_default_profile()
    if not places_db:
        print("No Firefox profile found", file=sys.stderr)
        sys.exit(1)

    os.makedirs(RECOLL_WEBQUEUE, exist_ok=True)
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)

    # Skip this run if the previous one is still fetching pages
    lock = open(STATE_FILE + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if args.verbose:
            print("Previous run still in progress")
        return

    if FETCH_LIMIT > 0 and not online():
        if args.verbose:
            print("Offline, nothing exported")
        return  # entries exported now would never get their page text

    # Read last exported timestamp (Firefox uses microseconds since epoch)
    last_ts = 0
    try:
        with open(STATE_FILE) as f:
            last_ts = int(f.read().strip())
    except (FileNotFoundError, ValueError):
        pass
    since = last_ts
    if args.days > 0:
        since = max(since, int((time.time() - args.days * 86400) * 1_000_000))

    conn = sqlite3.connect(f"file:{places_db}?immutable=1", uri=True)
    conn.text_factory = lambda b: b.decode("utf-8", "replace")
    rows = conn.execute(
        "SELECT url, COALESCE(title,''), last_visit_date, COALESCE(description,'')"
        " FROM moz_places"
        " WHERE last_visit_date > ? AND hidden = 0 AND url NOT LIKE 'place:%'"
        " ORDER BY last_visit_date ASC",
        (since,),
    ).fetchall()
    conn.close()

    count = fetches = fetched = 0
    left = len(rows)
    max_ts = last_ts  # every entry up to this timestamp is exported
    todo_ts = None  # timestamp of the entry being worked on
    try:
        for url, title, visit_date, description in rows:
            todo_ts = visit_date
            if not url:
                left -= 1
                continue
            page = None
            fetchable = FETCH_LIMIT > 0 and is_fetchable(url)
            if fetchable is not False:  # needs the network; a failed lookup counts as a fetch
                # Entries sharing a timestamp stay together: the next run starts after max_ts
                if fetches >= FETCH_LIMIT and visit_date > max_ts:
                    break  # the rest is picked up on the next run
                fetches += 1
                if fetchable:
                    page = fetch_html(url)
                if page is None and not online():
                    break  # the network went away, try again on the next run
                fetched += page is not None
            h = hashlib.md5(url.encode()).hexdigest()

            # Recoll web queue format: paired files in the queue directory.
            # _<hash> = metadata dot file  (url, hit type, mime type, then t:key = value)
            # <hash>  = content file       (the page's HTML, or a stub with title and description)

            with open(os.path.join(RECOLL_WEBQUEUE, f"_{h}"), "w") as f:
                f.write(f"{url}\nWebHistory\ntext/html\nt:title = {title}\n")

            if page is None:
                t, d, u = html.escape(title), html.escape(description), html.escape(url)
                page = (
                    f"<html><head><meta charset=\"utf-8\"><title>{t}</title></head>"
                    f"<body><h1>{t}</h1><p>{d}</p><a href=\"{u}\">{u}</a></body></html>\n"
                ).encode()
            with open(os.path.join(RECOLL_WEBQUEUE, h), "wb") as f:
                f.write(page)

            max_ts = visit_date
            count += 1
            left -= 1
        else:
            todo_ts = None
    finally:
        # Stopped inside a group of entries with the same timestamp: redo that group next time
        if todo_ts is not None:
            max_ts = min(max_ts, todo_ts - 1)
        if max_ts > last_ts:
            with open(STATE_FILE, "w") as f:
                f.write(str(max_ts))

    if args.verbose:
        print(f"Exported {count} entries ({fetched}/{fetches} pages fetched) to {RECOLL_WEBQUEUE}"
              + (f", {left} left for the next runs" if left else ""))


if __name__ == "__main__":
    main()
