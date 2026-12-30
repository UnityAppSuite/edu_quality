import datetime
import json
import mimetypes
import os
import re
from io import BytesIO

import fitz
import frappe
import pytz
from frappe.utils import strip
from PIL import Image
from weasyprint import CSS, HTML

from edu_quality.api.google_drive_upload import (
	check_for_folder_in_google_drive,
	find_file_by_name_and_folder,
	get_absolute_path,
	get_google_folder_name_with_id,
	schedule_delete_file_from_drive,
	update_file_on_drive,
	update_file_stream_on_drive,
	upload_file_stream_to_drive,
	upload_file_to_drive,
)
from edu_quality.public.py.utils import (
	gen_qr_code_b64,
	gen_qr_code_b64_transparent,
	im_2_b64,
)

# from pdf2image import convert_from_bytes
# import imgkit
# import base64

drive_url_id_re = r"/file/d/([^/]+)"
dpi = 300


@frappe.whitelist()
def name(self):
	try:
		self = json.loads(self) if isinstance(self, str) else self

		if not self.get("item_group"):
			return self.item_code

		current_item_group = frappe.get_doc("Item Group", self.get("item_group"))

		if not self.get("custom_is_cmap"):
			return self.item_code

		short_code = current_item_group.custom_group_code
		subject = frappe.get_doc("Course", self.get("custom_subject"))
		textbook = frappe.get_doc("Textbook", self.get("custom_textbook"))
		chapter = frappe.get_doc("Topic", self.get("custom_chapter"))
		syllabus = subject.get("custom_syllabus")
		language = subject.get("custom_language")
		class_name = self.get("custom_class")
		textbook_short_code = textbook.get("short_code")
		class_doc = frappe.get_doc("Class Type", class_name)
		syllabus_code = "C" if syllabus == "CBSE" else "S"
		language_short_code = "E" if language == "English" else "M"
		chapter_code = chapter.get("custom_chapter_number")
		sheet_number = self.get("custom_sheet_number")
		item_code = strip(
			f"{short_code}{language_short_code}{syllabus_code}{class_doc.short_code}{textbook_short_code}{str(chapter_code).zfill(2)}{str(sheet_number).zfill(2)}"
		)
		return item_code
	except Exception as e:
		frappe.msgprint(str(e))


def autoname(self, method=None):
	if self.get("custom_is_cmap"):
		self.item_code = name(self)
	self.name = self.item_code
	if self.get("custom_is_cmap") or not self.get("item_name"):
		self.item_name = self.item_code


def after_rename(self, method=None, old=None, new=None, merge=False):
	"""Refresh the Item Name stored on Assets; a rename only updates link fields."""
	frappe.db.set_value(
		"Asset", {"item_code": self.name}, "item_name", self.item_name, update_modified=False
	)


def set_asset_item_name(doc, method=None):
	"""Fill Item Name on Assets auto-created from a purchase.

	ERPNext creates those with ``db_insert``, which skips ``fetch_from`` and
	``before_insert``. ``before_naming`` is the one event that still runs.
	"""
	if doc.item_code and not doc.item_name:
		doc.item_name = frappe.get_cached_value("Item", doc.item_code, "item_name")


@frappe.whitelist()
def calculate_sheet_number(self):
	self = json.loads(self) if isinstance(self, str) else self
	if not self.get("item_group"):
		return

	if not self.get("custom_is_cmap"):
		return

	sheet_number = 1
	list_topics = frappe.db.get_list(
		"Item",
		fields=["custom_sheet_number"],
		filters=[
			["custom_is_cmap", "=", 1],
			["item_group", "=", self.get("item_group")],
			["custom_textbook", "=", self.get("custom_textbook")],
			["custom_subject", "=", self.get("custom_subject")],
			["custom_class", "=", self.get("custom_class")],
			["custom_chapter", "=", self.get("custom_chapter")],
		],
		limit=1,
		order_by="custom_sheet_number DESC",
		ignore_permissions=True,
	)
	frappe.errprint(list_topics)
	if list_topics and len(list_topics):
		sheet_number = list_topics[0].get("custom_sheet_number") + 1
	return sheet_number


def before_insert(self, method=None):
	if frappe.flags.in_import:
		self.custom_product_url = ""
		self.custom_is_imported = 1
	if not self.custom_is_cmap:
		return
	if not frappe.flags.in_import:
		self.custom_sheet_number = calculate_sheet_number(self)


def on_update(doc, method=None):
	old_doc = doc.get_doc_before_save()
	if (
		doc.custom_is_cmap
		and old_doc
		and doc.is_test
		and doc.custom_product_url
		and old_doc.custom_product_url != doc.custom_product_url
	):
		delete_old_files_on_erp(doc)


