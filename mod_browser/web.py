"""HTTP: the public site and the local-only admin API, on two listeners.

Public listener (behind Caddy, Internet-facing, no login):
  GET /             the page
  GET /static/...   its CSS and JS
  GET /api/status   server state, players, TPS, last restart, address
  GET /api/mods     the pack's mod list; ?q= &side= &kind= filter it (the
                    page's search box uses these, so matching lives here only)
  GET /api/health   liveness

  GET /add          the "find a mod" page (search, version picker, verdict)
  GET /api/catalog/search?q=            Modrinth (and CurseForge when enabled), or a pasted CurseForge id
  GET /api/catalog/versions?source=&id= the versions for NeoForge 1.21.1 and the default
  GET /api/catalog/resolve?source=&id=&version=   what adding it would do

  GET /queue        what friends asked for, by whom, and where each stands
  GET /api/requests the same as JSON; POST /api/requests {name, source, id, version?} asks
  GET /admin        the owner's page; every /admin route needs the vault password (401 without it)
  /admin/api/requests[...]   list, add, approve, deny, override, remove, requeue (JSON)
  POST /admin/api/apply {mode}, /admin/api/apply/cancel, /admin/api/restart-now (= mode now)

Admin listener (bound to loopback inside the container; nothing proxies it):
  GET  /admin-api/v1/health
  GET  /admin-api/v1/requests?since=<seq>     every request changed since a poll
  POST /admin-api/v1/requests                 add as the owner
  POST /admin-api/v1/requests/<id>/<action>   approve | deny | override | remove | requeue; approve and deny
                                              take an optional {"fingerprint"} and answer 409 if the request changed
  POST /admin-api/v1/apply {mode}             the owner asks to apply what is queued: when-empty | now
  POST /admin-api/v1/apply/cancel             withdraw that ask
  GET  /admin-api/v1/maintenance              the maintenance runner's poll: asked for? queued? halted?
  POST /admin-api/v1/maintenance/claim        the runner takes a batch (queued -> testing)
  POST /admin-api/v1/maintenance/release      {batch, reason}: deferred before the server was touched (-> queued)
  POST /admin-api/v1/maintenance/phase        {batch, phase, detail, state?}: what the status page says
  POST /admin-api/v1/maintenance/finish       {batch, outcome, reason}: applied | test-failed | rolled-back, verified
  POST /admin-api/v1/maintenance/halt         {reason}: the runner wants the owner; nothing more is claimed
  POST /admin-api/v1/applier/resume           the runner's recovery verified the server: clear the halt
  GET  /admin-api/v1/upstream                 the daily upstream check: last result, any error (reported once a day)
  POST /admin-api/v1/upstream/check           check now
  The hypervisor reaches it with `pct exec` + `docker exec`, so it needs no password and
  must never be published or proxied.

Writes are POST with a JSON body of at most 8 KiB, `Content-Type:
application/json` (which a cross-site form cannot send without a preflight we
never answer), and, when the browser names an Origin, the same origin as the
Host. A body no route reads closes its connection after the answer, so it can
never be parsed as the next request on a connection Caddy reuses.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import html
import ipaddress
import json
import mimetypes
import re
import sys
import threading
import time
import tomllib
import traceback
from dataclasses import dataclass, field
from functools import lru_cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from . import cfpack
from .catalog import SOURCES, camel, default_version
from .applier import DeskRefused
from .intake import Intake, Refused
from .limits import KeyedLimiter
from .pack import PackCatalog, search
from .prism import PackFiles, instance_zip
from .ports import CatalogPort, InstalledPort, JarPort
from .queue import InvalidTransition, NoSuchRequest, Queue, fingerprint
from .resolver import Busy, NotFound, Verdict, resolve
from .status import StatusMonitor

STATIC = Path(__file__).parent / "static"
_MAX_QUERY = 200
_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
# Resolving can download jars from a CDN, so only a few may run at once.
MAX_RESOLVES = 3
#: /setup's "download these by hand" list: how long CurseForge's answer stands, and how long to
#: wait after it did not answer.
BLOCKED_TTL = 6 * 3600.0
BLOCKED_RETRY = 300.0
MIN_ADMIN_PASSWORD = 20
# Connections served at once per listener. Caddy keeps a small pool of
# upstream connections; anything past this is closed at once rather than
# given a thread, so a burst cannot exhaust the container's pids limit.
MAX_CONNECTIONS = 48
# Seconds a connection may sit idle or half-sent before it is dropped.
SOCKET_TIMEOUT = 15

# A request body is a small JSON object: a name, a mod id, a version id, a reason.
MAX_BODY = 8 * 1024
_ROUTE_ID = r"(\d{1,9})"
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
ADMIN_ACTIONS = ("approve", "deny", "override", "remove", "requeue")

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: https://cdn.modrinth.com https://media.forgecdn.net; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
}

Response = tuple[int, str, bytes, dict[str, str]]


@dataclass
class Browse:
    """The three ports the catalog routes read through, and the cap on concurrent resolves."""

    catalog: CatalogPort
    jars: JarPort
    installed: InstalledPort
    _gate: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(MAX_RESOLVES))

    pack_root: Path | None = None

    def resolve(self, source: str, project_id: str, version_id: str | None) -> Verdict:
        """Raises Busy when MAX_RESOLVES are already running."""
        if not self._gate.acquire(blocking=False):
            raise Busy()
        try:
            return resolve(self.catalog, self.jars, self.installed, source, project_id, version_id, self.pack_root)
        finally:
            self._gate.release()


@dataclass
class Requests:
    """The request queue and the rules that move it."""

    queue: Queue
    intake: Intake


_TRUSTED: list[Any] = [ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128")]


def set_trusted_proxies(networks: list[str]) -> None:
    """Replace the addresses whose X-Forwarded-For is believed (default: loopback only)."""
    _TRUSTED[:] = [ipaddress.ip_network(n.strip(), strict=False) for n in networks if n.strip()]


def is_trusted(peer: str) -> bool:
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(address in net for net in _TRUSTED if net.version == address.version)


_WARNED: set[str] = set()


def _warn_untrusted_once(peer: str) -> None:
    if peer not in _WARNED and len(_WARNED) < 64:
        _WARNED.add(peer)
        sys.stderr.write(f"mod-browser: X-Forwarded-For from {peer} ignored; add it to MOD_BROWSER_TRUSTED_PROXIES if it is the proxy\n")


def client_key(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address[:64])
    except ValueError:
        return "unknown"
    return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 else str(ip)


@dataclass
class Setup:
    """What the Prism instance and the public pack files are built from."""

    files: PackFiles
    pack_url: str
    bootstrap_jar: Path | None = None
    min_mb: int = 2048
    max_mb: int = 6144
    #: CurseForge file ids -> the ones it hands out no URL for (CurseForgeCatalog.blocked_files).
    blocked_files: Callable[[list[str]], set[str]] | None = None
    export_http: Any = None
    export_match: Callable[[int, str], dict[str, int] | None] | None = None


@dataclass
class Req:
    """One request to a dynamic route."""

    method: str
    path: str
    query: dict[str, list[str]]
    headers: Any
    body: bytes
    match: re.Match[str]
    peer: str = ""

    def json(self) -> dict[str, Any]:
        if not self.body:
            return {}
        try:
            data = json.loads(self.body)
        except ValueError as exc:
            raise Refused(400, "The body is not JSON.") from exc
        if not isinstance(data, dict):
            raise Refused(400, "The body must be a JSON object.")
        return data

    @property
    def address(self) -> str:
        """Who is asking. Caddy runs beside this app and sets X-Forwarded-For; its last entry is
        believed only when the connection itself comes from a trusted proxy address (loopback
        unless MOD_BROWSER_TRUSTED_PROXIES says otherwise), so no one else can choose their own
        identity. Anything that is not an IP address comes back as "unknown"."""
        forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
        if forwarded and not is_trusted(self.peer):
            # Either a caller choosing its own identity (ignored), or the proxy is not where we think:
            # then every friend shares the proxy's address and one limit. Say so, once per peer.
            _warn_untrusted_once(self.peer)
            forwarded = ""
        try:
            return str(ipaddress.ip_address((forwarded or self.peer)[:64]))
        except ValueError:
            return "unknown"

    @property
    def client(self) -> str:
        """The address, for rate limits. IPv6 clients are grouped by /64, so rotating the low bits buys nothing."""
        return client_key(self.address)


def _log_decision(req: Req, action: str, request_id: int) -> None:
    """One line per owner decision, to stderr (the container log keeps it): when, what, from which
    address, and through which door, since /admin is reachable from the Internet with the password
    and the Discord cards come in over the loopback API."""
    door = "/admin" if req.path.startswith("/admin/") else "loopback"
    when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    sys.stderr.write(f"mod-browser: decision {when} {action} request {request_id} from {req.address} via {door}\n")


DynamicRoute = tuple[str, "re.Pattern[str]", Callable[[Req], "Response"]]


def _json(body: Any, status: int = 200) -> Response:
    return status, "application/json", json.dumps(body, separators=(",", ":")).encode(), {"Cache-Control": "no-store"}


def _error(status: HTTPStatus, message: str) -> Response:
    return _json({"error": message}, status.value)


class App:
    """The routes, with the ports wired in. Tests build one with fakes."""

    def __init__(self, monitor: StatusMonitor, catalog: PackCatalog, name: str = "Tel Aviv",
                 browse: "Browse | None" = None, requests: "Requests | None" = None,
                 admin_password: str | None = None, applier: Any | None = None, setup: "Setup | None" = None,
                 upstream: Any | None = None):
        self.applier = applier
        self.upstream = upstream
        self._owner_lock = threading.Lock()
        self.setup = setup
        self._zip: tuple[Any, bytes] | None = None
        self._cf_zip: tuple[str, bytes] | None = None
        self._cf_export_lock = threading.Lock()
        self.monitor, self.catalog, self.name, self.browse = monitor, catalog, name, browse
        if browse is not None:
            browse.pack_root = catalog.root
        self.requests = requests if browse is not None else None
        # An unset or short password leaves /admin shut (404), never open.
        self._admin_password = admin_password if admin_password and len(admin_password) >= MIN_ADMIN_PASSWORD else None
        self._bad_logins = KeyedLimiter(10, 60.0, ceiling=300)
        pages = ("index.html", "add.html", "queue.html", "admin.html", "setup.html")
        self._page, self._add_page, self._queue_page, self._admin_page, self._setup_page = (
            self._render(f, name, monitor.address, browse is not None, self.requests is not None, setup is not None)
            for f in pages)
        self._mods_json: tuple[str, bytes] | None = None
        self._blocked: tuple[str, set[str], float] | None = None
        self._blocked_lock = threading.Lock()
        self._blocked_running = False
        self._blocked_retry_at = float("-inf")
        self._clock = time.monotonic

    @staticmethod
    def _render(filename: str, name: str, address: str, browsing: bool, queueing: bool = False,
                setting_up: bool = False) -> bytes:
        text = (STATIC / filename).read_text()
        links = []
        if browsing:
            links.append('<a href="/add">Looking for a mod that is not in the pack? Find one.</a>')
        if queueing:
            links.append('<a href="/queue">See what friends have asked for.</a>')
        if setting_up:
            links.append('<a href="/setup">Set up the game on your computer.</a>')
        text = text.replace("{{addlink}}", "<p>" + " ".join(links) + "</p>" if links else "")
        # The nav names only the pages this site serves, the same switches as the links above.
        here = {"index.html": "/", "add.html": "/add", "queue.html": "/queue", "setup.html": "/setup"}.get(filename)
        nav = [("/", "Status", True), ("/add", "Find a mod", browsing), ("/queue", "Requests", queueing),
               ("/setup", "Set up", setting_up)]
        text = text.replace("{{navlinks}}", "".join(
            '<li><a href="%s"%s>%s</a></li>' % (href, ' aria-current="page"' if href == here else "", label)
            for href, label, on in nav if on))
        text = text.replace("{{requesting}}", "true" if queueing else "false")
        for key, value in {"name": name, "address": address}.items():
            text = text.replace("{{" + key + "}}", html.escape(value))
        return text.encode()

    # ---- public ----
    def page(self, query: dict[str, list[str]]) -> Response:
        return 200, "text/html; charset=utf-8", self._page, {"Cache-Control": "no-cache"}

    def status(self, query: dict[str, list[str]]) -> Response:
        snapshot = self.monitor.snapshot()
        if self.applier is not None and self.applier.enabled:
            snapshot = {**snapshot, "apply": self.applier.status()}
        return _json(snapshot)

    def mods(self, query: dict[str, list[str]]) -> Response:
        def one(name: str) -> str:
            return (query.get(name) or [""])[0][:_MAX_QUERY]

        data = self.catalog.catalog()
        q, side, kind = one("q"), one("side"), one("kind")
        if q or side or kind:
            found = search(data["mods"], q, side, kind)
            return _json({**data, "mods": found, "matched": len(found)})
        # The whole list is the common answer: encode it once per pack commit.
        cached = self._mods_json
        if cached is None or cached[0] != data["pack"]["commit"]:
            cached = self._mods_json = (data["pack"]["commit"], _json(data)[2])
        return 200, "application/json", cached[1], {"Cache-Control": "no-store"}

    def health(self, query: dict[str, list[str]]) -> Response:
        return _json({"ok": True})

    # ---- catalog: read-only browsing; requests come with the queue ----
    def add_page(self, query: dict[str, list[str]]) -> Response:
        return 200, "text/html; charset=utf-8", self._add_page, {"Cache-Control": "no-cache"}

    def _failed(self, exc: Exception) -> Response:
        if isinstance(exc, NotFound):
            return _error(HTTPStatus.NOT_FOUND, str(exc))
        sys.stderr.write("mod-browser: catalog request failed\n" + "".join(traceback.format_exception(exc)))
        return _error(HTTPStatus.BAD_GATEWAY, "Modrinth or CurseForge did not answer; try again shortly.")

    def catalog_search(self, query: dict[str, list[str]]) -> Response:
        q = ((query.get("q") or [""])[0]).strip()[:100]
        if len(q) < 2:
            return _error(HTTPStatus.BAD_REQUEST, "search needs at least two characters")
        projects, warnings = self.browse.catalog.search(q)
        return _json({"query": q, "results": camel(projects), "warnings": warnings})

    def _source_and_id(self, query: dict[str, list[str]]) -> tuple[str, str] | None:
        source, ident = ((query.get(k) or [""])[0] for k in ("source", "id"))
        return (source, ident) if source in SOURCES and _ID.match(ident) else None

    def catalog_versions(self, query: dict[str, list[str]]) -> Response:
        want = self._source_and_id(query)
        if want is None:
            return _error(HTTPStatus.BAD_REQUEST, "source and id are required")
        try:
            versions = self.browse.catalog.versions(*want)
        except Exception as exc:  # noqa: BLE001
            return self._failed(exc)
        pick = default_version(versions)
        return _json({
            "default": {"id": pick[0].id, "fallback": pick[1]} if pick else None,
            "versions": [{"id": v.id, "versionNumber": v.version_number, "channel": v.channel,
                          "publishedAt": v.published_at, "fileName": v.file_name, "blocked": v.blocked}
                         for v in versions],
        })

    def catalog_resolve(self, query: dict[str, list[str]]) -> Response:
        want = self._source_and_id(query)
        if want is None:
            return _error(HTTPStatus.BAD_REQUEST, "source and id are required")
        version = (query.get("version") or [None])[0]
        if version is not None and not _ID.match(version):
            return _error(HTTPStatus.BAD_REQUEST, "bad version")
        try:
            return _json(camel(self.browse.resolve(*want, version)))
        except Busy:
            return _error(HTTPStatus.TOO_MANY_REQUESTS, "busy, try again in a moment")
        except Exception as exc:  # noqa: BLE001
            return self._failed(exc)

    # ---- requests: friends ----
    def _page_of(self, body: bytes) -> Callable[[Req], Response]:
        return lambda req: (200, "text/html; charset=utf-8", body, {"Cache-Control": "no-cache"})

    def _same_origin(self, req: Req) -> None:
        """A write must be JSON from this site: a form on another site can send neither."""
        if not (req.headers.get("Content-Type") or "").lower().startswith("application/json"):
            raise Refused(415, "Send JSON.")
        origin, host = req.headers.get("Origin"), req.headers.get("Host")
        if origin and host and urlsplit(origin).netloc != host:
            raise Refused(403, "Cross-site writes are refused.")

    def _answering(self, fn: Callable[[Req], Response]) -> Callable[[Req], Response]:
        """Turns the domain's refusals into answers, and an unexpected failure into a 503."""
        def run(req: Req) -> Response:
            try:
                return fn(req)
            except Refused as r:
                return _json({"error": r.message, **r.details}, r.status)
            except InvalidTransition as exc:
                return _error(HTTPStatus.CONFLICT, str(exc))
            except NoSuchRequest:
                return _error(HTTPStatus.NOT_FOUND, "no such request")
            except Busy:
                return _error(HTTPStatus.TOO_MANY_REQUESTS, "busy, try again in a moment")
            except NotFound as exc:
                return _error(HTTPStatus.NOT_FOUND, str(exc))
        return run

    def list_public(self, req: Req) -> Response:
        # An upstream update is the owner's alone: it is not an ask a friend made.
        return _json({"requests": [r.public() for r in reversed(self.requests.queue.all()) if r.kind != "upstream"]})

    def submit(self, req: Req) -> Response:
        self._same_origin(req)
        body = req.json()
        source, ident, version = (str(body.get(k) or "") for k in ("source", "id", "version"))
        if source not in SOURCES or not _ID.match(ident) or (version and not _ID.match(version)):
            raise Refused(400, "source and id are required")
        made = self.requests.intake.submit(str(body.get("name") or ""), source, ident, version or None, req.client)
        return _json({"request": made.public()}, 201)

    # ---- requests: the owner (same operations on /admin/api, behind the password, and on the loopback API) ----
    def _owner_list(self, req: Req) -> Response:
        raw = (req.query.get("since") or ["0"])[0]
        since = int(raw) if raw.isdigit() else 0
        found = self.requests.queue.all(since)
        return _json({"requests": [r.admin() for r in found], "seq": max((r.seq for r in found), default=since)})

    def _owner_add(self, req: Req) -> Response:
        self._same_origin(req)
        body = req.json()
        source, ident, version = (str(body.get(k) or "") for k in ("source", "id", "version"))
        if source not in SOURCES or not _ID.match(ident) or (version and not _ID.match(version)):
            raise Refused(400, "source and id are required")
        made = self.requests.intake.add_directly(source, ident, version or None)
        _log_decision(req, "add", made.id)
        return _json({"request": made.admin()}, 201)

    def _owner_act(self, req: Req) -> Response:
        self._same_origin(req)
        request_id, action = int(req.match.group(1)), req.match.group(2)
        intake, body = self.requests.intake, req.json()
        expected = body.get("fingerprint")
        if expected is not None and (action not in ("approve", "deny") or not isinstance(expected, str)
                                     or not _FINGERPRINT.match(expected)):
            raise Refused(400, "fingerprint is 64 lowercase hex characters, and only for approve or deny")
        # Owner actions are serialized, so nothing an owner can do (an override from /admin) changes the
        # request between this check and the approval it guards.
        with self._owner_lock:
            if expected is not None and fingerprint(self.requests.queue.get(request_id).admin()) != expected:
                raise Refused(409, "The request changed since it was checked; look at it again.",
                              {"fingerprint": self.requests.queue.get(request_id).admin()["fingerprint"]})
            response = self._owner_do(request_id, action, intake, body)
        _log_decision(req, action, request_id)
        return response

    def _owner_do(self, request_id: int, action: str, intake: Intake, body: dict[str, Any]) -> Response:
        if action == "approve":
            done = intake.approve(request_id)
        elif action == "deny":
            done = intake.deny(request_id, str(body.get("reason") or ""))
        elif action == "override":
            version = str(body.get("version") or "")
            if not _ID.match(version):
                raise Refused(400, "version is required")
            done = intake.override(request_id, version)
        elif action == "remove":
            done = intake.remove(request_id)
        else:
            done = intake.requeue(request_id)
        return _json({"request": done.admin()})

    # ---- applying: the owner asks, the maintenance runner (started from the hypervisor) does the work ----
    def _desk(self) -> Any:
        if self.applier is None or not self.applier.enabled:
            raise Refused(409, "The applier is switched off.")
        return self.applier

    def _desked(self, fn: Callable[[Req], Any], write: bool = True) -> Callable[[Req], Response]:
        def run(req: Req) -> Response:
            if write:
                self._same_origin(req)
            try:
                return _json({"apply": fn(req)})
            except DeskRefused as exc:
                raise Refused(exc.status, exc.message) from exc
        return run

    def _apply(self, req: Req) -> Any:
        return self._desk().request(str(req.json().get("mode") or "when-empty"))

    def _restart_now(self, req: Req) -> Any:
        return self._desk().request("now")

    def _cancel(self, req: Req) -> Any:
        return self._desk().cancel()

    def _maintenance(self, req: Req) -> Any:
        return self._desk().pending()

    def _claim(self, req: Req) -> Any:
        return self._desk().claim()

    @staticmethod
    def _batch_of(body: dict[str, Any]) -> int:
        batch = body.get("batch")
        if not isinstance(batch, int) or isinstance(batch, bool) or batch < 1:
            raise Refused(400, "batch is required")
        return batch

    def _release(self, req: Req) -> Any:
        body = req.json()
        return self._desk().release(self._batch_of(body), str(body.get("reason") or ""))

    def _phase(self, req: Req) -> Any:
        body = req.json()
        batch = self._batch_of(body) if body.get("batch") is not None else None
        state = body.get("state")
        return self._desk().phase(batch, str(body.get("phase") or ""), str(body.get("detail") or ""),
                                  str(state) if state is not None else None)

    def _finish(self, req: Req) -> Any:
        body = req.json()
        return self._desk().finish(self._batch_of(body), str(body.get("outcome") or ""), str(body.get("reason") or ""))

    def _halt(self, req: Req) -> Any:
        return self._desk().halt(str(req.json().get("reason") or ""))

    def _resume(self, req: Req) -> Any:
        """Loopback only: a halt is never cleared from the Internet."""
        return self._desk().resume()

    def _upstream_status(self, req: Req) -> Response:
        return _json({"upstream": self.upstream.status() if self.upstream is not None else {"configured": False}})

    def _upstream_check(self, req: Req) -> Response:
        self._same_origin(req)
        if self.upstream is None:
            raise Refused(409, "Upstream checks are not set up.")
        return _json({"upstream": self.upstream.check()})

    def _password_ok(self, req: Req) -> bool:
        header = req.headers.get("Authorization") or ""
        if not header.startswith("Basic "):
            return False
        try:
            _, _, given = base64.b64decode(header[6:], validate=True).decode("utf-8").partition(":")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return False
        return hmac.compare_digest(given.encode(), self._admin_password.encode())

    def _behind_password(self, fn: Callable[[Req], Response]) -> Callable[[Req], Response]:
        def guarded(req: Req) -> Response:
            if self._admin_password is None:
                return _error(HTTPStatus.NOT_FOUND, "not found")
            if self._password_ok(req):
                return fn(req)  # the right password always gets in, and is never counted
            if self._bad_logins.full(req.client):
                return _error(HTTPStatus.TOO_MANY_REQUESTS, "too many wrong passwords; wait a minute")
            self._bad_logins.record(req.client)
            status, kind, body, headers = _error(HTTPStatus.UNAUTHORIZED, "password required")
            return status, kind, body, {**headers, "WWW-Authenticate": 'Basic realm="Tel Aviv admin", charset="UTF-8"'}
            return fn(req)
        return guarded

    # ---- setting up: the Prism instance, the public pack files, what changed ----
    def setup_info(self, req: Req) -> Response:
        data = self.catalog.catalog()
        pack = data["pack"]
        # Only what a player installs: the server's own copies come from Ansible, not this page.
        player = [m for m in data["mods"] if m["side"] != "server"]
        blocked = self._blocked_files(pack["commit"], [m["curseforgeFile"] for m in player if m.get("curseforgeFile")])
        have_jar = self.setup.bootstrap_jar is not None and self.setup.bootstrap_jar.is_file()
        cf_missing = cfpack.missing(data["mods"], direct=self.setup.export_http is not None)
        return _json({
            "address": self.monitor.address,
            "packUrl": self.setup.pack_url,
            "minecraft": pack["minecraft"], "neoforge": pack["neoforge"],
            "instance": {"available": have_jar, "url": "/prism/instance.zip", "memoryMb": self.setup.max_mb},
            # Every player-side entry needs CurseForge ids or a pinned direct mod source.
            "curseforge": {"available": not cf_missing, "url": "/curseforge/pack.zip",
                           "missing": [m["name"] for m in cf_missing]},
            "manual": [{"name": m["name"], "filename": m["filename"], "url": m["source"]["url"]}
                       for m in player if m.get("manual") or m.get("curseforgeFile") in blocked],
            "pack": {"commit": pack["commit"], "version": pack["version"]},
        })

    def _blocked_files(self, commit: str, file_ids: list[str]) -> set[str]:
        """Which of these CurseForge hands out no URL for, as last learned for this pack commit.

        Never asked on the request path: a stale or missing answer starts one background check
        (never two at once) and the page answers now with what is known, the notes' list at the
        least. An answer is refreshed after BLOCKED_TTL, since an author can switch distribution
        off without the pack changing; after a failure the next try waits BLOCKED_RETRY.
        """
        check = self.setup.blocked_files if self.setup else None
        if check is None or not file_ids:
            return set()
        now = self._clock()
        with self._blocked_lock:
            known = self._blocked if self._blocked and self._blocked[0] == commit else None
            stale = known is None or now - known[2] >= BLOCKED_TTL
            if stale and not self._blocked_running and now >= self._blocked_retry_at:
                self._blocked_running = True
                threading.Thread(target=self._check_blocked, args=(check, commit, list(file_ids)), daemon=True).start()
            return known[1] if known else set()

    def _check_blocked(self, check: Callable[[list[str]], set[str]], commit: str, file_ids: list[str]) -> None:
        try:
            found = check(file_ids)
        except Exception:  # noqa: BLE001 - CurseForge down must not take /setup with it
            sys.stderr.write("mod-browser: CurseForge blocked-file check failed\n" + traceback.format_exc())
            with self._blocked_lock:
                self._blocked_running, self._blocked_retry_at = False, self._clock() + BLOCKED_RETRY
            return
        with self._blocked_lock:
            self._blocked, self._blocked_running = (commit, found, self._clock()), False

    def pack_changes(self, req: Req) -> Response:
        since = (req.query.get("since") or [""])[0]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
            return _error(HTTPStatus.BAD_REQUEST, "since must be a date like 2026-11-12")
        return _json(self.catalog.changes(since))

    def prism_zip(self, req: Req) -> Response:
        jar = self.setup.bootstrap_jar
        if jar is None or not jar.is_file():
            return _error(HTTPStatus.NOT_FOUND, "the instance is not available yet")
        stat = jar.stat()
        key = (self.catalog.catalog()["pack"]["commit"], stat.st_size, stat.st_mtime_ns, self.setup.pack_url)
        if self._zip is None or self._zip[0] != key:
            pack = tomllib.loads((self.setup.files.root / "pack.toml").read_text())
            blob = instance_zip(pack, jar.read_bytes(), name=self.name, pack_url=self.setup.pack_url,
                                max_mb=self.setup.max_mb, min_mb=self.setup.min_mb)
            self._zip = (key, blob)
        filename = re.sub(r"[^A-Za-z0-9]+", "-", self.name).strip("-") or "instance"
        return 200, "application/zip", self._zip[1], {
            "Content-Disposition": f'attachment; filename="{filename}.zip"', "Cache-Control": "no-cache"}

    def curseforge_zip(self, req: Req) -> Response:
        if not self._cf_export_lock.acquire(blocking=False):
            return _error(HTTPStatus.SERVICE_UNAVAILABLE, "the client import is being prepared; try again shortly")
        try:
            return self._curseforge_zip(req)
        finally:
            self._cf_export_lock.release()

    def _curseforge_zip(self, req: Req) -> Response:
        data = self.catalog.catalog()
        if cfpack.missing(data["mods"], direct=self.setup.export_http is not None):
            return _error(HTTPStatus.NOT_FOUND, "the CurseForge import is not available: some mods are not on CurseForge")
        commit = data["pack"]["commit"]
        if self._cf_zip is None or self._cf_zip[0] != commit:
            pack = tomllib.loads((self.setup.files.root / "pack.toml").read_text())
            version = f"{data['pack'].get('version') or 'pack'} ({commit[:7]})"
            mods, overrides = data["mods"], self.setup.files.overrides()
            if self.setup.export_http is not None:
                try:
                    mods, direct = cfpack.prepare(mods, self.setup.export_http, self.setup.export_match)
                    if overrides.keys() & direct.keys():
                        raise ValueError("a mod override collides with an indexed pack file")
                    overrides.update(direct)
                except Exception:
                    return _error(HTTPStatus.BAD_GATEWAY, "the client import could not be verified; try again shortly")
            blob = cfpack.modpack_zip(pack, mods, overrides, name=self.name, version=version)
            self._cf_zip = (commit, blob)
        filename = (re.sub(r"[^A-Za-z0-9]+", "-", self.name).strip("-") or "pack") + "-CurseForge"
        return 200, "application/zip", self._cf_zip[1], {
            "Content-Disposition": f'attachment; filename="{filename}.zip"', "Cache-Control": "no-cache"}

    def pack_file(self, req: Req) -> Response:
        rel = unquote(req.match.group(1))
        data = None if "\x00" in rel or "\\" in rel else self.setup.files.read(rel)
        if data is None:
            return _error(HTTPStatus.NOT_FOUND, "not found")
        kind = "text/plain; charset=utf-8" if rel.endswith(".toml") else "application/octet-stream"
        fresh = rel in ("pack.toml", "index.toml")
        return 200, kind, data, {"Cache-Control": "no-cache" if fresh else "public, max-age=60"}

    def _setup_dynamic(self) -> list[DynamicRoute]:
        if self.setup is None:
            return []
        answer = self._answering
        return [
            ("GET", re.compile(r"^/setup$"), self._page_of(self._setup_page)),
            ("GET", re.compile(r"^/api/setup$"), answer(self.setup_info)),
            ("GET", re.compile(r"^/api/pack/changes$"), answer(self.pack_changes)),
            ("GET", re.compile(r"^/prism/instance\.zip$"), answer(self.prism_zip)),
            ("GET", re.compile(r"^/curseforge/pack\.zip$"), answer(self.curseforge_zip)),
            ("GET", re.compile(r"^/pack/(.{1,200})$"), answer(self.pack_file)),
        ]

    @property
    def public_dynamic(self) -> list[DynamicRoute]:
        return [*self._setup_dynamic(), *self._request_dynamic()]

    def _request_dynamic(self) -> list[DynamicRoute]:
        if self.requests is None:
            return []
        answer = self._answering
        root = re.compile(r"^/admin/api/requests$")
        act = re.compile(rf"^/admin/api/requests/{_ROUTE_ID}/({'|'.join(ADMIN_ACTIONS)})$")
        guard = self._behind_password
        return [
            ("GET", re.compile(r"^/queue$"), self._page_of(self._queue_page)),
            ("GET", re.compile(r"^/api/requests$"), answer(self.list_public)),
            ("POST", re.compile(r"^/api/requests$"), answer(self.submit)),
            ("GET", re.compile(r"^/admin$"), guard(self._page_of(self._admin_page))),
            ("GET", root, guard(answer(self._owner_list))),
            ("POST", root, guard(answer(self._owner_add))),
            ("POST", act, guard(answer(self._owner_act))),
            ("POST", re.compile(r"^/admin/api/restart-now$"), guard(answer(self._desked(self._restart_now)))),
            ("POST", re.compile(r"^/admin/api/apply$"), guard(answer(self._desked(self._apply)))),
            ("POST", re.compile(r"^/admin/api/apply/cancel$"), guard(answer(self._desked(self._cancel)))),
            ("GET", re.compile(r"^/admin/api/upstream$"), guard(answer(self._upstream_status))),
            ("POST", re.compile(r"^/admin/api/upstream/check$"), guard(answer(self._upstream_check))),
        ]

    @property
    def admin_dynamic(self) -> list[DynamicRoute]:
        if self.requests is None:
            return []
        answer = self._answering
        return [
            ("GET", re.compile(r"^/admin-api/v1/requests$"), answer(self._owner_list)),
            ("POST", re.compile(r"^/admin-api/v1/requests$"), answer(self._owner_add)),
            ("POST", re.compile(rf"^/admin-api/v1/requests/{_ROUTE_ID}/({'|'.join(ADMIN_ACTIONS)})$"), answer(self._owner_act)),
            ("POST", re.compile(r"^/admin-api/v1/restart-now$"), answer(self._desked(self._restart_now))),
            ("POST", re.compile(r"^/admin-api/v1/apply$"), answer(self._desked(self._apply))),
            ("POST", re.compile(r"^/admin-api/v1/apply/cancel$"), answer(self._desked(self._cancel))),
            ("GET", re.compile(r"^/admin-api/v1/maintenance$"), answer(self._desked(self._maintenance, write=False))),
            ("POST", re.compile(r"^/admin-api/v1/maintenance/claim$"), answer(self._desked(self._claim))),
            ("POST", re.compile(r"^/admin-api/v1/maintenance/release$"), answer(self._desked(self._release))),
            ("POST", re.compile(r"^/admin-api/v1/maintenance/phase$"), answer(self._desked(self._phase))),
            ("POST", re.compile(r"^/admin-api/v1/maintenance/finish$"), answer(self._desked(self._finish))),
            ("POST", re.compile(r"^/admin-api/v1/maintenance/halt$"), answer(self._desked(self._halt))),
            ("POST", re.compile(r"^/admin-api/v1/applier/resume$"), answer(self._desked(self._resume))),
            ("GET", re.compile(r"^/admin-api/v1/upstream$"), answer(self._upstream_status)),
            ("POST", re.compile(r"^/admin-api/v1/upstream/check$"), answer(self._upstream_check)),
        ]

    @property
    def public_routes(self) -> dict[str, Callable[[dict[str, list[str]]], Response]]:
        routes = {"/": self.page, "/api/status": self.status, "/api/mods": self.mods, "/api/health": self.health}
        if self.browse:
            routes.update({"/add": self.add_page, "/api/catalog/search": self._guarded(self.catalog_search),
                           "/api/catalog/versions": self.catalog_versions, "/api/catalog/resolve": self.catalog_resolve})
        return routes

    def _guarded(self, route: Callable[[dict[str, list[str]]], Response]) -> Callable[[dict[str, list[str]]], Response]:
        def wrapped(query: dict[str, list[str]]) -> Response:
            try:
                return route(query)
            except Exception as exc:  # noqa: BLE001
                return self._failed(exc)
        return wrapped

    # ---- admin (loopback only) ----
    @property
    def admin_routes(self) -> dict[str, Callable[[dict[str, list[str]]], Response]]:
        return {"/admin-api/v1/health": self.health}


