# Copyright (c) 2021, Frappe and contributors
# For license information, please see LICENSE

from datetime import timedelta

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import get_datetime, now_datetime
from shopify.collection import PaginatedIterator
from shopify.resources import Location

from ecommerce_integrations.controllers.setting import (
	ERPNextWarehouse,
	IntegrationWarehouse,
	SettingController,
)
from ecommerce_integrations.shopify import connection, store_3
from ecommerce_integrations.shopify.constants import (
	ADDRESS_ID_FIELD,
	CUSTOMER_ID_FIELD,
	FULLFILLMENT_ID_FIELD,
	ITEM_SELLING_RATE_FIELD,
	ORDER_ID_FIELD,
	ORDER_ITEM_DISCOUNT_FIELD,
	ORDER_NUMBER_FIELD,
	ORDER_STATUS_FIELD,
	SUPPLIER_ID_FIELD,
)
from ecommerce_integrations.shopify.utils import (
	ensure_old_connector_is_disabled,
	migrate_from_old_connector,
)


class ShopifySetting(SettingController):
	def is_enabled(self) -> bool:
		return bool(self.enable_shopify)

	def validate(self):
		ensure_old_connector_is_disabled()

		if self.shopify_url:
			self.shopify_url = self.shopify_url.replace("https://", "")
		
		# Clean Store 2 URL if provided
		if self.shopify_url_2:
			self.shopify_url_2 = self.shopify_url_2.replace("https://", "")
		
		# Clean Store 3 URL if provided
		if self.get("shopify_url_3"):
			self.shopify_url_3 = self.shopify_url_3.replace("https://", "").strip().rstrip("/")

		self._validate_store_3_name()

		self._handle_webhooks()
		self._validate_warehouse_links()
		self._initalize_default_values()

		if self.is_enabled():
			setup_custom_fields()

	def on_update(self):
		if self.is_enabled() and not self.is_old_data_migrated:
			migrate_from_old_connector()

	def _handle_webhooks(self):
		"""Handle webhook registration/unregistration for both stores."""
		
		# Handle Store 1 webhooks
		if self.is_enabled() and not self.webhooks:
			new_webhooks = connection.register_webhooks(self.shopify_url, self.get_password("password"))

			if not new_webhooks:
				msg = _("Failed to register webhooks with Shopify Store 1.") + "<br>"
				msg += _("Please check credentials and retry.") + " "
				msg += _("Disabling and re-enabling the integration might also help.")
				frappe.throw(msg)

			for webhook in new_webhooks:
				self.append("webhooks", {"webhook_id": webhook.id, "method": webhook.topic})
			
			frappe.logger().info(f"Registered {len(new_webhooks)} webhooks for Store 1")

		elif not self.is_enabled():
			connection.unregister_webhooks(self.shopify_url, self.get_password("password"))
			self.webhooks = list()  # remove all webhooks
			frappe.logger().info("Unregistered Store 1 webhooks")
		
		# Handle Store 2 webhooks
		if self.enable_store_2 and self.shopify_url_2 and not self.webhooks_2:
			try:
				new_webhooks_2 = connection.register_webhooks(
					self.shopify_url_2, 
					self.get_password("password_2")
				)

				if not new_webhooks_2:
					msg = _("Failed to register webhooks with Shopify Store 2.") + "<br>"
					msg += _("Please check Store 2 credentials and retry.")
					frappe.throw(msg)

				for webhook in new_webhooks_2:
					self.append("webhooks_2", {"webhook_id": webhook.id, "method": webhook.topic})
				
				frappe.logger().info(f"Registered {len(new_webhooks_2)} webhooks for Store 2 ({self.store_2_name})")
			
			except Exception as e:
				frappe.log_error(
					title="Store 2 Webhook Registration Failed",
					message=f"Error registering webhooks for Store 2: {str(e)}"
				)
				# Don't throw - allow Store 1 to continue working
				frappe.msgprint(
					_("Warning: Failed to register Store 2 webhooks. Store 1 will continue working. Error: {0}").format(str(e)),
					alert=True
				)

		elif not self.enable_store_2 and self.shopify_url_2 and self.webhooks_2:
			# Store 2 disabled but webhooks exist - unregister them
			try:
				connection.unregister_webhooks(self.shopify_url_2, self.get_password("password_2"))
				self.webhooks_2 = list()  # remove all Store 2 webhooks
				frappe.logger().info("Unregistered Store 2 webhooks")
			except Exception as e:
				frappe.log_error(
					title="Store 2 Webhook Unregistration Failed",
					message=f"Error unregistering webhooks for Store 2: {str(e)}"
				)

		# Handle Store 3 webhooks (Dev Dashboard app: token from the client credentials grant)
		if self.get("enable_store_3") and self.get("shopify_url_3") and not self.get("webhooks_3"):
			try:
				# get_password returns the typed value while it is still plain on
				# self (first save) and the stored value once it is masked.
				token, expires_in = store_3.request_store_3_token(
					self.shopify_url_3,
					self.client_id_3,
					self.get_password("client_secret_3", raise_exception=False),
				)
				# Set on the document being saved: DB helpers would be overwritten
				# by this save. Frappe encrypts password_3 when the document is saved.
				self.password_3 = token
				self.token_expiry_3 = now_datetime() + timedelta(seconds=expires_in)

				new_webhooks_3 = connection.register_webhooks(self.shopify_url_3, token)
				token = None

				if not new_webhooks_3:
					msg = _("Failed to register webhooks with Shopify Store 3.") + "<br>"
					msg += _("Please check Store 3 credentials and retry.")
					frappe.throw(msg)

				for webhook in new_webhooks_3:
					self.append("webhooks_3", {"webhook_id": webhook.id, "method": webhook.topic})

				frappe.logger().info(f"Registered {len(new_webhooks_3)} webhooks for Store 3 ({self.store_3_name})")

			except Exception as e:
				token = None
				frappe.log_error(
					title="Store 3 Webhook Registration Failed",
					message=f"Error registering webhooks for Store 3: {str(e)}"
				)
				# Don't throw - allow Store 1 and Store 2 to continue working
				frappe.msgprint(
					_("Warning: Failed to register Store 3 webhooks. Store 1 and Store 2 will continue working. Error: {0}").format(str(e)),
					alert=True
				)

		elif not self.get("enable_store_3") and self.get("shopify_url_3") and self.get("webhooks_3"):
			# Store 3 disabled but webhooks exist - unregister them
			try:
				token = store_3.get_store_3_access_token(self)
				connection.unregister_webhooks(self.shopify_url_3, token)
				token = None
				# Keep the stored token and its expiry: this save writes these fields back.
				self.password_3 = self.password_3 or store_3.PASSWORD_MASK
				self.token_expiry_3 = frappe.db.get_single_value("Shopify Setting", "token_expiry_3")
				self.webhooks_3 = list()  # remove all Store 3 webhooks
				frappe.logger().info("Unregistered Store 3 webhooks")
			except Exception as e:
				token = None
				frappe.log_error(
					title="Store 3 Webhook Unregistration Failed",
					message=f"Error unregistering webhooks for Store 3: {str(e)}"
				)
				frappe.msgprint(
					_("Warning: Failed to unregister Store 3 webhooks. Error: {0}").format(str(e)),
					alert=True
				)

	def _validate_store_3_name(self):
		"""Stores are told apart by name, so Store 3's name must be unique."""
		if not self.get("enable_store_3"):
			return

		self.store_3_name = (self.store_3_name or "").strip()
		if not self.store_3_name:
			frappe.throw(_("Store 3 Name is required when Store 3 is enabled."))
		if self.store_3_name == "Store 1":
			frappe.throw(_("Store 3 Name cannot be 'Store 1'."))
		if self.store_3_name == (self.store_2_name or "Store 2"):
			frappe.throw(_("Store 3 Name must be different from Store 2 Name."))

	def _validate_warehouse_links(self):
		for wh_map in self.shopify_warehouse_mapping:
			if not wh_map.erpnext_warehouse:
				frappe.throw(_("ERPNext warehouse required in warehouse map table."))

	def _initalize_default_values(self):
		if not self.last_inventory_sync:
			self.last_inventory_sync = get_datetime("1970-01-01")

	@frappe.whitelist()
	@connection.temp_shopify_session
	def update_location_table(self):
		"""Fetch locations from shopify and add it to child table so user can
		map it with correct ERPNext warehouse."""

		self.shopify_warehouse_mapping = []
		for locations in PaginatedIterator(Location.find()):
			for location in locations:
				self.append(
					"shopify_warehouse_mapping",
					{"shopify_location_id": location.id, "shopify_location_name": location.name},
				)

	def get_erpnext_warehouses(self) -> list[ERPNextWarehouse]:
		return [wh_map.erpnext_warehouse for wh_map in self.shopify_warehouse_mapping]

	def get_erpnext_to_integration_wh_mapping(self) -> dict[ERPNextWarehouse, IntegrationWarehouse]:
		return {
			wh_map.erpnext_warehouse: wh_map.shopify_location_id for wh_map in self.shopify_warehouse_mapping
		}

	def get_integration_to_erpnext_wh_mapping(self) -> dict[IntegrationWarehouse, ERPNextWarehouse]:
		return {
			wh_map.shopify_location_id: wh_map.erpnext_warehouse for wh_map in self.shopify_warehouse_mapping
		}


