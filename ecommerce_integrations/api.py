import frappe
import requests
import base64

@frappe.whitelist()
def proxy_image(url):
    try:
        response = requests.get(url, timeout=10)
        b64 = base64.b64encode(response.content).decode("utf-8")
        return b64
    except Exception as e:
        frappe.log_error(str(e), "proxy_image error")
        return None
def before_print_work_order(doc, method=None, *args, **kwargs):
    if doc.sales_order:
        work_orders = frappe.get_all("Work Order",
            filters={"sales_order": doc.sales_order},
            fields=["production_item"])
    else:
        work_orders = [{"production_item": doc.production_item}]

    seen = set()
    for wo in work_orders:
        item_code = wo["production_item"]
        if item_code in seen:
            continue
        seen.add(item_code)
        url = frappe.db.get_value("Item", item_code, "custom_zipcovers_image_url")
        if not url:
            continue
        b64 = proxy_image(url)
        if b64:
            frappe.db.set_value("Item", item_code, "custom_zipcovers_image_b64", b64, update_modified=False)

    frappe.db.commit()
