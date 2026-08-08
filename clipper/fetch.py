"""Downloading CAMPAIGN-PROVIDED assets straight into a campaign folder.

This module is the ONE narrow hole in the "never sources content from the
internet" boundary, and it is deliberately shaped so that the hole cannot widen
by accident. Read this before touching it.

WHAT CHANGED, AND WHAT DID NOT
------------------------------
The boundary used to be "no URL, ever", enforced by refusing anything
URL-shaped at intake. That was one rule doing two jobs:

  1. Don't let this tool become a third-party video scraper.
  2. Don't fetch anything at all.

Only (1) was ever the real constraint. (2) was the cheap way to guarantee it,
and the cost landed on the wrong case: the campaign organiser's OWN asset
links -- the Drive folder, the MediaSilo review link, the direct .mp4 named in
the brief -- are the material the campaign is *asking* you to clip, and making
the user hand-carry every one of them through a browser bought no safety.

So (1) is now enforced directly, by host, and (2) is gone. The distinction is
NOT "who pasted it" -- provenance is unknowable by the time a string reaches
this module, and a rule that depends on the caller being honest is not a rule.
It is "what is on the other end":

  * A VIDEO PLATFORM (YouTube, TikTok, Instagram, X, Twitch, ...) is refused
    permanently, by every caller, no matter who linked it or what a campaign
    brief says is allowed. A campaign organiser cannot grant permission over
    YouTube's terms, and programmatic recurring downloads across many
    campaigns is exactly the pattern platform abuse-detection exists to catch.
    A human occasionally saving one clip by hand is a different risk profile
    and stays available to the user -- it just is not something this tool does
    for them.
  * A CAMPAIGN ASSET HOST (Drive, Dropbox, Box, OneDrive/SharePoint,
    MediaSilo, Frame.io, WeTransfer, object storage), or any URL whose path
    ends in a media file, downloads.
  * ANYTHING ELSE is refused and handed back to the user, because a default of
    "allow what we don't recognise" turns every unclassified host into a way
    around the first rule. Default-deny is the only setting under which the
    platform ban is worth anything.

Classification is re-run on EVERY REDIRECT HOP, not just the URL we were
handed. A shortener, or an asset host that 302s onward, would otherwise be a
one-hop bypass of the entire deny list.

A link that resolves to a PAGE rather than a file (the MediaSilo review-page
case) raises `NotDirectlyDownloadable`, which is a distinct type on purpose:
it is the "download this one yourself" prompt, not a failure.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlparse

import httpx

from .errors import ClipperError

__all__ = [
    "FetchError",
    "UrlRefused",
    "NotDirectlyDownloadable",
    "UrlVerdict",
    "classify_url",
    "download_asset",
    "PLATFORM_HOSTS",
    "ASSET_HOSTS",
    "MAX_ASSET_BYTES",
]


class FetchError(ClipperError):
    """An asset URL could not be downloaded. Nothing usable was left on disk."""


class UrlRefused(FetchError):
    """This tool will not download this URL. Not a transient failure."""


class NotDirectlyDownloadable(FetchError):
    """The link resolves to a page, not a file -- the user must fetch it."""


# Video platforms. NEVER downloaded, by any caller, regardless of what a
# campaign brief permits. Matched on the registrable domain and every
# subdomain of it. This list is the load-bearing half of the module; the
# allow-list below is only a convenience on top of default-deny.
PLATFORM_HOSTS = frozenset({
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "tiktok.com", "douyin.com",
    "instagram.com", "cdninstagram.com",
    "facebook.com", "fb.watch", "fbcdn.net",
    "twitter.com", "x.com", "t.co",
    "twitch.tv", "kick.com",
    "reddit.com", "redd.it",
    "snapchat.com", "pinterest.com", "linkedin.com",
    "rumble.com", "bitchute.com", "dailymotion.com",
})

# Hosts that campaigns actually deliver assets on. Being here only saves the
# user from a refusal when the URL has no file extension to go on (a Drive
# link, a MediaSilo id); it grants nothing that a direct .mp4 link would not
# already get.
ASSET_HOSTS = frozenset({
    "drive.google.com", "docs.google.com", "googleusercontent.com",
    "dropbox.com", "dropboxusercontent.com",
    "box.com", "boxcloud.com",
    "onedrive.com", "sharepoint.com", "1drv.ms",
    "mediasilo.com",
    "frame.io",
    "wetransfer.com", "we.tl",
    "amazonaws.com", "cloudfront.net", "r2.dev", "backblazeb2.com",
    "storage.googleapis.com", "blob.core.windows.net",
})

_MEDIA_SUFFIXES = frozenset({
    ".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".mpg", ".mpeg", ".ts",
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus",
})

# 4 GiB. Source footage is genuinely large, so this is a runaway-response stop,
# not a policy about what is reasonable to clip.
MAX_ASSET_BYTES = 4 * 1024**3

_MAX_REDIRECTS = 5
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CONTENT_DISPOSITION_RE = re.compile(
    r"""filename\*?=(?:UTF-8''|")?([^";]+)""", re.IGNORECASE
)


@dataclass(frozen=True)
class UrlVerdict:
    """Why a URL may or may not be downloaded.

    `kind` is one of "asset" (download it), "platform" (never), "unknown"
    (default-deny), "unsupported_scheme". `reason` is written to be shown to
    the user verbatim -- it is the whole explanation they get.
    """

    kind: str
    reason: str
    host: str = ""

    @property
    def allowed(self) -> bool:
        return self.kind == "asset"


def _registrable_match(host: str, known: frozenset[str]) -> str:
    """Return the matched entry, treating every subdomain as part of its parent."""
    host = host.lower().rstrip(".")
    for entry in known:
        if host == entry or host.endswith("." + entry):
            return entry
    return ""


def classify_url(url: str) -> UrlVerdict:
    """Decide whether `url` is a campaign asset this tool may download.

    Pure and offline -- no DNS, no request. Safe to call on anything, which
    matters because it runs on every redirect hop as well as on user input.
    """
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return UrlVerdict(
            "unsupported_scheme",
            f"only http and https links can be downloaded, not {scheme or 'a bare path'!r}.",
        )

    host = (parsed.hostname or "").lower()
    if not host:
        return UrlVerdict("unknown", "this link has no host to check.")

    platform = _registrable_match(host, PLATFORM_HOSTS)
    if platform:
        return UrlVerdict(
            "platform",
            f"{platform} is a video platform. This tool never downloads "
            "third-party platform video -- not even when a campaign brief says "
            "you may self-source, because that permission is the organiser's to "
            "give and the platform's terms are not. Save the clip yourself and "
            "add the local file.",
            host,
        )

    asset_host = _registrable_match(host, ASSET_HOSTS)
    if asset_host:
        return UrlVerdict("asset", f"{asset_host} is a campaign asset host.", host)

    suffix = Path(unquote(parsed.path)).suffix.lower()
    if suffix in _MEDIA_SUFFIXES:
        return UrlVerdict("asset", f"the link points directly at a {suffix} file.", host)

    return UrlVerdict(
        "unknown",
        f"{host} is not a known campaign asset host and the link does not point "
        "at a media file, so this tool will not fetch it. Download it yourself "
        "and add the local file.",
        host,
    )


def _assert_public_host(host: str) -> None:
    """Refuse loopback, private, link-local and reserved addresses.

    A campaign brief is untrusted text, and this runs on the user's own machine
    with their LAN reachable -- `http://192.168.1.1/`, `http://localhost:8000/`
    and the cloud metadata address are all things a malicious or merely
    careless doc could point at.

    Honest limitation: the name is resolved here and connected to by name
    afterwards, so a host that answers with a public address now and a private
    one on the next lookup is not caught. Closing that needs pinning the
    connection to the address checked here, which httpx will not do without a
    custom transport. For a local tool fed links the user is reading anyway,
    the check that stops the obvious cases is worth having and the residual is
    stated rather than papered over.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise FetchError(f"could not resolve {host}: {exc}") from exc

    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if not ip.is_global:
            raise UrlRefused(
                f"{host} resolves to {ip}, which is a private, loopback or "
                "reserved address. This tool only downloads from public hosts."
            )