def setup_custom_fields():
	custom_fields = {
		"Item": [
			dict(
				fieldname=ITEM_SELLING_RATE_FIELD,
				label="Shopify Selling Rate",
				fieldtype="Currency",
				insert_after="standard_rate",
			)
		],
		"Customer": [
			dict(
				fieldname=CUSTOMER_ID_FIELD,
				label="Shopify Customer Id",
				fieldtype="Data",
				insert_after="series",
				read_only=1,
				print_hide=1,
			)
		],
		"Supplier": [
			dict(
				fieldname=SUPPLIER_ID_FIELD,
				label="Shopify Supplier Id",
				fieldtype="Data",
				insert_after="supplier_name",
				read_only=1,
				print_hide=1,
			)
		],
		"Address": [
			dict(
				fieldname=ADDRESS_ID_FIELD,
				label="Shopify Address Id",
				fieldtype="Data",
				insert_after="fax",
				read_only=1,
				print_hide=1,
			)
		],
		"Sales Order": [
			dict(
				fieldname=ORDER_ID_FIELD,
				label="Shopify Order Id",
				fieldtype="Small Text",
				insert_after="title",
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_NUMBER_FIELD,
				label="Shopify Order Number",
				fieldtype="Small Text",
				insert_after=ORDER_ID_FIELD,
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_STATUS_FIELD,
				label="Shopify Order Status",
				fieldtype="Small Text",
				insert_after=ORDER_NUMBER_FIELD,
				read_only=1,
				print_hide=1,
			),
		],
		"Sales Order Item": [
			dict(
				fieldname=ORDER_ITEM_DISCOUNT_FIELD,
				label="Shopify Discount per unit",
				fieldtype="Float",
				insert_after="discount_and_margin",
				read_only=1,
			),
		],
		"Delivery Note": [
			dict(
				fieldname=ORDER_ID_FIELD,
				label="Shopify Order Id",
				fieldtype="Small Text",
				insert_after="title",
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_NUMBER_FIELD,
				label="Shopify Order Number",
				fieldtype="Small Text",
				insert_after=ORDER_ID_FIELD,
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_STATUS_FIELD,
				label="Shopify Order Status",
				fieldtype="Small Text",
				insert_after=ORDER_NUMBER_FIELD,
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=FULLFILLMENT_ID_FIELD,
				label="Shopify Fulfillment Id",
				fieldtype="Small Text",
				insert_after="title",
				read_only=1,
				print_hide=1,
			),
		],
		"Sales Invoice": [
			dict(
				fieldname=ORDER_ID_FIELD,
				label="Shopify Order Id",
				fieldtype="Small Text",
				insert_after="title",
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_NUMBER_FIELD,
				label="Shopify Order Number",
				fieldtype="Small Text",
				insert_after=ORDER_ID_FIELD,
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_STATUS_FIELD,
				label="Shopify Order Status",
				fieldtype="Small Text",
				insert_after=ORDER_ID_FIELD,
				read_only=1,
				print_hide=1,
			),
		],
	}

	create_custom_fields(custom_fields)
