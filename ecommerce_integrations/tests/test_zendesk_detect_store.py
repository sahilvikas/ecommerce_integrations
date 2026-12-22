import importlib
import sys
import types
import unittest
from unittest.mock import patch


class _Order(dict):
	"""Stand-in for frappe._dict: missing attributes read as None."""

	__getattr__ = dict.get


def _load_detect_store():
	"""Import _detect_store. Outside a bench, frappe and requests are stubbed for the import only."""
	stubs = {}
	try:
		importlib.import_module("frappe")
	except ModuleNotFoundError:
		stubs["frappe"] = types.ModuleType("frappe")
		stubs["frappe"].whitelist = lambda *args, **kwargs: lambda fn: fn
	try:
		importlib.import_module("requests")
	except ModuleNotFoundError:
		stubs["requests"] = types.ModuleType("requests")

	if not stubs:
		return importlib.import_module("ecommerce_integrations.zendesk.api")._detect_store
	with patch.dict(sys.modules, stubs):
		return importlib.import_module("ecommerce_integrations.zendesk.api")._detect_store


_detect_store = _load_detect_store()


class TestZendeskDetectStore(unittest.TestCase):
	def check(self, expected, **fields):
		self.assertEqual(_detect_store(_Order(fields)), expected)

	def test_zipcushions_prefix(self):
		self.check(("ZIPCushions", "zipcushions"), custom_sales_order_name="F-43-52212-21")

	def test_zipcovers_number_containing_43(self):
		self.check(("ZIPCovers", "zipcovers"), custom_sales_order_name="C-53-7869943-18")

	def test_zipdrapes_prefix(self):
		self.check(("ZIPDrapes", "zipdrapes"), custom_sales_order_name="F-63-1008-33")

	def test_zipdrapes_number_containing_43(self):
		self.check(("ZIPDrapes", "zipdrapes"), custom_sales_order_name="F-63-1043-33")

	def test_zipdrapes_flag_without_prefix(self):
		self.check(("ZIPDrapes", "zipdrapes"), custom_is_zipdrapes_order=1, custom_sales_order_name="SO-0001")

	def test_marketplace(self):
		self.check(("Etsy", "zipcushions"), custom_is_market_placed=1, custom_sales_order_name="F-53-1001-18")

	def test_empty_name_falls_back_to_zipcushions(self):
		self.check(("ZIPCushions", "zipcushions"), custom_sales_order_name="")


if __name__ == "__main__":
	unittest.main()
