import frappe
from frappe.tests.utils import FrappeTestCase


def _make_item(item_code, **kwargs):
	"""Insert a non-CMAP Item; ``custom_is_cmap`` defaults to 1 on a new Item."""
	doc = frappe.new_doc("Item")
	doc.update(
		{
			"item_code": item_code,
			"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
			"stock_uom": "Nos",
			"custom_is_cmap": 0,
		}
	)
	doc.update(kwargs)
	doc.insert(ignore_permissions=True)
	return doc


def _make_asset(item):
	"""Create an Asset the way ERPNext does on purchase: ``db_insert`` only."""
	asset = frappe.get_doc(
		{
			"doctype": "Asset",
			"naming_series": "ACC-ASS-.YYYY.-",
			"item_code": item.name,
			"asset_name": item.item_name,
		}
	)
	asset.db_insert()
	return asset.name


class TestItemName(FrappeTestCase):
	def test_manual_item_keeps_its_own_name(self):
		doc = _make_item("_Test FA-Bed", item_name="Bed")
		self.assertEqual(frappe.db.get_value("Item", doc.name, "item_name"), "Bed")

	def test_item_name_falls_back_to_code(self):
		doc = _make_item("_Test FA-NoName")
		self.assertEqual(doc.item_name, "_Test FA-NoName")

	def test_purchase_created_asset_gets_item_name(self):
		asset = _make_asset(_make_item("_Test FA-Fan", item_name="Fan"))
		self.assertEqual(frappe.db.get_value("Asset", asset, "item_name"), "Fan")

	def test_item_rename_refreshes_asset_item_name(self):
		# ERPNext renames item_name along with the code when the two are equal
		asset = _make_asset(_make_item("_Test FA-Old"))
		frappe.rename_doc("Item", "_Test FA-Old", "_Test FA-New", force=True)
		self.assertEqual(
			frappe.db.get_value("Asset", asset, ["item_code", "item_name"]),
			("_Test FA-New", "_Test FA-New"),
		)
