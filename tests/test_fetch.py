"""Tests for campaign-asset downloading (clipper/fetch.py).

Standalone executable script with a hand-rolled expect(), like the rest of
tests/ -- NOT pytest.

    python tests/test_fetch.py

This module is the one hole in the "never sources content from the internet"
boundary, so the tests are about the SHAPE OF THE HOLE, not about happy-path
downloading:

  * the platform deny list is checked before every allowance, including on
    redirect hops -- a shortener must not be a one-hop bypass;
  * an unknown host is refused (default-deny), because "allow what we do not
    recognise" would make the deny list decorative;
  * a link that resolves to a PAGE raises its own type, because "download this
    one yourself" is a different outcome from "this failed";
  * nothing partial is ever left in a campaign folder, on any exit path -- a
    half-downloaded `.part` picked up as source footage would be a silent
    corrupt render.

The transport tests run against a real `http.server` on 127.0.0.1. That
address is exactly what `_assert_public_host` exists to refuse, so those tests
patch the guard out and the guard itself is tested separately by direct call.
Patching it is the point: it proves the guard is a distinct, removable step
rather than something tangled into the download path.
"""
import http.server
import socket
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tempfile

from clipper import fetch

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


# ==========================================================================
print("=== classify_url: platform deny list ===")
# ==========================================================================

PLATFORM = [
    "https://www.youtube.com/watch?v=abc",
    "https://youtu.be/abc",
    "https://m.youtube.com/watch?v=abc",
    "https://vm.tiktok.com/ZM123/",
    "https://www.tiktok.com/@user/video/123",
    "https://instagram.com/reel/abc/",
    "https://x.com/user/status/1",
    "https://twitter.com/user/status/1",
    "https://clips.twitch.tv/abc",
    "https://www.reddit.com/r/x/comments/y/",
]
for url in PLATFORM:
    verdict = fetch.classify_url(url)
    expect(verdict.kind == "platform", f"{url} -> platform ({verdict.kind})")

# Ordering matters: the deny list runs BEFORE the "points at a media file"
# allowance. If it did not, any platform URL ending in .mp4 would walk through.
expect(fetch.classify_url("https://youtube.com/x/video.mp4").kind == "platform",
       "a platform URL ending in .mp4 is still refused -- deny beats allow")
expect(fetch.classify_url("https://cdn.tiktok.com/a.mov").kind == "platform",
       "a platform CDN subdomain is refused too")

# Substring matching would be a bug in the other direction.
expect(fetch.classify_url("https://notyoutube.com/a.mp4").kind == "asset",
       "a host merely ending in a platform name is not a false positive")
expect(fetch.classify_url("https://youtube.com.evil.example/a.mp4").kind == "asset",
       "a platform name in a LEFT label does not match the registrable domain")


# ==========================================================================
print("\n=== classify_url: campaign assets and default-deny ===")
# ==========================================================================

for url in ["https://drive.google.com/file/d/abc/view",
            "https://www.dropbox.com/scl/fi/abc/clip.mov?dl=0",
            "https://mediasilo.com/#/project/abc",
            "https://acme.frame.io/reviews/abc",
            "https://acme.sharepoint.com/:v:/s/x",
            "https://bucket.s3.amazonaws.com/footage.mp4",
            "https://we.tl/t-abc"]:
    expect(fetch.classify_url(url).allowed, f"{url} -> campaign asset")

for url in ["https://cdn.some-brand.example/promo.mp4",
            "https://files.example.org/a/b/raw_footage.MOV",
            "https://example.net/audio/track.wav"]:
    expect(fetch.classify_url(url).allowed, f"{url} -> direct media file")

for url in ["https://example.com/watch",
            "https://random.example/asset",
            "https://example.com/page.html",
            "https://example.com/archive.zip"]:
    verdict = fetch.classify_url(url)
    expect(verdict.kind == "unknown", f"{url} -> refused, default-deny ({verdict.kind})")

for url in ["file:///C:/evil.mp4", "ftp://example.com/a.mp4", "/just/a/path.mp4"]:
    expect(fetch.classify_url(url).kind == "unsupported_scheme",
           f"{url} -> unsupported scheme")

expect(fetch.classify_url("https://DRIVE.GOOGLE.COM/x").allowed,
       "host matching is case-insensitive")
expect(fetch.classify_url("https://drive.google.com./x").allowed,
       "a trailing root dot does not defeat host matching")


# ==========================================================================
print("\n=== _assert_public_host: SSRF guard ===")
# ==========================================================================
# A campaign brief is untrusted text and this runs on the user's own machine,
# so a doc pointing at the LAN or the cloud metadata address must not be
# followed.

