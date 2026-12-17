"""CalDAV-клиент Яндекс.Календаря на ``httpx`` + ``xml.etree.ElementTree``.

Клиент авторизуется ``Authorization: OAuth <access_token>`` (токен берёт
:class:`prokop.calendar.creds.CredentialsStore`), на HTTP 401 делает один
принудительный refresh и один повтор запроса. В логи попадают только
метод, путь и статус — без заголовков, тел и токенов.

Методы: :meth:`discover_home`, :meth:`calendars`, :meth:`resolve_calendar`,
:meth:`fetch_events`, :meth:`find_event`, :meth:`create_event`,
:meth:`update_event`, :meth:`delete_event`.
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape as _xml_escape

import httpx

from prokop.calendar.config import (
    CalendarConfig,
    CalendarRuntimeError,
    CalendarUsageError,
)
from prokop.calendar.creds import CredentialsStore
from prokop.calendar.ics import (
    MSK,
    UPDATE_EVENT_FIELDS,
    _IcsNotFoundError,
    _IcsParseError,
    build_event_ics,
    parse_dt,
    parse_ics_events,
    update_event_ics,
)
from prokop.logging_setup import get_logger

log = get_logger("calendar.caldav")

#: Пространства имён CalDAV/DAV.
DAV_NS = "DAV:"
CAL_NS = "urn:ietf:params:xml:ns:caldav"
ICAL_NS = "http://apple.com/ns/ical/"
CS_NS = "http://calendarserver.org/ns/"

#: Псевдонимы (короткие имена).
DAV = DAV_NS
CAL = CAL_NS
ICAL = ICAL_NS
CS = CS_NS

USER_AGENT = "prokop-calendar/0.22.0"

_UID_RE = re.compile(r"^[A-Za-z0-9._@\-]{1,200}$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_XML_DECL = '<?xml version="1.0" encoding="utf-8"?>\n'
_PROPFIND_PRINCIPAL = (
    _XML_DECL
    + f'<d:propfind xmlns:d="{DAV_NS}"><d:prop>'
    "<d:current-user-principal/></d:prop></d:propfind>"
)
_PROPFIND_HOME = (
    _XML_DECL
    + f'<d:propfind xmlns:d="{DAV_NS}" xmlns:c="{CAL_NS}"><d:prop>'
    "<c:calendar-home-set/></d:prop></d:propfind>"
)
_PROPFIND_CALENDARS = (
    _XML_DECL
    + f'<d:propfind xmlns:d="{DAV_NS}" xmlns:c="{CAL_NS}" '
    f'xmlns:i="{ICAL_NS}" xmlns:cs="{CS_NS}"><d:prop>'
    "<d:displayname/><d:resourcetype/>"
    "<i:calendar-color/><cs:getctag/>"
    "</d:prop></d:propfind>"
)
_REPORT_EVENTS_TEMPLATE = (
    _XML_DECL
    + f'<c:calendar-query xmlns:d="{DAV_NS}" xmlns:c="{CAL_NS}">'
    "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
    "<c:filter><c:comp-filter name=\"VCALENDAR\">"
    "<c:comp-filter name=\"VEVENT\">"
    '<c:time-range start="{start}" end="{end}"/>'
    "</c:comp-filter></c:comp-filter></c:filter>"
    "</c:calendar-query>"
)
_REPORT_UID_TEMPLATE = (
    _XML_DECL
    + f'<c:calendar-query xmlns:d="{DAV_NS}" xmlns:c="{CAL_NS}">'
    "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
    "<c:filter><c:comp-filter name=\"VCALENDAR\">"
    "<c:comp-filter name=\"VEVENT\">"
    "<c:prop-filter name=\"UID\">"
    '<c:text-match collation="i;octet">{uid}</c:text-match>'
    "</c:prop-filter>"
    "</c:comp-filter></c:comp-filter></c:filter>"
    "</c:calendar-query>"
)


def _qname(ns: str, tag: str) -> str:
    return f"{{{ns}}}{tag}"


def _parse_xml(content: Any) -> ET.Element:
    try:
        if isinstance(content, str):
            content = content.encode("utf-8")
        return ET.fromstring(content)
    except Exception:  # noqa: BLE001 — любой сбой разбора XML
        raise CalendarRuntimeError("некорректный ответ CalDAV (XML)") from None


def _response_props(response: ET.Element) -> dict[str, ET.Element]:
    """Свойства ``<d:response>`` из propstat со статусом 200."""
    result: dict[str, ET.Element] = {}
    propstats = response.findall(_qname(DAV_NS, "propstat"))
    if not propstats:
        prop = response.find(_qname(DAV_NS, "prop"))
        if prop is not None:
            for child in prop:
                result.setdefault(child.tag, child)
        return result
    for propstat in propstats:
        status_el = propstat.find(_qname(DAV_NS, "status"))
        status_text = (status_el.text or "") if status_el is not None else ""
        if status_text and "200" not in status_text:
            continue
        prop = propstat.find(_qname(DAV_NS, "prop"))
        if prop is None:
            continue
        for child in prop:
            result.setdefault(child.tag, child)
    return result


def _iter_responses(root: ET.Element) -> Iterable[ET.Element]:
    for response in root.findall(f".//{_qname(DAV_NS, 'response')}"):
        yield response


def _response_href(response: ET.Element) -> str:
    href_el = response.find(_qname(DAV_NS, "href"))
    return (href_el.text or "").strip() if href_el is not None else ""


def _prop_href(root: ET.Element, ns: str, prop_tag: str) -> str:
    """Href внутри свойства (``current-user-principal``/``calendar-home-set``)."""
    prop_q = _qname(ns, prop_tag)
    for response in _iter_responses(root):
        props = _response_props(response)
        element = props.get(prop_q)
        if element is None:
            element = response.find(f".//{prop_q}")
        if element is None:
            continue
        href_el = element.find(_qname(DAV_NS, "href"))
        if href_el is not None and (href_el.text or "").strip():
            return (href_el.text or "").strip()
        if (element.text or "").strip().startswith("/"):
            return element.text.strip()
    return ""


def _prop_text(props: dict[str, ET.Element], qname: str) -> str:
    element = props.get(qname)
    if element is None:
        return ""
    return (element.text or "").strip()


class CalDavClient:
    """Клиент CalDAV Яндекса: календари, события, создание/правка/удаление."""

    def __init__(
        self,
        config: CalendarConfig,
        creds: CredentialsStore,
        *,
        http_client_factory: Optional[Callable[..., Any]] = None,
        now_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], Any] = time.sleep,
        retry_delays: Iterable[float] = (0.0, 1.0, 2.0),
    ) -> None:
        if not isinstance(config, CalendarConfig):
            raise CalendarUsageError("календарь: неверная конфигурация")
        self.config = config
        self.creds = creds
        self.http_client_factory = http_client_factory
        self.now_fn = now_fn
        self.sleep_fn = sleep_fn
        self.retry_delays = tuple(retry_delays)

    # ── HTTP ──────────────────────────────────────────────────────

    @staticmethod
    def _origin(url: str) -> Optional[tuple[str, str, Optional[int]]]:
        """Origin URL (scheme, host, port) или ``None`` для некорректного URL."""
        try:
            parts = urlsplit(str(url or ""))
            scheme = parts.scheme.lower()
            host = (parts.hostname or "").lower()
            if scheme not in ("http", "https") or not host:
                return None
            port = parts.port
        except ValueError:
            return None
        if port is None:
            port = 443 if scheme == "https" else 80
        return (scheme, host, port)

    def _same_origin(self, url: str) -> bool:
        """Совпадает ли origin абсолютного URL с ``config.base_url``."""
        expected = self._origin(self.config.base_url)
        actual = self._origin(url)
        return expected is not None and actual == expected

    def _resolve_url(self, path: str) -> str:
        text = str(path or "")
        low = text.lower()
        if low.startswith("http://") or low.startswith("https://"):
            if not self._same_origin(text):
                raise CalendarRuntimeError("CalDAV вернул URL чужого origin")
            return text
        base = self.config.base_url.rstrip("/")
        if not text:
            return base + "/"
        return base + "/" + text.lstrip("/")

    def _check_href_origin(self, href: str) -> None:
        """Отклонить абсолютный href из ответа CalDAV чужого origin."""
        text = str(href or "").strip()
        low = text.lower()
        if (
            low.startswith("http://") or low.startswith("https://")
        ) and not self._same_origin(text):
            raise CalendarRuntimeError("CalDAV вернул URL чужого origin")

    def _new_client(self) -> Any:
        factory = self.http_client_factory or httpx.Client
        return factory(timeout=self.config.timeout_s, follow_redirects=False)

    @staticmethod
    def _close_client(client: Any) -> None:
        close = getattr(client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        headers: Optional[dict[str, str]] = None,
        depth: Optional[Any] = None,
    ) -> Any:
        """Выполнить запрос с OAuth-токеном; на 401 — один refresh и повтор."""
        url = self._resolve_url(path)
        base_headers: dict[str, str] = {"User-Agent": USER_AGENT}
        if headers:
            for key, value in headers.items():
                if value is not None:
                    base_headers[key] = str(value)
        if depth is not None:
            base_headers["Depth"] = str(depth)

        client = self._new_client()
        try:
            token = self.creds.token(http_client=client, config=self.config)
            response = self._send(client, method, url, body, base_headers, token, path)
            if response.status_code == 401:
                token = self.creds.token(True, http_client=client, config=self.config)
                response = self._send(
                    client, method, url, body, base_headers, token, path
                )
            return response
        finally:
            self._close_client(client)

    def _send(
        self,
        client: Any,
        method: str,
        url: str,
        body: Any,
        base_headers: dict[str, str],
        token: str,
        path: str,
    ) -> Any:
        headers = dict(base_headers)
        headers["Authorization"] = f"OAuth {token}"
        try:
            if body is None:
                response = client.request(method, url, headers=headers)
            else:
                response = client.request(method, url, content=body, headers=headers)
        except Exception as exc:  # noqa: BLE001 — сеть/таймаут httpx
            raise CalendarRuntimeError(
                f"CalDAV: ошибка сети ({type(exc).__name__})"
            ) from None
        log.info(
            "caldav: %s %s status=%d",
            method,
            str(path),
            int(getattr(response, "status_code", 0)),
        )
        return response

    # ── discovery и календари ─────────────────────────────────────

    def discover_home(self) -> str:
        """Вернуть ``home`` из кредов или найти principal → calendar-home-set."""
        data = self.creds.load()
        existing = data.get("home")
        if isinstance(existing, str) and existing.strip():
            value = existing.strip()
            low = value.lower()
            if (
                low.startswith("http://") or low.startswith("https://")
            ) and not self._same_origin(value):
                raise CalendarRuntimeError("CalDAV вернул URL чужого origin")
            return value

        resp = self._request(
            "PROPFIND",
            "/",
            body=_PROPFIND_PRINCIPAL,
            headers={"Content-Type": "application/xml; charset=utf-8"},
            depth="0",
        )
        if resp.status_code not in (207, 200):
            raise CalendarRuntimeError(
                f"CalDAV: поиск principal: HTTP {resp.status_code}"
            )
        root = _parse_xml(resp.content)
        principal = _prop_href(root, DAV_NS, "current-user-principal")
        if not principal:
            raise CalendarRuntimeError("некорректный ответ CalDAV (XML)")

        resp2 = self._request(
            "PROPFIND",
            principal,
            body=_PROPFIND_HOME,
            headers={"Content-Type": "application/xml; charset=utf-8"},
            depth="0",
        )
        if resp2.status_code not in (207, 200):
            raise CalendarRuntimeError(
                f"CalDAV: поиск календарей: HTTP {resp2.status_code}"
            )
        root2 = _parse_xml(resp2.content)
        home = _prop_href(root2, CAL_NS, "calendar-home-set")
        if not home:
            raise CalendarRuntimeError("некорректный ответ CalDAV (XML)")
        low = home.lower()
        if (
            low.startswith("http://") or low.startswith("https://")
        ) and not self._same_origin(home):
            raise CalendarRuntimeError("CalDAV вернул URL чужого origin")
        self.creds.update_home(home)
        return home

    def calendars(self) -> list[dict[str, Any]]:
        """Календари событий: ``[{id, name, color, href}]``."""
        home = self.discover_home()
        resp = self._request(
            "PROPFIND",
            home,
            body=_PROPFIND_CALENDARS,
            headers={"Content-Type": "application/xml; charset=utf-8"},
            depth="1",
        )
        if resp.status_code not in (207, 200):
            raise CalendarRuntimeError(
                f"CalDAV: список календарей: HTTP {resp.status_code}"
            )
        root = _parse_xml(resp.content)
        result: list[dict[str, Any]] = []
        for response in _iter_responses(root):
            href = _response_href(response)
            if not href:
                continue
            low = href.lower()
            if (
                low.startswith("http://") or low.startswith("https://")
            ) and not self._same_origin(href):
                raise CalendarRuntimeError("CalDAV вернул URL чужого origin")
            lower = href.lower()
            if "/inbox/" in lower or "/outbox/" in lower:
                continue
            props = _response_props(response)
            resourcetype = props.get(_qname(DAV_NS, "resourcetype"))
            is_calendar = resourcetype is not None and (
                resourcetype.find(_qname(CAL_NS, "calendar")) is not None
            )
            if not (is_calendar or "/events-" in href):
                continue
            trimmed = href.rstrip("/")
            raw_id = trimmed.split("/")[-1] if trimmed else ""
            calendar_id = unquote(raw_id)
            if not calendar_id:
                continue
            displayname = _prop_text(props, _qname(DAV_NS, "displayname"))
            color = _prop_text(props, _qname(ICAL_NS, "calendar-color"))
            result.append(
                {
                    "id": calendar_id,
                    "name": displayname or calendar_id,
                    "color": color,
                    "href": href,
                }
            )
        log.info("caldav: calendars count=%d", len(result))
        return result

    def resolve_calendar(self, key: Any) -> dict[str, Any]:
        """Найти календарь: точный id → имя без регистра → подстрока."""
        if not isinstance(key, str) or not key.strip():
            raise CalendarUsageError("календарь: укажите имя или id календаря")
        needle = key.strip()
        calendars = self.calendars()
        for cal in calendars:
            if cal["id"] == needle:
                return cal
        folded = needle.casefold()
        for cal in calendars:
            if cal["name"].casefold() == folded or cal["id"].casefold() == folded:
                return cal
        for cal in calendars:
            if folded in cal["name"].casefold() or folded in cal["id"].casefold():
                return cal
        listing = (
            "; ".join(f"{cal['name']} ({cal['id']})" for cal in calendars)
            if calendars
            else "нет календарей"
        )
        raise CalendarUsageError(f"календарь не найден: {needle}; есть: {listing}")

    # ── события ───────────────────────────────────────────────────

    def fetch_events(
        self,
        cal: dict[str, Any],
        date_from: Any,
        date_to: Any,
        query: str = "",
    ) -> list[dict[str, Any]]:
        """События календаря за период с фильтром по подстроке ``query``."""
        range_start = self._period_bound(date_from, end=False)
        range_end = self._period_bound(date_to, end=True)
        body = _REPORT_EVENTS_TEMPLATE.format(
            start=range_start.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
            end=range_end.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        )
        href = cal.get("href") or ""
        resp = self._request(
            "REPORT",
            href,
            body=body,
            headers={"Content-Type": "application/xml; charset=utf-8"},
            depth="1",
        )
        if resp.status_code not in (207, 200):
            raise CalendarRuntimeError(
                f"CalDAV: события календаря {cal.get('id', '')}: HTTP {resp.status_code}"
            )
        root = _parse_xml(resp.content)
        raw_events: list[dict[str, Any]] = []
        for response in _iter_responses(root):
            event_href = _response_href(response)
            self._check_href_origin(event_href)
            props = _response_props(response)
            etag = _prop_text(props, _qname(DAV_NS, "getetag"))
            data_el = props.get(_qname(CAL_NS, "calendar-data"))
            if data_el is None:
                continue
            ics_text = data_el.text or ""
            for event in parse_ics_events(ics_text):
                enriched = dict(event)
                enriched.update(
                    {
                        "etag": etag,
                        "calendar": cal.get("name", ""),
                        "calendar_id": cal.get("id", ""),
                        "href": event_href,
                        "raw_ics": ics_text,
                    }
                )
                raw_events.append(enriched)
        needle = query.strip().casefold() if isinstance(query, str) else ""
        filtered: list[tuple[datetime, dict[str, Any]]] = []
        for event in raw_events:
            start_dt = self._event_start(event)
            if start_dt is None:
                continue
            if not self._overlaps(event, start_dt, range_start, range_end):
                continue
            if needle:
                haystack = " ".join(
                    [
                        str(event.get("summary") or ""),
                        str(event.get("description") or ""),
                        str(event.get("location") or ""),
                    ]
                ).casefold()
                if needle not in haystack:
                    continue
            filtered.append((start_dt, event))
        filtered.sort(key=lambda item: item[0])
        return [event for _start, event in filtered]

    @staticmethod
    def _period_bound(value: Any, *, end: bool) -> datetime:
        if isinstance(value, datetime):
            return value.astimezone(MSK) if value.tzinfo else value.replace(tzinfo=MSK)
        if isinstance(value, date):
            dt = datetime(value.year, value.month, value.day, tzinfo=MSK)
            return dt + timedelta(days=1) if end else dt
        text = str(value or "").strip()
        if _DATE_ONLY_RE.match(text):
            try:
                year, month, day = (int(part) for part in text.split("-"))
                dt = datetime(year, month, day, tzinfo=MSK)
            except ValueError:
                raise CalendarUsageError(
                    f"неверная дата: {text[:40]} (ожидается YYYY-MM-DD)"
                ) from None
            return dt + timedelta(days=1) if end else dt
        return parse_dt(text)

    @staticmethod
    def _event_start(event: dict[str, Any]) -> Optional[datetime]:
        raw = event.get("start")
        if not raw:
            return None
        try:
            return parse_dt(raw)
        except CalendarUsageError:
            return None

    @staticmethod
    def _overlaps(
        event: dict[str, Any],
        start_dt: datetime,
        range_start: datetime,
        range_end: datetime,
    ) -> bool:
        rrule = str(event.get("rrule") or "").strip()
        if rrule:
            # Мастер повторяющегося события не отбрасываем, если он начался
            # раньше периода.
            return start_dt < range_end
        end_raw = event.get("end")
        try:
            end_dt = parse_dt(end_raw) if end_raw else start_dt
        except CalendarUsageError:
            end_dt = start_dt
        if event.get("all_day"):
            if end_dt <= start_dt:
                end_dt = start_dt + timedelta(days=1)
        elif end_dt <= start_dt:
            end_dt = start_dt + timedelta(seconds=1)
        return start_dt < range_end and end_dt > range_start

    def find_event(self, uid: Any) -> Optional[dict[str, Any]]:
        """Найти событие по uid во всех календарях через REPORT (UID-фильтр).

        Возвращает событие с фактическим ``href``/``etag`` из multistatus и
        исходным ``raw_ics`` ресурса — URL не строится из UID.
        """
        if not isinstance(uid, str) or not _UID_RE.match(uid):
            raise CalendarUsageError("uid: недопустимое значение")
        calendars = self.calendars()
        delays = self.retry_delays or (0.0,)
        body = _REPORT_UID_TEMPLATE.format(uid=_xml_escape(uid))
        for attempt in range(len(delays)):
            if attempt > 0:
                self.sleep_fn(delays[attempt])
            for cal in calendars:
                cal_href = cal.get("href") or ""
                resp = self._request(
                    "REPORT",
                    cal_href,
                    body=body,
                    headers={"Content-Type": "application/xml; charset=utf-8"},
                    depth="1",
                )
                if resp.status_code == 404:
                    continue
                if resp.status_code not in (207, 200):
                    raise CalendarRuntimeError(
                        f"CalDAV: чтение события: HTTP {resp.status_code}"
                    )
                root = _parse_xml(resp.content)
                for response in _iter_responses(root):
                    event_href = _response_href(response)
                    if not event_href:
                        continue
                    self._check_href_origin(event_href)
                    props = _response_props(response)
                    etag = _prop_text(props, _qname(DAV_NS, "getetag"))
                    data_el = props.get(_qname(CAL_NS, "calendar-data"))
                    if data_el is None:
                        continue
                    ics_text = data_el.text or ""
                    if not ics_text.strip():
                        continue
                    matching = [
                        item
                        for item in parse_ics_events(ics_text)
                        if str(item.get("uid") or "").strip() == uid
                    ]
                    if not matching:
                        continue
                    chosen = None
                    for item in matching:
                        if not item.get("recurrence_id"):
                            chosen = item
                            break
                    if chosen is None:
                        chosen = matching[0]
                    event = dict(chosen)
                    event["etag"] = etag
                    event["calendar"] = cal.get("name", "")
                    event["calendar_id"] = cal.get("id", "")
                    event["href"] = event_href
                    event["raw_ics"] = ics_text
                    return event
        return None

    def create_event(
        self,
        cal: dict[str, Any],
        *,
        uid: str,
        summary: str,
        start: Any,
        end: Any = None,
        all_day: bool = False,
        description: str = "",
        location: str = "",
        url: str = "",
        rrule: str = "",
        reminders: Iterable[int] = (),
    ) -> dict[str, Any]:
        """Создать событие PUT с ``If-None-Match: *``."""
        body = build_event_ics(
            uid=uid,
            summary=summary,
            start=start,
            end=end,
            all_day=all_day,
            description=description,
            location=location,
            url=url,
            rrule=rrule,
            reminders=tuple(reminders or ()),
        ).encode("utf-8")
        path = cal["href"].rstrip("/") + "/" + quote(uid, safe="@-._~") + ".ics"
        resp = self._request(
            "PUT",
            path,
            body=body,
            headers={
                "Content-Type": "text/calendar; charset=utf-8",
                "If-None-Match": "*",
            },
        )
        if resp.status_code in (200, 201, 204):
            return {
                "uid": uid,
                "href": path,
                "etag": resp.headers.get("etag", "").strip(),
                "calendar": cal.get("name", ""),
                "calendar_id": cal.get("id", ""),
            }
        if resp.status_code == 412:
            raise CalendarUsageError(f"событие с uid={uid} уже существует")
        raise CalendarRuntimeError(
            f"CalDAV: создание события: HTTP {resp.status_code}"
        )

    def update_event(
        self, event: dict[str, Any], *, fields: dict[str, Any]
    ) -> dict[str, Any]:
        """Обновить событие PUT по его href с ``If-Match`` (если есть etag).

        Патчится исходный ICS события (``raw_ics`` или GET по фактическому
        href), а не пересобирается с нуля: ATTENDEE/EXDATE/RECURRENCE-ID/
        CATEGORIES/X-* и другие компоненты сохраняются.
        """
        href = event.get("href")
        if not isinstance(href, str) or not href.strip():
            raise CalendarUsageError("событие: не указан href для обновления")
        if not isinstance(fields, dict):
            raise CalendarUsageError("fields: ожидается словарь")
        unknown = sorted(key for key in fields if key not in UPDATE_EVENT_FIELDS)
        if unknown:
            raise CalendarUsageError(f"неизвестное поле: {unknown[0]}")
        uid = str(event.get("uid") or "").strip()
        if not uid:
            raise CalendarUsageError("событие: не указан uid для обновления")
        recurrence_id = event.get("recurrence_id")

        def patch(raw_text: str) -> str:
            return update_event_ics(
                raw_text,
                uid=uid,
                fields=fields,
                recurrence_id=recurrence_id,
            )

        body_text: Optional[str] = None
        raw_ics = event.get("raw_ics")
        if isinstance(raw_ics, str) and raw_ics.strip():
            try:
                body_text = patch(raw_ics)
            except _IcsNotFoundError:
                raise CalendarRuntimeError(
                    "CalDAV: событие или экземпляр (RECURRENCE-ID) не найден в ICS"
                ) from None
            except _IcsParseError:
                body_text = None
        if body_text is None:
            resp = self._request("GET", href)
            if resp.status_code != 200:
                raise CalendarRuntimeError(
                    f"CalDAV: чтение события: HTTP {resp.status_code}"
                )
            try:
                body_text = patch(resp.text)
            except _IcsParseError:
                raise CalendarRuntimeError(
                    "CalDAV: не удалось разобрать ICS события"
                ) from None
            except _IcsNotFoundError:
                raise CalendarRuntimeError(
                    "CalDAV: событие или экземпляр (RECURRENCE-ID) не найден в ICS"
                ) from None

        body = body_text.encode("utf-8")
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        etag = str(event.get("etag") or "").strip()
        if etag:
            headers["If-Match"] = etag
        resp = self._request("PUT", href, body=body, headers=headers)
        if resp.status_code in (200, 204):
            return {
                "etag": resp.headers.get("etag", etag).strip(),
                "href": href,
            }
        if resp.status_code == 412:
            raise CalendarRuntimeError(
                "событие изменено другим клиентом (HTTP 412); повторите чтение"
            )
        raise CalendarRuntimeError(
            f"CalDAV: обновление события: HTTP {resp.status_code}"
        )

    def delete_event(self, event: dict[str, Any]) -> None:
        """Удалить событие DELETE по его href (200/204/404 — успех)."""
        href = event.get("href")
        if not isinstance(href, str) or not href.strip():
            raise CalendarUsageError("событие: не указан href для удаления")
        headers: dict[str, str] = {}
        etag = str(event.get("etag") or "").strip()
        if etag:
            headers["If-Match"] = etag
        resp = self._request("DELETE", href, headers=headers or None)
        if resp.status_code in (200, 204, 404):
            return
        raise CalendarRuntimeError(
            f"CalDAV: удаление события: HTTP {resp.status_code}"
        )


__all__ = [
    "CAL",
    "CAL_NS",
    "CS",
    "CS_NS",
    "DAV",
    "DAV_NS",
    "ICAL",
    "ICAL_NS",
    "USER_AGENT",
    "CalDavClient",
]
