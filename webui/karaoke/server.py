#!/usr/bin/env python3
"""RiffHound karaoke library server.

Serves one or more folders of tracks over HTTP so that the karaoke client --
or a phone on a music stand, or curl -- can list them, search them, and play
them without touching the filesystem.  A track is a media file; the beatmap is
the .txt of the same stem beside it, and is optional.

    ./server.py                         the current folder, here and for the whole room
    ./server.py ~/Music/practice ~/Music/setlist
    ./server.py --local                 the current folder, this machine only
    ./server.py --port 9000 --host 10.0.0.5 ~/Music

The page is served from this same directory, so the client it hands out is
same-origin with the API it then calls: no CORS to arrange, no file:// limits,
and the browser's own cache does the caching.

Endpoints
---------
GET /                        the karaoke page
GET /api/hello               { riffhound, name, roots, tracks } -- the handshake
GET /api/tracks[?q=][&list=] { tracks: [...], lists: [...] }, filtered by a
                             subsequence match on q, or to the tracks of a list
GET /api/lists               { lists: [...] } -- the lists alone
GET /api/resolve?path=ABS    the id of that file, as text/plain (404 if unknown)
GET /media/<id>              the audio, with Range and ETag
GET /chart/<id>              the beatmap .txt, with ETag
GET /api/backgrounds         { backgrounds: [name, ...] } -- what is in backgrounds/
GET /backgrounds/<name>      one of those, with ETag
GET /vendor/<path>           third-party code the page loads on demand, with ETag
GET /api/stems/<id>          { state, available, ... } -- the track's stems:
                             state "none", "queued" (position), "running"
                             (progress 0..1, status), "ready" (stems: [name]),
                             or "failed" (error)
POST /api/stems/<id>         separate it, if it is not already; answers as GET
GET /stems/<id>/<name>       one stem (mp3, or wav mid-compression), with Range

A list is a file named list-<Name>.txt anywhere under a root: one track per
line, by name, and the lines are the order.  A setlist for Friday, the hymns
for a service, the twelve you are working up -- anything you would write on a
piece of paper and tape to the stand.  A line names a track by its title, its
file name with or without the extension, or its path under the root; case,
and the difference between spaces, dashes and underscores, do not count.  A
line that names nothing in the library is reported back as missing rather than
dropped, because a setlist with a typo in it should say so before the gig.
Blank lines and lines starting with # are ignored.

Backgrounds are animations the page can play behind the display: whatever
.gif or .webp files sit in backgrounds/ beside the page.  They belong to the
page rather than to the library, so they are not under any root and no root
can shadow them.  At startup the server also writes their names into
backgrounds/list.js, for pages opened off the disk that cannot ask it.

Folders that are not part of the library -- originals/, stems/, anything whose
contents mirror what is already there -- are left out two ways: a .riffignore
file inside the folder, which travels with the library and so holds for every
client and every way of starting the server, or --exclude on the command line
for someone who would rather not write to the library at all.  Hidden files and
folders are always skipped.

An id is "<root index>/<path under that root, without extension>", which is
readable, debuggable, and stable as long as the file stays where it is.  It is
deliberately not a content hash: hashing every file to list a folder is a cost
with no payer yet, and swapping it in later changes this one function plus the
ETags, not the protocol.

Stems are separated by beatmapper's own tool (beatmapper/scripts/stems.py,
--stems-tool to point elsewhere), one track at a time on a worker thread, and
live in beatmapper's cache (~/.cache/beatmapper/stems), keyed on the track's
path, size and mtime: a track the beatmapper has separated is ready here
without a second pass, and the other way round.  Nothing about them is kept
in the library.

Caching is the boring kind on purpose.  Every file response carries an ETag of
its size and mtime and honours If-None-Match, so a reload costs one 304 per
file and the client stores nothing it has to invalidate.  Content-hash ids
would let a client keep a copy across renames and edits; that is the
conversation this leaves room for rather than pre-empts.
"""

import argparse
import fnmatch
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

