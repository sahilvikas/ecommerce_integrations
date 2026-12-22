# ecommerce_integrations/zendesk/api.py  (moved unchanged from customizations/api.py, 22 Dec 2026)
# Zendesk Ticket Creation from ERPNext Sales Orders
#
# MODEL:
#   - Tickets ALWAYS live on F- orders (Fabrics And More sibling)
#   - Customer-facing data (name, email, address, grand_total) is fetched
#     from the sibling C- order (Cozy Corner Patios)
#   - Shipments live on F- orders, so delivery triggers fire on F-
#   - No cross-sibling ticket ID syncing — C- stays clean, ticket lives on F- only
#
# TRIGGERS (all fire on F- orders via Zendesk-Auto Ticket server script):
#   1. Sales Assisted      → when F- sibling of sales-assisted C- is submitted
#   2. Etsy/Marketplace    → when F- sibling of marketplace C- is submitted
#   3. Fabric Sample       → F- shipment row.status contains 'delivered'
#   4. Mixed Order         → F- any shipment row.status contains 'delivered' (Order Processing group)
#   5. Manual Button       → sidebar "Create Zendesk Ticket" (F- orders only)
#
# TICKET ID STORAGE ON ERP:
#   - Sales Assisted, Etsy, Manual → store on custom_zendesk_ticket_id (visible on ERP)
#   - Fabric Sample, Mixed Delivered → fire-and-forget (Zendesk only, ERP field empty)
#
# DUPLICATE PROTECTION:
#   - Before creating a ticket on triggers that write to ERP field,
#     checks Zendesk for current ticket status via _existing_ticket_is_active().
#     Only skips if existing ticket is new/open/pending/hold.
#     If old ticket is solved/closed/deleted, creates a new one and overwrites.
#   - Fabric/Mixed triggers have no ERP-side dupe check (may create duplicates
#     in Zendesk on re-triggers; acceptable).
#
# CLOSE-ON-SHIP:
#   - When tracking info is entered on any shipment row (custom_tracking_entered_on
#     becomes non-null), server script calls close_pending_ticket_on_ship.
#   - If the linked Zendesk ticket is in 'pending' status, marks it 'solved'
#     with an internal-only comment.
#   - Other statuses (open/new/solved/closed/hold) are left untouched.
#
# DELIVERY DETECTION:
#   Primary source: shipment row-level 'status' field (e.g. "Delivered")
#   Secondary:      row-level delivery-date fields
#   Fallback:       tracking_data_json parsing
#   (Case-insensitive, handles 'Delivered', 'DELIVERED', 'delivered')

import frappe
import json
import base64
import requests
from datetime import date


# ══════════════════════════════════════════════════════════════════
#  ZENDESK CONSTANTS
# ══════════════════════════════════════════════════════════════════
TICKET_OWNER_FIELD_ID = 360051544471
BRAND_FIELD_ID        = 360051481952
TICKET_TYPE_FIELD_ID  = 10814507601933
ORDER_NUMBER_FIELD_ID = 39689367175053

SUPPORT01_AGENT_ID        = 408728985831
SALES_GROUP_ID            = 4555974872589   # "Sales Main"
ORDER_PROCESSING_GROUP_ID = 15701253153677  # "Order Processing" — mixed order delivered tickets

DELIVERED_KEYWORDS = ("delivered", "complete", "completed")

# Zendesk ticket status buckets (used by _existing_ticket_is_active)
# Active = customer/agent conversation still alive; don't create a second ticket
# Inactive = conversation done/archived; safe to create a new ticket for new events
ACTIVE_TICKET_STATUSES   = ("new", "open", "pending", "hold")
INACTIVE_TICKET_STATUSES = ("solved", "closed")

EMAIL_TO_ZD_OWNER = {
    "alex":     "alex",
    "anthony":  "anthony_",
    "brandon":  "brandon_",
    "henry":    "henry",
    "joe":      "joes",
    "marcel":   "marcel",
    "michael":  "michael",
    "karishma": "karishma",
    "miles":    "miles",
    "isaac":    "isaac",
    "kalyanee": "kalyanee",
    "smith":    "smith",
    "leo":      "leo",
    "oscar":    "oscar",
    "liam":     "liam",
    "richard":  "rich",
    "mohit":    "m",
    "jason":    "jasond",
    "ajay":     "ajay_k",
    "luke":     "luke",
}


# ══════════════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════════════

def _get_zendesk_owner_value(email):
    if not email:
        return None
    prefix = email.lower().split("@")[0].strip()
    return EMAIL_TO_ZD_OWNER.get(prefix)


def _get_assigned_user_email(so):
    assign_raw = so._assign
    if not assign_raw:
        return None
    try:
        assigned_list = json.loads(assign_raw)
        if assigned_list and isinstance(assigned_list, list):
            return assigned_list[0]
    except (json.JSONDecodeError, TypeError):
        pass
    return None


def _detect_store(so):
    """Works on either C- or F- order. Uses custom_sales_order_name pattern."""
    if so.custom_is_market_placed:
        return "Etsy", "zipcushions"
    order_name = so.custom_sales_order_name or ""
    # the store is the prefix right after C-/F- (C-43-..., F-53-..., F-63-...), not "43-" anywhere in the number
    code = order_name[2:] if order_name.startswith(("C-", "F-")) else order_name
    if so.get("custom_is_zipdrapes_order") or code.startswith("63-"):
        return "ZIPDrapes", "zipdrapes"
    if code.startswith("43-"):
        return "ZIPCushions", "zipcushions"
    elif code.startswith("53-"):
        return "ZIPCovers", "zipcovers"
    return "ZIPCushions", "zipcushions"


def _extract_shopify_order_number(so):
    order_code = so.custom_sales_order_name or so.name or ""
    # Strip C-/F- prefix so tickets display "#43-..." instead of "#C-43-..."
    if order_code.startswith(("C-", "F-")):
        order_code = order_code[2:]
    return order_code