def _safe_filename(url: str, content_disposition: str, content_type: str) -> str:
    """Work out a safe BASENAME for the downloaded file.

    Never trusts the remote end with a path. Anything that is not a plain
    filename character is collapsed, so `../../evil` and `C:\\evil` both come
    out as inert text rather than as somewhere to write.
    """
    name = ""
    if content_disposition:
        match = _CONTENT_DISPOSITION_RE.search(content_disposition)
        if match:
            name = unquote(match.group(1)).strip().strip('"')
    if not name:
        name = unquote(Path(urlparse(url).path).name)

    name = _SAFE_NAME_RE.sub("_", name).strip("._-")
    if not name:
        name = "campaign_asset"

    suffix = Path(name).suffix
    if not suffix:
        suffix = {
            "video/mp4": ".mp4", "video/quicktime": ".mov",
            "video/x-matroska": ".mkv", "video/webm": ".webm",
            "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/mp4": ".m4a",
        }.get(content_type.split(";")[0].strip().lower(), "")
        stem = name
    else:
        stem = name[: -len(suffix)]

    # Truncate the STEM and re-attach the suffix. Capping the whole string
    # instead drops the extension off any long `Content-Disposition` filename,
    # and a file that arrives without one is not recognised as media by
    # `brief._resolve_sources` -- so a working download would land unusable.
    return (stem[: 120 - len(suffix)] or "campaign_asset") + suffix


def _reject_if_page(content_type: str, url: str) -> None:
    base = content_type.split(";")[0].strip().lower()
    if base in ("text/html", "application/xhtml+xml"):
        raise NotDirectlyDownloadable(
            f"{url} resolves to a web page, not a file -- this is normally a "
            "review/preview link (MediaSilo and Drive both do this). Open it "
            "yourself, download the file, and add the local path."
        )