# Ordered, because the order is a preference: two files with the same stem are
# one track -- song.mp3 and song.m4a are the same song, not two of them -- and
# the one served should be the same one every time rather than whichever the
# directory walk happened to reach last.
MEDIA_EXT = (".mp3", ".m4a", ".ogg", ".webm", ".flac", ".wav",
             ".mp4", ".m4v", ".mov")
RESCAN_AFTER = 5.0          # seconds; a listing this stale is re-walked
PAGE = "v0.4.html"
LIST_RE = re.compile(r"^list-(.+)\.txt$", re.I)   # list-Friday.txt names "Friday"
BACKGROUND_EXT = (".gif", ".webp")   # what an <img> will animate

# A folder holding this file is not part of the library.  A library that keeps
# its untouched copies in originals/ has every track twice -- once to play and
# once that is not for playing -- and no amount of looking at the names can tell
# which is which.  The marker travels with the folder, so it holds for every
# client and every way of starting the server; --exclude is the same rule for
# someone who would rather not write to the library at all.
IGNORE_FILE = ".riffignore"


# --- charts ---------------------------------------------------------------

# Memoised on (size, mtime): the chart being edited next door is re-read, the
# other four hundred are not.  Without this a listing walks every sidecar every
# five seconds, which is the kind of cost that only shows up on someone else's
# library.
_flags = {}


def chart_flags(path):
    """What kinds of annotation a chart carries.

    So that a client can filter a listing -- "only tracks I have beatmapped" --
    without fetching every chart in it.  The keywords are the ones in
    format-spec.md; a reader that does not know an event ignores it, which is
    why an unknown line counts for nothing rather than for something.
    """
    try:
        st = path.stat()
    except OSError:
        return {"beats": False, "chords": False, "lyrics": False, "loops": False,
                "melody": False, "trade": False}

    key = (str(path), st.st_size, st.st_mtime_ns)
    hit = _flags.get(str(path))
    if hit and hit[0] == key:
        return hit[1]

    has = {"beats": False, "chords": False, "lyrics": False, "loops": False,
           "melody": False, "trade": False}
    roles = set()
    try:
        with path.open("r", errors="replace") as f:
            for line in f:
                line = re.sub(r"(^|[ \t])#.*", "", line).strip()
                parts = line.split(None, 2)
                if len(parts) < 3:
                    continue
                tok = parts[2].split(None, 1)[0]
                if tok in ("B", "BM") or tok.startswith(("Bx", "BMx")):
                    has["beats"] = True
                elif tok in ("chord:", "chords:"):
                    has["chords"] = True
                elif tok in ("lyric:", "lyric"):
                    has["lyrics"] = True
                elif tok.startswith("loop:"):
                    has["loops"] = True
                elif tok == "voice:":
                    has["melody"] = True
                elif tok.rstrip(":") in ("licks", "backing"):
                    # Trading needs both halves; one alone is just a mark.
                    roles.add(tok.rstrip(":"))
                    has["trade"] = len(roles) == 2
                if all(has.values()):
                    break
    except OSError:
        pass

    _flags[str(path)] = (key, has)
    return has


# --- the library ----------------------------------------------------------

