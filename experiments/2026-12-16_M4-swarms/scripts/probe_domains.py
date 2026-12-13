#!/usr/bin/env python3
"""M4, волна 1 · T2 — read-only проба 13 хостов из ``data/domains.yaml``.

Что делает (сеть только на чтение, ничего не пишет вне ``--out``):

1. DNS — системный резолв ``socket.getaddrinfo`` (A/AAAA, без переопределения резолвера).
2. TLS — ``ssl`` + ``getpeercert``: срок (``not_after``), издатель, ошибка проверки.
   Если проверка сертификата падает (просрочен/чужое имя), делается *диагностический*
   повтор без верификации — чтобы получить дату истечения; факт помечается
   ``tls_verified: false``, и такой хост остаётся красным.
3. HTTP — ``urllib`` c отключённым авторедиректом (виден реальный первый статус).
4. Дни до истечения сертификата на момент пробы.

Хосты независимы, поэтому проба идёт в пуле потоков (``--workers``, по умолчанию 4):
зависший хост не должен растягивать прогон на минуты, а порядок записей в выходе
всегда совпадает с порядком ``domains.yaml`` (результаты собираются по индексу).
``--workers 1`` — мягкий последовательный режим для узких мест.

Режимы:

* ``--check`` — валидация ``domains.yaml`` **без сети**: 13 записей, слаги и хосты
  уникальны, строки реестра 1..11 покрыты, поля на месте, ``sha256`` канонического
  JSON совпадает с ``input.sha256`` в ``spec.yaml``.
* обычный запуск — проба + запись ``--out`` (по умолчанию ``work/probe.json``).
* ``--emit-fixture [PATH]`` — дополнительно сохранить ту же пробу как фикстуру
  для офлайновых прогонов (по умолчанию ``work/probe_fixture.json``).

Коды выхода: 0 — проба/проверка выполнены (красные хосты — это данные, не сбой),
2 — битый вход, 3 — расхождение sha256 с спекой, 4 — сеть недоступна целиком.

Только stdlib + PyYAML (зависимость проекта), новых зависимостей нет.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - окружение проекта всегда с PyYAML
    sys.stderr.write("нужен PyYAML (зависимость проекта, новых не ставим)\n")
    raise SystemExit(2)

EXPERIMENT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA = EXPERIMENT_DIR / "data" / "domains.yaml"
DEFAULT_SPEC = EXPERIMENT_DIR / "spec.yaml"
DEFAULT_OUT = EXPERIMENT_DIR / "work" / "probe.json"
DEFAULT_FIXTURE = EXPERIMENT_DIR / "work" / "probe_fixture.json"
DEFAULT_TIMEOUT = 8.0
DEFAULT_WORKERS = 4
UA = "prokop-probe/0.7.0 (+read-only)"

REQUIRED_FIELDS = ("slug", "host", "registry_row", "note")
# Поля записи, которые участвуют в probe_sha256: только факты пробы,
# без времени запуска и «дней до истечения» (они меняются от даты прогона).
STABLE_FIELDS = (
    "slug",
    "host",
    "dns_ok",
    "ips",
    "tls_ok",
    "tls_error",
    "not_after",
    "http_status",
)


# ---------------------------------------------------------------- канонический JSON


def canonical_json(payload: object) -> str:
    """Канонический JSON: отсортированные ключи, без пробелов, UTF-8 как есть."""
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def domains_sha256(hosts: list[dict]) -> str:
    """sha256 канонического JSON списка записей (ровно 4 контрактных поля, порядок как в файле)."""
    payload = [{key: rec[key] for key in REQUIRED_FIELDS} for rec in hosts]
    return sha256_text(canonical_json(payload))


def probe_sha256(records: list[dict], data_sha: str) -> str:
    """sha256 фактов пробы: записи по slug, только стабильные поля + sha256 входа."""
    stable = []
    for rec in sorted(records, key=lambda r: r["slug"]):
        item = {}
        for key in STABLE_FIELDS:
            value = rec.get(key)
            if key == "ips" and value is not None:
                value = sorted(value)
            item[key] = value
        stable.append(item)
    return sha256_text(canonical_json({"data_sha256": data_sha, "hosts": stable}))


# ---------------------------------------------------------------- вход


class InputError(Exception):
    """Вход не соответствует контракту."""


def load_domains(path: Path) -> dict:
    if not path.is_file():
        raise InputError(f"нет файла данных: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise InputError(f"domains.yaml не разобран: {exc}") from exc
    if not isinstance(data, dict):
        raise InputError("domains.yaml: ожидался mapping на верхнем уровне")
    hosts = data.get("hosts")
    if not isinstance(hosts, list):
        raise InputError("domains.yaml: нет списка hosts")
    return data


def validate_domains(data: dict, expected_count: int = 13) -> list[str]:
    """Проверки входа без сети. Возвращает список проблем (пустой — годен)."""
    problems: list[str] = []
    hosts = data.get("hosts") or []
    if len(hosts) != expected_count:
        problems.append(f"hosts: ожидалось {expected_count}, в файле {len(hosts)}")

    slugs: dict[str, int] = {}
    names: dict[str, int] = {}
    rows: set[int] = set()
    for idx, rec in enumerate(hosts, start=1):
        if not isinstance(rec, dict):
            problems.append(f"запись #{idx}: не mapping")
            continue
        missing = [key for key in REQUIRED_FIELDS if key not in rec]
        if missing:
            problems.append(f"запись #{idx}: нет полей {missing}")
            continue
        extra = sorted(set(rec) - set(REQUIRED_FIELDS))
        if extra:
            problems.append(f"запись #{idx}: лишние поля {extra}")
        slug = rec["slug"]
        host = rec["host"]
        if not isinstance(slug, str) or not slug.strip():
            problems.append(f"запись #{idx}: пустой slug")
        elif slug in slugs:
            problems.append(f"запись #{idx}: slug «{slug}» повторяется")
        else:
            slugs[slug] = idx
        if not isinstance(host, str) or not host.strip():
            problems.append(f"запись #{idx}: пустой host")
        elif host in names:
            problems.append(f"запись #{idx}: host «{host}» повторяется")
        else:
            names[host] = idx
        if not isinstance(rec["registry_row"], int) or rec["registry_row"] < 1:
            problems.append(f"запись #{idx}: registry_row должен быть целым ≥ 1")
        else:
            rows.add(rec["registry_row"])
        note = rec["note"]
        if not isinstance(note, str) or not note.strip():
            problems.append(f"запись #{idx}: пустой note")

    declared_rows = data.get("registry_rows")
    if not isinstance(declared_rows, int) or declared_rows < 1:
        problems.append("registry_rows: ожидалось целое ≥ 1")
    else:
        expected_rows = set(range(1, declared_rows + 1))
        uncovered = sorted(expected_rows - rows)
        if uncovered:
            problems.append(f"строки реестра без хоста: {uncovered}")
        stray = sorted(rows - expected_rows)
        if stray:
            problems.append(f"registry_row вне 1..{declared_rows}: {stray}")
    return problems


def spec_sha_expectation(spec_path: Path) -> str | None:
    if not spec_path.is_file():
        return None
    try:
        spec = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return None
    return ((spec.get("input") or {}).get("sha256")) or None


# ---------------------------------------------------------------- сеть


def probe_dns(host: str) -> tuple[bool, list[str], str | None]:
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        return False, [], f"gaierror: {exc}"
    except OSError as exc:  # таймаут/недоступность резолвера
        return False, [], f"{type(exc).__name__}: {exc}"
    ips = sorted({info[4][0] for info in infos})
    if not ips:
        return False, [], "getaddrinfo вернул пустой список"
    return True, ips, None


def _classify_tls_error(exc: BaseException) -> str:
    text = str(exc).lower()
    name = type(exc).__name__
    if "certificate has expired" in text or "expired" in text:
        return "expired"
    if (
        "hostname mismatch" in text
        or "not valid for" in text
        or "doesn't match" in text
    ):
        return "mismatch"
    if (
        "unable to get local issuer" in text
        or "self-signed" in text
        or "self signed" in text
    ):
        return "untrusted"
    if isinstance(exc, (TimeoutError, socket.timeout)) or "timed out" in text:
        return "timeout"
    if name == "SSLCertVerificationError":
        return "verify_failed"
    if name == "SSLError":
        return "tls_error"
    return "connect_error"


def _cert_facts(cert: dict) -> dict:
    issuer = {k: v for item in cert.get("issuer", ()) for k, v in item}
    subject = {k: v for item in cert.get("subject", ()) for k, v in item}
    not_after = cert.get("notAfter")
    days_left = None
    not_after_iso = None
    if not_after:
        parsed = dt.datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=dt.UTC
        )
        not_after_iso = parsed.strftime("%Y-%m-%dT%H:%M:%SZ")
        now = dt.datetime.now(dt.UTC)
        days_left = (parsed - now).days
    return {
        "not_after": not_after_iso,
        "days_left": days_left,
        "issuer": issuer.get("commonName") or issuer.get("organizationName"),
        "issuer_org": issuer.get("organizationName"),
        "subject_cn": subject.get("commonName"),
        "sans": [value for _kind, value in cert.get("subjectAltName", ())][:8],
    }


# --- DER: срок действия сертификата, который не прошёл проверку -------------------
# ``getpeercert()`` отдаёт разобранный сертификат только при проверке; для просроченного
# или чужого сертификата остаётся ``binary_form``, поэтому дату достаём из DER сами
# (три уровня ASN.1, без внешних библиотек).


def _der_next(data: bytes, offset: int) -> tuple[int, bytes, int]:
    """Один TLV: (tag, value, следующий offset)."""
    tag = data[offset]
    length = data[offset + 1]
    offset += 2
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(data[offset : offset + count], "big")
        offset += count
    return tag, data[offset : offset + length], offset + length


def _der_time(tag: int, value: bytes) -> dt.datetime | None:
    """UTCTime (0x17) / GeneralizedTime (0x18) → aware datetime (UTC)."""
    text = value.decode("ascii").rstrip("Z")
    try:
        if tag == 0x17:  # YYMMDDHHMMSSZ
            year = int(text[0:2])
            year += 2000 if year < 50 else 1900
            rest = text[2:]
        elif tag == 0x18:  # YYYYMMDDHHMMSSZ
            year = int(text[0:4])
            rest = text[4:]
        else:
            return None
        month, day, hour, minute, second = (
            int(rest[i : i + 2]) for i in range(0, 10, 2)
        )
        return dt.datetime(year, month, day, hour, minute, second, tzinfo=dt.UTC)
    except (IndexError, ValueError):
        return None


def _der_tbs_children(der: bytes) -> list[tuple[int, bytes]]:
    """Дети tbsCertificate в порядке следования."""
    tag, certificate, _ = _der_next(der, 0)
    if tag != 0x30:
        return []
    tag, tbs, _ = _der_next(certificate, 0)
    if tag != 0x30:
        return []
    children: list[tuple[int, bytes]] = []
    offset = 0
    while offset < len(tbs):
        child_tag, child, offset = _der_next(tbs, offset)
        children.append((child_tag, child))
    return children


def _der_not_after(children: list[tuple[int, bytes]]) -> dt.datetime | None:
    """Validity — первый SEQUENCE, внутри которого две даты; берём вторую (notAfter)."""
    for child_tag, child in children:
        if child_tag != 0x30:
            continue
        inner_tag, _inner, _ = _der_next(child, 0)
        if inner_tag not in (0x17, 0x18):
            continue
        _tag1, _value1, offset = _der_next(child, 0)
        tag2, value2, _ = _der_next(child, offset)
        return _der_time(tag2, value2)
    return None


def _der_subject_cn(children: list[tuple[int, bytes]]) -> str | None:
    """CN из subject (OID 2.5.4.3). Subject — первый SEQUENCE после Validity."""
    after_validity = False
    for child_tag, child in children:
        if child_tag != 0x30:
            continue
        inner_tag, _inner, _ = _der_next(child, 0)
        if not after_validity:
            after_validity = inner_tag in (0x17, 0x18)  # встретили Validity
            continue
        if inner_tag != 0x31:  # subject начинается с SET (RDN)
            continue
        offset = 0
        while offset < len(child):
            set_tag, set_value, offset = _der_next(child, offset)
            if set_tag != 0x31:
                continue
            inner_offset = 0
            while inner_offset < len(set_value):
                seq_tag, seq_value, inner_offset = _der_next(set_value, inner_offset)
                if seq_tag != 0x30:
                    continue
                oid_tag, oid, value_offset = _der_next(seq_value, 0)
                if oid_tag == 0x06 and oid == b"\x55\x04\x03":  # 2.5.4.3 commonName
                    value_tag, value, _ = _der_next(seq_value, value_offset)
                    return _der_string(value_tag, value)
        return None
    return None


def _der_string(tag: int, value: bytes) -> str | None:
    if tag == 0x1E:  # BMPString
        return value.decode("utf-16-be", "replace")
    if tag in (0x0C, 0x13, 0x14, 0x16):  # UTF8 / Printable / T61 / IA5
        return value.decode("utf-8", "replace")
    return None


def der_cert_info(der: bytes) -> dict:
    """notAfter и CN субъекта из DER: Certificate → tbsCertificate → validity/subject."""
    try:
        children = _der_tbs_children(der)
        return {
            "not_after": _der_not_after(children),
            "subject_cn": _der_subject_cn(children),
        }
    except (IndexError, ValueError):
        return {"not_after": None, "subject_cn": None}


def _connect(host: str, port: int, timeout: float) -> socket.socket:
    """TCP-соединение с предпочтением IPv4.

    Зачем: у части хостов в зоне есть AAAA, а IPv6-маршрута с рабочей машины нет —
    тогда каждый ``create_connection`` съедает полный таймаут. IPv6 остаётся запасным
    путём: пробуем его, если IPv4 не ответил.
    """
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ordered = sorted(infos, key=lambda info: 0 if info[0] == socket.AF_INET else 1)
    last_error: OSError | None = None
    for family, socktype, proto, _canon, sockaddr in ordered:
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(timeout)
        try:
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise last_error or OSError(f"нет адресов для {host}")


def _der_cert_facts(tls: ssl.SSLSocket) -> dict:
    """Факты по недоверенному сертификату: дата и CN субъекта из DER, издатель недоступен."""
    info = der_cert_info(tls.getpeercert(binary_form=True) or b"")
    not_after = info["not_after"]
    return {
        "not_after": not_after.strftime("%Y-%m-%dT%H:%M:%SZ") if not_after else None,
        "days_left": (not_after - dt.datetime.now(dt.UTC)).days if not_after else None,
        "issuer": None,
        "issuer_org": None,
        "subject_cn": info["subject_cn"],
        "sans": [],
    }


def _handshake(host: str, timeout: float, verify: bool) -> dict:
    if verify:
        ctx = ssl.create_default_context()
    else:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    # Половина бюджета на TCP, половина на рукопожатие: один шаг не съедает два таймаута.
    half = max(1.0, timeout / 2)
    raw = _connect(host, 443, half)
    raw.settimeout(half)
    try:
        with ctx.wrap_socket(raw, server_hostname=host) as tls:
            if verify:
                return _cert_facts(tls.getpeercert() or {})
            return _der_cert_facts(tls)
    finally:
        try:
            raw.close()
        except OSError:
            pass


def _remaining(deadline: float, timeout: float) -> float:
    """Сколько секунд осталось на шаг: не больше ``timeout`` и не меньше 1 с."""
    return max(1.0, min(timeout, deadline - time.monotonic()))


def probe_tls(host: str, timeout: float, deadline: float | None = None) -> dict:
    """Руки в TLS. Проверка обязательна; при провале — диагностический повтор без доверия."""
    deadline = deadline if deadline is not None else time.monotonic() + timeout * 2
    result: dict = {
        "tls_ok": False,
        "tls_error": None,
        "tls_error_detail": None,
        "tls_verified": False,
        "cert_source": None,
        "not_after": None,
        "days_left": None,
        "issuer": None,
        "subject_cn": None,
        "sans": [],
    }
    try:
        facts = _handshake(host, _remaining(deadline, timeout), verify=True)
        result.update(facts)
        result["tls_ok"] = True
        result["tls_verified"] = True
        result["cert_source"] = "verified"
        return result
    except ssl.SSLCertVerificationError as exc:
        result["tls_error"] = _classify_tls_error(exc)
        result["tls_error_detail"] = str(exc)
    except (ssl.SSLError, OSError) as exc:
        result["tls_error"] = _classify_tls_error(exc)
        result["tls_error_detail"] = f"{type(exc).__name__}: {exc}"

    # Диагностика без доверия: цель — дата истечения для отчёта (DER), издатель недоступен.
    # Для сетевых сбоев (таймаут/нет соединения) повтор бессмысленен — только сожжёт бюджет.
    if result["tls_error"] in ("timeout", "connect_error"):
        return result
    try:
        facts = _handshake(host, _remaining(deadline, timeout), verify=False)
        result.update(facts)
        result["cert_source"] = "der-unverified" if facts.get("not_after") else None
    except (ssl.SSLError, OSError) as exc:
        result.setdefault("tls_error_detail", f"{type(exc).__name__}: {exc}")
    return result


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe_http(host: str, timeout: float) -> dict:
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(
        f"https://{host}/", method="GET", headers={"User-Agent": UA}
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return {"http_ok": True, "http_status": resp.status, "http_error": None}
    # 4xx/5xx и 3xx без редиректа — это статус ответа, а не сбой пробы.
    except urllib.error.HTTPError as exc:
        return {
            "http_ok": 200 <= exc.code < 400,
            "http_status": exc.code,
            "http_error": None,
        }
    except urllib.error.URLError as exc:
        return {"http_ok": False, "http_status": None, "http_error": str(exc.reason)}
    except (OSError, ValueError) as exc:
        return {
            "http_ok": False,
            "http_status": None,
            "http_error": f"{type(exc).__name__}: {exc}",
        }


def probe_host(record: dict, timeout: float) -> dict:
    host = record["host"]
    started = time.monotonic()
    out = {
        "slug": record["slug"],
        "host": host,
        "registry_row": record["registry_row"],
        "note": record["note"],
    }
    dns_ok, ips, dns_error = probe_dns(host)
    out.update({"dns_ok": dns_ok, "ips": ips, "dns_error": dns_error})

    if not dns_ok:
        out.update(
            {
                "tls_ok": False,
                "tls_error": None,
                "tls_error_detail": "пропущено: нет DNS",
                "tls_verified": False,
                "cert_source": None,
                "not_after": None,
                "days_left": None,
                "issuer": None,
                "subject_cn": None,
                "sans": [],
                "http_ok": False,
                "http_status": None,
                "http_error": "пропущено: нет DNS",
            }
        )
    else:
        deadline = started + timeout * 2  # бюджет хоста: TLS (+диагностика) + GET
        out.update(probe_tls(host, timeout, deadline))
        out.update(probe_http(host, _remaining(deadline, timeout)))

    reds: list[str] = []
    if not out["dns_ok"]:
        reds.append("dns")
    if out["dns_ok"] and not out["tls_ok"]:
        reds.append(f"tls_{out['tls_error'] or 'error'}")
    status = out.get("http_status")
    if status is not None and status >= 400:
        reds.append(f"http_{status}")
    elif out.get("http_error") and out["dns_ok"]:
        reds.append("http_error")
    out["red"] = bool(reds)
    out["reds"] = reds
    out["seconds"] = round(time.monotonic() - started, 2)
    return out


# ---------------------------------------------------------------- вывод


def probe_all(hosts: list[dict], timeout: float, workers: int) -> list[dict]:
    """Проба всех хостов с сохранением порядка записей domains.yaml."""
    if workers <= 1:
        return [probe_host(record, timeout) for record in hosts]
    with ThreadPoolExecutor(max_workers=min(workers, len(hosts))) as pool:
        futures = [pool.submit(probe_host, record, timeout) for record in hosts]
        return [future.result() for future in futures]


def summarize(records: list[dict], wall: float) -> dict:
    def count(predicate) -> int:
        return sum(1 for rec in records if predicate(rec))

    kinds: dict[str, int] = {}
    for rec in records:
        for red in rec["reds"]:
            key = red.split("_")[0] if red.startswith("tls_") else red
            kinds[key] = kinds.get(key, 0) + 1
    return {
        "total": len(records),
        "dns_ok": count(lambda r: r["dns_ok"]),
        "dns_fail": count(lambda r: not r["dns_ok"]),
        "tls_ok": count(lambda r: r.get("tls_ok")),
        "tls_fail": count(lambda r: r["dns_ok"] and not r.get("tls_ok")),
        "http_ok": count(lambda r: r.get("http_ok")),
        "red": count(lambda r: r["red"]),
        "red_kinds": dict(sorted(kinds.items())),
        "wall_seconds": round(wall, 2),
    }


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def run_check(data_path: Path, spec_path: Path) -> int:
    data = load_domains(data_path)
    problems = validate_domains(data)
    hosts = data.get("hosts") or []
    rows = sorted({rec.get("registry_row") for rec in hosts if isinstance(rec, dict)})
    data_sha = (
        domains_sha256([rec for rec in hosts if isinstance(rec, dict)])
        if not problems
        else ""
    )
    expected = spec_sha_expectation(spec_path)

    if problems:
        print(f"[check] FAIL {data_path}")
        for problem in problems:
            print(f"  - {problem}")
        return 2

    print(f"[check] hosts={len(hosts)} (ожидалось 13)")
    print(
        f"[check] строки реестра покрыты: {len(rows)}/{data.get('registry_rows')} -> {rows}"
    )
    print(f"[check] слаги уникальны: {len({r['slug'] for r in hosts})}")
    print(f"[check] хосты: {', '.join(r['host'] for r in hosts)}")
    print(f"[check] data_sha256={data_sha}")
    if expected is None:
        print(
            f"[check] spec.yaml: input.sha256 не найден ({spec_path}) — сверка пропущена"
        )
        return 0
    if expected != data_sha:
        print(f"[check] FAIL sha256: spec={expected} data={data_sha}")
        return 3
    print(f"[check] spec.yaml sha256 совпадает: {expected}")
    print("[check] OK (сеть не использовалась)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="read-only проба хостов (DNS/TLS/GET)")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA, help="domains.yaml")
    parser.add_argument(
        "--spec", type=Path, default=DEFAULT_SPEC, help="spec.yaml (сверка sha256)"
    )
    parser.add_argument(
        "--out", type=Path, default=DEFAULT_OUT, help="куда писать probe.json"
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT, help="таймаут на шаг, с"
    )
    parser.add_argument(
        "--check", action="store_true", help="только валидация входа, без сети"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"сколько хостов пробовать одновременно (по умолчанию {DEFAULT_WORKERS}; 1 — по одному)",
    )
    parser.add_argument(
        "--emit-fixture",
        nargs="?",
        const=str(DEFAULT_FIXTURE),
        default=None,
        metavar="PATH",
        help="дополнительно сохранить пробу как фикстуру (по умолчанию work/probe_fixture.json)",
    )
    args = parser.parse_args(argv)

    if args.check:
        try:
            return run_check(args.data, args.spec)
        except InputError as exc:
            print(f"[check] FAIL: {exc}")
            return 2

    try:
        data = load_domains(args.data)
    except InputError as exc:
        print(f"[probe] FAIL: {exc}")
        return 2
    problems = validate_domains(data)
    if problems:
        print("[probe] FAIL: вход не прошёл валидацию")
        for problem in problems:
            print(f"  - {problem}")
        return 2

    hosts = data["hosts"]
    data_sha = domains_sha256(hosts)
    if args.workers < 1:
        print("[probe] FAIL: --workers должен быть >= 1")
        return 2
    socket.setdefaulttimeout(args.timeout)
    started = time.monotonic()
    records = probe_all(hosts, args.timeout, args.workers)
    wall = time.monotonic() - started

    summary = summarize(records, wall)
    payload = {
        "generated_by": "experiments/2026-12-16_M4-swarms/scripts/probe_domains.py",
        "tool_version": "0.7.0-M4",
        "mode": "read-only (DNS/TLS/GET, без записи в чужие данные)",
        "as_of": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "timeout_seconds": args.timeout,
        "workers": args.workers,
        "data": str(args.data),
        "data_sha256": data_sha,
        "probe_sha256": probe_sha256(records, data_sha),
        "summary": summary,
        "hosts": records,
    }
    write_json(args.out, payload)

    if args.emit_fixture:
        fixture = dict(payload)
        fixture["fixture"] = True
        fixture["as_of"] = "2026-12-16T00:00:00Z"  # фикстура не зависит от часа прогона
        write_json(Path(args.emit_fixture), fixture)

    print(
        f"[probe] записей={summary['total']} dns_ok={summary['dns_ok']} tls_ok={summary['tls_ok']}"
    )
    print(
        f"[probe] red={summary['red']} kinds={summary['red_kinds']} wall={summary['wall_seconds']}s"
    )
    for rec in records:
        if rec["red"]:
            marks = ",".join(rec["reds"])
            extra = (
                rec.get("tls_error_detail")
                or rec.get("dns_error")
                or rec.get("http_error")
                or ""
            )
            print(
                f"[red] {rec['slug']:<16} {rec['host']:<24} {marks:<18} {str(extra)[:90]}"
            )
    print(f"[probe] out={args.out}")
    print(f"[probe] probe_sha256={payload['probe_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