for host in ["localhost", "127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254"]:
    try:
        fetch._assert_public_host(host)
        expect(False, f"{host} refused as a private/loopback address")
    except fetch.UrlRefused as exc:
        expect("private, loopback or reserved" in str(exc),
               f"{host} refused as a private/loopback address")
    except fetch.FetchError:
        # No resolver for this name in a sandbox: not the case under test.
        expect(True, f"{host} did not resolve (skipped)")


# ==========================================================================
print("\n=== download_asset: transport, redirects, cleanup ===")
# ==========================================================================

BODY = b"\x00\x00\x00\x18ftypmp42" + b"payload" * 500
STATE = {"redirect_to": "", "mode": "file"}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", STATE["redirect_to"])
            self.end_headers()
            return
        if self.path.startswith("/page"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body>review page</body></html>")
            return
        if self.path.startswith("/truncated"):
            # Promises more than it sends, then hangs up mid-body.
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            self.wfile.write(BODY[:20])
            self.wfile.flush()
            self.close_connection = True
            return
        if self.path.startswith("/huge"):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(64 * 1024**3))
            self.end_headers()
            return
        if self.path.startswith("/named"):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header(
                "Content-Disposition", 'attachment; filename="../../evil name.mp4"')
            self.end_headers()
            self.wfile.write(BODY)
            return
        if self.path.startswith("/noext"):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.end_headers()
            self.wfile.write(BODY)
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)


sock = socket.socket()
sock.bind(("127.0.0.1", 0))
PORT = sock.getsockname()[1]
sock.close()
server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{PORT}"

# 127.0.0.1 is precisely what the guard refuses, so it is patched out for the
# transport tests -- and the fact that this is a clean single-function patch is
# itself the evidence that the guard is a separable step. Kept, because the
# per-hop guard test at the bottom of this file puts the REAL one back: a patch
# that is never restored silently removes the guard from every test after it.
_real_guard = fetch._assert_public_host
fetch._assert_public_host = lambda host: None
# Same for classification: the test server is not a known asset host. The
# classifier is exercised exhaustively above; here the subject is transport.
_real_classify = fetch.classify_url

tmp = Path(tempfile.mkdtemp(prefix="fetch_"))


def allow_all(url):
    return fetch.UrlVerdict("asset", "test.", "127.0.0.1")


fetch.classify_url = allow_all
dest_dir = tmp / "camp"
dest_dir.mkdir()

got = fetch.download_asset(f"{BASE}/clip.mp4", dest_dir)
expect(got.is_file() and got.read_bytes() == BODY, "a plain file downloads intact")
expect(got.name == "clip.mp4", f"the filename comes from the URL path ({got.name})")
expect(got.parent == dest_dir,
       "it landed DIRECTLY in the campaign folder -- no staging hop to dedup later")

# Content-Disposition is remote-controlled input and must never be trusted
# with a path.
got2 = fetch.download_asset(f"{BASE}/named", dest_dir)
expect(got2.parent == dest_dir, "a path-traversing filename cannot escape the folder")
expect("/" not in got2.name and "\\" not in got2.name and ".." not in got2.name,
       f"the remote filename is reduced to a safe basename ({got2.name})")

# Long names are truncated on the STEM, never through the extension. Capping
# the whole string drops the suffix, and a media file that arrives without one
# is not resolved as media by brief._resolve_sources -- a successful download
# that lands unusable.
for disposition, url, expected in [
    (f'attachment; filename="{"x" * 130}.mp4"', "https://h/a", ".mp4"),
    ("", "https://h/" + "y" * 200 + ".mov", ".mov"),
    (f'attachment; filename="{"z" * 130}"', "https://h/a", ".mp4"),
]:
    name = fetch._safe_filename(url, disposition, "video/mp4")
    expect(name.endswith(expected) and len(name) <= 120,
           f"a long filename keeps its extension and stays bounded ({name[-10:]!r}, "
           f"len {len(name)})")

got3 = fetch.download_asset(f"{BASE}/noext", dest_dir)
expect(got3.suffix == ".mp4",
       f"a missing extension is filled in from the content type ({got3.name})")

# A second download of the same name must not silently overwrite footage.
try:
    fetch.download_asset(f"{BASE}/clip.mp4", dest_dir)
    expect(False, "a colliding download is refused")
except fetch.FetchError as exc:
    expect("already exists" in str(exc), "a colliding download is refused")

# The MediaSilo case: a link that is really a review PAGE.
try:
    fetch.download_asset(f"{BASE}/page", dest_dir)
    expect(False, "an HTML page is refused")
