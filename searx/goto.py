# SPDX-License-Identifier: AGPL-3.0-or-later
"""Redirect proxy for GOTO url

Related:

- https://brave.com/blog/google-goto-anti-scraping/

"""

import typing as t
import hashlib
import hmac
import time
from urllib.parse import urljoin, urlsplit

import msgspec
import flask
from curl_cffi.requests.exceptions import RequestException

from searx import logger
from searx import get_setting
from searx.extended_types import sxng_request, SXNG_Response
from searx.network import get, stream  # see https://github.com/searxng/searxng/issues/762

log = logger.getChild("goto")
app = flask.Blueprint("goto", __name__)
"""Blueprint for the /goto endpoint."""

token_encoder = msgspec.json.Encoder(order="sorted")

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


class GotoURL(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """URL that must be handled by a redirect proxy (EP: ``/goto``)"""

    url: str
    """GOTO url (cloaking scheme)"""

    link: str = ""
    """Alternative URL that should be displayed to the user as long as the real
    URL is not yet known."""

    method: MethodT = "proxy_redirect"
    """Method that determines how the GOTO URL is to be handled."""

    token: str = ""
    """The token is built at the time of the instantiation of the class and is
    valid from then on for 60 minutes."""

    expires: int = msgspec.field(default_factory=lambda: int(time.time()) + 3600)
    """Time from which the proxy URL becomes invalid."""

    def __post_init__(self) -> None:
        if not self.token:
            self.token = self._token()
        if self.method not in Methods:
            raise ValueError(f"GotoURL.method named {self.method} is unknown")
        _ = urlsplit(self.url)  # will raise a ValueError if url is invalid

    def _token(self) -> str:
        secret: bytes = get_setting("server.secret_key").encode("utf-8")  # type: ignore
        fields: dict[str, t.Any] = msgspec.to_builtins(self)  # pyright: ignore[reportAny]
        del fields["token"]
        return hmac.new(secret, token_encoder.encode(fields), hashlib.sha256).hexdigest()

    @property
    def token_is_valid(self) -> bool:
        return hmac.compare_digest(
            self.token.encode("utf-8"),
            self._token().encode("ascii"),
        )

    @property
    def has_expired(self) -> bool:
        return time.time() >= self.expires

    def proxy_url(self) -> str:
        """Generates the URL for the GOTO proxy endpoint."""
        data = msgspec.json.encode(self).decode("utf-8")
        return flask.url_for("goto.goto", data=data, _external=True)

    @classmethod
    def from_payload(cls, payload: bytes) -> t.Self | tuple[flask.Response, int]:

        # pylint: disable=too-many-return-statements
        if size := len(payload) > 8192:
            return flask.jsonify(error=f"GotoURL: payload - exceeds maximum size ({size})"), 413
        try:
            raw = msgspec.json.decode(payload)  # pyright: ignore[reportAny]
        except msgspec.DecodeError:
            return flask.jsonify(error="GotoURL: payload - can't decode"), 400

        # There must be a token in the payload, otherwise GotoURL.__post_init__
        # will create a valid token by default and we can no longer test the
        # validity of token (from the payload).

        token = raw.get("token")  # pyright: ignore[reportAny]
        if not (isinstance(token, str) and token):
            return flask.jsonify(error="GotoURL: payload - missing or invalid 'token'"), 400

        # factory build incl. data type validation
        try:
            goto_url = msgspec.convert(raw, type=cls)
        except msgspec.ValidationError as exc:
            return flask.jsonify(error=f"GotoURL: payload - ValidationError {exc}"), 400

        if not goto_url.token_is_valid:
            return flask.jsonify(error="GotoURL: token - isn't valid"), 403

        if goto_url.has_expired:
            return flask.jsonify(error="GotoURL: token - has been expired"), 403

        return goto_url


def proxy_redirect(goto_url: GotoURL) -> flask.Response | tuple[flask.Response, int]:
    g = urlsplit(goto_url.url)
    if g.scheme not in ("http", "https"):
        return flask.jsonify(error=f"GotoURL: proxy_redirect - cant handle {g.scheme}"), 400
    try:
        resp = get(
            goto_url.url,
            # pass redirect downstream, don't follow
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
    proxy_resp.headers["Location"] = urljoin(goto_url.url, location)
    log.debug(f"proxy_redirect")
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


def filter_hop_by_hop_headers(resp: SXNG_Response) -> list[tuple[str, str]]:
    headers: list[str] = resp.headers.get("Connection", "").split(",")  # type: ignore
    excl: set[str] = HOP_BY_HOP_HEADERS | {n.strip().lower() for n in headers}
    return [(name, value) for name, value in resp.headers.items() if name.lower() not in excl and value is not None]


def proxy_get(goto_url: GotoURL) -> flask.Response | tuple[flask.Response, int]:
    g = urlsplit(goto_url.url)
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

    proxy = flask.Response(iter_body, status=resp.status_code, headers=filter_hop_by_hop_headers(resp))
    proxy.call_on_close(_close)
    return proxy


@app.route("/goto", methods=["GET", "POST"])
def goto() -> flask.Response | tuple[flask.Response, int]:

    if sxng_request.method == "GET":
        values = sxng_request.args.getlist("data")
        if len(values) != 1:
            return flask.jsonify(error="invalid data URL"), 400
        payload = values[0].encode("utf-8")

    else:
        payload = sxng_request.get_data()

    obj = GotoURL.from_payload(payload)
    if not isinstance(obj, GotoURL):
        return obj

    match obj.method:
        case "proxy_redirect":
            proxy_resp = proxy_redirect(obj)
        case "proxy_get":
            proxy_resp = proxy_get(obj)
        case _:  # pyright: ignore[reportUnnecessaryComparison]
            proxy_resp = (
                # pyright: ignore[reportUnreachable]
                flask.jsonify(error=f"can't handle goto method {obj.method}"),
                400,
            )

    return proxy_resp
