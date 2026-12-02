"""Seller-scoped listing triage and review history."""

import hashlib
import math
import os
from datetime import date, datetime, timedelta, timezone
from statistics import median
from uuid import NAMESPACE_URL, UUID, uuid5

from . import commerce_agent as commerce, market_metrics as market

WINDOW = 30
LIMIT = 10
COST_FIELDS = ("itemCost", "sellerPaidShipping", "feeRate", "fixedFee", "buyerPaidShipping", "minimumProfit")


def _today():
    return datetime.now(timezone.utc).date()


def _day(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS listing_recovery_reviews (
        id TEXT PRIMARY KEY, seller_id TEXT NOT NULL, listing_id TEXT NOT NULL,
        proposal_json TEXT NOT NULL, approved_by TEXT NOT NULL, approved_at TEXT NOT NULL,
        changed_on TEXT, profit_before REAL, profit_after REAL
    )""")


def _active(seller_id):
    return [item for item in commerce.list_listings({"status": "active"}, seller_id)
            if item.get("listingId")]


def _ensure_costs(db):
    db.execute("""CREATE TABLE IF NOT EXISTS listing_recovery_costs (
        seller_id TEXT NOT NULL, listing_id TEXT NOT NULL, costs_json TEXT NOT NULL,
        PRIMARY KEY (seller_id, listing_id)
    )""")


def save_costs(seller_id, listing_id, payload):
    costs = {key: _number(payload.get(key)) for key in COST_FIELDS}
    if None in costs.values() or costs["feeRate"] >= 1:
        raise ValueError("Enter all amounts and a fee rate from 0 to less than 1.")
    if not any(str(item["listingId"]) == listing_id for item in _active(seller_id)):
        raise ValueError("Listing is unavailable.")
    with commerce.connect() as db:
        _ensure_costs(db)
        db.execute("""INSERT INTO listing_recovery_costs VALUES (?,?,?)
            ON CONFLICT(seller_id,listing_id) DO UPDATE SET costs_json=excluded.costs_json""",
            (seller_id, listing_id, commerce._json(costs)))


def _ensure_market(db):
    db.execute("""CREATE TABLE IF NOT EXISTS listing_recovery_market (
        seller_id TEXT NOT NULL, listing_id TEXT NOT NULL, evidence_json TEXT NOT NULL,
        PRIMARY KEY (seller_id, listing_id)
    )""")


def _refresh_market(seller_id):
    listings = {str(item["listingId"]): item for item in _active(seller_id)}
    remote = os.environ.get("SOLD_COMPS_API_URL", "").strip()
    use_csv = bool(market._sold_records_from_csv())
    evidence = []
    for proposal in review(seller_id)["listings"]:
        item = listings.get(proposal["listingId"])
        if not item:
            continue
        active = item.get("activeListingEstimate")
        _, asks = commerce._fetch_live_market_candidates(item, None, active, 0)
        records = []
        if remote and not use_csv:
            records, _ = market._fetch_remote_sold_records(item, market._sold_query(item), remote)
        evidence.append((seller_id, proposal["listingId"], commerce._json({
            "asks": asks, "sold": (records or [])[:100],
        })))
    with commerce.connect() as db:
        _ensure_market(db)
        for values in evidence:
            db.execute("""INSERT INTO listing_recovery_market VALUES (?,?,?)
                ON CONFLICT(seller_id,listing_id) DO UPDATE SET evidence_json=excluded.evidence_json""", values)


def _ensure_traffic(db):
    db.execute("""CREATE TABLE IF NOT EXISTS listing_recovery_traffic (
        seller_id TEXT NOT NULL, listing_id TEXT NOT NULL, metric_date TEXT NOT NULL,
        metrics_json TEXT NOT NULL, PRIMARY KEY (seller_id, listing_id, metric_date)
    )""")


def store_traffic(seller_id, end, rows, requested_ids):
    fields = {"impressions": "TOTAL_IMPRESSION_TOTAL", "views": "LISTING_VIEWS_TOTAL",
              "clicks": "LISTING_VIEWS_SOURCE_SEARCH_RESULTS_PAGE",
              "searchImpressions": "LISTING_IMPRESSION_SEARCH_RESULTS_PAGE",
              "transactions": "TRANSACTION"}
    with commerce.connect() as db:
        _ensure_traffic(db)
        received = {str(row["listingId"]): row.get("metrics") or {}
                    for row in rows if row.get("listingId")}
        for listing_id in requested_ids:
            values = received.get(listing_id, {})
            metrics = {key: _number(values.get(field)) for key, field in fields.items()}
            metrics["ctr"] = _percent(metrics["clicks"], metrics["searchImpressions"])
            metrics["conversion_rate"] = _percent(metrics["transactions"], metrics["views"])
            db.execute("""INSERT INTO listing_recovery_traffic VALUES (?,?,?,?)
                ON CONFLICT(seller_id,listing_id,metric_date) DO UPDATE
                SET metrics_json=excluded.metrics_json""",
                (seller_id, listing_id, end.isoformat(), commerce._json(metrics)))


def _traffic(seller_id):
    with commerce.connect() as db:
        _ensure_traffic(db)
        rows = db.execute("""SELECT * FROM listing_recovery_traffic WHERE seller_id=?
                           ORDER BY metric_date DESC""", (seller_id,)).fetchall()
    return [{"ebay_listing_id": row["listing_id"], "metric_date": row["metric_date"],
             **commerce._decode(row["metrics_json"], {})} for row in rows]


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _percent(numerator, denominator):
    return round(100 * numerator / denominator, 2) if numerator is not None and denominator else None


def _floor(item, rules):
    values = [_number(item.get(key)) for key in
              ("itemCost", "sellerPaidShipping", "feeRate", "fixedFee", "buyerPaidShipping")]
    if None in values or values[2] >= 1:
        return None
    cost, shipping, fee_rate, fixed_fee, buyer_shipping = values
    min_profit = max(float(rules["minimum_profit"]), _number(item.get("minimumProfit")) or 0)
    minimum = (cost + shipping + fixed_fee + min_profit) / (1 - fee_rate) - buyer_shipping
    return max(float(rules["minimum_price"]), math.ceil(minimum * 100) / 100)


def _matches(item, record):
    for keys in (("brand",), ("model", "style"), ("size",), ("cid", "conditionId", "condition")):
        expected = next((str(item[key]).strip().casefold() for key in keys if item.get(key)), "")
        actual = next((str(record[key]).strip().casefold() for key in keys if record.get(key)), "")
        if not expected or expected != actual:
            return False
    return market._usable_sold_record(item, record)


def _pricing(item, rules, records, today):
    comps = []
    seen = set()
    currency = str(item.get("currency") or "USD").upper()
    for row in records:
        if not isinstance(row, dict) or str(row.get("currency") or currency).upper() != currency:
            continue
        sold_on = _day(row.get("soldDate") or row.get("sold_date") or row.get("Sold Date"))
        # Delivered totals already include shipping, so require an item price.
        price = market._record_price({key: value for key, value in row.items() if key != "totalPrice"})
        shipping = _number(next((row[key] for key in ("shipping", "shippingCost", "Shipping", "shipping_price")
                                 if key in row and row[key] != ""), None))
        if sold_on and sold_on <= today and price > 0 and shipping is not None and _matches(item, row):
            sale_key = row.get("transactionId") or row.get("itemId") or row.get("listingId")
            key = (str(sale_key or row.get("title") or ""), sold_on, price, shipping)
            if key in seen:
                continue
            seen.add(key)
            comps.append({"date": sold_on.isoformat(), "price": price, "shipping": shipping,
                          "title": str(row.get("title") or row.get("itemTitle") or "")})
    comps.sort(key=lambda comp: comp["date"], reverse=True)
    recent = [comp for comp in comps if comp["date"] >= (today - timedelta(days=90)).isoformat()]
    older = [comp for comp in comps if (today - timedelta(days=180)).isoformat() <= comp["date"]
             < (today - timedelta(days=90)).isoformat()]
    recent_totals = [comp["price"] + comp["shipping"] for comp in recent]
    older_totals = [comp["price"] + comp["shipping"] for comp in older]
    floor = _floor(item, rules)
    current = _number(item.get("price"))
    buyer_shipping = _number(item.get("buyerPaidShipping"))
    candidate = None
    if len(recent) >= 3 and floor is not None and current and buyer_shipping is not None:
        target = max(floor, round(median(recent_totals) - buyer_shipping, 2))
        if floor <= target < current:
            candidate = target
    _, asks = market.sanitize_market_evidence(None, item.get("activeListingEstimate"))
    return {"comps": recent, "olderCount": len(older), "activeAsks": asks,
            "olderMedian": round(median(older_totals), 2) if older else None,
            "dateRange": [recent[-1]["date"], recent[0]["date"]] if recent else [],
            "floor": floor, "candidate": candidate, "confidence": "medium" if len(recent) >= 3 else "low",
            "trend": round(median(recent_totals) - median(older_totals), 2)
            if len(recent) >= 3 and len(older) >= 3 else None,
            "aiEstimate": market._ai_fallback_price(item) or None}


def _diagnose(metric):
    impressions, ctr, views, conversion = (metric.get(key) for key in
                                            ("impressions", "ctr", "views", "conversion_rate"))
    if impressions is not None and impressions < 25:
        return 3, "Low visibility in the last 30 days.", "Review category and required specifics"
    if (metric.get("searchImpressions") or 0) >= 25 and ctr is not None and ctr < 1:
        return 4, "Listing impressions are turning into few clicks.", "Review the lead photo"
    if views is not None and views >= 10 and conversion is not None and conversion <= 1:
        return 5, "Buyers are viewing the item, with little conversion.", "Hold price"
    if None in (impressions, ctr, views, conversion):
        return 2, "Some eBay traffic metrics are unavailable.", "Review available traffic"
    return 1, "Traffic does not show a clear drop-off.", "Hold price"


def review(seller_id):
    today = _today()
    with commerce.connect() as db:
        _ensure_costs(db)
        _ensure_market(db)
        market_rows = db.execute("SELECT * FROM listing_recovery_market WHERE seller_id=?", (seller_id,)).fetchall()
        cost_rows = db.execute("SELECT * FROM listing_recovery_costs WHERE seller_id=?", (seller_id,)).fetchall()
    evidence = {row["listing_id"]: commerce._decode(row["evidence_json"], {}) for row in market_rows}
    costs = {row["listing_id"]: commerce._decode(row["costs_json"], {}) for row in cost_rows}
    traffic = _traffic(seller_id)
    latest = {}
    for row in traffic:
        if _day(row["metric_date"]) >= today - timedelta(days=7):
            latest.setdefault(str(row["ebay_listing_id"]), row)
    ranked = []
    for item in _active(seller_id):
        listed = _day(item.get("listingStartTime"))
        age = (today - listed).days if listed else None
        if age is None or age < WINDOW:
            continue
        listing_id = str(item["listingId"])
        metric = latest.get(listing_id, {})
        priority, reason, action = _diagnose(metric)
        ranked.append((priority, age, listing_id, item, metric, reason, action))
    ranked.sort(key=lambda row: (-row[0], -row[1], row[2]))
    rules = commerce.settings()
    csv_records = market._sold_records_from_csv()
    proposals = []
    for priority, age, listing_id, item, metric, reason, action in ranked[:LIMIT]:
        cached = evidence.get(listing_id, {})
        records = csv_records or cached.get("sold", [])
        if cached.get("asks"):
            item = {**item, "activeListingEstimate": cached["asks"]}
        cost_inputs = {key: item[key] for key in COST_FIELDS if key in item}
        cost_inputs.update(costs.get(listing_id, {}))
        cost_inputs.setdefault("minimumProfit", rules["minimum_profit"])
        pricing = _pricing({**item, **cost_inputs}, rules, records or [], today)
        pricing["costs"] = cost_inputs
        if priority == 5 and pricing["candidate"] is not None:
            action = "Lower price"
        proposal = {"listingId": listing_id, "title": item.get("title") or listing_id,
                    "ageDays": age, "traffic": metric, "reason": reason, "action": action,
                    "currentPrice": item.get("price"), "pricing": pricing}
        pricing["source"] = "Verified sold-comps CSV" if csv_records else (
            "Configured sold-comps provider" if records else "Sold comps unavailable")
        proposal["id"] = hashlib.sha256(commerce._json([
            seller_id, listing_id, action, proposal["currentPrice"], pricing["candidate"], pricing["floor"],
        ]).encode()).hexdigest()
        proposals.append(proposal)
    with commerce.connect() as db:
        _schema(db)
        history = db.execute("SELECT * FROM listing_recovery_reviews WHERE seller_id=? ORDER BY approved_at DESC",
                             (seller_id,)).fetchall()
    return {"listings": proposals, "history": [_outcome(dict(row), traffic) for row in history],
            "weekly": os.environ.get("LISTING_RECOVERY_WEEKLY_SELLER_ID") == seller_id}


def approve(seller_id, actor, proposal_id):
    proposal = next((p for p in review(seller_id)["listings"] if p["id"] == proposal_id), None)
    if not proposal or proposal["action"] in {"Hold price", "Review available traffic"}:
        raise ValueError("Refresh the review and select a current change proposal.")
    with commerce.connect() as db:
        _schema(db)
        db.execute("""INSERT INTO listing_recovery_reviews
                   (id,seller_id,listing_id,proposal_json,approved_by,approved_at)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                   (proposal_id, seller_id, proposal["listingId"], commerce._json(proposal), actor, commerce.utc_now()))