except fetch.NotDirectlyDownloadable as exc:
    expect("download" in str(exc).lower(),
           "an HTML page raises NotDirectlyDownloadable and says to fetch it by hand")

expect(issubclass(fetch.NotDirectlyDownloadable, fetch.FetchError)
       and not issubclass(fetch.NotDirectlyDownloadable, fetch.UrlRefused),
       "NotDirectlyDownloadable is its own type: 'do it yourself', not 'never'")

# Oversized, declared up front.
try:
    fetch.download_asset(f"{BASE}/huge", dest_dir)
    expect(False, "an oversized declared length is refused")
except fetch.FetchError as exc:
    expect("limit" in str(exc), "an oversized declared length is refused before any bytes")

# Mid-download failure.
try:
    fetch.download_asset(f"{BASE}/truncated", dest_dir)
    expect(False, "a truncated response fails")
except fetch.FetchError:
    expect(True, "a truncated response fails rather than yielding a short file")

# THE load-bearing assertion: after every failure above, nothing partial is
# left behind. A `.part` picked up by a later run would render silently corrupt
# footage.
expect(not list(dest_dir.glob("*.part")),
       f"no partial file survives any failure path ({[p.name for p in dest_dir.iterdir()]})")
expect(sorted(p.name for p in dest_dir.iterdir()) == ["clip.mp4", "evil_name.mp4", "noext.mp4"],
       f"only the successful downloads are in the folder "
       f"({sorted(p.name for p in dest_dir.iterdir())})")

# ---- redirects are re-classified on EVERY hop ----------------------------
fetch.classify_url = _real_classify

hop_dir = tmp / "hops"
hop_dir.mkdir()
STATE["redirect_to"] = "https://www.youtube.com/watch?v=abc"

# An allowed-looking entry point that redirects onto a platform. Without
# per-hop re-classification this is a one-hop bypass of the whole deny list.
#
# `except FetchError`, not `except UrlRefused`: if the per-hop check ever
# regresses, this reaches youtube.com for real and comes back as some OTHER
# FetchError. Catching only UrlRefused let that escape as an uncaught
# exception -- which does fail the run, but by crashing the script rather than
# naming the broken property, and only after a live request the suite should
# never make. Caught broadly, then asserted on the type.
classify_calls = []


def counting_classify(url):
    classify_calls.append(url)
    return allow_all(url) if "127.0.0.1" in url else _real_classify(url)


fetch.classify_url = counting_classify
try:
    fetch.download_asset(f"{BASE}/redirect/a.mp4", hop_dir)
    expect(False, "a redirect onto a video platform is refused")
except fetch.FetchError as exc:
    expect(isinstance(exc, fetch.UrlRefused),
           f"the refusal is UrlRefused -- i.e. it was REFUSED, not merely "
           f"failed on arrival ({type(exc).__name__}: {exc})")
    expect("video platform" in str(exc) and "redirected" in str(exc),
           f"a redirect onto a video platform is refused mid-chain ({exc})")

# Asserted as "the target was classified", not as a call count: `download_asset`
# also classifies the entry URL once up front, before the client exists, so the
# count is 3 and would change with any harmless reshuffle of that early check.
# The property that matters is which URLs got looked at.
expect(any("youtube.com" in call for call in classify_calls),
       f"the redirect TARGET was classified, not just the entry point "
       f"({classify_calls})")
expect(not list(hop_dir.iterdir()),
       "a refused redirect leaves the campaign folder completely untouched")

# The HOST GUARD must re-run per hop too, and neither test above shows that:
# both run with `_assert_public_host` patched to a no-op, so hoisting the guard
# above the loop would leave them green.
#
# It cannot be shown by pointing a redirect at loopback either -- this test
# server IS on loopback, so the entry point would be refused on hop 0 and the
# assertion would pass without the guard ever running twice. (Confirmed by
# mutation: `if hop == 0: _assert_public_host(...)` left that version green.)
# So the guard is patched with a RECORDER instead, and the subject of the test
# is how many times it was called.
guard_calls = []


def recording_guard(host):
    guard_calls.append(host)


fetch._assert_public_host = recording_guard
fetch.classify_url = allow_all
STATE["redirect_to"] = f"{BASE}/clip.mp4"
landed = fetch.download_asset(f"{BASE}/redirect/a.mp4", hop_dir)
expect(landed.is_file(), "a two-hop redirect downloads the file at the end of it")
expect(len(guard_calls) == 2,
       f"the host guard ran on EVERY hop, not just the first ({len(guard_calls)} calls)")

fetch._assert_public_host = _real_guard

fetch.classify_url = _real_classify
server.shutdown()

print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILED:")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("all fetch tests passed")