def download_asset(
    url: str,
    campaign_dir: Path,
    *,
    max_bytes: int = MAX_ASSET_BYTES,
    timeout: float = 30.0,
    on_progress: Optional[Callable[[int, Optional[int]], None]] = None,
) -> Path:
    """Download one campaign-provided asset DIRECTLY into `campaign_dir`.

    There is no staging directory and no Downloads hop by construction: the
    bytes land in the campaign folder or nowhere, so there is never a duplicate
    to clean up afterwards. That is the same reasoning `_place_sources` moves
    rather than copies, applied one step earlier.

    Writes to a `.part` file and renames only on success, so an interrupted
    download can never be picked up as source footage by a later run. Returns
    the final path.

    Raises `UrlRefused` (never allowed), `NotDirectlyDownloadable` (a page, so
    the user fetches it by hand), or `FetchError` (transient/transport). All
    three leave nothing behind.
    """
    verdict = classify_url(url)
    if not verdict.allowed:
        raise UrlRefused(verdict.reason)

    campaign_dir = Path(campaign_dir)
    part = campaign_dir / f".download-{abs(hash(url)) & 0xFFFFFFFF:08x}.part"
    current = url

    try:
        # `trust_env=False` is load-bearing, not tidiness. Left at its default,
        # httpx reads the ambient environment -- including `~/.netrc`, whose
        # Basic-auth credentials it would attach to a matching host. This
        # module documents itself as sending no credentials anywhere; that has
        # to be a property of the code, not of whatever happens to be in the
        # user's home directory. Also keeps proxy env vars out of a path that
        # has no business being proxied.
        #
        # NO TEST COVERS THIS, deliberately -- asserting it would mean reaching
        # into httpx's internals. So if you drop, move or refactor this
        # keyword, the suite stays green and the leak is silent. Same if an
        # httpx upgrade changes the default, which would not appear as a diff
        # here at all. Re-verify by hand against `~/.netrc` before changing
        # this line. CLAUDE.md, "Permanently uncovered, by decision".
        with httpx.Client(
            follow_redirects=False, timeout=timeout, trust_env=False
        ) as client:
            for hop in range(_MAX_REDIRECTS + 1):
                hop_verdict = classify_url(current)
                if not hop_verdict.allowed:
                    # Re-checked per hop: a shortener or an asset host that
                    # redirects onward would otherwise walk straight past the
                    # platform deny list on hop two.
                    raise UrlRefused(
                        f"the link redirected to {hop_verdict.host or current}, and "
                        f"{hop_verdict.reason}"
                    )
                _assert_public_host(hop_verdict.host)

                with client.stream("GET", current) as response:
                    if response.is_redirect:
                        location = response.headers.get("location", "")
                        if not location:
                            raise FetchError(
                                f"{current} returned a redirect with no destination."
                            )
                        current = str(response.url.join(location))
                        continue

                    if response.status_code >= 400:
                        raise FetchError(
                            f"{current} returned HTTP {response.status_code}. "
                            "If this is a share link, check it is readable by "
                            "anyone with the link."
                        )

                    content_type = response.headers.get("content-type", "")
                    _reject_if_page(content_type, current)

                    declared = response.headers.get("content-length")
                    total = int(declared) if declared and declared.isdigit() else None
                    if total is not None and total > max_bytes:
                        raise FetchError(
                            f"{current} is {total / 1024**3:.1f} GiB, over the "
                            f"{max_bytes / 1024**3:.1f} GiB limit."
                        )

                    written = 0
                    campaign_dir.mkdir(parents=True, exist_ok=True)
                    with part.open("wb") as handle:
                        for chunk in response.iter_bytes(chunk_size=1024 * 256):
                            written += len(chunk)
                            if written > max_bytes:
                                raise FetchError(
                                    f"{current} exceeded the "
                                    f"{max_bytes / 1024**3:.1f} GiB limit mid-download."
                                )
                            handle.write(chunk)
                            if on_progress:
                                on_progress(written, total)

                    if written == 0:
                        raise FetchError(f"{current} returned an empty file.")

                    name = _safe_filename(current, response.headers.get(
                        "content-disposition", ""), content_type)
                    dest = campaign_dir / name
                    if dest.exists():
                        raise FetchError(
                            f"{name} already exists in the campaign folder."
                        )
                    part.replace(dest)
                    return dest

            raise FetchError(
                f"{url} redirected more than {_MAX_REDIRECTS} times without "
                "reaching a file."
            )
    except httpx.HTTPError as exc:
        raise FetchError(f"could not download {url}: {exc}") from exc
    finally:
        # A refusal, a transport error or a size blow-up all leave a partial
        # file that must never be mistaken for footage. `.part` is not a media
        # extension, but leaving litter in the user's campaign folder is its
        # own small betrayal.
        if part.exists():
            part.unlink(missing_ok=True)
