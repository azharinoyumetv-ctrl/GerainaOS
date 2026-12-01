"""Account-bound prepaid subscriptions; the portal verifies its Xendit invoice.

Shared payment proof rules apply to both products. Geraina additionally exposes
active-term details for package-change confirmation. A redirect or webhook body
never grants access: read payment truth from the fixed portal payment service.
"""
import calendar
import re
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from database import get_db, utcnow
from subscription_state import subscription_for

PRICES = {
    "geraina": {"starter": (149000, 1490000), "pro": (349000, 3490000), "business": (549000, 5490000)},
    "dapuros": {"starter": (249000, 2490000), "pro": (499000, 4990000), "business": (749000, 7490000)},
}
PAYMENT_STATUS_URL = "https://dagangos.com/api/subscriptions/payment-status"


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def term_end(start, period):
    month = start.month - 1 + (12 if period == "yearly" else 1)
    year = start.year + month // 12
    month = month % 12 + 1
    return start.replace(year=year, month=month, day=min(start.day, calendar.monthrange(year, month)[1]))


async def prepare_order(payload, user):
    if payload.get('kind') == 'addon':
        from addon_billing import prepare
        return await prepare(payload, user)
    if payload.get('kind') is not None:
        raise HTTPException(400, 'Jenis pesanan tidak valid')
    module = user["current_module"]
    tier, period, order_id = payload.get("tier"), payload.get("period"), payload.get("orderId")
    if tier not in PRICES.get(module, {}) or period not in ("monthly", "yearly") or not isinstance(order_id, str) or not re.fullmatch(rf"DG-{module}-[a-f0-9]{{32}}", order_id):
        raise HTTPException(400, "Pilihan paket tidak valid")
    active = subscription_for(user, module)
    if active and active["active"] and active["tier"] == tier and (module != "geraina" or active.get("period") == period):
        raise HTTPException(409, detail={"code": "subscription_active", "subscription": active})
    record = {
        "_id": order_id, "owner_id": user["id"], "store_id": user["store_id"],
        "module": module, "tier": tier, "period": period,
        "amount": PRICES[module][tier][period == "yearly"],
        "status": "pending", "created_at": stamp(utcnow()),
    }
    db = get_db()
    store = await db.stores.find_one({"id": user["store_id"], "owner_user_id": user["id"], "module": {"$in": [module, None]}})
    if not store:
        raise HTTPException(403, "Akun pemilik toko diperlukan")
    scope = payload.get("affiliateCheck")
    eligibility = {}
    if scope in ("global", "merchant_product"):
        eligibility["affiliate_eligible"] = await first_purchase_eligible(db, user, module, scope, order_id)
        eligibility["affiliate_signup_at"] = store.get("trial_started_at") or store.get("created_at")
    try:
        await db.subscription_orders.insert_one(record)
    except DuplicateKeyError:
        existing = await db.subscription_orders.find_one({"_id": order_id})
        if not existing or any(existing.get(key) != record[key] for key in ("owner_id", "store_id", "module", "tier", "period", "amount")):
            raise HTTPException(409, "Pesanan tidak cocok dengan akun ini")
        record = existing
    result = {**{key: record[key] for key in ("owner_id", "store_id", "module", "tier", "period", "amount")}, "order_id": order_id, "email": user["email"]}
    result.update(eligibility)
    if module == "geraina" and active and active["active"]:
        result["active_subscription"] = {key: active.get(key) for key in ("tier", "period", "expires_at")}
    return result


async def first_purchase_eligible(db, user, module, scope, order_id):
    orders = {"owner_id": user["id"], "kind": {"$ne": "addon"}}
    stores = {"owner_user_id": user["id"], "plan": {"$in": ["starter", "pro", "business"]}}
    subscriptions = user.get("subscriptions") or {}
    if scope == "merchant_product":
        orders["module"] = module
        stores["module"] = {"$in": [module, None]}
        subscriptions = {module: subscriptions.get(module)}
    if any(isinstance(item, dict) and (item.get("paid_at") or item.get("tier")) for item in subscriptions.values()):
        return False
    if await db.stores.find_one(stores) or await db.subscription_orders.find_one({
        **orders, "$or": [{"status": {"$in": ["paid", "refunded"]}}, {"paid_at": {"$exists": True}}],
    }):
        return False
    pending = await db.subscription_orders.find_one({
        **orders, "_id": {"$ne": order_id}, "status": "pending", "receipt": {"$exists": True},
    })
    if pending:
        raise HTTPException(409, detail={
            "code": "first_purchase_pending", "module": pending["module"], "receipt": pending["receipt"],
        })
    return True