def search_file_id(url):
	try:
		file_id = re.search(drive_url_id_re, url).group(1)
		return file_id
	except Exception as e:
		return None


def after_delete(self, method=None):
	try:
		file_id = search_file_id(self.custom_product_url)
		schedule_delete_file_from_drive(file_id)
	except Exception as e:
		frappe.log_error("Error Deleting", str(e))
		pass


@frappe.whitelist()
def get_qr_code(name):
	return gen_qr_code_b64(name)


def generate_worksheet_template(chapter_name, subject_name, qr_code, worksheet_name):
	base_url = frappe.utils.get_url()
	template = frappe.render_template(
		"edu_quality/templates/pdf/worksheet_header.html",
		{
			"chapter_name": chapter_name,
			"subject_name": subject_name,
			"qr_code": qr_code,
			"worksheet_name": worksheet_name,
		},
	)

	html = HTML(
		string=template,
		base_url=base_url,
	)
	main_doc = html.render()
	main_doc = main_doc.write_pdf()
	# frappe.errprint(main_doc)
	doc = fitz.open("pdf", main_doc)
	page = doc[0]
	pix = page.get_pixmap()

	doc = fitz.open("pdf", main_doc)
	page = doc.load_page(0)
	pix = page.get_pixmap(alpha=True, dpi=dpi)

	img_byte_array = BytesIO()
	img = Image.frombytes("RGBA", [pix.width, pix.height], pix.samples)
	width_inch = img.width / dpi
	height_inch = img.height / dpi
	metadata = {
		"dpi": (dpi, dpi),
		"physical_size": (width_inch, height_inch),
	}
	img.info.update(metadata)
	img.save(img_byte_array, format="PNG")
	img_byte_array.seek(0)

	image_data = img_byte_array.read()
	frappe.local.response.filename = "Temporary Id Card.pdf".format()
	frappe.local.response.filecontent = main_doc
	frappe.local.response.type = "pdf"
	frappe.local.response.filename = f"Header {worksheet_name}.png"
	frappe.local.response.filecontent = image_data
	frappe.local.response.type = "download"
	frappe.response.display_content_as = "attachment"

	doc.close()