class Library:
    """The roots, walked on demand and remembered for a few seconds.

    Rescanning per request keeps the listing honest while you are editing
    charts next door, which is the whole point of running this beside the
    beatmapper; caching it for RESCAN_AFTER keeps a phone hammering the search
    box from walking the disk once per keystroke.
    """

    def __init__(self, roots, exclude=()):
        self.roots = dedupe_roots(Path(r).expanduser().resolve() for r in roots)
        self.exclude = list(exclude)
        self.lock = threading.Lock()
        self.tracks = {}        # id -> dict
        self.lists = []         # dicts, in walk order
        self.by_path = {}       # resolved media path -> id
        self.scanned = 0.0

    def skip(self, root, d):
        """Is this folder outside the library?"""
        if d.name.startswith("."):
            return True
        if (d / IGNORE_FILE).is_file():
            return True
        rel = d.relative_to(root).as_posix()
        return any(fnmatch.fnmatch(d.name, g) or fnmatch.fnmatch(rel, g)
                   for g in self.exclude)

    def scan(self, force=False):
        with self.lock:
            if not force and time.time() - self.scanned < RESCAN_AFTER:
                return
            tracks, by_path, found = {}, {}, []
            for i, root in enumerate(self.roots):
                for dirpath, dirnames, filenames in os.walk(root):
                    here = Path(dirpath)
                    # Pruned in place, so os.walk does not descend into it: an
                    # excluded tree costs one readdir rather than a walk of
                    # everything underneath.
                    dirnames[:] = sorted(d for d in dirnames
                                         if not self.skip(root, here / d))
                    for name in sorted(filenames):
                        if name.startswith("."):
                            continue
                        path = here / name
                        if LIST_RE.match(name):
                            # Resolved once the walk is done, because a list may
                            # name a track the walk has not reached yet.
                            found.append((i, root, path))
                            continue
                        if path.suffix.lower() not in MEDIA_EXT:
                            continue

                        rel = path.relative_to(root)
                        tid = f"{i}/{rel.with_suffix('').as_posix()}"

                        # Same stem, another extension: one track, and the
                        # better encoding wins whichever order they were found.
                        old = tracks.get(tid)
                        if old and (MEDIA_EXT.index(Path(old["media"]).suffix.lower())
                                    <= MEDIA_EXT.index(path.suffix.lower())):
                            continue

                        chart = path.with_suffix(".txt")
                        st = path.stat()
                        folder = rel.parent.as_posix()
                        tracks[tid] = {
                            "id": tid,
                            "title": re.sub(r"[_\-]+", " ", rel.stem).strip(),
                            "source": root.name,
                            # The folder under the root, which is the only thing
                            # that tells two files of the same name apart -- a
                            # library with the same hymn in two folders is a
                            # library, not a mistake.
                            "folder": "" if folder == "." else folder,
                            "media": path.name,
                            "chart": chart.is_file(),
                            "has": chart_flags(chart) if chart.is_file()
                                   else {"beats": False, "chords": False,
                                         "lyrics": False, "loops": False},
                            "bytes": st.st_size,
                            "mtime": int(st.st_mtime),
                        }
                        by_path[str(path)] = tid
            lists = [read_list(i, root, path, tracks) for i, root, path in found]
            self.tracks, self.lists, self.by_path = tracks, lists, by_path
            self.scanned = time.time()

    def list(self, q=None, lst=None):
        """The tracks, filtered by q; or the tracks of the lists named lst, in
        the order the list gives them -- a setlist has an order, and sorting it
        by title would throw that away."""
        self.scan()
        if lst is not None:
            want = lst.strip().lower()
            rows, seen = [], set()
            for l in self.lists:
                if l["name"].lower() != want:
                    continue
                for tid in l["tracks"]:
                    if tid not in seen:
                        seen.add(tid)
                        rows.append(self.tracks[tid])
        else:
            rows = sorted(self.tracks.values(), key=lambda t: (t["source"], t["title"]))
        if q:
            rows = [t for t in rows
                    if fuzzy(q, t["title"]) or fuzzy(q, t["source"])]
        return rows

    def media_path(self, tid):
        """The media file for an id, or None -- never a path outside a root."""
        self.scan()
        t = self.tracks.get(tid)
        if not t:
            return None
        i, _, rel = tid.partition("/")
        root = self.roots[int(i)]
        path = (root / rel).with_suffix(Path(t["media"]).suffix)
        # The id came out of our own scan, so this cannot escape; check anyway,
        # because the day it can is the day someone else builds the id.
        try:
            path.resolve().relative_to(root)
        except ValueError:
            return None
        return path if path.is_file() else None

    def chart_path(self, tid):
        media = self.media_path(tid)
        if not media:
            return None
        chart = media.with_suffix(".txt")
        return chart if chart.is_file() else None

    def resolve(self, path):
        """The id of a file named by absolute path, or None if it is not ours."""
        self.scan(force=True)
        try:
            return self.by_path.get(str(Path(path).expanduser().resolve()))
        except OSError:
            return None


