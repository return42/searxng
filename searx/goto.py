# SPDX-License-Identifier: AGPL-3.0-or-later
"""Redirect proxy for GOTO url

Related:

- https://brave.com/blog/google-goto-anti-scraping/

"""

import typing as t
import hashlib
import hmac
import time
import urllib.parse

import msgspec
import flask
from curl_cffi.requests.exceptions import RequestException

from searx import logger
from searx.urltype import URLType
from searx import get_setting
from searx.extended_types import sxng_request, SXNG_Response
from searx.network import get, stream  # see https://github.com/searxng/searxng/issues/762

GOTO_PROXY_LIFETIME = 3600
"""Lifetime of a proxy URL in seconds."""
SECRET: bytes = get_setting("server.secret_key").encode("utf-8")  # pyright: ignore[reportAny]

log = logger.getChild("goto")
token_encoder = msgspec.json.Encoder(order="sorted")

app = flask.Blueprint("goto", __name__)
"""Blueprint for the /goto endpoint."""

MethodT = t.Literal["proxy_redirect", "proxy_get"]
"""Method that determines how the GOTO URL is to be handled.

proxy_redirect:
  The HTTP redirect of the cloaked URL is fetched from upstream and the HTTP
  status und "Location" are passed downstream to the client.

proxy_get:
  Forwards an HTTP GET request 1:1 through the proxy.  The HTTP body from the
  upstream is streamed to the client, only the *hop by hop* headers are removed
  from the response
"""

Methods: tuple[str] = t.get_args(MethodT)
"""List of GOTO method names."""


class GotoURL(URLType):
    """URL that must be handled by a redirect proxy (EP: ``/goto``)"""

    url: str
    """GOTO url (cloaking scheme)"""

    link: str = ""
    """Alternative URL that should be displayed to the user as long as the real
    URL is not yet known."""

    method: MethodT = "proxy_redirect"
    """Method that determines how the GOTO URL is to be handled."""

    token: str = ""
    """The token is built at the time of serialization (``self.encode()``) and
    is valid from then on for 60 minutes."""

    proxy_expire: int = 0
    """Time from which the proxy URL becomes invalid.  If not set, a default is
    applied where the proxy URL becomes invalid in :py:obj:GOTO_PROXY_LIFETIME:
    seconds after :py:obj:`GotoURl.proxy_url()` has been generated.
    """

    def __str__(self) -> str:
        return self.proxy_url()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.method not in Methods:
            raise ValueError(f"GotoURL.method named {self.method} is unknown")

    def _new_token(self) -> str:
        fields = self.validate_fields()
        del fields["token"]
        return hmac.new(
            SECRET,
            token_encoder.encode(fields),
            hashlib.sha256,
        ).hexdigest()

    def validate_token(self) -> bool:
        return hmac.compare_digest(
            self.token.encode("utf-8"),
            self._new_token().encode("ascii"),
        )

    def proxy_expired(self) -> bool:
        return time.time() >= self.proxy_expire

    def encode(self) -> bytes:
        """Renew :py:obj:`GotoURL.token` and encode to JSON, includes type
        validation.
        """
        self.token = self._new_token()
        return super().encode()

    def proxy_url(self) -> str:
        """Renew :py:obj:`GotoURL.proxy_expire`, encode self object and return
        the generated URL for the GOTO proxy endpoint.
        """
        self.proxy_expire = int(time.time()) + GOTO_PROXY_LIFETIME
        data = self.encode().decode("utf-8")
        return flask.url_for("goto.goto", data=data, _external=True)