async def attach_reference(order_id, receipt, user):
    if not isinstance(receipt, str) or not 50 <= len(receipt) <= 4000:
        raise HTTPException(400, "Referensi pembayaran tidak valid")
    result = await get_db().subscription_orders.update_one(
        {"_id": order_id, "owner_id": user["id"], "store_id": user["store_id"], "module": user["current_module"],
         "$or": [{"receipt": {"$exists": False}}, {"receipt": receipt}]},
        {"$set": {"receipt": receipt}},
    )
    if not result.matched_count:
        raise HTTPException(409, "Referensi pesanan tidak cocok")
    return {"ok": True}


async def fetch_payment_status(receipt):
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        response = await client.post(PAYMENT_STATUS_URL, json={"receipt": receipt})
        response.raise_for_status()
        return response.json()


async def reconcile_order(order_id, *, force=True):
    db = get_db()
    order = await db.subscription_orders.find_one({"_id": order_id})
    if not order or not order.get("receipt"):
        raise HTTPException(404, "Pesanan tidak ditemukan")
    if not force:
        claimed = await db.subscription_orders.update_one(
            {"_id": order_id, "$or": [{"checked_at": {"$exists": False}}, {"checked_at": {"$lt": stamp(utcnow() - timedelta(seconds=15))}}]},
            {"$set": {"checked_at": stamp(utcnow())}},
        )
        if not claimed.matched_count:
            return {"status": order["status"], "activation": order.get("activation", "pending"),
                    "activated_at": order.get("activated_at")}
    try:
        payment = await fetch_payment_status(order["receipt"])
    except (httpx.HTTPError, ValueError, TypeError):
        raise HTTPException(503, "Status pembayaran belum dapat diperiksa")
    expected = {"orderId": order["_id"], "ownerId": order["owner_id"], "storeId": order["store_id"], **{key: order[key] for key in ("module", "tier", "period", "amount")}}
    if order.get('kind') == 'addon':
        expected.update(kind='addon', addonId=order['addon_id'], renewalId=order.get('renewal_id'))
    if payment.get("acquisition") is True and not order.get("kind"):
        base = order["amount"]
        discount = (base + 5) // 10
        if payment.get("baseAmount") != base or payment.get("amount") not in (base, base - discount):
            raise HTTPException(502, "Diskon tidak cocok dengan pesanan")
        expected["amount"] = payment["amount"]
    if any(payment.get(key) != value for key, value in expected.items()):
        raise HTTPException(502, "Konfirmasi pembayaran tidak cocok dengan pesanan")
    state = payment.get("status")
    if state not in ("paid", "pending", "failed", "refunded"):
        raise HTTPException(503, "Pembayaran belum terverifikasi")
    if order.get('kind') == 'addon':
        from addon_billing import apply_payment
        return await apply_payment(order, payment)
    field = f"subscriptions.{order['module']}"
    activation = order.get("activation", "pending")
    expiry = order.get("expires_at")
    if state == "paid":
        try:
            paid_at = datetime.fromisoformat(payment["paidAt"])
            if paid_at.tzinfo is None:
                raise ValueError("Missing payment timezone")
        except (KeyError, ValueError, TypeError):
            raise HTTPException(502, "Waktu pembayaran belum terverifikasi")
        paid_stamp, expiry = stamp(paid_at), stamp(term_end(paid_at, order["period"]))
        subscription = {"tier": order["tier"], "period": order["period"], "status": "active", "order_id": order_id, "paid_at": paid_stamp, "expires_at": expiry}
        # A legacy paid order has no reliable activation timestamp. Keep it unknown.
        observed_at = utcnow()
        record_activation = (order.get("status") != "paid" and order.get("activation") != "active"
                             and term_end(paid_at, order["period"]) > observed_at)
        # Deterministic dates and an atomic timestamp/order comparison make retries
        # harmless and stop an older payment from overwriting a newer subscription.
        changes = {"$set": {field: subscription}}
        observation_field = f"subscription_activation_observations.{order['module']}"
        if record_activation:
            changes["$set"][f"{observation_field}.order_id"] = order_id
            changes["$currentDate"] = {f"{observation_field}.activated_at": True}
        result = await db.users.update_one(
            {"id": order["owner_id"], "$or": [
                {f"{field}.paid_at": {"$exists": False}},
                {f"{field}.paid_at": {"$lt": paid_stamp}},
                {f"{field}.paid_at": paid_stamp, f"{field}.order_id": {"$lt": order_id}},
            ]}, changes,
        )
        if result.matched_count and record_activation:
            current = await db.users.find_one({"id": order["owner_id"], f"{field}.order_id": order_id})
            if current:
                observation = current.get("subscription_activation_observations", {}).get(order["module"], {})
                if observation.get("order_id") == order_id and isinstance(observation.get("activated_at"), datetime):
                    activated_at = observation["activated_at"]
                    if activated_at.tzinfo is None:
                        activated_at = activated_at.replace(tzinfo=timezone.utc)
                    subscription["activated_at"] = stamp(activated_at)
                    await db.users.update_one({"id": order["owner_id"], f"{field}.order_id": order_id},
                                              {"$set": {f"{field}.activated_at": subscription["activated_at"]}})
            else:
                result = await db.users.update_one({"id": order["owner_id"], f"{field}.order_id": order_id}, {"$set": {field: subscription}})
        if not result.matched_count:
            # On retries preserve the original timestamp, including an unknown
            # timestamp on subscriptions created before this field existed.
            current = await db.users.find_one({"id": order["owner_id"], f"{field}.order_id": order_id})
            if current:
                previous = current["subscriptions"][order["module"]]
                subscription.pop("activated_at", None)
                observation = current.get("subscription_activation_observations", {}).get(order["module"], {})
                if previous.get("activated_at"):
                    subscription["activated_at"] = previous["activated_at"]
                elif observation.get("order_id") == order_id and isinstance(observation.get("activated_at"), datetime):
                    activated_at = observation["activated_at"]
                    if activated_at.tzinfo is None:
                        activated_at = activated_at.replace(tzinfo=timezone.utc)
                    subscription["activated_at"] = stamp(activated_at)
                result = await db.users.update_one(
                    {"id": order["owner_id"], f"{field}.order_id": order_id},
                    {"$set": {field: subscription}},
                )
        activation = "active" if result.matched_count else "superseded"
        if result.matched_count:
            store = await db.stores.update_one(
                {"id": order["store_id"], "owner_user_id": order["owner_id"], "$or": [
                    {"subscription.paid_at": {"$exists": False}},
                    {"subscription.paid_at": {"$lt": paid_stamp}},
                    {"subscription.paid_at": paid_stamp, "subscription.order_id": {"$lte": order_id}},
                ]},
                {"$set": {"subscription": subscription, "plan": order["tier"]}},
            )
            if not store.matched_count and not await db.stores.find_one({"id": order["store_id"], "owner_user_id": order["owner_id"]}):
                raise HTTPException(503, "Toko untuk aktivasi tidak ditemukan")
    elif state in ("failed", "refunded"):
        result = await db.users.update_one(
            {"id": order["owner_id"], f"{field}.order_id": order_id},
            {"$set": {f"{field}.status": "revoked"}},
        )
        if result.matched_count:
            await db.stores.update_one(
                {"id": order["store_id"], "owner_user_id": order["owner_id"], "subscription.order_id": order_id},
                {"$set": {"subscription.status": "revoked", "plan": "expired"}},
            )
        activation = "revoked" if result.matched_count else "pending"
    update = {"status": state, "activation": activation, "expires_at": expiry, "checked_at": stamp(utcnow())}
    if state == "paid":
        update["paid_at"] = paid_stamp
        if activation == "active" and subscription.get("activated_at"):
            update["activated_at"] = subscription["activated_at"]
    await db.subscription_orders.update_one({"_id": order_id}, {"$set": update})
    saved = await db.subscription_orders.find_one({"_id": order_id})
    return {"status": state, "activation": activation, "tier": order["tier"], "expires_at": expiry,
            "activated_at": saved.get("activated_at")}


async def reconcile_pending(user, module):
    # Login/focus can recover a missed webhook without repeatedly checking every API request.
    orders = await get_db().subscription_orders.find({"owner_id": user["id"], "module": module, "kind": {"$ne": "addon"}, "receipt": {"$exists": True}, "status": "pending"}).sort("created_at", -1).limit(1).to_list(length=1)
    for order in orders:
        try:
            await reconcile_order(order["_id"], force=False)
        except HTTPException:
            pass  # A payment-service outage must not prevent the user from signing in.
