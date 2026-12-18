"""Store 3 (Shopify Dev Dashboard app) access token handling.

Store 3's Shopify app was created in the Dev Dashboard, so it has no permanent
access token. The app has a Client ID and a Client secret, and an access token
is requested with the OAuth client credentials grant. That token expires after
about 24 hours, so this module requests it, stores it in the ``password_3``
field of Shopify Setting and refreshes it before it expires.

Rules for this module:
- Never put the Client secret or an access token (or any part of them) in a
  log, an error message, a msgprint or a return value, except the token
  returned to the caller that needs it to talk to Shopify.
- Do not import from ``connection.py``: connection imports this module.
"""

from datetime import timedelta

import frappe
import requests
from frappe.utils import cint, cstr, flt, get_datetime, now_datetime
from frappe.utils.password import set_encrypted_password

from ecommerce_integrations.shopify.constants import SETTING_DOCTYPE

DEFAULT_STORE_3_NAME = "Store 3"
TOKEN_REQUEST_TIMEOUT = 30
# Used only if Shopify leaves out expires_in: assume a short life so the token
# is refreshed early rather than late.
FALLBACK_EXPIRES_IN = 3600
# Value kept in tabSingles for password_3, the way Frappe stores Password
# fields. Without it, saving the settings form would send an empty password_3
# and Frappe would delete the stored token. Fixed length, so it says nothing
# about the token.
PASSWORD_MASK = "*" * 10
REFRESH_FAILED_TITLE = "[SHOPIFY] Store 3 token refresh failed"


class Store3TokenError(Exception):
	"""Raised when a Store 3 access token cannot be obtained or stored.

	The message holds only an HTTP status and Shopify's error fields.
	"""


def get_store_3_name(setting) -> str:
	return setting.get("store_3_name") or DEFAULT_STORE_3_NAME


def is_store_3(setting, store_name) -> bool:
	"""True only when Store 3 is enabled and store_name is Store 3's name."""
	if not setting or not store_name:
		return False
	if not cint(setting.get("enable_store_3")):
		return False
	return store_name == get_store_3_name(setting)


def get_store_name_for_order(payload, setting=None):
	"""Work out the store of an order payload from its order number prefix.

	Used only when a handler runs without store_name (the retry path of
	Ecommerce Integration Log). Returns Store 3's name when the order name
	starts with "<order_prefix_3>-", otherwise None.
	"""
	if not isinstance(payload, dict):
		return None

	setting = setting or frappe.get_cached_doc(SETTING_DOCTYPE)
	if not cint(setting.get("enable_store_3")):
		return None

	prefix = cstr(setting.get("order_prefix_3")).strip()
	if prefix.startswith("#"):
		prefix = prefix[1:]
	if not prefix:
		return None

	order_name = cstr(payload.get("name")).strip()
	if order_name.startswith("#"):
		order_name = order_name[1:]

	if order_name.startswith(prefix + "-"):
		return get_store_3_name(setting)

	return None


def _clean_shop_url(shopify_url) -> str:
	url = cstr(shopify_url).strip()
	for scheme in ("https://", "http://"):
		if url.lower().startswith(scheme):
			url = url[len(scheme) :]
	return url.strip("/")


def request_store_3_token(shopify_url, client_id, client_secret) -> tuple[str, int]:
	"""Request a new access token with the client credentials grant.

	Returns (access_token, expires_in_seconds).
	"""
	shop = _clean_shop_url(shopify_url)
	if not shop or not client_id or not client_secret:
		client_secret = None
		raise Store3TokenError(
			"Store 3 access token request needs the Shop URL, Client ID and Client Secret"
		)

	try:
		response = requests.post(
			f"https://{shop}/admin/oauth/access_token",
			headers={"Content-Type": "application/x-www-form-urlencoded"},
			data={
				"grant_type": "client_credentials",
				"client_id": client_id,
				"client_secret": client_secret,
			},
			timeout=TOKEN_REQUEST_TIMEOUT,
		)
	except requests.RequestException as e:
		# Do not chain the original exception: its frames hold the request body.
		error_type = type(e).__name__
		client_secret = None
		raise Store3TokenError(f"Store 3 access token request failed ({error_type})") from None

	# Keep the secret out of this frame from here on, in case a traceback
	# with local variables is logged.
	client_secret = None

	try:
		body = response.json()
	except ValueError:
		body = {}
	if not isinstance(body, dict):
		body = {}

	if response.status_code != 200 or not body.get("access_token"):
		details = [f"HTTP {response.status_code}"]
		for key in ("error", "error_description"):
			value = body.get(key)
			if value:
				details.append(f"{key}: {cstr(value)[:300]}")
		if response.status_code == 200:
			details.append("response has no access_token")
		body = None
		raise Store3TokenError("Store 3 access token request failed (" + "; ".join(details) + ")")

	expires_in = cint(body.get("expires_in")) or FALLBACK_EXPIRES_IN
	return body["access_token"], expires_in