# edu_quality.overrides_hooks.item.upload_to_drive
@frappe.whitelist()
def upload_to_drive(**doc):
	try:
		service_account_doc = frappe.get_single("Google Service Account")
		files = frappe.request.files

		is_private = frappe.form_dict.is_private
		doctype = frappe.form_dict.doctype
		docname = frappe.form_dict.docname
		fieldname = frappe.form_dict.fieldname
		file_url = frappe.form_dict.file_url
		folder = frappe.form_dict.folder or "Home"
		method = frappe.form_dict.method
		filename = frappe.form_dict.file_name
		optimize = frappe.form_dict.optimize
		content = None

		file_extension = ""
		frappe.publish_progress(
			0,
			title="Uploading File",
			doctype="Item",
			docname=docname,
		)
		try:
			file_extension = mimetypes.guess_extension(files["file"].mimetype)
		except:
			file_extension = ""

		item_doc = frappe.get_doc("Item", docname)

		chapter_doc = frappe.get_doc("Topic", item_doc.custom_chapter)

		file_name_with_ext = f"{docname} - {chapter_doc.get('name')}{file_extension}"
		# search for extension with

		drive_existing_folder = get_google_folder_name_with_id(item_doc.custom_product_folder)
		file_id = search_file_id(item_doc.custom_product_folder)

		if drive_existing_folder and drive_existing_folder.get("name") and not file_id:
			file_doc = find_file_by_name_and_folder(
				file_name_with_ext,
				item_doc.get("custom_product_folder"),
			)
			if file_doc:
				file_id = file_doc.get("id")

		custom_product_folder = item_doc.get("custom_product_folder", None)

		if not drive_existing_folder or not custom_product_folder:
			custom_product_folder = create_item_directory(item_doc)

		if "file" not in files:
			return

		file = files["file"]
		file_binary = file.stream.read()

		if not drive_existing_folder or not file_id:
			id = upload_file_stream_to_drive(
				file_binary,
				item_doc.get("custom_product_folder", custom_product_folder),
				file_name_with_ext,
				files["file"].mimetype,
				True,
				"Item",
				docname,
			)
		else:
			id = update_file_stream_on_drive(
				file_binary,
				file_id,
				files["file"].mimetype,
				file_name_with_ext,
				True,
				"Item",
				docname,
			)

		utc_now = datetime.datetime.now(pytz.UTC)
		ist_now = utc_now.astimezone(pytz.timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
		item_doc.custom_upload_date_on_drive = ist_now
		item_doc.custom_product_url = (
			f"https://drive.google.com/file/d/{id.get('id')}" or "Something went wrong"
		)
		item_doc.save()
	except Exception as e:
		print(str(e))
		frappe.msgprint(str(e))


@frappe.whitelist()
def get_worksheet_template(name):
	worksheet_doc = frappe.get_doc("Item", name)
	subject = worksheet_doc.get("custom_subject")
	chapter = worksheet_doc.get("custom_chapter")
	textbook = worksheet_doc.get("custom_textbook")
	chapter_doc = frappe.get_doc("Topic", chapter)
	textbook_doc = frappe.get_doc("Textbook", textbook)

	qr_code = gen_qr_code_b64_transparent(name)
	return generate_worksheet_template(
		chapter_name=gen_chapter_name(chapter_doc, worksheet_doc.get("custom_sheet_number")),
		subject_name=gen_textbook_name(worksheet_doc.get("custom_class"), textbook_doc),
		qr_code=qr_code,
		worksheet_name=name,
	)


def gen_chapter_name(chapter_doc, sheet_no):
	chapter_code = str(chapter_doc.get("custom_chapter_number", "")).zfill(2)
	str_without_name = f"{chapter_code} : TO_REPLACE - {sheet_no}"
	length_left = 48 - len(str_without_name)
	name_chapter = chapter_doc.topic_name
	if len(name_chapter) <= length_left:
		new_string = str_without_name.replace("TO_REPLACE", name_chapter).upper()
	else:
		new_string = str_without_name.replace("TO_REPLACE", name_chapter[: length_left - 3 :].upper() + "...")
	return new_string


def gen_textbook_name(class_id, textbook_doc):
	textbook = str(textbook_doc.get("name1", "")).zfill(2)
	str_without_name = f"{class_id} : TO_REPLACE"

	length_left = 33 - len(str_without_name)
	if len(textbook) <= length_left:
		new_string = str_without_name.replace("TO_REPLACE", textbook).upper()
	else:
		new_string = str_without_name.replace("TO_REPLACE", textbook[: length_left - 3 :].upper() + "...")
	return new_string


def create_product_class_textbook(class_name, textbook):
	service_account_doc = frappe.get_single("Google Service Account")
	root_products_folder = service_account_doc.get("products_folder")

	if not root_products_folder:
		return frappe.msgprint(
			"Error creating product directory, product directory not set in google service account settings"
		)

	return check_for_folder_in_google_drive(f"{class_name} {textbook}", root_products_folder)


def create_product_chapter_folder(product_class_folder, chapter_number, chapter_name):
	return check_for_folder_in_google_drive(
		f"{str(chapter_number).zfill(2)}. {chapter_name}", product_class_folder
	)


def create_item_directory(self):
	try:
		textbook = frappe.get_doc("Textbook", self.get("custom_textbook"))
		subject_folder = self.custom_class_subject_folder or create_product_class_textbook(
			self.get("custom_class"), textbook.get("name1")
		)
		self.custom_class_subject_folder = subject_folder
		chapter = frappe.get_doc("Topic", self.get("custom_chapter"))

		product_folder = create_product_chapter_folder(
			subject_folder,
			chapter.get("custom_chapter_number"),
			chapter.get("topic_name"),
		)
		if product_folder is None:
			raise Exception("Error creating product is none")
		self.custom_product_folder = product_folder
		return product_folder
	except Exception as e:
		frappe.errprint(str(e))
		frappe.msgprint("Error creating product directory")


def get_pending_items():
	return frappe.db.get_list(
		"Item",
		filters={
			"custom_is_imported": 1,
			"custom_import_file_synced": 0,
			"custom_is_cmap": 1,
		},
		pluck="name",
		ignore_permissions=True,
	)


def get_product_files(extensions, pending_items):
	return frappe.db.get_list(
		"File",
		filters=[
			[
				"file_name",
				"in",
				[item + extension for item in pending_items for extension in extensions],
			],
			["folder", "=", "Home/products_to_sync"],
			["uploaded_to_google_drive", "=", 0],
		],
		fields=["name", "file_url", "file_name", "uploaded_to_google_drive"],
		ignore_permissions=True,
	)


def remove_file_extension(extensions, product_items):
	for index in range(len(product_items)):
		file_name = product_items[index].get("file_name")
		for extension in extensions:
			if file_name.endswith(extension):
				product_items[index]["file_name"] = file_name[: -len(extension)]
				break


# edu_quality.overrides_hooks.item.upload_all_imported_to_drive
@frappe.whitelist()
def upload_all_imported_to_drive():
	#  get all the pending imported items which are not synced
	pending_items = get_pending_items()
	#  create hash out of their list

	items_hash = {i: {} for i in pending_items}

	extensions = [".pdf", ".ppsx", ".pptx", ".ppsx", ".doc", ".docx"]
	# get all product files which are in products to sync folder and matches the items which are pending
	product_items = get_product_files(extensions=extensions, pending_items=pending_items)

	# remove file extension from file name
	remove_file_extension(extensions=extensions, product_items=product_items)

	for file in product_items:
		file_name = file.get("file_name")
		if file and file_name in items_hash:
			items_hash[file_name] = file

	for item, file in items_hash.items():
		if item and file:
			frappe.enqueue(
				"edu_quality.overrides_hooks.item.upload_to_drive_from_filesystem",
				docname=item,
				file=file,
				queue="long",
				timeout=1800,
			)


# edu_quality.overrides_hooks.item.upload_to_drive_from_filesystem
@frappe.whitelist()
def upload_to_drive_from_filesystem(docname, file):
	file_extension = ""
	file_url = file.get("file_url")
	item_doc = frappe.get_doc("Item", docname)
	if (
		item_doc.get("custom_import_file_synced", 1) == 1
		or item_doc.get("custom_is_imported", 0) == 0
		or item_doc.get("custom_is_cmap") == 0
		or file.get("uploaded_to_google_drive") == 1
	):
		return
	frappe.db.set_value("File", file.get("name"), "uploaded_to_google_drive", 1)
	try:
		file_extension = frappe.db.get_value(
			"File",
			filters={"attached_to_doctype": "Item", "attached_to_name": docname},
			fieldname="file_type",
		)
		chapter_doc = frappe.get_doc("Topic", item_doc.custom_chapter)
		file_name_with_ext = f"{docname} - {chapter_doc.get('name')}.{str(file_extension).lower()}"

		mimetype = mimetypes.guess_type(file_name_with_ext)

		# search for extension with

		drive_existing_folder = get_google_folder_name_with_id(item_doc.custom_product_folder)

		file_id = search_file_id(item_doc.custom_product_folder)

		if drive_existing_folder and drive_existing_folder.get("name") and not file_id:
			file_doc = find_file_by_name_and_folder(
				file_name_with_ext,
				item_doc.get("custom_product_folder"),
			)
			if file_doc:
				file_id = file_doc.get("id")

		custom_product_folder = item_doc.get("custom_product_folder", None)

		if not drive_existing_folder or not custom_product_folder:
			custom_product_folder = create_item_directory(item_doc)
		mimetype = "application/octet-stream"
		if not drive_existing_folder or not file_id:
			id = upload_file_to_drive(
				file_url=file_url,
				root_folder=item_doc.get("custom_product_folder", custom_product_folder),
				file_name=file_name_with_ext,
				mimetype=mimetype,
			)
		else:
			id = update_file_on_drive(
				file_url=file_url,
				file_id=file_id,
				mimetype=mimetype,
				file_name=file_name_with_ext,
			)
		utc_now = datetime.datetime.now(pytz.UTC)
		ist_now = utc_now.astimezone(pytz.timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
		item_doc.custom_upload_date_on_drive = ist_now
		item_doc.custom_import_file_synced = 1

		item_doc.custom_product_url = f"https://drive.google.com/file/d/{id.get('id')}"
		frappe.delete_doc("File", file.get("name"), ignore_permissions=True)
	except Exception as e:
		item_doc.custom_import_file_synced = 0
		frappe.db.set_value("File", file.get("name"), "uploaded_to_google_drive", 0)
		frappe.log_error("Error while syncing item to drive", str(e))
	finally:
		item_doc.save(ignore_permissions=True)


# edu_quality.overrides_hooks.item.delete_old_files_on_erp


def delete_old_files_on_erp(self):
	doctype = self.doctype
	docname = self.name
	fieldname = "custom_product_url"
	last_attached_file = frappe.get_last_doc(
		"File",
		filters={
			"attached_to_doctype": doctype,
			"attached_to_name": docname,
			"attached_to_field": fieldname,
		},
	)
	all_attachs = frappe.db.get_all(
		"File",
		filters={
			"attached_to_doctype": doctype,
			"attached_to_name": docname,
			"attached_to_field": fieldname,
		},
	)
	for attach in all_attachs:
		if attach.get("name") != last_attached_file.get("name"):
			frappe.delete_doc("File", attach.get("name"))
	return "Success"
