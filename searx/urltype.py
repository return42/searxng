# SPDX-License-Identifier: AGPL-3.0-or-later
"""Serializable URL"""

__all__ = ["URLType"]

import types
import typing as t
import urllib.parse

import msgspec
import flask

# URL types
# =========

URLTypeT = type["URLType"]
URL_TYPES: list[URLTypeT] = []


class URLMetaCls(msgspec.StructMeta):
    """Meta class for :py:obj::`URLType`."""

    # pylint: disable=too-few-public-methods, bad-classmethod-argument
    def __new__(
        mcs,
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, t.Any],
        /,
        **kwargs: t.Any,  # pyright: ignore[reportAny]
    ) -> type:

        kwargs.setdefault("tag", f'{namespace["__module__"]}.{namespace["__qualname__"]}')
        kwargs.setdefault("tag_field", "type")
        kwargs.setdefault("kw_only", True)
        kwargs.setdefault("forbid_unknown_fields", True)

        # pylint: disable=too-many-function-args
        cls = super().__new__(
            mcs,
            name,
            bases,
            namespace,
            **kwargs,  # pyright: ignore[reportAny]
        )
        URL_TYPES.append(t.cast(URLTypeT, cls))
        return cls


class URLType(msgspec.Struct, metaclass=URLMetaCls):
    """Serializable URL, makes it possible to implement I/O protocols and
    different views of a URL."""

    url: str
    """String representation of the main URL.

    It is checked whether the string is a valid URL and can be split into the
    five (optional) components :py:obj:`urllib.parse.urlsplit`::

        <scheme>://<netloc>/<path>?<query>#<fragment>
    """

    link: str = ""
    """Alternative name of the main URL that should be displayed to the user."""

    def __str__(self) -> str:
        return self.url

    def __post_init__(self) -> None:
        urllib.parse.urlsplit(self.url)  # will raise a ValueError if url is invalid

    def validate_fields(self) -> dict[str, t.Any]:
        """Validate the fields of this url instance."""
        data: dict[str, t.Any] = msgspec.to_builtins(self)  # pyright: ignore[reportAny]
        msgspec.convert(data, type=type(self))
        return data

    def encode(self) -> bytes:
        """Encode url instance to JSON, includes type validation."""
        self.validate_fields()
        return msgspec.json.encode(self)

    @classmethod
    def decode(cls, payload: bytes) -> t.Self:
        """Decode url instance from JSON, includes type validation."""
        _union: URLTypeT | types.UnionType = cls
        for _type in URL_TYPES:
            if issubclass(_type, cls):
                _union |= _type
        return msgspec.json.decode(payload, type=_union)  # pyright: ignore[reportAny]

    def parse_url(self, url: str | t.Self = "") -> urllib.parse.ParseResult:
        url = url or self.url
        if isinstance(url, URLType):
            url = url.url
        return urllib.parse.urlparse(url)

    def pretty_url(self, url: str | urllib.parse.ParseResult | t.Self = "") -> list[str]:

        # pylint: disable=import-outside-toplevel
        from searx import get_setting
        from searx.extended_types import sxng_request

        if not url:
            if self.link:
                return [self.link]
            url = self.url

        if isinstance(url, URLType):
            url = url.parse_url()
        elif not isinstance(url, urllib.parse.ParseResult):
            url = self.parse_url(url)

        # url_format: t.Literal["pretty", "full", "host"]
        url_format: str = get_setting("ui.url_formatting")  # pyright: ignore[reportAny]
        if flask.has_request_context():
            url_format = sxng_request.preferences.get_value("url_formatting") or url_format

        if url_format == "full":
            return [url.geturl()]
        if url_format == "host":
            return [url.netloc]

        # pretty ..
        p = url.path
        p = p[:-1] if len(p) > 0 and p[-1] == "/" else p
        p = urllib.parse.unquote(p.replace("/", " › "))

        # Keep the query argument for URLs like:
        # - 'http://example.org?/foo/bar' --> url.query is 'foo/bar'
        query_args: list[tuple[str, str]] = list(urllib.parse.parse_qsl(url.query))
        if not query_args and url.query:
            p += (" › .." if len(url.query) > 24 else " › ") + url.query[-24:]
        return [url.scheme + "://" + url.netloc, p]