# --- stems ----------------------------------------------------------------

class Stems:
    """Stem separation, by running the stems tool once per track.

    The tool owns the cache; this only remembers what it said.  A ready answer
    is memoised on the media file's (size, mtime) -- the same things the
    tool's cache key is made of -- so serving six stems does not mean six
    cache checks, and an edited file is asked about afresh.  Jobs run one at a
    time: a separation already has the GPU to itself, and a second one at the
    same time only makes both slower.
    """

    def __init__(self, tool):
        self.tool = Path(tool) if tool else None
        self.lock = threading.Lock()
        self.jobs = {}          # tid -> {state, progress, status, error}
        self.queue = []         # tids waiting, in order
        self.ready_memo = {}    # media path -> (size, mtime, {name: path})
        self.wake = threading.Condition(self.lock)
        self.available = self._probe()
        if self.available:
            threading.Thread(target=self._worker, daemon=True).start()

    def _probe(self):
        if not self.tool or not self.tool.is_file():
            return False
        try:
            return subprocess.run([sys.executable, str(self.tool), "--probe"],
                                  capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    @staticmethod
    def _parse(lines):
        return {f[1]: f[2] for f in (ln.rstrip("\n").split("\t") for ln in lines)
                if len(f) == 3 and f[0] == "stem"}

    def ready(self, media):
        """{name: path} if the track's stems are cached, else None."""
        st = media.stat()
        key = str(media)
        with self.lock:
            hit = self.ready_memo.get(key)
        if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
            # The paths may have moved from .wav to .mp3 since (beatmapper's
            # background compressor); a missing one means ask again.
            if all(Path(p).is_file() for p in hit[2].values()):
                return hit[2]
        if not self.tool or not self.tool.is_file():
            return None
        try:
            r = subprocess.run([sys.executable, str(self.tool), str(media), "--check"],
                               capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return None
        stems = self._parse(r.stdout.splitlines()) if r.returncode == 0 else {}
        if not stems:
            return None
        with self.lock:
            self.ready_memo[key] = (st.st_size, st.st_mtime_ns, stems)
        return stems

    def status(self, tid, media):
        out = {"available": self.available}
        with self.lock:
            job = {k: v for k, v in (self.jobs.get(tid) or {}).items() if k != "media"}
            if job.get("state") == "queued":
                job["position"] = self.queue.index(tid) + 1 if tid in self.queue else 1
        if job.get("state") in ("queued", "running"):
            return {**out, **job}
        stems = self.ready(media)
        if stems:
            return {**out, "state": "ready", "stems": list(stems)}
        if job.get("state") == "failed":
            return {**out, **job}
        return {**out, "state": "none"}

    def start(self, tid, media):
        st = self.status(tid, media)
        if st["state"] in ("ready", "queued", "running") or not self.available:
            return st
        with self.lock:
            self.jobs[tid] = {"state": "queued", "progress": 0.0, "status": "queued",
                              "media": str(media)}
            self.queue.append(tid)
            self.wake.notify()
        return self.status(tid, media)

    def _worker(self):
        while True:
            with self.lock:
                while not self.queue:
                    self.wake.wait()
                tid = self.queue.pop(0)
                job = self.jobs[tid]
                job["state"] = "running"
                media = job["media"]
            lines, last = [], ""
            try:
                p = subprocess.Popen([sys.executable, str(self.tool), media],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, bufsize=1)
                for ln in p.stdout:
                    f = ln.rstrip("\n").split("\t")
                    with self.lock:
                        if f[0] == "progress" and len(f) > 1:
                            try:
                                job["progress"] = float(f[1])
                            except ValueError:
                                pass
                        elif f[0] == "status" and len(f) > 1:
                            job["status"] = last = f[1]
                        elif f[0] == "stem":
                            lines.append(ln)
                rc = p.wait()
            except OSError as e:
                rc, last = 1, "failed: %s" % e
            stems = self._parse(lines)
            with self.lock:
                if rc == 0 and stems:
                    st = os.stat(media)
                    self.ready_memo[media] = (st.st_size, st.st_mtime_ns, stems)
                    self.jobs.pop(tid, None)
                else:
                    self.jobs[tid] = {"state": "failed",
                                      "error": last.removeprefix("failed: ") or
                                               "the stems tool exited with %d" % rc}

    def stem_path(self, media, name):
        stems = self.ready(media)
        p = stems and stems.get(name)
        return Path(p) if p and Path(p).is_file() else None


def vendored(folder):
    """The files under vendor/, by path relative to it.

    Third-party code beside the page that it fetches only when asked to -- the
    Signalsmith Stretch build, today.  Like the backgrounds, a request is
    matched against this listing rather than joined onto the folder, so there
    is nothing for a "../" to mean."""
    try:
        return {p.relative_to(folder).as_posix() for p in folder.rglob("*")
                if p.is_file() and not any(part.startswith(".")
                                           for part in p.relative_to(folder).parts)}
    except OSError:
        return set()


def backgrounds(folder):
    """The animations in a folder, by file name.  No folder is no backgrounds."""
    try:
        return sorted((p.name for p in folder.iterdir()
                       if p.is_file() and not p.name.startswith(".")
                       and p.suffix.lower() in BACKGROUND_EXT), key=str.lower)
    except OSError:
        return []


BACKGROUND_LIST = "list.js"


def write_background_list(folder):
    """Keep backgrounds/list.js in step with the folder, for pages opened
    straight off the disk.  Such a page cannot list a folder or fetch a file,
    but it can load a <script>, so the names go in one (the drum machine reads
    it).  Only written when it would change, so an unchanged folder leaves the
    file, and git, alone.  Returns whether it wrote."""
    names = backgrounds(folder)
    if not names:
        return False
    text = ("// The animations in this folder, for pages opened from file://, which cannot\n"
            "// list it.  Written by karaoke/server.py at startup; do not edit.\n"
            "window.RIFFHOUND_BACKGROUNDS = %s;\n" % json.dumps(names, indent=1))
    path = folder / BACKGROUND_LIST
    try:
        if path.is_file() and path.read_text() == text:
            return False
        path.write_text(text)
        return True
    except OSError:
        return False


def list_key(s):
    """The form a list line and a track name are compared in: lower case, with
    runs of spaces, dashes and underscores as one space.  "Battle_Hymn" and
    "battle hymn" are the same song to anyone who would write either."""
    return re.sub(r"[\s_\-]+", " ", s).strip().lower()


def read_list(i, root, path, tracks):
    """One list file, resolved against the tracks of the scan it was found in.

    Every way a track might be written down is a key for it: the title as the
    listing shows it, the file name with and without its extension, the path
    under the root with and without.  A line then matches every track with that
    key -- the same hymn in two folders is two entries, which is what the line
    said -- and a line that matches nothing is kept as missing.
    """
    keys = {}
    for tid, t in tracks.items():
        _, _, rel = tid.partition("/")
        stem = rel.rsplit("/", 1)[-1]
        ext = Path(t["media"]).suffix
        # A set, because the title and the stem usually collapse to the same
        # key, and a line should match a track once.
        for k in {list_key(k) for k in (t["title"], stem, stem + ext, rel, rel + ext)}:
            keys.setdefault(k, []).append(tid)

    rel = path.relative_to(root)
    folder = rel.parent.as_posix()
    out = {
        "id": f"{i}/{rel.with_suffix('').as_posix()}",
        "name": LIST_RE.match(path.name).group(1),
        "source": root.name,
        "folder": "" if folder == "." else folder,
        "tracks": [],
        "missing": [],
    }
    try:
        with path.open("r", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                hit = keys.get(list_key(line))
                if hit:
                    out["tracks"].extend(hit)
                else:
                    out["missing"].append(line)
    except OSError:
        pass
    return out


def lan_address():
    """The address of the interface that would carry traffic off this machine.

    Opens a UDP socket and sends nothing: connect() on a datagram socket only
    consults the routing table, which is the only thing that knows which of
    several interfaces a phone across the room would arrive on.  Guessing from
    gethostname() gets you 127.0.0.1 on a machine with a tidy /etc/hosts.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return socket.gethostname()
    finally:
        s.close()


def dedupe_roots(roots):
    """Distinct roots, none of them inside another.

    Serving a folder and one of its subfolders lists everything in the
    subfolder twice, under two ids, because nothing downstream can tell that
    two paths are the same file.  The subfolder is already covered, so it goes.
    """
    out = []
    for r in sorted(set(roots), key=lambda p: len(p.parts)):
        if any(r == k or k in r.parents for k in out):
            sys.stderr.write("[server] %s is already inside %s; skipping it\n" % (r, out[-1]))
            continue
        out.append(r)
    return out


def fuzzy(q, s):
    """Every letter of the query in order -- the same match the client uses."""
    q, s, qi = q.lower(), s.lower(), 0
    for ch in s:
        if qi < len(q) and ch == q[qi]:
            qi += 1
    return qi == len(q)


# --- the server -----------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "riffhound/1"
    protocol_version = "HTTP/1.1"

    # set on the class by main()
    library = None
    page = None
    backgrounds = None      # the folder, beside the page
    vendor = None           # likewise
    stems = None            # a Stems
    quiet = False
    touch = staticmethod(lambda: None)

    def log_message(self, fmt, *args):
        if not self.quiet:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- replies -----------------------------------------------------------

    def head(self, status, ctype, length, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        # Anything may ask: the threat model here is "everyone in the room",
        # and a client served from somewhere else still has to be able to look.
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def send_bytes(self, body, ctype, status=200, extra=None):
        self.head(status, ctype, len(body), extra)
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, obj, status=200):
        self.send_bytes(json.dumps(obj).encode(), "application/json", status,
                        {"Cache-Control": "no-store"})

    def send_text(self, text, status=200):
        self.send_bytes(text.encode(), "text/plain; charset=utf-8", status,
                        {"Cache-Control": "no-store"})

    def fail(self, status, why):
        self.send_text(why + "\n", status)

    def send_file(self, path, ctype=None):
        """A file, with ETag revalidation and Range -- both of which the audio
        element needs: Range to seek without refetching, ETag so returning to a
        track you played yesterday costs a 304 rather than the whole file."""
        st = path.stat()
        etag = '"%x-%x"' % (st.st_size, st.st_mtime_ns)
        ctype = ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        common = {"ETag": etag, "Accept-Ranges": "bytes", "Cache-Control": "no-cache"}

        if self.headers.get("If-None-Match") == etag:
            self.head(304, ctype, 0, common)
            return

        start, end = 0, st.st_size - 1
        rng = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip()) if rng else None
        partial = False
        if m and st.st_size:
            g0, g1 = m.group(1), m.group(2)
            if g0:
                start = int(g0)
                if g1:
                    end = min(int(g1), st.st_size - 1)
            elif g1:                      # bytes=-N is the last N bytes
                start = max(0, st.st_size - int(g1))
            partial = True

        # A start past the end is unsatisfiable, not the last byte: clamping it
        # would hand back one byte and call it success.
        if partial and (start >= st.st_size or start > end):
            self.head(416, ctype, 0, {**common,
                                      "Content-Range": "bytes */%d" % st.st_size})
            return

        n = end - start + 1
        if partial:
            common["Content-Range"] = "bytes %d-%d/%d" % (start, end, st.st_size)
        self.head(206 if partial else 200, ctype, n, common)
        if self.command == "HEAD":
            return
        with path.open("rb") as f:
            f.seek(start)
            left = n
            while left > 0:
                chunk = f.read(min(1 << 16, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    # -- routing -----------------------------------------------------------

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        self.touch()
        path = unquote(urlparse(self.path).path)
        try:
            # Whatever body came with it means nothing here, but it must be read
            # or a keep-alive connection is left holding it.
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            if path.startswith("/api/stems/"):
                tid = path[len("/api/stems/"):]
                media = self.library.media_path(tid)
                if not media:
                    return self.fail(404, "no such track")
                if not self.stems.available:
                    return self.send_json({**self.stems.status(tid, media),
                                           "error": "this server cannot separate stems"}, 501)
                return self.send_json(self.stems.start(tid, media), 202)
            return self.fail(404, "no such endpoint")
        except BrokenPipeError:
            pass
        except Exception as e:
            self.log_message("error: %s", e)
            try:
                self.fail(500, str(e))
            except Exception:
                pass

    def do_OPTIONS(self):
        # The preflight a client served from elsewhere sends before a POST.
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.touch()
        u = urlparse(self.path)
        path = unquote(u.path)
        query = parse_qs(u.query)
        lib = self.library

        try:
            if path in ("/", "/index.html", "/karaoke"):
                return self.send_file(self.page, "text/html; charset=utf-8")

            if path == "/api/hello":
                lib.scan()
                return self.send_json({
                    "riffhound": 1,
                    "name": socket.gethostname(),
                    "roots": [r.name for r in lib.roots],
                    "tracks": len(lib.tracks),
                    "lists": len(lib.lists),
                    "stems": self.stems.available,
                })

            if path == "/api/tracks":
                q = (query.get("q") or [""])[0].strip()
                lst = (query.get("list") or [None])[0]
                return self.send_json({"tracks": lib.list(q or None, lst),
                                       "lists": lib.lists})

            if path == "/api/lists":
                lib.scan()
                return self.send_json({"lists": lib.lists})

            if path == "/api/resolve":
                want = (query.get("path") or [""])[0]
                tid = lib.resolve(want) if want else None
                return self.send_text(tid) if tid else self.fail(404, "not in any root")

            if path == "/api/backgrounds":
                return self.send_json({"backgrounds": backgrounds(self.backgrounds)})

            if path.startswith("/backgrounds/"):
                # Matched against the listing rather than joined onto the
                # folder: a name that is not in the listing is not served,
                # which leaves nothing for a "../" to mean.
                name = path[len("/backgrounds/"):]
                if name not in backgrounds(self.backgrounds):
                    return self.fail(404, "no such background")
                return self.send_file(self.backgrounds / name)

            if path.startswith("/vendor/"):
                name = path[len("/vendor/"):]
                if name not in vendored(self.vendor):
                    return self.fail(404, "no such file")
                return self.send_file(self.vendor / name)

            if path.startswith("/api/stems/"):
                tid = path[len("/api/stems/"):]
                media = lib.media_path(tid)
                if not media:
                    return self.fail(404, "no such track")
                return self.send_json(self.stems.status(tid, media))

            if path.startswith("/stems/"):
                # The id has slashes in it, the stem name does not.
                tid, _, name = path[len("/stems/"):].rpartition("/")
                media = lib.media_path(tid)
                got = media and self.stems.stem_path(media, name)
                if not got:
                    return self.fail(404, "no such stem")
                return self.send_file(got, "audio/mpeg" if got.suffix == ".mp3"
                                      else "audio/wav")

            for prefix, find in (("/media/", lib.media_path), ("/chart/", lib.chart_path)):
                if path.startswith(prefix):
                    got = find(path[len(prefix):])
                    if not got:
                        return self.fail(404, "no such track")
                    return self.send_file(
                        got, "text/plain; charset=utf-8" if prefix == "/chart/" else None)

            return self.fail(404, "no such endpoint")
        except BrokenPipeError:
            pass                    # the audio element hung up mid-seek; normal
        except Exception as e:      # never take the server down over one request
            self.log_message("error: %s", e)
            try:
                self.fail(500, str(e))
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("roots", nargs="*", default=["."],
                    help="folders of tracks to serve (default: the current folder)")
    ap.add_argument("--host", nargs="?", const="auto", default="0.0.0.0", metavar="ADDR",
                    help="address to listen on; --host alone binds only to this "
                         "machine's address on the network (default: %(default)s, "
                         "every interface: localhost and the rest of the room)")
    ap.add_argument("--local", dest="host", action="store_const", const="127.0.0.1",
                    help="listen on 127.0.0.1 only: this machine, nobody else")
    ap.add_argument("--port", type=int, default=8086,
                    help="0 picks a free one (default: %(default)s)")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                    help="skip folders matching this, by name or by path under "
                         "the root; repeatable (e.g. --exclude originals)")
    ap.add_argument("--stems-tool", default=None, metavar="PATH",
                    help="the stem separator (default: beatmapper/scripts/stems.py "
                         "in this checkout)")
    ap.add_argument("--page", default=None, help="the client to serve at /")
    ap.add_argument("--url-file", default=None,
                    help="write the server's URL here once it is listening")
    ap.add_argument("--idle-exit", type=float, default=0,
                    help="quit after this many seconds with no requests")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    for r in args.roots:
        if not Path(r).expanduser().is_dir():
            sys.exit("not a folder: %s" % r)

    here = Path(__file__).resolve().parent
    candidates = [Path(args.page)] if args.page else [here / PAGE, here / "karaoke.html"]
    page = next((c for c in candidates if c.is_file()), None)
    if page is None:
        sys.exit("no page to serve at %s (pass --page)" % " or ".join(str(c) for c in candidates))

    last = [time.time()]
    Handler.library = Library(args.roots, args.exclude)
    Handler.page = page
    Handler.backgrounds = page.resolve().parent / "backgrounds"
    Handler.vendor = page.resolve().parent / "vendor"
    Handler.stems = Stems(args.stems_tool or here.parent.parent / "beatmapper" / "scripts" / "stems.py")
    Handler.quiet = args.quiet
    Handler.touch = staticmethod(lambda: last.__setitem__(0, time.time()))

    host = lan_address() if args.host == "auto" else args.host
    httpd = ThreadingHTTPServer((host, args.port), Handler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    loopback = host in ("127.0.0.1", "localhost", "::1")
    wildcard = host in ("0.0.0.0", "::", "")
    lan = lan_address()
    # Bound to every interface, the server answers on both, and both are worth
    # printing: localhost for this machine (and the URL file, since it survives
    # a change of network), the LAN address for the phone on the music stand.
    url = "http://%s:%d" % ("localhost" if loopback or wildcard else host, port)
    urls = [url]
    if wildcard and not lan.startswith("127."):
        urls.append("http://%s:%d" % (lan, port))

    if write_background_list(Handler.backgrounds):
        print("updated %s" % (Handler.backgrounds / BACKGROUND_LIST), flush=True)
    Handler.library.scan()
    n = len(Handler.library.lists)
    print("%s  -- %d tracks%s in %s%s" %
          ("  ".join(urls), len(Handler.library.tracks),
           " and %d list%s" % (n, "" if n == 1 else "s") if n else "",
           ", ".join(str(r) for r in Handler.library.roots),
           "  (skipping %s)" % ", ".join(args.exclude) if args.exclude else ""),
          flush=True)
    # Bound to loopback, the address the phone on the music stand would use is
    # not merely absent from this line -- it does not work, and nothing about
    # "127.0.0.1" says why.  So say it here, where the question gets asked.
    if loopback:
        print("this machine only; drop --local to let the rest of the room in "
              "(then http://%s:%d)" % (lan, port), flush=True)
    if not Handler.stems.available:
        print("stem separation unavailable: %s" %
              ("no stems tool at %s" % Handler.stems.tool
               if not (Handler.stems.tool and Handler.stems.tool.is_file())
               else "the separator is not installed (make stems-model in beatmapper)"),
              flush=True)
    if args.url_file:
        Path(args.url_file).write_text(url + "\n")

    if args.idle_exit > 0:
        # For the server riffplay starts behind you: it should not outlive the
        # browser tab that wanted it, and nothing else is going to tidy it up.
        def reaper():
            while time.time() - last[0] < args.idle_exit:
                time.sleep(min(5.0, args.idle_exit))
            httpd.shutdown()
        threading.Thread(target=reaper, daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    httpd.server_close()


if __name__ == "__main__":
    main()