def _get_customer_email_and_name(so):
    customer_email = None
    customer_name  = so.custom_end_customer_name or so.customer_name or ""

    if so.shipping_address_name:
        addr = frappe.db.get_value(
            "Address", so.shipping_address_name,
            ["email_id", "address_title"], as_dict=True
        )
        if addr:
            customer_email = addr.email_id or None
            if not customer_name:
                customer_name = addr.address_title or ""

    if not customer_email and so.contact_email:
        customer_email = so.contact_email

    if not customer_email:
        customer_email = so.get("custom_end_customer_email") or None

    return customer_email, customer_name


def _get_sibling_c_order(f_so):
    """
    Given an F- Sales Order doc, return the sibling C- Sales Order doc.
    Returns None if no sibling found or if input is not an F- order.
    Relationship: F-43-36172-21  ↔  C-43-36172-21
    """
    f_code = f_so.custom_sales_order_name or ""
    if not f_code.startswith("F-"):
        return None

    c_code = "C-" + f_code[2:]
    c_so_name = frappe.db.get_value(
        "Sales Order",
        {"custom_sales_order_name": c_code, "docstatus": 1},  # active C- only
        "name"
    )
    if not c_so_name:
        return None

    return frappe.get_doc("Sales Order", c_so_name)


def _resolve_ticket_context(f_so):
    """
    Given an F- order, produce all ticket data by pulling customer-facing
    info from the sibling C- order. Falls back to F- fields if no sibling.
    """
    c_so = _get_sibling_c_order(f_so)
    source = c_so if c_so else f_so

    store_name, brand_value       = _detect_store(source)
    order_number                  = _extract_shopify_order_number(source)
    customer_email, customer_name = _get_customer_email_and_name(source)
    assigned_email                = _get_assigned_user_email(source)
    zd_owner_value                = _get_zendesk_owner_value(assigned_email)
    grand_total                   = source.grand_total or 0

    return {
        "c_so":           c_so,
        "source":         source,
        "store_name":     store_name,
        "brand_value":    brand_value,
        "order_number":   order_number,
        "customer_email": customer_email,
        "customer_name":  customer_name,
        "assigned_email": assigned_email,
        "zd_owner_value": zd_owner_value,
        "grand_total":    grand_total,
    }


def _any_shipment_delivered(so):
    """
    Returns True if any shipment on this SO is delivered.
    Checks row-level fields first (where the truth actually lives),
    then row-level delivery-date fields, then falls back to parsing
    tracking_data_json.

    Case-insensitive: matches 'Delivered', 'DELIVERED', 'delivered',
    'complete', 'completed'.
    """
    for shipment in (so.custom_shipments or []):
        # Primary: row-level status fields
        for fieldname in ("status", "shipment_status", "tracking_status", "delivery_status"):
            val = shipment.get(fieldname)
            if val:
                v_lower = str(val).lower()
                for kw in DELIVERED_KEYWORDS:
                    if kw in v_lower:
                        return True

        # Secondary: row-level delivery-date fields (presence = delivered)
        for fieldname in ("delivered_at", "actual_delivery_date", "delivery_date"):
            if shipment.get(fieldname):
                return True

        # Fallback: parse tracking_data_json
        if not shipment.tracking_data_json:
            continue
        try:
            data = json.loads(shipment.tracking_data_json)
            if isinstance(data, dict):
                for key in list(data.keys()):
                    value = data.get(key)
                    if value is None:
                        continue
                    k_lower = str(key).lower()
                    v_lower = str(value).lower()
                    if "status" in k_lower or "state" in k_lower:
                        for kw in DELIVERED_KEYWORDS:
                            if kw in v_lower:
                                return True
                    if "deliver" in k_lower and value:
                        return True
        except Exception:
            pass

    return False


def _get_zendesk_creds():
    settings    = frappe.get_single("Business Settings")
    subdomain   = (settings.zendesk_subdomain or "yourcozycornerpatios").strip()
    agent_email = (settings.zendesk_agent_email or "").strip()
    api_token   = settings.get_password("zendesk_api_token")
    if not agent_email or not api_token:
        frappe.throw("Zendesk credentials not configured in Business Settings")
    auth_b64 = base64.b64encode(f"{agent_email}/token:{api_token}".encode()).decode()
    return subdomain, auth_b64


def _post_ticket(subdomain, auth_b64, ticket_data):
    url      = f"https://{subdomain}.zendesk.com/api/v2/tickets.json"
    headers  = {"Authorization": f"Basic {auth_b64}", "Content-Type": "application/json"}
    response = requests.post(url, json=ticket_data, headers=headers, timeout=30)
    if response.status_code not in (200, 201):
        err = response.text[:500]
        frappe.log_error(title="Zendesk Ticket Failed", message=err)
        frappe.throw(f"Zendesk API error ({response.status_code}): {err}")
    return response.json().get("ticket", {})


def _save_ticket_to_f_order(f_so_name, ticket, subdomain, subject, ctx):
    """
    Saves the ticket ID/URL to the F- Sales Order. Used ONLY by triggers
    where the ticket should be visible on ERP (Sales Assisted, Etsy, Manual).
    Fabric Sample and Mixed Delivered triggers do NOT call this; they use
    _log_zendesk_data_only() instead so the ERP field stays empty.

    No syncing to C- sibling — ticket lives on F- only.
    """
    ticket_id  = ticket.get("id")
    ticket_url = f"https://{subdomain}.zendesk.com/agent/tickets/{ticket_id}"

    # Audit: if a prior ticket existed (now closed/solved), note it on the SO
    prior_ticket_id = frappe.db.get_value("Sales Order", f_so_name, "custom_zendesk_ticket_id")
    if prior_ticket_id:
        _log_prior_ticket_on_so(f_so_name, prior_ticket_id, ticket_id)

    frappe.db.set_value("Sales Order", f_so_name, {
        "custom_zendesk_ticket_id":  str(ticket_id),
        "custom_zendesk_ticket_url": ticket_url,
        "custom_zendesk_data": json.dumps({
            "ticket_id":       ticket_id,
            "subject":         subject,
            "store":           ctx["store_name"],
            "owner":           ctx["zd_owner_value"],
            "assigned_from":   ctx["assigned_email"],
            "requester_email": ctx["customer_email"],
            "requester_name":  ctx["customer_name"],
            "data_source":     ctx["c_so"].name if ctx["c_so"] else f_so_name,
            "created_at":      ticket.get("created_at"),
        }),
    })
    frappe.db.commit()

    return ticket_id, ticket_url


