"""Login forms, read out of a portal's page with the standard library.

No browser and no JavaScript: a captive portal is a form posted back to the
gateway. The one common portal that computes something in a script (MikroTik's
CHAP) is a recipe of its own.
"""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

# Inputs a person types a username into. "" is an <input> with no type at all.
TEXT_TYPES = frozenset({"", "text", "email", "tel"})
# Tried in order: the first text input whose name contains one of these.
USERNAME_HINTS = ("user", "login", "mail", "name", "id")


@dataclass
class Field:
    name: str
    type: str
    value: str = ""
    checked: bool = False


@dataclass
class Form:
    action: str = ""
    method: str = "get"
    name: str = ""
    fields: list[Field] = field(default_factory=list)

    def names(self) -> set[str]:
        return {f.name for f in self.fields}

    def password_field(self) -> Field | None:
        return next((f for f in self.fields if f.type == "password"), None)

    def username_field(self) -> Field | None:
        texts = [f for f in self.fields if f.type in TEXT_TYPES]
        for hint in USERNAME_HINTS:
            for candidate in texts:
                if hint in candidate.name.lower():
                    return candidate
        return texts[0] if len(texts) == 1 else None

    def defaults(self) -> dict[str, str]:
        """What a browser sends when nobody has typed anything.

        Hidden fields matter most: portals put session tokens in them
        (FortiGate's `magic`) and customised pages add their own.
        """
        data: dict[str, str] = {}
        submitted = False
        for f in self.fields:
            if f.type in ("submit", "image"):
                # A browser sends the button that was pressed, and only that one.
                if not submitted:
                    data[f.name] = f.value
                    submitted = True
            elif f.type == "radio":
                if f.checked:
                    data[f.name] = f.value
            elif f.type == "checkbox":
                # "I accept the terms": ticking it is what a person does.
                data[f.name] = f.value or "on"
            elif f.type in ("password", "file", "reset", "button"):
                continue
            else:
                data.setdefault(f.name, f.value)
        return data


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[Form] = []
        self._open: Form | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {key.lower(): (value or "") for key, value in attrs}
        if tag == "form":
            self._open = Form(
                action=a.get("action", ""),
                method=(a.get("method") or "get").lower(),
                name=a.get("name", ""),
            )
            self.forms.append(self._open)
            return
        if self._open is None or not a.get("name"):
            return
        if tag == "input":
            self._open.fields.append(
                Field(a["name"], a.get("type", "").lower(), a.get("value", ""), "checked" in a)
            )
        elif tag == "button":
            kind = (a.get("type") or "submit").lower()
            self._open.fields.append(
                Field(a["name"], "submit" if kind == "submit" else "button", a.get("value", ""))
            )
        elif tag in ("select", "textarea"):
            self._open.fields.append(Field(a["name"], tag, a.get("value", "")))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._open = None


def find_forms(html: str) -> list[Form]:
    parser = _Parser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001 - a broken page still yields the forms read so far
        pass
    return parser.forms


def login_form(html: str) -> Form | None:
    """The one form with a password box; None when there is none, or several."""
    candidates = [form for form in find_forms(html) if form.password_field() is not None]
    return candidates[0] if len(candidates) == 1 else None


_REFRESH = (
    re.compile(r"http-equiv=[\"']?refresh[\"']?[^>]*content=[\"']?\s*(\d+)", re.I),
    re.compile(r"content=[\"']?\s*(\d+)[^>]*http-equiv=[\"']?refresh", re.I),
)


def refresh_seconds(html: str) -> int | None:
    """The page's own `<meta http-equiv="refresh">` interval, if it has one."""
    for pattern in _REFRESH:
        match = pattern.search(html or "")
        if match:
            return int(match.group(1))
    return None


# `window.location = "..."`, `location.href='...'`, `top.location.replace("...")`:
# how FortiGate and others intercept plain HTTP -- a 200 whose script moves the
# browser on, with no Location header for a client that runs no script.
_SCRIPT_REDIRECT = re.compile(
    r"\blocation(?:\.href)?\s*=\s*[\"']([^\"']+)[\"']"
    r"|\blocation\.(?:replace|assign)\(\s*[\"']([^\"']+)[\"']",
    re.I,
)
_META_TAG = re.compile(r"<meta\b[^>]*>", re.I)
_META_URL = re.compile(r"content=[\"']?\s*\d*\s*;\s*url\s*=\s*[\"']?([^\"'>\s]+)", re.I)


def page_redirect(html: str) -> str | None:
    """Where the page sends a browser by script or meta refresh, as written.

    A refresh with no address -- a keepalive page reloading itself -- is not one.
    """
    html = html or ""
    for tag in _META_TAG.findall(html):
        if re.search(r"http-equiv=[\"']?refresh", tag, re.I):
            match = _META_URL.search(tag)
            if match:
                return match.group(1)
    match = _SCRIPT_REDIRECT.search(html)
    if match:
        return match.group(1) or match.group(2)
    return None