@lru_cache(maxsize=32)
def _static(path: str) -> Response | None:
    if not path.startswith("/static/"):
        return None
    name = path.removeprefix("/static/")
    target = (STATIC / name).resolve()
    if STATIC.resolve() not in target.parents or not target.is_file():
        return None
    kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    if kind.startswith("text/") or kind == "application/javascript":
        kind += "; charset=utf-8"
    return 200, kind, target.read_bytes(), {"Cache-Control": "public, max-age=300"}


def _handler(routes: Callable[[], dict[str, Callable[..., Response]]], dynamic: Callable[[], list[DynamicRoute]],
             serve_static: bool):
    class Handler(BaseHTTPRequestHandler):
        server_version = "mod-browser"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        timeout = SOCKET_TIMEOUT

        def log_message(self, fmt: str, *args: Any) -> None:  # Caddy logs requests
            pass

        def log_error(self, fmt: str, *args: Any) -> None:
            sys.stderr.write("mod-browser: " + (fmt % args) + "\n")

        def _has_body(self) -> bool:
            length = self.headers.get("Content-Length", "0").strip() or "0"
            return length != "0" or "Transfer-Encoding" in self.headers

        def _respond(self, response: Response, head: bool, extra: dict[str, str] | None = None) -> None:
            status, kind, body, headers = response
            if self._has_body():
                self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for key, value in {**SECURITY_HEADERS, **headers, **(extra or {})}.items():
                self.send_header(key, value)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _body(self) -> bytes | None:
            """The request body, or None after answering 411/413 (the connection is then closed)."""
            length = self.headers.get("Content-Length", "")
            if "Transfer-Encoding" in self.headers or not length.isdigit():
                if length == "" and "Transfer-Encoding" not in self.headers:
                    return b""
                self.close_connection = True
                self._respond(_error(HTTPStatus.LENGTH_REQUIRED, "send a Content-Length"), head=False)
                return None
            if int(length) > MAX_BODY:
                self.close_connection = True
                self._respond(_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large"), head=False)
                return None
            return self.rfile.read(int(length))

        def _dispatch(self, head: bool, method: str = "GET") -> None:
            url = urlsplit(self.path)
            for verb, pattern, fn in dynamic():
                match = pattern.match(url.path)
                if verb == method and match:
                    body = self._body()
                    if body is None:
                        return
                    try:
                        response = fn(Req(method, url.path, parse_qs(url.query), self.headers, body, match, self.client_address[0]))
                    except Exception:  # noqa: BLE001
                        sys.stderr.write(f"mod-browser: {url.path} failed\n{traceback.format_exc()}")
                        response = _error(HTTPStatus.SERVICE_UNAVAILABLE, "temporarily unavailable")
                    self._respond(response, head)
                    return
            if method not in ("GET", "HEAD"):
                self._refuse()
                return
            route = routes().get(url.path)
            try:
                if route:
                    response = route(parse_qs(url.query))
                else:
                    response = (_static(url.path) if serve_static else None) or _error(HTTPStatus.NOT_FOUND, "not found")
            except Exception:  # noqa: BLE001 - one bad read must not kill the listener
                sys.stderr.write(f"mod-browser: {url.path} failed\n{traceback.format_exc()}")
                response = _error(HTTPStatus.SERVICE_UNAVAILABLE, "temporarily unavailable")
            self._respond(response, head)

        def do_GET(self) -> None:
            self._dispatch(head=False)

        def do_HEAD(self) -> None:
            self._dispatch(head=True)

        def do_POST(self) -> None:
            self._dispatch(head=False, method="POST")

        def _refuse(self) -> None:
            # The body is never read, so the connection must not be reused.
            self.close_connection = True
            self._respond(_error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed"), head=False,
                          extra={"Allow": "GET, HEAD"})

        def do_PUT(self) -> None:
            self._refuse()

        do_PATCH = do_DELETE = do_OPTIONS = do_PUT

    return Handler


class _BoundedServer(ThreadingHTTPServer):
    """A thread per connection, up to MAX_CONNECTIONS; past that, close at once."""

    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address):  # type: ignore[override]
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):  # type: ignore[override]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class Servers:
    """Both listeners, each on its own thread."""

    def __init__(self, app: App, public: tuple[str, int], admin: tuple[str, int]):
        self.public = _BoundedServer(public, _handler(lambda: app.public_routes, lambda: app.public_dynamic, serve_static=True))
        self.admin = _BoundedServer(admin, _handler(lambda: app.admin_routes, lambda: app.admin_dynamic, serve_static=False))
        self._threads = [threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
                         for s in (self.public, self.admin)]

    def start(self) -> "Servers":
        for thread in self._threads:
            thread.start()
        return self

    def stop(self) -> None:
        for server in (self.public, self.admin):
            server.shutdown()
            server.server_close()