def _log_zendesk_data_only(f_so_name, ticket, subdomain, subject, ctx):
    """
    Fire-and-forget logging used by Fabric Sample Delivered and Mixed Delivered.
    Writes ONLY to custom_zendesk_data (audit blob), does NOT populate
    custom_zendesk_ticket_id or custom_zendesk_ticket_url.
    Result: the ticket is created in Zendesk but the ERP SO has no visible link.
    """
    ticket_id  = ticket.get("id")
    ticket_url = f"https://{subdomain}.zendesk.com/agent/tickets/{ticket_id}"

    try:
        # Append to whatever custom_zendesk_data already holds; these triggers
        # may fire multiple times and we want an audit of each.
        existing_raw = frappe.db.get_value("Sales Order", f_so_name, "custom_zendesk_data") or ""
        entry = {
            "ticket_id":       ticket_id,
            "ticket_url":      ticket_url,
            "subject":         subject,
            "store":           ctx["store_name"],
            "owner":           ctx["zd_owner_value"],
            "assigned_from":   ctx["assigned_email"],
            "requester_email": ctx["customer_email"],
            "requester_name":  ctx["customer_name"],
            "data_source":     ctx["c_so"].name if ctx["c_so"] else f_so_name,
            "created_at":      ticket.get("created_at"),
            "trigger":         ctx.get("trigger_label", "delivery"),
            "erp_field_populated": False,
        }
        # Store as a JSON list of entries (append if already a list, else reset)
        try:
            existing = json.loads(existing_raw) if existing_raw else []
            if not isinstance(existing, list):
                existing = [existing]
        except Exception:
            existing = []
        existing.append(entry)
        frappe.db.set_value("Sales Order", f_so_name,
                            "custom_zendesk_data",
                            json.dumps(existing),
                            update_modified=False)
        frappe.db.commit()
    except Exception:
        # Non-critical — if logging fails, the ticket still exists in Zendesk
        frappe.log_error(
            title="Zendesk: fire-and-forget log failed",
            message=f"F- SO: {f_so_name}\nTicket: {ticket_id}\n{frappe.get_traceback()}"
        )

    return ticket_id, ticket_url


def _build_ticket_data(subject, body, priority, custom_fields,
                        customer_email, customer_name,
                        group_id=None):
    ticket = {
        "subject":       subject,
        "comment":       {"body": body, "public": False},
        "type":          "task",
        "priority":      priority,
        "assignee_id":   SUPPORT01_AGENT_ID,
        "due_at":        date.today().isoformat(),
        "custom_fields": custom_fields,
    }
    if group_id:
        ticket["group_id"] = group_id
    if customer_email:
        ticket["requester"] = {
            "email": customer_email,
            "name":  customer_name or customer_email,
        }
    return {"ticket": ticket}


def _build_custom_fields(ctx):
    fields = [
        {"id": BRAND_FIELD_ID,        "value": ctx["brand_value"]},
        {"id": TICKET_TYPE_FIELD_ID,  "value": "order"},
        {"id": ORDER_NUMBER_FIELD_ID, "value": ctx["order_number"]},
    ]
    if ctx["zd_owner_value"]:
        fields.append({"id": TICKET_OWNER_FIELD_ID, "value": ctx["zd_owner_value"]})
    return fields


def _require_f_order(so):
    """Guard — all ticket creation functions must receive an F- order."""
    code = so.custom_sales_order_name or ""
    if not code.startswith("F-"):
        frappe.throw(
            f"Zendesk tickets must be created on F- orders only. "
            f"Got: {so.name} ({code or 'no custom_sales_order_name'})"
        )


# ══════════════════════════════════════════════════════════════════
#  ZENDESK TICKET STATUS MANAGEMENT (used for dupe-check + close-on-ship)
# ══════════════════════════════════════════════════════════════════

def _get_ticket_status(subdomain, auth_b64, ticket_id):
    """
    GET a Zendesk ticket and return its status (lowercase).
    Returns None on non-200 (API error), or "deleted" on 404.
    Never raises — callers handle None/deleted and decide how to proceed.
    """
    url = f"https://{subdomain}.zendesk.com/api/v2/tickets/{ticket_id}.json"
    try:
        response = requests.get(
            url,
            headers={
                "Authorization": f"Basic {auth_b64}",
                "Content-Type": "application/json",
            },
            timeout=10,
        )
        if response.status_code == 200:
            data = response.json()
            ticket = data.get("ticket") or {}
            return (ticket.get("status") or "").lower()
        elif response.status_code == 404:
            return "deleted"
        else:
            frappe.log_error(
                title="Zendesk status check failed",
                message=f"Ticket {ticket_id} HTTP {response.status_code}"
            )
            return None
    except Exception as ex:
        frappe.log_error(
            title="Zendesk status check exception",
            message=f"Ticket {ticket_id} — {str(ex)[:300]}"
        )
        return None


def _existing_ticket_is_active(f_so):
    """
    Check if the F- SO's existing ticket (if any) is still in an active state.
    Returns True only if ticket exists and Zendesk reports status in
    ACTIVE_TICKET_STATUSES (new/open/pending/hold).

    FAILS OPEN: if no ticket ID, ticket deleted, or API call fails,
    returns False (allows new ticket creation). This prevents Zendesk
    outages from blocking ticket creation.
    """
    existing_id = f_so.get("custom_zendesk_ticket_id")
    if not existing_id:
        return False
    subdomain, auth_b64 = _get_zendesk_creds()
    status = _get_ticket_status(subdomain, auth_b64, existing_id)
    if status is None or status == "deleted":
        return False
    return status in ACTIVE_TICKET_STATUSES


