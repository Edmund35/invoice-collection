"""Deterministic travel chains and conservative meeting grouping.

Missing/invalid dates never become today's date. Ambiguous ancillary invoices
stay ungrouped for manual review; an open chain never invents a return ticket.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import re

from app.services.station_city_map import load_travel_settings, normalize_transport_city


def parse_datetime(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime.combine(value, time())
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r"\d{8}", value):
        try:
            return datetime.strptime(value, "%Y%m%d")
        except ValueError:
            return None
    match = re.fullmatch(
        r"(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})日?"
        r"(?:[T\s]+(\d{1,2})[:时](\d{1,2})(?:[:分](\d{1,2}))?秒?分?)?"
        r"(?:Z|[+-]\d{2}:\d{2})?", value)
    if not match:
        return None
    try:
        return datetime(*(int(x or 0) for x in match.groups()))
    except ValueError:
        return None


def parse_date(value):
    parsed = parse_datetime(value)
    return parsed.date() if parsed else None


def _raw_values(invoice, keys):
    raw = invoice.get("extracted_data") or {}
    if not isinstance(raw, dict):
        return
    for key in keys:
        yield raw.get(key)
    for container in ("raw", "原始数据", "extracted_data"):
        nested = raw.get(container)
        if isinstance(nested, dict):
            for key in keys:
                yield nested.get(key)
    for trip in raw.get("出行信息", []) if isinstance(raw.get("出行信息"), list) else []:
        if isinstance(trip, dict):
            for key in keys:
                yield trip.get(key)


def invoice_datetime(invoice):
    # Ticket travel dates precede normalized departure_time, which legacy
    # extraction sometimes populated with the invoice issue date.
    raw_dates = [v for v in _raw_values(invoice, (
        "乘车日期", "乘车时间", "出发日期", "起飞时间", "航班日期", "航班日期(DATE)",
        "出行日期", "入住日期", "会议日期", "会议开始日期", "departure_date")) if v]
    raw_times = [v for v in _raw_values(invoice, ("出发时间", "departure_time")) if v]
    normalized = parse_datetime(invoice.get("departure_time"))
    for value in raw_dates + raw_times:
        parsed = parse_datetime(value)
        if parsed is None:
            continue
        for clock in raw_times:
            if isinstance(clock, str) and re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", clock.strip()):
                try:
                    return datetime.combine(parsed.date(), time.fromisoformat(clock.strip().zfill(5)))
                except ValueError:
                    pass
        if parsed.time() == time() and normalized and normalized.date() == parsed.date():
            return normalized
        return parsed
    if raw_dates:
        return None
    if invoice.get("departure_time"):
        return normalized
    return parse_datetime(invoice.get("issue_date"))


def _city(invoice, key, settings):
    aliases = {"departure_city": ("出发城市", "出发站", "出发地", "出发车站", "始发站"),
               "arrival_city": ("到达城市", "到达站", "到达地", "到达车站", "终到站")}
    value = invoice.get(key) or next((v for v in _raw_values(invoice, aliases[key]) if v), None)
    return normalize_transport_city(value, settings["station_city_map"])


@dataclass
class TravelLoop:
    start_date: date | None = None
    end_date: date | None = None
    cities: list[str] = field(default_factory=list)
    transport_invoice_ids: list[int] = field(default_factory=list)
    all_invoice_ids: list[int] = field(default_factory=list)
    is_closed: bool = False
    last_arrival: datetime | None = None
    review_reason: str | None = None


def detect_travel_loops(invoices, home_city=None, *, settings=None):
    settings = settings or load_travel_settings()
    home = normalize_transport_city(home_city or settings["home_city"], settings["station_city_map"])
    legs = []
    for inv in invoices:
        dep, arr = (_city(inv, key, settings) for key in ("departure_city", "arrival_city"))
        start = invoice_datetime(inv)
        end = parse_datetime(inv.get("arrival_time")) or start
        if dep and arr and dep != arr and start and end >= start:
            legs.append((start, end, inv["id"], dep, arr))
    loops = []
    for start, end, invoice_id, dep, arr in sorted(legs):
        candidates = [loop for loop in loops if not loop.is_closed and loop.cities[-1] == dep
                      and dep != home and loop.last_arrival <= start
                      and (start.date() - loop.end_date).days <= settings["max_connection_days"]
                      and (end.date() - loop.start_date).days <= settings["max_trip_days"]]
        if len(candidates) == 1:
            loop = candidates[0]
        else:
            loop = TravelLoop(start_date=start.date(), cities=[dep],
                              review_reason="缺少回程或路线不完整")
            loops.append(loop)
        loop.end_date = end.date()
        loop.last_arrival = end
        loop.cities.append(arr)
        loop.transport_invoice_ids.append(invoice_id)
        loop.all_invoice_ids.append(invoice_id)
        loop.is_closed = loop.cities[0] == home and arr == home
        if loop.is_closed:
            loop.review_reason = None
    assigned = {i for loop in loops for i in loop.all_invoice_ids}
    for inv in invoices:
        if inv["id"] in assigned:
            continue
        # Malformed route tickets must not be attached as incidental expenses.
        dep, arr = (_city(inv, key, settings) for key in ("departure_city", "arrival_city"))
        if inv.get("is_transport") and dep != arr:
            continue
        index = match_invoice_to_travel_loop(inv, loops, settings=settings,
                                            date_padding_days=settings["date_padding_days"])
        if index is not None:
            loops[index].all_invoice_ids.append(inv["id"])
            assigned.add(inv["id"])
    return loops


def _matches(invoice, loops, padding, settings, require_city):
    moment = invoice_datetime(invoice)
    if moment is None:
        return None
    cities = {_city(invoice, key, settings) for key in ("departure_city", "arrival_city")} - {None}
    # City-free matching is deliberately separate for explicit callers.
    if require_city and not cities:
        return None
    candidates = []
    for index, loop in enumerate(loops):
        end = loop.end_date
        if not loop.is_closed:
            end = min(end + timedelta(days=settings["max_connection_days"]),
                      loop.start_date + timedelta(days=settings["max_trip_days"]))
        if loop.start_date - timedelta(days=padding) <= moment.date() <= end + timedelta(days=padding):
            if not require_city or cities <= set(loop.cities):
                candidates.append(index)
    return candidates[0] if len(candidates) == 1 else None


def match_invoice_to_travel_loop(invoice, loops, date_padding_days=1, *, settings=None):
    return _matches(invoice, loops, date_padding_days, settings or load_travel_settings(), True)


def match_invoice_to_travel_loop_by_time_only(invoice, loops, date_padding_days=1, *, settings=None):
    return _matches(invoice, loops, date_padding_days, settings or load_travel_settings(), False)


def build_travel_group_name(loop, index=0):
    route = "→".join(loop.cities)
    dates = str(loop.start_date or "日期待核对")
    if loop.end_date and loop.end_date != loop.start_date:
        dates += f"～{loop.end_date}"
    return f"差旅{index + 1} {dates} {route}（{'闭环' if loop.is_closed else '待复核'}）"[:200]


def _meeting_title(inv):
    return next((str(v).strip() for v in _raw_values(inv, ("会议名称", "会议主题", "meeting_name")) if v), "")


async def group_meeting_invoices(invoices, use_llm=True, *, settings=None):
    settings = settings or load_travel_settings()
    by_id = {inv["id"]: inv for inv in invoices}
    groups = []
    for inv in sorted(by_id.values(), key=lambda v: (invoice_datetime(v) or datetime.max, v["id"])):
        moment = invoice_datetime(inv)
        title = _meeting_title(inv)
        seller = str(inv.get("seller_name") or "").strip()
        city = _city(inv, "departure_city", settings) or _city(inv, "arrival_city", settings)
        target = None
        for group in groups:
            first = by_id[group[0]]
            first_date = invoice_datetime(first)
            first_city = _city(first, "departure_city", settings) or _city(first, "arrival_city", settings)
            same_identity = (title == _meeting_title(first) if title else
                             not _meeting_title(first) and seller == str(first.get("seller_name") or "").strip())
            if (moment and first_date and (title or seller) and same_identity
                    and city == first_city
                    and abs((moment.date() - first_date.date()).days) <= (settings["meeting_date_gap_days"] if title else 0)):
                target = group
                break
        if target is None:
            groups.append([inv["id"]])
        else:
            target.append(inv["id"])
    if use_llm and len(groups) > 1:
        from app.services.llm_client import get_llm_client, is_llm_configured
        if is_llm_configured():
            try:
                proposed = await get_llm_client().classify_meeting_group(list(by_id.values()))
                flat = [i for group in proposed for i in group] if isinstance(proposed, list) and all(isinstance(g, list) and g for g in proposed) else []
                valid = (all(type(i) is int for i in flat) and len(flat) == len(set(flat))
                         and set(flat) == set(by_id))
                if valid:
                    for group in proposed:
                        dates = [invoice_datetime(by_id[i]) for i in group]
                        titles = {_meeting_title(by_id[i]) for i in group} - {""}
                        cities = {_city(by_id[i], "departure_city", settings) or _city(by_id[i], "arrival_city", settings) for i in group} - {None}
                        if len(group) > 1 and (None in dates or len(titles) > 1 or len(cities) > 1 or
                                (max(dates).date() - min(dates).date()).days > settings["meeting_date_gap_days"]):
                            valid = False
                            break
                if valid:
                    groups = proposed
            except Exception:
                # Deterministic partition remains complete on model failure.
                pass
    return groups


def build_meeting_group_name(invoices, index=0):
    dates = sorted({moment.date() for inv in invoices if (moment := invoice_datetime(inv))})
    label = next((_meeting_title(inv) for inv in invoices if _meeting_title(inv)), "")
    label = label or next((str(inv.get("seller_name")) for inv in invoices if inv.get("seller_name")), "会议")
    period = str(dates[0]) if dates else "日期待核对"
    if len(dates) > 1:
        period += f"～{dates[-1]}"
    return f"会议{index + 1} {period} {label}"[:200]