def _get_stored_expiry():
	expiry = frappe.db.get_single_value(SETTING_DOCTYPE, "token_expiry_3")
	return get_datetime(expiry) if expiry else None


def _has_valid_stored_token(setting, min_validity_seconds) -> bool:
	if not setting.get_password("password_3", raise_exception=False):
		return False
	expiry = _get_stored_expiry()
	return bool(expiry and expiry > now_datetime() + timedelta(seconds=flt(min_validity_seconds)))


def _store_token(token, expires_in):
	"""Save a token in password_3 and its expiry in token_expiry_3.

	Uses DB helpers with update_modified=False so a background refresh does not
	cause "document has been modified" for someone with the settings form open.
	Does not commit.
	"""
	set_encrypted_password(SETTING_DOCTYPE, SETTING_DOCTYPE, token, "password_3")
	frappe.db.set_single_value(SETTING_DOCTYPE, "password_3", PASSWORD_MASK, update_modified=False)
	frappe.db.set_single_value(
		SETTING_DOCTYPE,
		"token_expiry_3",
		now_datetime() + timedelta(seconds=cint(expires_in)),
		update_modified=False,
	)
	frappe.clear_document_cache(SETTING_DOCTYPE, SETTING_DOCTYPE)


def get_store_3_access_token(setting=None, force=False, min_validity_seconds=600) -> str:
	"""Return a Store 3 access token valid for at least min_validity_seconds.

	Requests and stores a new token when the stored one is missing, about to
	expire, or force is set. Does not commit: it runs inside webhook jobs that
	roll back on error.
	"""
	setting = setting or frappe.get_doc(SETTING_DOCTYPE)

	if not force and _has_valid_stored_token(setting, min_validity_seconds):
		return setting.get_password("password_3", raise_exception=False)

	token, expires_in = request_store_3_token(
		setting.get("shopify_url_3"),
		setting.get("client_id_3"),
		setting.get_password("client_secret_3", raise_exception=False),
	)
	_store_token(token, expires_in)
	return token


@frappe.whitelist()
def refresh_store_3_token_if_due(min_hours_left=12) -> dict:
	"""Refresh the Store 3 token if it has min_hours_left hours or less left.

	Called hourly by a site-side Scheduler Server Script. Never returns or logs
	the token.
	"""
	frappe.only_for("System Manager")

	setting = frappe.get_doc(SETTING_DOCTYPE)
	if not cint(setting.get("enable_store_3")):
		return {"refreshed": False, "reason": "disabled"}

	if _has_valid_stored_token(setting, flt(min_hours_left) * 3600):
		return {"refreshed": False, "expires_at": cstr(_get_stored_expiry())}

	try:
		get_store_3_access_token(setting, force=True)
		frappe.db.commit()
	except Exception as e:
		frappe.db.rollback()
		if isinstance(e, Store3TokenError):
			message = str(e)
		else:
			# Other errors (for example from the database) could quote values,
			# so log only their type.
			message = f"Store 3 token refresh failed ({type(e).__name__})"
		frappe.log_error(title=REFRESH_FAILED_TITLE, message=message)
		frappe.db.commit()
		raise

	return {"refreshed": True, "expires_at": cstr(_get_stored_expiry())}