@app.route("/goto", methods=["GET", "POST"])
def goto() -> flask.Response | tuple[flask.Response, int]:
    # pylint: disable=too-many-return-statements

    if sxng_request.method == "GET":
        values = sxng_request.args.getlist("data")
        if len(values) != 1:
            return flask.jsonify(error="invalid data URL"), 400
        payload = values[0].encode("utf-8")

    else:
        payload = sxng_request.get_data()

    if size := len(payload) > 8192:
        return flask.jsonify(error=f"GotoURL: payload - exceeds maximum size ({size})"), 413

    # factory build incl. data type validation
    try:
        goto_url = GotoURL.decode(payload)
    except msgspec.ValidationError as exc:
        return flask.jsonify(error=f"GotoURL: payload - ValidationError {exc}"), 400

    if not isinstance(goto_url, GotoURL):
        # Should actually never occur, only as a precaution in case there are
        # cases in the inheritance that would require this type check.
        return goto_url

    if not goto_url.validate_token():
        return flask.jsonify(error="GotoURL: token - isn't valid"), 403

    if goto_url.proxy_expired():
        return flask.jsonify(error="GotoURL: url - has been expired"), 403

    match goto_url.method:
        case "proxy_redirect":
            proxy_resp = proxy_redirect(goto_url=goto_url)
        case "proxy_get":
            proxy_resp = proxy_get(goto_url=goto_url)
        case _:  # pyright: ignore[reportUnnecessaryComparison]
            proxy_resp = (
                # pyright: ignore[reportUnreachable]
                flask.jsonify(error=f"can't handle goto method {goto_url.method}"),
                400,
            )

    return proxy_resp


def proxy_redirect(goto_url: GotoURL) -> flask.Response | tuple[flask.Response, int]:
    g = urllib.parse.urlsplit(goto_url.url)
    if g.scheme not in ("http", "https"):
        return flask.jsonify(error=f"GotoURL: proxy_redirect - cant handle {g.scheme}"), 400
    try:
        resp = get(
            goto_url.url,
            # pass redirects downstream to client, don't follow
            allow_redirects=False,
            timeout=get_setting("outgoing.request_timeout", 3),
        )
        location: str = resp.headers.get("Location") or ""
        status = resp.status_code
        # don't load the response body, close!
        resp.close()
    except RequestException as exc:
        return flask.jsonify(error=f"GotoURL: proxy_redirect - {exc}"), 400

    if not (status in (301, 302, 303, 307, 308) and location):
        return flask.jsonify(error=f"HTTP status {status} from {g.hostname}"), 502

    proxy_resp = flask.Response(status=resp.status_code)
    proxy_resp.headers["Location"] = urllib.parse.urljoin(goto_url.url, location)
    log.debug("proxy_redirect %s", proxy_resp.headers["Location"])
    return proxy_resp


HOP_BY_HOP_HEADERS: set[str] = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
"""Static list of hop-by-hop headers that should always be deleted."""


def filter_hop_by_hop_headers(resp: SXNG_Response) -> list[tuple[str, str]]:
    """Returns the HTTP headers that do not belong to the *hop by hop* headers."""
    con: list[str] = resp.headers.get("Connection", "").split(",")  # type: ignore
    excl: set[str] = HOP_BY_HOP_HEADERS | {n.strip().lower() for n in con}
    return [(name, val) for name, val in resp.headers.items() if name.lower() not in excl and val is not None]


def proxy_get(goto_url: GotoURL) -> flask.Response | tuple[flask.Response, int]:
    """Sends the request from the SearXNG network and streams the response
    downstream to the client (without caching the request). The 'hop to hop'
    headers are removed.
    """
    g = urllib.parse.urlsplit(goto_url.url)
    if g.scheme not in ("http", "https"):
        return flask.jsonify(error=f"GotoURL: proxy_get - cant handle {g.scheme}"), 400

    max_size = 1048576  # 1024 * 1024
    resp = None
    iter_body = None

    def _close():
        nonlocal resp, iter_body
        try:
            if resp:
                resp.close()
                del resp
        except RequestException as exc:
            log.error("Exception while closing response: %s", exc)
        del iter_body

    try:
        resp, iter_body = stream(
            method="GET",
            url=goto_url.url,
            allow_redirects=True,
            timeout=get_setting("outgoing.request_timeout", 3),
        )
    except RequestException as exc:
        return flask.jsonify(error=f"GotoURL: proxy_get - {exc}"), 400

    c_len: str = resp.headers.get("content-length") or ""
    if c_len and c_len.isdigit() and int(c_len) > max_size:
        return flask.jsonify(error=f"content-length ({c_len}) exceeds maximum value"), 400
    if resp.status_code not in (200, 206, 203):
        return flask.jsonify(error=f"HTTP status {resp.status_code} from {g.hostname}"), 502

    proxy = flask.Response(
        iter_body,
        status=resp.status_code,
        headers=filter_hop_by_hop_headers(resp),
    )
    proxy.call_on_close(_close)
    return proxy