def _update_ticket_status(subdomain, auth_b64, ticket_id, new_status, internal_comment=None):
    """
    PUT to update a Zendesk ticket's status. Optional internal-only
    comment (public=False, not sent to customer via email).
    Returns True on success, False on failure (logs error).
    """
    url = f"https://{subdomain}.zendesk.com/api/v2/tickets/{ticket_id}.json"
    payload = {"ticket": {"status": new_status}}
    if internal_comment:
        payload["ticket"]["comment"] = {
            "body": internal_comment,
            "public": False,  # internal note only
        }
    try:
        response = requests.put(
            url,
            headers={
                "Authorization": f"Basic {auth_b64}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=10,
        )
        if response.status_code in (200, 201):
            return True
        frappe.log_error(
            title="Zendesk status update failed",
            message=f"Ticket {ticket_id} -> {new_status} "
                    f"HTTP {response.status_code}\n{response.text[:500]}"
        )
        return False
    except Exception as ex:
        frappe.log_error(
            title="Zendesk status update exception",
            message=f"Ticket {ticket_id} — {str(ex)[:300]}"
        )
        return False


def _log_prior_ticket_on_so(so_name, prior_ticket_id, new_ticket_id):
    """
    When overwriting custom_zendesk_ticket_id with a fresh ticket,
    leave an audit comment on the SO noting the replacement.
    Non-critical: silently swallows failures.
    """
    try:
        frappe.get_doc({
            "doctype": "Comment",
            "comment_type": "Comment",
            "reference_doctype": "Sales Order",
            "reference_name": so_name,
            "content": (
                f"[Zendesk ticket replaced] Previous ticket #{prior_ticket_id} "
                f"was closed/solved; a new ticket #{new_ticket_id} has been "
                f"created for this order on {frappe.utils.nowdate()}."
            ),
        }).insert(ignore_permissions=True)
    except Exception:
        pass


@frappe.whitelist()
def close_pending_ticket_on_ship(sales_order_name):
    """
    Called when an F- SO has tracking info entered on any shipment row
    (detected via the Close Pending Ticket On Ship server script).

    If the linked Zendesk ticket is in 'pending' status, marks it 'solved'
    with an internal-only comment. Leaves other statuses untouched
    (open/new/solved/closed/hold).

    Returns a dict with 'action' + context for logging.
    """
    so = frappe.get_doc("Sales Order", sales_order_name)
    _require_f_order(so)
    ticket_id = so.get("custom_zendesk_ticket_id")
    if not ticket_id:
        return {"action": "skipped", "reason": "no ticket on SO"}

    subdomain, auth_b64 = _get_zendesk_creds()
    current_status = _get_ticket_status(subdomain, auth_b64, ticket_id)

    if current_status is None:
        return {"action": "skipped", "reason": "status check failed"}
    if current_status == "deleted":
        return {"action": "skipped", "reason": "ticket deleted on Zendesk"}
    if current_status != "pending":
        return {"action": "skipped",
                "reason": f"status is {current_status}, not pending"}

    order_code = so.get("custom_sales_order_name") or sales_order_name
    comment = (
        f"[Auto-close] Order {order_code} has been shipped (tracking info "
        f"entered on ERP). This ticket was in 'pending' state (awaiting "
        f"customer reply); marking solved automatically since the order "
        f"is now on its way. If the customer replies, this ticket will reopen."
    )

    ok = _update_ticket_status(
        subdomain, auth_b64, ticket_id, "solved",
        internal_comment=comment,
    )
    if ok:
        return {
            "action": "closed",
            "ticket_id": ticket_id,
            "sales_order": sales_order_name,
        }
    return {"action": "failed", "ticket_id": ticket_id}


# ══════════════════════════════════════════════════════════════════
#  1. MANUAL BUTTON — called from Client Script (F- orders only)
# ══════════════════════════════════════════════════════════════════

@frappe.whitelist()
def create_zendesk_ticket(sales_order_name):
    so = frappe.get_doc("Sales Order", sales_order_name)
    _require_f_order(so)

    if _existing_ticket_is_active(so):
        existing_id = so.get("custom_zendesk_ticket_id")
        frappe.throw(f"An active Zendesk ticket already exists for this order: #{existing_id}")

    subdomain, auth_b64 = _get_zendesk_creds()
    ctx = _resolve_ticket_context(so)
    ctx["trigger_label"] = "manual"

    subject = f"{ctx['store_name']} : Additional Information for Order #{ctx['order_number']}"
    body = (
        f"Order: #{ctx['order_number']}\n"
        f"Customer: {ctx['customer_name']}\n"
        f"Store: {ctx['store_name']}\n"
        f"Grand Total: ${ctx['grand_total']:.2f}\n"
        f"F- Order: {so.name}\n"
        f"C- Order (data source): {ctx['c_so'].name if ctx['c_so'] else 'not found'}"
    )

    ticket_data = _build_ticket_data(
        subject, body, "normal", _build_custom_fields(ctx),
        ctx["customer_email"], ctx["customer_name"]
    )

    ticket = _post_ticket(subdomain, auth_b64, ticket_data)
    ticket_id, ticket_url = _save_ticket_to_f_order(so.name, ticket, subdomain, subject, ctx)

    return {"ticket_id": ticket_id, "ticket_url": ticket_url, "store": ctx["store_name"]}


# ══════════════════════════════════════════════════════════════════
#  2. AUTO — Sales Assisted ticket  (stores ticket ID on ERP)
# ══════════════════════════════════════════════════════════════════

@frappe.whitelist()
def auto_create_sales_assisted_ticket(sales_order_name):
    f_so = frappe.get_doc("Sales Order", sales_order_name)
    _require_f_order(f_so)

    if f_so.docstatus != 1:
        return
    if _existing_ticket_is_active(f_so):
        return

    ctx = _resolve_ticket_context(f_so)
    ctx["trigger_label"] = "sales_assisted"
    c_so = ctx["c_so"]

    if not c_so or not c_so.custom_is_sales_assisted_order:
        return

    try:
        subdomain, auth_b64 = _get_zendesk_creds()

        subject = f"{ctx['store_name']} : Follow up on your Sales Assisted Order #{ctx['order_number']}"
        body = (
            f"This is a Sales Assisted order requiring attention.\n\n"
            f"Order: #{ctx['order_number']}\n"
            f"Customer: {ctx['customer_name']}\n"
            f"Customer Email: {ctx['customer_email'] or 'Not found'}\n"
            f"Store: {ctx['store_name']}\n"
            f"Grand Total: ${ctx['grand_total']:.2f}\n"
            f"F- Order (ticket attached here): {f_so.name}\n"
            f"C- Order (data source): {c_so.name}"
        )

        ticket_data = _build_ticket_data(
            subject, body, "high", _build_custom_fields(ctx),
            ctx["customer_email"], ctx["customer_name"], SALES_GROUP_ID
        )

        ticket = _post_ticket(subdomain, auth_b64, ticket_data)
        _save_ticket_to_f_order(f_so.name, ticket, subdomain, subject, ctx)

    except Exception:
        frappe.log_error(
            title="Zendesk: Sales Assisted Auto-Ticket Failed",
            message=f"F- SO: {sales_order_name}\n{frappe.get_traceback()}"
        )


# ══════════════════════════════════════════════════════════════════
#  3. AUTO — Etsy/Marketplace ticket  (stores ticket ID on ERP)
# ══════════════════════════════════════════════════════════════════

@frappe.whitelist()
def auto_create_etsy_ticket(sales_order_name):
    f_so = frappe.get_doc("Sales Order", sales_order_name)
    _require_f_order(f_so)

    if f_so.docstatus != 1:
        return
    if _existing_ticket_is_active(f_so):
        return

    ctx = _resolve_ticket_context(f_so)
    ctx["trigger_label"] = "etsy"
    c_so = ctx["c_so"]

    if not c_so or not c_so.custom_is_market_placed:
        return

    try:
        subdomain, auth_b64 = _get_zendesk_creds()

        subject = f"{ctx['store_name']} : Additional Information for Order #{ctx['order_number']}"
        body = (
            f"A new Etsy/Marketplace order has been received.\n\n"
            f"Order: #{ctx['order_number']}\n"
            f"Customer: {ctx['customer_name']}\n"
            f"Customer Email: {ctx['customer_email'] or 'Not found'}\n"
            f"Store: {ctx['store_name']}\n"
            f"Grand Total: ${ctx['grand_total']:.2f}\n"
            f"F- Order (ticket attached here): {f_so.name}\n"
            f"C- Order (data source): {c_so.name}"
        )

        ticket_data = _build_ticket_data(
            subject, body, "normal", _build_custom_fields(ctx),
            ctx["customer_email"], ctx["customer_name"], SALES_GROUP_ID
        )

        ticket = _post_ticket(subdomain, auth_b64, ticket_data)
        _save_ticket_to_f_order(f_so.name, ticket, subdomain, subject, ctx)

    except Exception:
        frappe.log_error(
            title="Zendesk: Etsy Auto-Ticket Failed",
            message=f"F- SO: {sales_order_name}\n{frappe.get_traceback()}"
        )


# ══════════════════════════════════════════════════════════════════
#  4. AUTO — Fabric Sample delivery ticket  (FIRE-AND-FORGET, no ERP field)
# ══════════════════════════════════════════════════════════════════

@frappe.whitelist()
def auto_create_delivery_ticket(sales_order_name):
    f_so = frappe.get_doc("Sales Order", sales_order_name)
    _require_f_order(f_so)

    ctx = _resolve_ticket_context(f_so)
    ctx["trigger_label"] = "fabric_sample_delivered"
    c_so = ctx["c_so"]

    is_fabric_sample = bool(
        f_so.custom_is_fabric_sample_order or
        (c_so and c_so.custom_is_fabric_sample_order)
    )
    if not is_fabric_sample:
        return

    # FIRE-AND-FORGET — no dupe check based on custom_zendesk_ticket_id
    # (field stays empty on ERP for this trigger type). Duplicates in Zendesk
    # are acceptable per design.

    if not _any_shipment_delivered(f_so):
        return

    try:
        subdomain, auth_b64 = _get_zendesk_creds()
        delivery_date = str(date.today())

        subject = f"{ctx['store_name']} : Follow up on your fabric sample order #{ctx['order_number']}"
        body = (
            f"A Fabric Sample order has been delivered.\n\n"
            f"Order: #{ctx['order_number']}\n"
            f"Customer: {ctx['customer_name']}\n"
            f"Customer Email: {ctx['customer_email'] or 'Not found'}\n"
            f"Store: {ctx['store_name']}\n"
            f"Grand Total: ${ctx['grand_total']:.2f}\n"
            f"Delivered on: {delivery_date}\n"
            f"F- Order (ticket attached here): {f_so.name}\n"
            f"C- Order (data source): {c_so.name if c_so else 'not found'}"
        )

        ticket_data = _build_ticket_data(
            subject, body, "normal", _build_custom_fields(ctx),
            ctx["customer_email"], ctx["customer_name"], SALES_GROUP_ID
        )

        ticket = _post_ticket(subdomain, auth_b64, ticket_data)
        # Fire-and-forget: write to custom_zendesk_data only, NOT custom_zendesk_ticket_id
        _log_zendesk_data_only(f_so.name, ticket, subdomain, subject, ctx)

    except Exception:
        frappe.log_error(
            title="Zendesk: Fabric Sample Delivery Ticket Failed",
            message=f"F- SO: {sales_order_name}\n{frappe.get_traceback()}"
        )


# ══════════════════════════════════════════════════════════════════
#  5. AUTO — Mixed Order delivered ticket  (FIRE-AND-FORGET, no ERP field)
# ══════════════════════════════════════════════════════════════════

@frappe.whitelist()
def auto_create_mixed_order_ticket(sales_order_name):
    f_so = frappe.get_doc("Sales Order", sales_order_name)
    _require_f_order(f_so)

    ctx = _resolve_ticket_context(f_so)
    ctx["trigger_label"] = "mixed_delivered"
    c_so = ctx["c_so"]

    is_mixed = bool(
        f_so.custom_is_mixed_order or
        (c_so and c_so.custom_is_mixed_order)
    )
    if not is_mixed:
        return

    # FIRE-AND-FORGET — no dupe check based on custom_zendesk_ticket_id
    # (field stays empty on ERP for this trigger type). Duplicates in Zendesk
    # are acceptable per design.

    if not _any_shipment_delivered(f_so):
        return

    try:
        subdomain, auth_b64 = _get_zendesk_creds()
        delivery_date = str(date.today())

        subject = f"{ctx['store_name']} : Mixed Order - Fabric Sample Delivered #{ctx['order_number']}"
        body = (
            f"A Mixed Order (fabric sample + production items) has a delivered shipment.\n"
            f"The fabric sample portion has been delivered to the customer — "
            f"please confirm fabric approval before proceeding with remaining production items.\n\n"
            f"Order: #{ctx['order_number']}\n"
            f"Customer: {ctx['customer_name']}\n"
            f"Customer Email: {ctx['customer_email'] or 'Not found'}\n"
            f"Store: {ctx['store_name']}\n"
            f"Grand Total: ${ctx['grand_total']:.2f}\n"
            f"Delivered on: {delivery_date}\n"
            f"F- Order (ticket attached here): {f_so.name}\n"
            f"C- Order (data source): {c_so.name if c_so else 'not found'}"
        )

        ticket_data = _build_ticket_data(
            subject, body, "normal", _build_custom_fields(ctx),
            ctx["customer_email"], ctx["customer_name"], ORDER_PROCESSING_GROUP_ID
        )

        ticket = _post_ticket(subdomain, auth_b64, ticket_data)
        # Fire-and-forget: write to custom_zendesk_data only, NOT custom_zendesk_ticket_id
        _log_zendesk_data_only(f_so.name, ticket, subdomain, subject, ctx)

    except Exception:
        frappe.log_error(
            title="Zendesk: Mixed Order Ticket Failed",
            message=f"F- SO: {sales_order_name}\n{frappe.get_traceback()}"
        )

# ════════════════════════════════════════════════════════════════════════════
#  ERP → ZENDESK STATUS SYNC
#
#  Pushes 5 status fields from ERP onto the linked Zendesk ticket whenever
#  they change. Fields:
#    1. Ops Status        ← Sales Order.custom_ops_status
#    2. Shipment Status   ← Sales Order.custom_shipment_status
#    3. Production Status ← Sales Order.custom__aggregate_production_status
#    4. QA Status         ← Work Order.qa_status (master WO of SO)
#    5. Ingredient Status ← Work Order.custom_ingredient_status (master WO)
#
#  Triggers:
#    - Sales Order on_update  → syncs all 5
#    - Work Order  on_update  → finds linked SO, syncs (re-fetches all 5)
#
#  Skipped silently when:
#    - SO has no custom_zendesk_ticket_id (fire-and-forget tickets, or any
#      SO that was never given a Zendesk ticket)
#    - No master WO found → QA + Ingredient send None (clears the Zendesk
#      field), other 3 still sync normally
# ════════════════════════════════════════════════════════════════════════════

# ─── Zendesk ticket field IDs (from Zendesk admin URLs) ────────────────────
ZD_FIELD_OPS_STATUS         = 45522328622349
ZD_FIELD_SHIPMENT_STATUS    = 45522331052557
ZD_FIELD_PRODUCTION_STATUS  = 45522358463117
ZD_FIELD_QA_STATUS          = 45522307927565
ZD_FIELD_INGREDIENT_STATUS  = 45522351081101


# ─── ERP value → Zendesk tag mappings ──────────────────────────────────────
# Tags MUST be lowercase, no spaces, globally unique across all dropdown
# fields in Zendesk. Prefixes prevent collisions.

OPS_STATUS_TAGS = {
    "NEW":                                  "ops_new",
    "CONFIRMATION PENDING":                 "ops_confirmation_pending",
    "PRE_APPROVAL_CUSTOMER HOLD":           "ops_pre_approval_customer_hold",
    "ALTERNATE FABRIC":                     "ops_alternate_fabric",
    "OPS REVIEW":                           "ops_review",
    "OPS REVIEW FAILED":                    "ops_review_failed",
    "APPROVED":                             "ops_approved",
    "BLOCK REVIEW":                         "ops_block_review",
    "CANCEL REQUEST":                       "ops_cancel_request",
    "POST APPROVAL HOLD OR CHANGE REQUEST": "ops_post_approval_hold",
    "PRE APPROVAL SALES HOLD":              "ops_pre_approval_sales_hold",
}

SHIPMENT_STATUS_TAGS = {
    "Not Shipped":       "ship_not_shipped",
    "Shipped":           "ship_shipped",
    "Partially Shipped": "ship_partially_shipped",
    "Returned":          "ship_returned",
}

QA_STATUS_TAGS = {
    "AWAITING":    "qa_awaiting",
    "NEW":         "qa_new",
    "PASS":        "qa_pass",
    "FAIL":        "qa_fail",
    "WIP":         "qa_wip",
    "HOLD":        "qa_hold",
    "IN PROGRESS": "qa_in_progress",
    "DONE":        "qa_done",
    "COMPLETED":   "qa_completed",
    "N/A":         "qa_na",
    "SKIPPED":     "qa_skipped",
}

PRODUCTION_STATUS_TAGS = {
    "CANCELLED":                            "prod_cancelled",
    "CANCEL REQUEST":                       "prod_cancel_request",
    "BLOCKED_FACTORY":                      "prod_blocked_factory",
    "BLOCKED_OPS":                          "prod_blocked_ops",
    "BLOCK REVIEW":                         "prod_block_review",
    "QA REWORK":                            "prod_qa_rework",
    "POST APPROVAL HOLD OR CHANGE REQUEST": "prod_post_approval_hold",
    "PRE_APPROVAL_CUSTOMER HOLD":           "prod_pre_approval_customer_hold",
    "ALTERNATE FABRIC":                     "prod_alternate_fabric",
    "OPS REVIEW":                           "prod_ops_review",
    "CONFIRMATION PENDING":                 "prod_confirmation_pending",
    "APPROVED":                             "prod_approved",
    "WIP":                                  "prod_wip",
    "IN PROGRESS":                          "prod_in_progress",
    "NEW":                                  "prod_new",
    "DONE":                                 "prod_done",
    "COMPLETED":                            "prod_completed",
}

INGREDIENT_STATUS_TAGS = {
    "NO RECIPE":          "ing_no_recipe",
    "REVIEW REQUIRED":    "ing_review_required",
    "NOT AVAILABLE":      "ing_not_available",
    "EXPECTED":           "ing_expected",
    "COM EXPECTED":       "ing_com_expected",
    "IN STOCK":           "ing_in_stock",
    "IN STOCK TENTATIVE": "ing_in_stock_tentative",
}

# Fields whose changes should trigger a sync. Used for change-detection on
# both Sales Order and Work Order updates so we don't fire a Zendesk call on
# every save (only when a tracked field actually changed).
SO_TRACKED_FIELDS = (
    "custom_ops_status",
    "custom_shipment_status",
    "custom__aggregate_production_status",
)
WO_TRACKED_FIELDS = (
    "qa_status",
    "custom_ingredient_status",
    "custom_is_master_work_order",  # if master flag flips, re-sync
)


# ════════════════════════════════════════════════════════════════════════════
#  ONE-SHOT SETUP — populate Zendesk dropdown options for all 5 fields
# ════════════════════════════════════════════════════════════════════════════

@frappe.whitelist()
def setup_zendesk_status_field_options():
    """
    Run ONCE to push all dropdown options to the 5 Zendesk fields.
    Hit via: /api/method/ecommerce_integrations.zendesk.api.setup_zendesk_status_field_options

    Idempotent — safe to re-run if you change a mapping. Zendesk replaces
    custom_field_options entirely on each PUT, so options not in our dict
    will be removed. That's intentional: Zendesk should mirror ERP exactly.
    """
    subdomain, auth_b64 = _get_zendesk_creds()
    headers = {
        "Authorization": f"Basic {auth_b64}",
        "Content-Type":  "application/json",
    }

    field_setups = [
        (ZD_FIELD_OPS_STATUS,        OPS_STATUS_TAGS,        "Ops Status"),
        (ZD_FIELD_SHIPMENT_STATUS,   SHIPMENT_STATUS_TAGS,   "Shipment Status"),
        (ZD_FIELD_QA_STATUS,         QA_STATUS_TAGS,         "QA Status"),
        (ZD_FIELD_PRODUCTION_STATUS, PRODUCTION_STATUS_TAGS, "Production Status"),
        (ZD_FIELD_INGREDIENT_STATUS, INGREDIENT_STATUS_TAGS, "Ingredient Status"),
    ]

    results = []
    for field_id, mapping, label in field_setups:
        options = [
            {"name": erp_value, "value": tag}
            for erp_value, tag in mapping.items()
        ]
        payload = {"ticket_field": {"custom_field_options": options}}
        url = f"https://{subdomain}.zendesk.com/api/v2/ticket_fields/{field_id}.json"

        try:
            r = requests.put(url, json=payload, headers=headers, timeout=30)
            if r.status_code in (200, 201):
                results.append({
                    "field":         label,
                    "field_id":      field_id,
                    "status":        "ok",
                    "options_added": len(options),
                })
            else:
                results.append({
                    "field":     label,
                    "field_id":  field_id,
                    "status":    "failed",
                    "http_code": r.status_code,
                    "error":     r.text[:300],
                })
        except Exception as ex:
            results.append({
                "field":    label,
                "field_id": field_id,
                "status":   "exception",
                "error":    str(ex)[:300],
            })

    return {"results": results}


# ════════════════════════════════════════════════════════════════════════════
#  CORE SYNC HELPERS
# ════════════════════════════════════════════════════════════════════════════

def _get_master_work_order(sales_order_name):
    """
    Find the master Work Order for an SO. Tries explicit master flag first;
    falls back to oldest WO if no flag set. Returns None if no WOs exist.
    """
    master = frappe.db.get_value(
        "Work Order",
        {"sales_order": sales_order_name, "custom_is_master_work_order": 1},
        ["name", "qa_status", "custom_ingredient_status"],
        as_dict=True,
    )
    if master:
        return master

    rows = frappe.get_all(
        "Work Order",
        filters={"sales_order": sales_order_name},
        fields=["name", "qa_status", "custom_ingredient_status"],
        order_by="creation asc",
        limit=1,
    )
    return rows[0] if rows else None


def _build_status_custom_fields(so):
    """
    Build the custom_fields list for the Zendesk PUT payload.
    Each entry: {"id": <field_id>, "value": <tag or None>}.
    Sending None/empty clears the Zendesk field.
    """
    fields = []

    # 1. Ops Status (SO)
    ops_value = so.get("custom_ops_status")
    fields.append({
        "id":    ZD_FIELD_OPS_STATUS,
        "value": OPS_STATUS_TAGS.get(ops_value) if ops_value else None,
    })

    # 2. Shipment Status (SO)
    ship_value = so.get("custom_shipment_status")
    fields.append({
        "id":    ZD_FIELD_SHIPMENT_STATUS,
        "value": SHIPMENT_STATUS_TAGS.get(ship_value) if ship_value else None,
    })

    # 3. Production Status (SO — note double underscore)
    prod_value = so.get("custom__aggregate_production_status")
    fields.append({
        "id":    ZD_FIELD_PRODUCTION_STATUS,
        "value": PRODUCTION_STATUS_TAGS.get(prod_value) if prod_value else None,
    })

    # 4 + 5. QA + Ingredient (master Work Order)
    master_wo = _get_master_work_order(so.name)
    if master_wo:
        qa_value = master_wo.get("qa_status")
        fields.append({
            "id":    ZD_FIELD_QA_STATUS,
            "value": QA_STATUS_TAGS.get(qa_value) if qa_value else None,
        })
        ing_value = master_wo.get("custom_ingredient_status")
        fields.append({
            "id":    ZD_FIELD_INGREDIENT_STATUS,
            "value": INGREDIENT_STATUS_TAGS.get(ing_value) if ing_value else None,
        })
    else:
        # No WO yet — clear the WO-derived fields on Zendesk
        fields.append({"id": ZD_FIELD_QA_STATUS,         "value": None})
        fields.append({"id": ZD_FIELD_INGREDIENT_STATUS, "value": None})

    return fields


def _push_status_to_zendesk(ticket_id, custom_fields, so_name=""):
    """
    PUT the custom_fields payload to the Zendesk ticket. Logs failures but
    never raises — a Zendesk hiccup should never block an ERP save.
    """
    try:
        subdomain, auth_b64 = _get_zendesk_creds()
        url     = f"https://{subdomain}.zendesk.com/api/v2/tickets/{ticket_id}.json"
        headers = {
            "Authorization": f"Basic {auth_b64}",
            "Content-Type":  "application/json",
        }
        payload = {"ticket": {"custom_fields": custom_fields}}

        r = requests.put(url, json=payload, headers=headers, timeout=15)
        if r.status_code not in (200, 201):
            frappe.log_error(
                title="Zendesk status sync failed",
                message=(
                    f"SO: {so_name}\n"
                    f"Ticket: {ticket_id}\n"
                    f"HTTP {r.status_code}\n{r.text[:500]}"
                ),
            )
    except Exception:
        frappe.log_error(
            title="Zendesk status sync exception",
            message=f"SO: {so_name}\nTicket: {ticket_id}\n{frappe.get_traceback()}",
        )


def _sync_so_to_zendesk_now(so_name):
    """
    Worker function — actually does the sync. Called from the queue so a
    Zendesk slowdown can't block ERP saves. Loads SO fresh from DB
    (because the doc passed to the hook is the in-memory version, but we
    want to be sure we read committed values).
    """
    so = frappe.get_doc("Sales Order", so_name)

    ticket_id = so.get("custom_zendesk_ticket_id")
    if not ticket_id:
        return  # No linked Zendesk ticket → nothing to sync

    custom_fields = _build_status_custom_fields(so)
    _push_status_to_zendesk(ticket_id, custom_fields, so_name=so_name)


# ════════════════════════════════════════════════════════════════════════════
#  HOOK ENTRY POINTS
# ════════════════════════════════════════════════════════════════════════════

@frappe.whitelist()
def sync_sales_order_status_to_zendesk(sales_order_name):
    """
    Entry point called from the Zendesk-Auto Ticket Server Script
    on Sales Order > After Save. Loads the SO fresh, checks for a
    linked ticket, detects change against last-modified state, then
    enqueues the Zendesk PUT.
    """
    so = frappe.get_doc("Sales Order", sales_order_name)

    if not so.get("custom_zendesk_ticket_id"):
        return

    # Change detection — only fire if a tracked field actually changed.
    # In a Server Script "After Save" context, doc_before_save holds the
    # pre-save values; if missing (e.g. fresh load), fall back to syncing
    # unconditionally (safe — sync is idempotent).
    before = so.get_doc_before_save()
    if before:
        changed = any(
            so.get(fn) != before.get(fn) for fn in SO_TRACKED_FIELDS
        )
        if not changed:
            return

    frappe.enqueue(
        "ecommerce_integrations.zendesk.api._sync_so_to_zendesk_now",
        queue="short",
        timeout=60,
        so_name=sales_order_name,
        deduplicate=True,
        job_id=f"zendesk_status_sync::{sales_order_name}",
    )


@frappe.whitelist()
def sync_work_order_status_to_zendesk(work_order_name):
    """
    Entry point called from the Work Order Server Script on After Save.
    Only fires the SO sync if THIS WO is the master (or fallback oldest);
    saves on non-master WOs are no-ops to avoid pointless API calls.
    """
    wo = frappe.get_doc("Work Order", work_order_name)

    so_name = wo.get("sales_order")
    if not so_name:
        return

    # Is this WO the master (or the fallback oldest)?
    master_wo = _get_master_work_order(so_name)
    if not master_wo or master_wo.get("name") != work_order_name:
        return

    # Confirm SO has a ticket before queueing
    ticket_id = frappe.db.get_value(
        "Sales Order", so_name, "custom_zendesk_ticket_id"
    )
    if not ticket_id:
        return

    # Change detection
    before = wo.get_doc_before_save()
    if before:
        changed = any(
            wo.get(fn) != before.get(fn) for fn in WO_TRACKED_FIELDS
        )
        if not changed:
            return

    frappe.enqueue(
        "ecommerce_integrations.zendesk.api._sync_so_to_zendesk_now",
        queue="short",
        timeout=60,
        so_name=so_name,
        deduplicate=True,
        job_id=f"zendesk_status_sync::{so_name}",
    )

@frappe.whitelist()
def merge_zendesk_ticket(target_ticket_id, source_ticket_id):
    """
    Merge a source Zendesk ticket into a target ticket.
    Used by SAO flow: rep's original ticket -> new system ticket.
    """
    if not target_ticket_id or not source_ticket_id:
        return {"success": False, "error": "Missing ticket IDs"}

    target_ticket_id = str(target_ticket_id).strip()
    source_ticket_id = str(source_ticket_id).strip()

    if target_ticket_id == source_ticket_id:
        frappe.logger().info(
            f"Zendesk merge skipped: source == target ({target_ticket_id})"
        )
        return {"success": True, "skipped": True}

    subdomain, auth_b64 = _get_zendesk_creds()

    url = f"https://{subdomain}.zendesk.com/api/v2/tickets/{target_ticket_id}/merge"

    payload = {
        "ids": [int(source_ticket_id)],
        "target_comment": (
            f"Auto-merged: Sales rep original ticket #{source_ticket_id} "
            f"has been merged into this order ticket #{target_ticket_id}."
        ),
        "source_comment": (
            f"This ticket has been merged into order ticket #{target_ticket_id}. "
            f"All further communication will happen there."
        )
    }

    try:
        resp = requests.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Basic {auth_b64}",
                "Content-Type":  "application/json",
            },
            timeout=15,
        )

        if resp.status_code in (200, 201):
            frappe.logger().info(
                f"Zendesk merge OK: #{source_ticket_id} -> #{target_ticket_id}"
            )
            return {"success": True}
        else:
            frappe.logger().error(
                f"Zendesk merge FAILED: #{source_ticket_id} -> #{target_ticket_id} "
                f"- HTTP {resp.status_code} - {resp.text[:500]}"
            )
            return {
                "success": False,
                "error": f"HTTP {resp.status_code}: {resp.text[:200]}"
            }

    except requests.exceptions.Timeout:
        msg = f"Zendesk merge timeout: #{source_ticket_id} -> #{target_ticket_id}"
        frappe.logger().error(msg)
        return {"success": False, "error": msg}

    except Exception as e:
        msg = f"Zendesk merge exception: #{source_ticket_id} -> #{target_ticket_id} - {e}"
        frappe.logger().error(msg)
        return {"success": False, "error": msg}