def record_change(seller_id, proposal_id, payload):
    changed = _day(payload.get("changedOn"))
    if not changed or changed > _today():
        raise ValueError("Enter the date the approved change was made.")
    profits = []
    for key in ("profitBefore", "profitAfter"):
        value = payload.get(key)
        try:
            profit = float(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            raise ValueError("Enter verified net profit amounts.") from None
        if profit is not None and not math.isfinite(profit):
            raise ValueError("Enter verified net profit amounts.")
        profits.append(profit)
    with commerce.connect() as db:
        _schema(db)
        changed_rows = db.execute(
            """UPDATE listing_recovery_reviews SET changed_on=?, profit_before=?, profit_after=?
               WHERE id=? AND seller_id=? AND substr(approved_at,1,10)<=?""",
            (changed.isoformat(), *profits, proposal_id, seller_id, changed.isoformat()),
        )
        if changed_rows.rowcount != 1:
            raise ValueError("Use an approved change and a date on or after approval.")


def _outcome(row, traffic):
    changed = _day(row["changed_on"])
    snapshots = [metric for metric in traffic if str(metric["ebay_listing_id"]) == row["listing_id"]
                 and (metric.get("views") is not None or metric.get("transactions") is not None)]
    before = after = None
    if changed:
        before = next((m for m in snapshots if _day(m["metric_date"]) < changed), None)
        after = next((m for m in reversed(snapshots) if _day(m["metric_date"]) >= changed + timedelta(days=WINDOW)), None)
    return {"id": row["id"], "proposal": commerce._decode(row["proposal_json"], {}),
            "approvedAt": row["approved_at"], "changedOn": row["changed_on"],
            "before": before, "after": after, "profitBefore": row["profit_before"], "profitAfter": row["profit_after"]}


def refresh(seller_id):
    imported = commerce.import_active_listings(seller_id)
    ids = [str(item["listingId"]) for item in _active(seller_id)]
    with commerce.connect() as db:
        _schema(db)
        tracked = db.execute("SELECT DISTINCT listing_id FROM listing_recovery_reviews WHERE seller_id=?",
                             (seller_id,)).fetchall()
    ids.extend(row["listing_id"] for row in tracked)
    traffic = commerce.sync_performance(WINDOW, ids, recovery_seller_id=seller_id)
    _refresh_market(seller_id)
    return {"import": imported, "traffic": traffic}


def enqueue_weekly():
    seller_id = os.environ.get("LISTING_RECOVERY_WEEKLY_SELLER_ID", "").strip()
    if not seller_id:
        return
    year, week, _ = _today().isocalendar()
    try:
        seller_id = str(UUID(seller_id))
    except ValueError:
        return
    job_id = str(uuid5(NAMESPACE_URL, f"hhtcatalog/listing-recovery/{seller_id}/{year}/{week}"))
    with commerce.connect() as db:
        seller = db.execute("SELECT id FROM sellers WHERE id=? AND status='active'", (seller_id,)).fetchone()
    if seller:
        commerce._start_background_job("listing_recovery", {}, run_in_web_thread=False,
                                       seller_id=seller_id, job_id=job_id)
