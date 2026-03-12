from __future__ import annotations
import ast
import asyncio
import json
import logging
import os
import re
import shutil
import xml.etree.ElementTree as ET
import difflib
from argparse import Namespace
from typing import Any, AsyncGenerator, Dict, Optional, Union
from xml.dom import minidom

import ocrmypdf
import openai
import pdfplumber
import requests
import yaml
from azure.identity.aio import DefaultAzureCredential
from azure.storage.blob.aio import BlobServiceClient
from fastapi.concurrency import run_in_threadpool
from PyPDF2 import PdfReader, PdfWriter

from .services import analyze_invoice_with_azure
from .settings import settings
from .logger import logger

args = Namespace(
table=False, 
number=False, 
folder='/home/appuser/app/samples', 
xml=False, 
invoice=False, 
move=False, 
ai=False)

# ENGLISH_DICTIONARY = set(w.lower() for w in words.words())

# Replace 'your-api-key' with your OpenAI API key
openai.api_key = "API_KEY"

# Argument parser setup
# parser = argparse.ArgumentParser(description="Extract invoice data and optionally print XML.")
# parser.add_argument("-P", "--xml", action="store_true", help="Print the extracted invoice in XML format")
# parser.add_argument("-I", "--invoice", action="store_true", help="Print the extracted invoice text")
# parser.add_argument("-T", "--table", action="store_true", help="Print the extracted invoice text")
# parser.add_argument("-M", "--move", action="store_true", help="Move PDFs")
# parser.add_argument("-AI", "--ai", action="store_true", help="AI Extraction PDFs")
# parser.add_argument("-N", "--number", action="store_true", help="Number Conversion")
# parser.add_argument("-F", "--folder", required=True, type=str, help="Pass the folder")

# args = parser.parse_args()
AMT  = r"(?:-?(?:\d{1,3}(?:[ ,]\d{3})+|\d+)(?:[.,]\s*\d{2})?)"    # 122,222.00 | 122,222 00 | 7333.00
QTY  = r"(?:\d{1,3}(?:[ ,.]?\d{3})*|\d+)(?:[.,]\d+)?"
RATE = r"(?:\d{1,2}(?:[.,]\d{1,2})?|\d{1,2}\s\d{2})"              # 9.00 | 9,90 | 9 00

AMT_PART = rf'(?:-?\s*{AMT}|{AMT}\s*-|\(\s*{AMT}\s*\))'
CURRENCY = r'(?:\$|USD|EUR|MXN|DKK|INR|₹|€)'

# --- NOTE: All of your other helper functions (validate_invoice_totals, etc.) must be included.
# --- They are omitted here for brevity.

# --- Global cache, timestamps, and an event for startup synchronization ---
suppliers_config: Dict = {}
_config_last_modified_timestamp: Optional[str] = None
_config_loaded_event = asyncio.Event()

async def config_poller_task(logger: logging.Logger):
    """A background task that runs forever, polling Azure Blob for config changes and updating the global cache."""
    global suppliers_config, _config_last_modified_timestamp
    while True:
        try:
            logger.info("Background poller checking for config updates...")
            container_name = settings.AZURE_STORAGE_CONTAINER_NAME
            blob_name = "suppliers_config.yaml"

            # Authenticates using Managed Identity in Azure or local Azure CLI credentials
            credential = DefaultAzureCredential(
                exclude_interactive_browser_credential=True)
            blob_service_client = BlobServiceClient(
                account_url=settings.AZURE_STORAGE_ACCOUNT_URL, 
                credential=credential
            )
            
            async with credential, blob_service_client:
                blob_client = blob_service_client.get_blob_client(container_name, blob_name)
                
                # 1. Check the blob's last modification time before downloading
                properties = await blob_client.get_blob_properties()
                latest_mod_time = properties.last_modified

                # 2. If the file is unchanged, skip the download and wait for the next interval
                if latest_mod_time == _config_last_modified_timestamp:
                    logger.info("No config changes detected.")
                else:
                    # 3. If the file has been modified, download and parse it
                    logger.info(f"New config version detected. Downloading from '{container_name}/{blob_name}'...")
                    downloader = await blob_client.download_blob()
                    blob_bytes = await downloader.readall()
                    
                    new_config = yaml.safe_load(blob_bytes.decode('utf-8'))
                    
                    # 4. Validate the new config before applying it
                    if isinstance(new_config, dict) and new_config:
                        # If valid, update the global cache and timestamp
                        suppliers_config = new_config
                        _config_last_modified_timestamp = latest_mod_time
                        logger.info("✅ Successfully updated in-memory supplier config.")
                    else:
                        # If invalid, log a warning and keep using the old, good config
                        logger.warning("Downloaded config was empty or invalid. The old config will continue to be used.")
                
                # Signal that the initial configuration has been loaded (or an attempt was made)
                if not _config_loaded_event.is_set():
                    _config_loaded_event.set()

        except Exception as e:
            logger.error(f"Error in config poller task: {e}", exc_info=True)
            # Ensure the app doesn't hang on startup if the first load fails
            if not _config_loaded_event.is_set():
                _config_loaded_event.set()
        
        # 5. Wait for the configured refresh interval before the next check
        await asyncio.sleep(settings.CONFIG_REFRESH_INTERVAL.total_seconds())

# Helper function to find a supplier config
def get_supplier_config(invoice_text: str):
    """Finds a matching supplier in the globally loaded configuration."""
    for supplier, config in suppliers_config.items():
        if "identifier" in config and re.search(config["identifier"], invoice_text):
            return supplier, config
    return None, None

def validate_invoice_totals(xml_input, tolerance=0.01):
    """
    Returns True if sum(Item Amounts) + VAT equals Declared Total within tolerance; otherwise False.
    """
    # Parse XML
    if xml_input.strip().startswith("<"):
        root = ET.fromstring(xml_input)
    else:
        tree = ET.parse(xml_input)
        root = tree.getroot()

    if args.xml:
        print("Inside XML Validation")

    # Compute item total
    item_total = 0.0
    for item in root.findall(".//LineItems/Item"):
        amt = item.findtext("Amount", "0").replace(",", "")
        discount = item.findtext("Discount", "0").replace(",", "")
        try:
            item_total += (float(amt)- float(discount))
        except ValueError:
            return False

    if abs (item_total - 0) < 0.001 :
        return False
    
    # Read VAT and total
    try:
    #     vat = float(root.findtext(".//Totals/VATAmount", "0").replace(",", ""))
    #     igst = float(root.findtext(".//Totals/IGSTTotal", "0").replace(",", ""))
    #     cgst = float(root.findtext(".//Totals/CGSTTotal", "0").replace(",", ""))
    #     sgst = float(root.findtext(".//Totals/SGSTTotal", "0").replace(",", ""))
    #     declared_total = float(root.findtext(".//Totals/Total", "0").replace(",", ""))
    #     freight = float(root.findtext(".//Totals/FreightAmount", "0").replace(",", ""))
    #     gst = float(root.findtext(".//Totals/GSTAmount", "0").replace(",", ""))
    #     qst = float(root.findtext(".//Totals/QSTAmount", "0").replace(",", ""))
    #     hst = float(root.findtext(".//Totals/HSTAmount", "0").replace(",", ""))
    #     pst = float(root.findtext(".//Totals/PSTAmount", "0").replace(",", ""))
    #     roundoff = float(root.findtext(".//Totals/RoundOff", "0").replace(",", ""))
    #     hdr_discount = float(root.findtext(".//Totals/Discount", "0").replace(",", ""))
    # except ValueError:
    #     return False

    # # Compare with tolerance
    # calculated_total = item_total + vat + igst + cgst + sgst + roundoff + freight + gst + qst + hst + pst - hdr_discount 
        vat = float(root.findtext(".//Totals/VATAmount", "0").replace(",", ""))
        # GST and its variants (India)
        igst = float(root.findtext(".//Totals/IGSTTotal", "0").replace(",", ""))
        cgst = float(root.findtext(".//Totals/CGSTTotal", "0").replace(",", ""))
        sgst = float(root.findtext(".//Totals/SGSTTotal", "0").replace(",", ""))
        gst = float(root.findtext(".//Totals/GSTTotal", "0").replace(",", ""))
        # Canadian taxes
        qst = float(root.findtext(".//Totals/QSTTotal", "0").replace(",", ""))
        hst = float(root.findtext(".//Totals/HSTTotal", "0").replace(",", ""))
        pst = float(root.findtext(".//Totals/PSTTotal", "0").replace(",", ""))
        declared_total = float(root.findtext(".//Totals/Total", "0").replace(",", ""))
        roundoff = float(root.findtext(".//Totals/RoundOff", "0").replace(",", ""))
        hdr_discount = float(root.findtext(".//Totals/Discount", "0").replace(",", ""))
        # Freight/shipping
        freight = float(root.findtext(".//Totals/FreightAmount", "0").replace(",", ""))
    except ValueError:
        return False

    # Calculate total including all tax types and freight
    calculated_total = (item_total + vat + igst + cgst + sgst + gst + 
                    qst + hst + pst + roundoff + freight - hdr_discount)

    if args.xml:
        print("Table Value: " + str(calculated_total))
        print("Total Value: " + str(declared_total))

    return abs(calculated_total - declared_total) <= tolerance

def generate_invoice_xml(line_items, totals):
    root = ET.Element("Invoice")

    items_elem = ET.SubElement(root, "LineItems")
    for item in line_items:
        item_elem = ET.SubElement(items_elem, "Item")
        for key, value in item.items():
            field_elem = ET.SubElement(item_elem, key)
            field_elem.text = str(value)

    totals_elem = ET.SubElement(root, "Totals")
    for key, value in totals.items():
        field_elem = ET.SubElement(totals_elem, key)
        field_elem.text = str(value)

    xml_str = ET.tostring(root, encoding='utf-8')
    pretty_xml = minidom.parseString(xml_str).toprettyxml(indent="  ")
    return pretty_xml
# def normalize_number(num_str, force_positive=False):

#     if not num_str or not isinstance(num_str, str):
#         return "0.0"
    
#     num_str = num_str.replace('\xa0', '').strip()

#     # Handle trailing minus sign like "615.00-"
#     is_negative = num_str.endswith('-') or num_str.startswith('-')

#     # Remove minus for now to safely convert later
#     if is_negative:
#         if num_str.endswith('-'):
#             num_str = num_str[:-1].strip()
#         elif num_str.startswith('-'):
#             num_str = num_str[1:].strip()

#     # Remove spaces for grouping like "4 605,00"
#     num_str = num_str.replace(' ', '')
#     num_str = num_str.replace("'", "")

#     # Case 1: European style with comma as decimal
#     # e.g. 1.234,56 or 1234,56 or 29,8300
#     if re.match(r"^\d{1,3}(\.\d{3})*,\d+$", num_str) or re.match(r"^\d+,\d{2,}$", num_str):
#         num_str = num_str.replace('.', '').replace(',', '.')
#     # Case 2: US style with comma as thousand separator
#     else : #if re.match(r"^\d{1,3}(,\d{3})+\.\d{2,}$", num_str):
#         num_str = num_str.replace(',', '')

#     # Case 3: Already valid format, do nothing

#     try:
#         value = float(num_str)

#         if is_negative:
#             value = -value
#         if force_positive:
#             value = abs(value)
#         return str(value)
#     except ValueError:
#         return "0.0"

# def normalize_number(num_str, force_positive=False):

#     if not num_str or not isinstance(num_str, str):
#         return "0.0"
#     num_str = num_str.replace('\xa0', '').strip()


#     #  # 1. DETECT NEGATIVE INTENT
#     # # Matches: starts/ends with '-', starts with '(', or contains '(-' / '-('
#     # # This also catches '$(34)' because it contains '('
#     # is_negative = '-' in num_str or '(' in num_str or ')' in num_str

#     # # 2. CLEANING THE STRING
#     # # Remove currency symbols, parentheses, minus signs, and spaces
#     # # This handles "- 7300" (the space) and "$ (34)" (the symbol/space/parens)
#     # num_str = re.sub(r'[^\d,.]', '', num_str)
#      # DETECT NEGATIVE INTENT - handle all your formats
#     is_negative = False
    
#     # Check for various negative patterns
#     if num_str.startswith('-') or num_str.endswith('-'):
#         is_negative = True
#     elif re.search(r'^\(\s*\d', num_str) or re.search(r'\d\s*\)$', num_str):
#         is_negative = True
#     elif re.search(r'^-\s*\d', num_str):  # - 7300
#         is_negative = True
#     elif re.search(r'^\(\s*\$?\s*\d', num_str):  # ($32) or $(34)
#         is_negative = True
#     elif re.search(r'\$\s*\(\s*\d', num_str):  # $(34)
#         is_negative = True
    
#     # Remove currency symbols and parentheses, BUT KEEP MINUS SIGNS
#     # First, handle the negative sign carefully
#     if is_negative:
#         # Remove all minus signs temporarily
#         num_str = num_str.replace('-', '')
    
#     # Remove all non-digit, non-comma, non-period characters
#     # But preserve the structure for later conversion
#     num_str = re.sub(r'[^\d,.\s]', '', num_str)


#     # Remove spaces for grouping like "4 605,00"
#     num_str = num_str.replace(' ', '')
#     num_str = num_str.replace("'", "")
#     # Handle parentheses for negative numbers
#     num_str = num_str.strip('()')
#     # Case 1: European style with comma as decimal
#     # e.g. 1.234,56 or 1234,56 or 29,8300
#     if re.match(r"^\d{1,3}(\.\d{3})*,\d+$", num_str) or re.match(r"^\d+,\d{2,}$", num_str):
#         num_str = num_str.replace('.', '').replace(',', '.')
#     # Case 2: US style with comma as thousand separator
#     else : #if re.match(r"^\d{1,3}(,\d{3})+\.\d{2,}$", num_str):
#         num_str = num_str.replace(',', '')

#     # Case 3: Already valid format, do nothing
#     try:
#         value = float(num_str)

#         if is_negative:
#             value = -value
#         if force_positive:
#             value = abs(value)
#         return str(value)
#     except ValueError:
#         return "0.0""


# def normalize_xml_numbers(xml_input, tags_to_normalize=None):
#     """
#     Parses and normalizes numeric values in an XML string or file.
#     """
#     if tags_to_normalize is None:
#          tags_to_normalize = {"Number", "Qty", "UnitPrice", "Amount", "LineTotal", "Total", "VAT", 
#                             "VATAmount", "RoundOff", "IGSTAmount", "IGSTTotal", "CGSTAmount", "CGSTTotal", 
#                             "SGSTAmount", "SGSTTotal", "FreightAmount", "Freight", "Shipping", "Handling", "SubTotal", "Subtotal", "Discount", "DiscountPer"}
#     # if tags_to_normalize is None:
#     #     tags_to_normalize = {
#     #         "Number", "Qty", "UnitPrice", "Amount", "LineTotal", 
#     #         "Total", "VAT", "VATAmount", "RoundOff", 
#     #         "IGSTAmount", "IGSTTotal", "CGSTAmount", "CGSTTotal", 
#     #         "SGSTAmount", "SGSTTotal", "GSTAmount", "GSTTotal",
#     #         "QSTAmount", "QSTTotal", "HSTAmount", "HSTTotal",
#     #         "PSTAmount", "PSTTotal", "FreightAmount", "Freight",
#     #         "Shipping", "Handling", "SubTotal", "Subtotal"
#     #     }
#     # Parse XML input (string or file path)
#     if xml_input.strip().startswith("<"):
#         tree = ET.ElementTree(ET.fromstring(xml_input))
#     else:
#         tree = ET.parse(xml_input)

#     root = tree.getroot()
#     # Traverse and normalize numeric text values
#     for elem in root.iter():
#         if elem.tag in tags_to_normalize and elem.text and re.search(r"[\d]+[ ,.]?[\d]*", elem.text):
#             normalized = normalize_number(elem.text)
#             elem.text = normalized

#     # Return normalized XML as string
#     return ET.tostring(root, encoding='unicode')

# def get_supplier_config(invoice_text, suppliers_config):
#     try:
#         for supplier, config in suppliers_config.items():
#             # Check if supplier's identifier matches the invoice text
#             # print(invoice_text)
#             if re.search(config["identifier"], invoice_text):
#                 return supplier, config
#         return None, None
#     except Exception as e:
#         logger.info(f"Error processing supplier '{supplier}': {e}. Skipping.")
#         return None, None  # Return None if no supplier matches

# def apply_normalization_to_output(parsed_output, normalize_config):
#     def normalize_dict(data):
#         result = {}
#         #universal_num_pattern = r"-?\d+[ ,.]?\d*(?:[.,]\d{1,2})?$"
#         indian_num_pattern = r"^-?\d{1,3}(?:,\d{2})+(?:\.\d{1,2})?$"
#         universal_num_pattern = r"-?(?:\d{1,3}(?:[ ,.]?\d{2})*(?:[.,]\d{1,2})?|\d{1,3}(?:[ .]?\d{3})*(?:[.,]\d{1,2})?|\d+[.,]?\d{0,2})$"
#         universal_num_pattern = r"^-?(?:\d{1,3}(?:,\d{2})+(?:\.\d{1,2})?|\d{1,3}(?:[ ,.]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)$"

#         universal_num_pattern = r"""
#         ^-?                      # Optional negative sign
#         (?:
#             # Indian number format (5,01,818.64)
#             \d{1,3}              # First 1-3 digits
#             (?:,\d{2})+          # One or more comma-separated 2-digit groups
#             (?:\.\d{1,2})?       # Optional decimal portion
            
#             |                    # OR
            
#             # International formats (1,234.56 or 1.234,56 or 1 234,56)
#             \d{1,3}              # First 1-3 digits
#             (?:[ ,.]\d{3})*      # Optional thousand separators
#             (?:[.,]\d{1,2})?     # Optional decimal portion
            
#             |                    # OR
            
#             # Simple numbers (123456 or 123456.78)
#             \d+                  # Any number of digits
#             (?:[.,]\d{1,2})?     # Optional decimal portion
#         )$
#         """

#         AMOUNT_STRICT = (
#             r"^-?(?:"
#             r"\d{1,3}(?:,\d{2})*,\d{3}"                              # Indian: 12,34,567
#             r"|"
#             r"\d{1,3}(?P<sep>[ \xA0\.,])\d{3}(?:(?P=sep)\d{3})*"     # Western: 1 234 567 / 1,234,567 / 1.234.567
#             r"|"
#             r"\d+"
#             r")(?:[.,]\d{1,2})?$"
#         )

        
#         SKIP_NORMALIZATION_KEYS = {"ItemCode", "Division", "Currency", "ChargeDetails", "DiscountPer", "SACCode", "Description"}

#         if data is not None :
#             for key, val in data.items()  :
#                 rule = normalize_config.get(key, {})
#                 force_positive = rule.get("force_positive", False)
#                 default = rule.get("default")
#                 copy_from = rule.get("copy_from")
#                 net_from = rule.get("net_from")

#                 if args.table:
#                     print ("Input Value: " + key)
#                     print (" value: " + str(val))

#                 if val is None:
#                     if default is not None:
#                         result[key] = default
#                 elif copy_from and copy_from in data:
#                     result[key] = normalize_number(data[copy_from], force_positive)
#                 elif net_from and net_from in data:
#                     result[key] = float(normalize_number(val, force_positive)) * float(100) / (float(100) + float(normalize_number(data[net_from])))
#                 elif key not in SKIP_NORMALIZATION_KEYS and re.match(AMOUNT_STRICT, val.strip()):
#                     result[key] = normalize_number(val, force_positive)
#                 else:
#                     result[key] = val.strip() if isinstance(val, str) else val
#         return result

#     if "totals" in parsed_output:
#         parsed_output["totals"] = normalize_dict(parsed_output["totals"])
#         if args.table:
#             print("Total")
#             print(parsed_output["totals"])

#     if "line_items" in parsed_output:
#         parsed_output["line_items"] = [normalize_dict(item) for item in parsed_output["line_items"]]
#         if args.table:
#             print("Line Items")
#             print(parsed_output["line_items"])

#     return parsed_output

def normalize_number(num_str, force_positive=False):
    if not num_str or not isinstance(num_str, str):
        return "0.0"
    
    # Remove non-breaking spaces and trim
    num_str = num_str.replace('\xa0', '').strip()
    
    # Handle empty string after cleaning
    if not num_str:
        return "0.0"
    
    # Handle numbers in parentheses (like (239) or $(34) or (123.45))
    if '(' in num_str and ')' in num_str:
        # Remove parentheses and mark as negative
        num_str = num_str.replace('(', '').replace(')', '')
        is_negative = True
    else:
        # Handle trailing minus like "615.00-" or leading minus like "-123"
        is_negative = num_str.endswith('-') or num_str.startswith('-')
    
    # Remove minus signs for safe conversion
    if is_negative:
        if num_str.endswith('-'):
            num_str = num_str[:-1].strip()
        elif num_str.startswith('-'):
            num_str = num_str[1:].strip()
    
    # Remove currency symbols ($, €, £, etc.)
    num_str = re.sub(r'[$€£¥₹]', '', num_str)
    
    # Remove spaces between sign and number like "- 7300"
    num_str = num_str.strip()
    
    # Remove spaces for grouping like "4 605,00"
    num_str = num_str.replace(' ', '')
    num_str = num_str.replace("'", "")
    
    # Handle European style: 1.234,56 or 1234,56 or 29,8300
    if re.match(r"^\d{1,3}(\.\d{3})*,\d+$", num_str) or re.match(r"^\d+,\d{2,}$", num_str):
        num_str = num_str.replace('.', '').replace(',', '.')
    # Handle US/Indian style with commas as thousand separators
    else:
        # Remove commas only if they're thousand separators (not decimal)
        # Check if comma is followed by 3 digits and then optionally . or end
        if re.search(r',\d{3}(\.|$)', num_str):
            num_str = num_str.replace(',', '')
        # Handle Indian format with commas after 2 digits
        elif re.search(r',\d{2}(,|$)', num_str):
            num_str = num_str.replace(',', '')
    
    # Remove any remaining non-numeric characters except dot and minus
    # But keep the dot for decimal
    num_str = re.sub(r'[^\d.-]', '', num_str)
    
    # Handle case where we have multiple dots (keep only last one as decimal)
    if num_str.count('.') > 1:
        parts = num_str.split('.')
        num_str = parts[0] + '.' + ''.join(parts[1:])
    
    try:
        value = float(num_str)
        
        if is_negative:
            value = -value
        if force_positive:
            value = abs(value)
        # Return as string without .0 if it's an integer
        if value.is_integer():
            return str(int(value))
        return str(value)
    except ValueError:
        # Try to extract numbers using regex as fallback
        numbers = re.findall(r"[-+]?\d*\.?\d+", num_str)
        if numbers:
            try:
                value = float(numbers[0])
                if is_negative:
                    value = -value
                if force_positive:
                    value = abs(value)
                if value.is_integer():
                    return str(int(value))
                return str(value)
            except ValueError:
                pass
        return "0.0"

def normalize_xml_numbers(xml_input, tags_to_normalize=None):
    """
    Parses and normalizes numeric values in an XML string or file.
    """
    if tags_to_normalize is None:
        tags_to_normalize = {"Number", "Qty", "UnitPrice", "Amount", "LineTotal", "Total", "VAT", "VATAmount", "RoundOff", 
                            "IGSTAmount", "IGSTTotal", "CGSTAmount", "CGSTTotal", "SGSTAmount", "SGSTTotal", "FreightAmount", "Freight", "Shipping", "Handling", "SubTotal", "Subtotal", "Discount", "DiscountPer"}

    # Parse XML input (string or file path)
    if xml_input.strip().startswith("<"):
        tree = ET.ElementTree(ET.fromstring(xml_input))
    else:
        tree = ET.parse(xml_input)

    root = tree.getroot()
    # Traverse and normalize numeric text values
    for elem in root.iter():
        if elem.tag in tags_to_normalize and elem.text and re.search(r"[\d]+[ ,.]?[\d]*", elem.text):
            normalized = normalize_number(elem.text)
            elem.text = normalized

    # Return normalized XML as string
    return ET.tostring(root, encoding='unicode')

def get_supplier_config(invoice_text, suppliers_config):
    for supplier, config in suppliers_config.items():
        # Check if supplier's identifier matches the invoice text
        if re.search(config["identifier"], invoice_text):
            return supplier, config
    if args.invoice :
        print("Unmatched Invoice Content: " + invoice_text)
    return None, None  # Return None if no supplier matches

def apply_normalization_to_output(parsed_output, normalize_config, args=None):
    def normalize_dict(data):
        result = {}
        
        # Improved pattern to match various number formats
        # This pattern matches:
        # - Numbers with parentheses: (239), (123.45)
        # - Numbers with currency symbols: $23, €45, £67
        # - Numbers with spaces: - 7300
        # - Numbers with trailing minus: 45-
        # - Numbers with leading minus: -23
        # - Combinations: ($32), (-)84, $(34)
        AMOUNT_PATTERN = r"""
            ^\s*                      # Start with optional whitespace
            [\(\[\-\{]?              # Optional opening parenthesis, bracket, minus, or brace
            \s*                      # Optional whitespace
            [\$€£¥₹]?                # Optional currency symbol
            \s*                      # Optional whitespace
            [\(\[\-\{]?              # Another optional opening parenthesis, bracket, minus, or brace
            \s*                      # Optional whitespace
            \d+                      # At least one digit
            [\d,.\s]*               # More digits, commas, dots, spaces
            [\)\]\-\}]?             # Optional closing parenthesis, bracket, minus, or brace
            \s*                      # Optional trailing whitespace
            $                        # End of string
        """
        
        SKIP_NORMALIZATION_KEYS = {"SlNo", "ItemCode", "Division", "Currency", 
                                "ChargeDetails", "DiscountPer", "SACCode", "Description",
                                "HSNCode", "GSTIN", "PAN", "CIN"}
        
        if data is not None:
            for key, val in data.items():
                rule = normalize_config.get(key, {})
                force_positive = rule.get("force_positive", False)
                default = rule.get("default")
                copy_from = rule.get("copy_from")
                net_from = rule.get("net_from")
                
                if args and hasattr(args, 'table') and args.table:
                    print(f"Input Key: {key}")
                    print(f"Input Value: {val}")
                
                if val is None:
                    if default is not None:
                        result[key] = default
                    else:
                        result[key] = "0.0"
                    continue
                
                # Handle copy_from logic
                if copy_from and copy_from in data:
                    result[key] = normalize_number(data[copy_from], force_positive)
                
                # Handle net_from logic (for tax calculation)
                elif net_from and net_from in data:
                    try:
                        val_normalized = float(normalize_number(val, force_positive))
                        net_normalized = float(normalize_number(data[net_from], False))
                        if net_normalized != 0:
                            result[key] = str(val_normalized * 100 / (100 + net_normalized))
                        else:
                            result[key] = str(val_normalized)
                    except (ValueError, ZeroDivisionError):
                        result[key] = "0.0"
                
                # Normalize numeric values
                elif key not in SKIP_NORMALIZATION_KEYS:
                    if isinstance(val, str) and val.strip():
                        # Check if the value looks like a number
                        if re.search(r'\d', val):
                            normalized = normalize_number(val, force_positive)
                            result[key] = normalized
                        else:
                            result[key] = val.strip()
                    elif isinstance(val, (int, float)):
                        result[key] = str(val)
                    else:
                        result[key] = "0.0"
                
                # Keep non-numeric values as is
                else:
                    result[key] = val.strip() if isinstance(val, str) else val
        
        return result
    
    if "totals" in parsed_output:
        parsed_output["totals"] = normalize_dict(parsed_output["totals"])
        if args and hasattr(args, 'table') and args.table:
            print("Total")
            print(parsed_output["totals"])
    
    if "line_items" in parsed_output:
        parsed_output["line_items"] = [normalize_dict(item) for item in parsed_output["line_items"]]
        if args and hasattr(args, 'table') and args.table:
            print("Line Items")
            print(parsed_output["line_items"])
    
    return parsed_output
def extract_page_count(invoice_text):
    """
    Extracts total number of pages from invoice text using 'Page X of Y' pattern.
    Returns the integer page count or 0 if not found.
    """
    pattern = r"(?i)\b(?:page|pg|side)\s*[\.:]?\s*(?P<current>\d+)\s*(?:of|/|af)\s*(?P<page_count>\d+)\b"
    match = re.search(pattern, invoice_text, re.IGNORECASE)
    if match :
        try:
            return int(match.group("page_count"))
        except ValueError:
            pass
    return 0

def find_supplier_config(invoice_text):
    supplier_config = {}
    supplier_name, supplier_config = get_supplier_config(invoice_text, suppliers_config)
    if not supplier_config:
        raise ValueError("Agent failed to match supplier configuration.")
    logger.info(f"Using config for: {supplier_config['identifier']}")
    return supplier_config
    
def extract_invoice_lines(pdf_path, invoice_text, supplier_config):
    # Use the custom_config if provided, otherwise use the global one
    lines = invoice_text.splitlines()
    # print(lines)
    selected_format = None  # ✅ Initialize this variable
    # If supplier config contains multiple formats
    if "formats" in supplier_config:
        for fmt in supplier_config["formats"]:
            header_re = re.compile(fmt["header_pattern"])            
            if any(header_re.search(line) for line in lines):
                selected_format = fmt
                break
        if not selected_format:
            raise ValueError("No matching header format found in invoice")

    else:
        # Treat entire config as one format
        selected_format = supplier_config

    if args.invoice:
        print( "Invoice Content: "+ invoice_text)
    logger.info(supplier_config)
    # Compile regex patterns
    # identifier = re.compile(supplier_config["identifier"])
    pattern_full_row = re.compile(selected_format["pattern_full_row"])
    pattern_full_row1 = re.compile(selected_format["pattern_full_row1"])if selected_format.get("pattern_full_row1") else None
    
    pattern_partial_row = re.compile(selected_format.get("pattern_extra_line", "")) if selected_format.get("pattern_extra_line") else None
    header_pattern = re.compile(selected_format.get("header_pattern", "")) if selected_format.get("header_pattern") else None
    footer_pattern = re.compile(selected_format.get("footer_pattern", "")) if selected_format.get("footer_pattern") else None
    vat_pattern = re.compile(selected_format.get("vat_pattern", "")) if selected_format.get("vat_pattern") else None
    total_pattern = re.compile(selected_format.get("total_pattern", "")) if selected_format.get("total_pattern") else None
    total_pattern_multi_line = re.compile(selected_format.get("total_pattern_multi_line", "")) if selected_format.get("total_pattern_multi_line") else None
    freight_pattern = re.compile(selected_format.get("freight_pattern", "")) if selected_format.get("freight_pattern") else None
    cleanuplines = re.compile(selected_format.get("cleanuplines", "")) if selected_format.get("cleanuplines") else False
    
    vat_pattern_independent = re.compile(selected_format.get("vat_pattern_independent", "")) if selected_format.get("vat_pattern_independent") else False
    header_repeat_str = selected_format.get("header_repeat", "") if selected_format.get("header_repeat") else "False"

    header_repeat = False
    if header_repeat_str == "True":
        header_repeat = True

    specific_method_str = selected_format.get("Specific_method", "") if selected_format.get("Specific_method") else "False"

    specific_method = False
    if specific_method_str == "True":
        specific_method = True
    
    skip_pattern = re.compile(selected_format.get("skip_pattern", "")) if selected_format.get("skip_pattern") else False
    skip_line_before_total = re.compile(selected_format.get("skip_line_before_total", "")) if selected_format.get("skip_line_before_total") else None

    normalize_config = selected_format.get("normalize_fields", {})

    no_of_pages = selected_format.get("no_of_pages")
    page_count = 0
    if not no_of_pages or (isinstance(no_of_pages, str) and no_of_pages.isdigit()):
        page_count = int(no_of_pages) if no_of_pages else 0
        page_count_file = extract_page_count(invoice_text)

        if page_count_file > page_count:
            page_count = page_count_file
    else:
        page_count = re.compile(no_of_pages) if no_of_pages else 0    

    if page_count > 0:
        invoice_text = extract_text_from_pdf(pdf_path, page_count)
        lines = invoice_text.splitlines()

    if args.invoice:
        print( "Invoice Content: "+ invoice_text)

    # Setup flags
    header_found = header_pattern is None
    footer_found = False
    collecting_lines = False
    collecting_totals = False

    # Containers
    combined_lines = []
    totals = {}

    invoice_line_len = len(lines)
    for i in range(invoice_line_len):
        line = lines[i].strip()
        if i != invoice_line_len - 1:
            line2 = lines[i + 1].strip ()

        #skip line
        if skip_pattern and skip_pattern.search(line):
            continue

        if skip_line_before_total :
            if footer_pattern.search(line2) :
                if skip_line_before_total.search(line):
                    line = re.sub(r'\s+\d+$', '', line)

        # Detect table start
        if not (header_found) and header_pattern and header_pattern.search(line):
            if args.table:
                print("Header line :" + line)
            totals.update(header_pattern.search(line).groupdict())
            header_found = True
            collecting_lines = True
            footer_found = False
            collecting_totals = False
            continue

        # Detect table end
        if header_found and footer_pattern :
            footer_match = footer_pattern.search(line)

            if args.table:
                print("Inside Footer :" + line)
            if footer_match :
                if not header_repeat :
                    collecting_lines = False
                    footer_found = True
                    collecting_totals = True

                if args.table:
                    print("Footer Details footer_match:" + line)

                footer_data = footer_match.groupdict()
                if footer_data:
                    totals.update(footer_data)
                continue

            vat_match = vat_pattern.search(line) if vat_pattern else None
            if vat_match:
                vat_data = vat_match.groupdict()
                
                if not header_repeat :
                    collecting_lines = False
                    footer_found = True
                    collecting_totals = True

                if args.table:
                    print("Footer Details vat_match:" + line)
                    # print(vat_data)
                # Normalize VATAmount if it is "NIL"
                if "VATAmount" in vat_data and vat_data["VATAmount"].strip().upper() == "NIL":
                    vat_data["VATAmount"] = "0.00"
                                    
                totals.update(vat_data)
                continue
        
            freight_match = freight_pattern.search(line) if freight_pattern else None
            if freight_match:
                freight_data = freight_match.groupdict()
                
                if not header_repeat :
                    collecting_lines = False
                    footer_found = True
                    collecting_totals = True

                if args.table:
                    print("Footer Details freight_match:" + line)

                # Normalize VATAmount if it is "NIL"
                if "FreightAmt" in freight_data and freight_data["FreightAmt"].strip().upper() == "NIL":
                    freight_data["FreightAmt"] = "0.00"
                totals.update(freight_data)
                continue

            total_match = total_pattern.search(line) if total_pattern else None
            if total_match:
                if not header_repeat :
                    collecting_lines = False
                    footer_found = True
                    collecting_totals = True

                if args.table:
                    print("Footer Details total_match1:" + line)
                totals.update(total_match.groupdict())
                continue            

            total_match_ml = total_pattern_multi_line.search(line+ " " + line2) if total_pattern_multi_line else None
            if total_match_ml :
                if not header_repeat :
                    collecting_lines = False
                    footer_found = True
                    collecting_totals = True

                if args.table:
                    print("Footer Details total_match2:" + line + line2)
                totals.update(total_match_ml.groupdict())
                continue            
            
        # Collect line items
        if collecting_lines:
            # line = re.sub(r'-\s+(\d+\.\d+)', r'-\1', line)
            # Enhanced handling for negative values with spaces
            line = re.sub(r'-\s+(\d+\.\d+)', r'-\1', line)  # - 7300 -> -7300
            line = re.sub(r'\(\s*\$?\s*(\d+\.\d+)\)', r'-\1', line)  # ($34) -> -34
            line = re.sub(r'\$\s*\(\s*(\d+\.\d+)\)', r'-\1', line)  # $(34) -> -34
            line = re.sub(r'(\d+\.\d+)-', r'-\1', line)  # 45- -> -45
            # clean junk data in the lines
            if cleanuplines :
                line = re.sub(r'(\|\s*"?$)+', '', line).rstrip()

            if re.search(r"\d{1,3}(?:[ ,]\d{3})*(?:\.\d{1,2})?|\d+\.\d{1,2}", line) :            
                if args.table:
                    print("collecting_lines:", line)

                full_match = pattern_full_row.match(line)
                full_match1 = pattern_full_row1.match(line)if pattern_full_row1 else None
                partial_match = pattern_partial_row.search(line2) if pattern_partial_row else None

                if full_match:
                    if partial_match:
                        combined_lines.append(full_match.groupdict() | partial_match.groupdict())
                    else:
                        combined_lines.append(full_match.groupdict())
                        
                    if args.table:
                        print("collecting_lines full_match:", line)
                elif full_match1:
                    if partial_match:
                        combined_lines.append(full_match1.groupdict() | partial_match.groupdict())
                    else:
                        combined_lines.append(full_match1.groupdict())
                        
                    if args.table:
                        print("collecting_lines full_match1:", line)
                else:
                    if args.table:
                        print("Unmatched line (line):", line)

        # Collect totals
        elif (collecting_totals or vat_pattern_independent ) :
            vat_match = vat_pattern.search(line) if vat_pattern else None
            if vat_match:
                vat_data = vat_match.groupdict()
                
                # Normalize VATAmount if it is "NIL"
                if "VATAmount" in vat_data and vat_data["VATAmount"].strip().upper() == "NIL":
                    vat_data["VATAmount"] = "0.00"
                totals.update(vat_data)
    
            freight_match = freight_pattern.search(line) if freight_pattern else None
            if freight_match:
                freight_data = freight_match.groupdict()
                
                # Normalize VATAmount if it is "NIL"
                if "FreightAmt" in freight_data and freight_data["FreightAmt"].strip().upper() == "NIL":
                    freight_data["FreightAmt"] = "0.00"
                totals.update(freight_data)

            if total_pattern.search(line) if total_pattern else None:
                totals.update(total_match.groupdict())
                break

            total_match_ml = total_pattern_multi_line.search(line+ " " + line2) if total_pattern_multi_line else None
            if total_match_ml :
                if args.table:
                    print("Footer Details total_match3:" + line + line2)
                totals.update(total_match_ml.groupdict())
                break

    parsed_result = {
        "line_items": combined_lines,
        "totals": totals,
        "invoice_text": invoice_text,
        "no_of_pages": no_of_pages
    }

    if 'VATRate' in parsed_result['totals']:
        vat_rate = parsed_result['totals']['VATRate']
        for line in parsed_result['line_items']:
            line['VATRate'] = vat_rate

    if args.table:
        print(parsed_result)
        
    # 🔁 Apply normalization
    parsed_result = apply_normalization_to_output(parsed_result, normalize_config)

    # if specific_method :
        #   parsed_result = if_contains_run(parsed_result, identifier,"JOFFROY", specific_method1)
    logger.debug(parsed_result)
    return parsed_result

# def if_contains_run(s: str, needle: str, func):
    # if needle.casefold() in normalize(s):
        # func(s)
        
def extract_text_from_pdf(pdf_path, no_of_pages = 0):
    """Extracts text from each page of a PDF file."""
    text = ""
    page_count = 0

    try:
        page_count = int(no_of_pages)
    except (ValueError, TypeError):
        page_count = 0
    try:
        with pdfplumber.open(pdf_path) as pdf:
            pages_to_extract = pdf.pages if page_count == 0 else pdf.pages[:page_count]
            for i, page in enumerate(pages_to_extract):
                try:
                    page_text = page.extract_text()
                    if page_text:
                        text += page_text + "\n"
                except Exception as page_err:
                    print(f"⚠️ Error extracting text from page {i+1} in {pdf_path}: {page_err}")
    except Exception as e:
        print(f"❌ Failed to open or read PDF {pdf_path}: {e}")
        return ""

    return decode_cid_format(text)

def decode_cid_format(text):
    """
    Decodes (cid:XX) encoded characters into their corresponding ASCII or Unicode characters.

    Args:
        text (str): The input string containing (cid:XX) encoded characters.

    Returns:
        str: The decoded string.
    """
    def decode_match(match):
        try:
            # Extract the numeric value inside (cid:XX)
            cid_value = int(match.group(1))
            # Convert the numeric value to a character using chr()
            return chr(cid_value)
        except ValueError:
            # If decoding fails, replace with a placeholder or empty string
            return '?'

    # Find all occurrences of (cid:XX) and replace them with decoded characters
    return re.sub(r'\(cid:(\d+)\)', decode_match, text)

def move_pdf_to_output(pdf_path, isFailed = False):
    # Extract base folder and file name (without extension)
    base_folder = os.path.dirname(pdf_path)

    # Define subfolder to be created under the file-named folder
    subfolder_name = "Sucess"
    if isFailed :
        subfolder_name = "Failed"
    
    subfolder_path = os.path.join(base_folder, subfolder_name)

    # Ensure output directory exists
    os.makedirs(subfolder_path, exist_ok=True)

    # Extract filename from the full path
    filename = os.path.basename(pdf_path)

    # Construct new full path
    output_path = os.path.join(subfolder_path, filename)

    # Move the file
    shutil.move(pdf_path, output_path)


def create_searchable_pdf(input_pdf_path, output_pdf_path, page2extract = 2):
    
    temp_dir = os.path.dirname(input_pdf_path)
    temp_pdf_path = os.path.join(temp_dir, "temp_partial.pdf")
    temp_pdf_path1 = os.path.join(temp_dir, "temp_partial1.pdf")

    reader = PdfReader(input_pdf_path)
    total_pages = len(reader.pages)
    # temp_pdf_path = "temp_partial.pdf" # issue identified

    try: 
        # Use only the first N pages (up to 2)
        if total_pages > page2extract:
            pages_to_process = min(page2extract, total_pages)
            writer = PdfWriter()
            for i in range(pages_to_process):
                writer.add_page(reader.pages[i])

            with open(temp_pdf_path, "wb") as temp_pdf:
                writer.write(temp_pdf)

            ocrmypdf.ocr(
                temp_pdf_path,
                output_pdf_path,
                language='eng',
                deskew=True,
                force_ocr=True,
                optimize=1,
                rotate_pages=True,
                use_threads=True,
                clean=False,
                clean_final=False,   # keep intermediate files for debugging
                image_dpi=300,
                progress_bar=False          
            )
        else:
            # Process full PDF
            ocrmypdf.ocr(
                input_pdf_path,
                output_pdf_path,
                language='eng',
                deskew=True,
                force_ocr=True,
                optimize=1,
                rotate_pages=True,
                use_threads=True,
                clean=False,
                clean_final=False,
                image_dpi=300,
                progress_bar=False
            )
    except Exception:
        print ( "Exception in PDF generetion\n")
        # temp_pdf_path1 = "temp_partial1.pdf"
        reader = PdfReader(input_pdf_path)
        writer1 = PdfWriter()
        writer1.add_page(reader.pages[0])
        with open(temp_pdf_path1, "wb") as temp_pdf:
            writer1.write(temp_pdf)

        ocrmypdf.ocr(
                temp_pdf_path1,
                output_pdf_path,
                language='eng',
                deskew=True,
                force_ocr=True,
                optimize=1,
                rotate_pages=True,
                use_threads=True,
                clean=False,
                clean_final=False,
                image_dpi=300
        )

    print(f"✅ Searchable PDF saved as: {output_pdf_path}")
    
def extract_invoice_data_openai(invoice_text):
    """Sends extracted invoice text to OpenAI API to get XML format."""

    system_prompt = {
        "role": "system",
        "content": (
            "Extract the structured invoice data and return it in the following XML format:\n\n"
            "<?xml version=\"1.0\" ?>\n"
            "<Invoice>\n"
            "  <LineItems>\n"
            "    <Item>\n"
            "      <Description></Description>\n"
            "      <HSNCode></HSNCode>\n"
            "      <Qty></Qty>\n"
            "      <Unit></Unit>\n"
            "      <UnitPrice></UnitPrice>\n"
            "      <Amount></Amount>\n"
            "    </Item>\n"
            "  </LineItems>\n"
            "  <Totals>\n"
            "    <Currency></Currency>\n"
            "    <Tax></Tax>\n"
            "    <Total></Total>\n"
            "  </Totals>\n"
            "</Invoice>\n\n"
            "Ensure:\n"
            "- All XML fields are filled based on available data.\n"
            "- Special characters like &, <, > are escaped.\n"
            "- All line items are captured."
        )
    }

    user_prompt = {
        "role": "user",
        "content": f"Extract all invoice fields and line items from this invoice text:\n\n{invoice_text}"
    }

    response = openai.chat.completions.create(
        model="gpt-4o",
        messages=[system_prompt, user_prompt],
        temperature=0.2
    )

    return response.choices[0].message.content

from pathlib import Path


def is_pdf_searchable(pdf_path, sample_pages=1, min_chars=40, min_words=5):
    """
    Returns True if the PDF has selectable text on any of the first `sample_pages` pages.
    This avoids language heuristics and looks directly for text objects.
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise FileNotFoundError(pdf_path)

    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            for page in pdf.pages[:sample_pages]:
                # 1) Fast path: page has character objects (vector text)
                chars = getattr(page, "chars", None) or []
                if sum(1 for c in chars if c.get("text", "").strip()) >= min_chars:
                    return True

                # 2) Word objects (built from chars with spacing)
                words = page.extract_words() or []
                if len(words) >= min_words:
                    return True

                # 3) Fallback: raw extracted string (handles some tricky fonts)
                text = page.extract_text() or ""
                if sum(ch.isalpha() for ch in text) >= min_chars:
                    return True

        # No page had enough text-like content → likely image-only → needs OCR
        return False

    except Exception as e:
        # If we can't read it (encrypted/corrupt), treat as not searchable so it gets OCR
        print(f"⚠️ Could not read {pdf_path.name}: {e}")
        return False

def extract_invoice_data_llama(invoice_text):
    url = "http://localhost:11434/api/generate"
    prompt = f"""
        You are an invoice data extractor. Extract the following fields from the text:
        - Supplier Name
        - Invoice Number
        - Invoice Date in DD/MM/YY format
        - Currency in three characters
        - Line Items (with description, quantity, unit price, and total)
        - Tax in amount format
        - Grand Total in amount format

        Invoice Text:
        {invoice_text}

        Provide the output in XML format.
            """

    response = requests.post(url, json={
        "model": "llama3.2",
        "prompt": prompt,
        "stream": False
    })

    data = response.json()
    return data.get("response")

# Specify the folder path where the PDF files are located

SKIP_DIRS = {"move", "success", "sucess", "failed", "temp"}  # case-insensitive match
searchable_output_folder = "OCR/searchable"
lineitems_output_folder = "OCR/lineitems"

def iter_pdfs(base_path):
    for root, dirs, files in os.walk(base_path):
        # prune dirs we don't want to enter (case-insensitive)
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS]
        for name in files:
            if name.lower().endswith(".pdf"):
                yield os.path.join(root, name)

# Get all PDF files in the current directory
def natural_sort_key(s):
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', s)]

from decimal import ROUND_HALF_UP, Decimal

# ---------- helpers ----------
AMT_PART = r'(?:-)?(?:\d{1,3}(?:[.,]\d{3})*|\d+)[.,]\d{2,5}'

SUBTOTAL_RE = re.compile(
    rf'^\s*Sub[\s-]*total\b.*?(?P<SubTotal>{AMT_PART})\s*\*?\s*$',
    re.IGNORECASE | re.UNICODE
)

TAX_RE = re.compile(
    rf'^\s*(?:IVA)\b'                            # label
    rf'(?:[^0-9%]+(?P<VATRate>\d{{1,2}}(?:[.,]\d{{1,2}})?)\s*%)?'  # optional rate
    rf'.*?(?P<VATAmount>{AMT_PART})\s*\*?\s*$',             # amount
    re.IGNORECASE | re.UNICODE
)

# Accept "Total ... amount" or "amount ... Total"
TOTAL_RE_A = re.compile(
    rf'^\s*(?:Invoice\s+Total|Total)\b.*?(?P<Total>{AMT_PART})\s*\*?\s*$',
    re.IGNORECASE | re.UNICODE
)
TOTAL_RE_B = re.compile(  # rare layouts: amount before the word Total
    rf'^\s*(?P<Total>{AMT_PART}).*?\bTotal\b.*$',
    re.IGNORECASE | re.UNICODE
)

# Your item-line pattern (edit if you already have one for the supplier)
ITEM_RE = re.compile(
    r'^(?:(?P<ItemNo>\d{1,2})\s+)?(?:(?P<OrderQty>\d{1,4})\s+)?(?P<Qty>\d{1,4})\s+'
    r'(?P<Description>.+?)\s+'
    r'(?P<UnitPrice>\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2}))\s+'
    r'(?P<Amount>\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2}))\s*$'
)

Q2 = Decimal("0.01")
EPS = Decimal("0.02")   # tolerance for rounding drift

def parse_amount(s: str) -> Decimal:
    """Parse amounts with either comma or dot decimals (e.g., 1,440.00 or 1.440,00)."""
    s = s.strip().replace("\u00A0", " ").replace(" ", "")
    # pull out sign
    sign = -1 if s.startswith("-") else 1
    s = s.lstrip("+-")
    # detect separators
    if "," in s and "." in s:
        # decimal is the right-most separator
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    else:
        # single separator: assume it's decimal if it appears only once and is not a thousands group
        # (this is conservative; typical invoices are unambiguous)
        pass
    return (Decimal(s).quantize(Q2, rounding=ROUND_HALF_UP) * sign)

def find_first(lines, pattern):
    for idx, ln in enumerate(lines):
        m = pattern.search(ln)
        if m:
            return idx, m
    return None, None

def find_total(lines):
    idx, m = find_first(lines, TOTAL_RE_A)
    if m: return idx, m
    return find_first(lines, TOTAL_RE_B)

def extract_footer(lines):
    s_idx, s_m = find_first(lines, SUBTOTAL_RE)
    t_idx, t_m = find_first(lines, TAX_RE)
    g_idx, g_m = find_total(lines)
    return (s_idx, s_m), (t_idx, t_m), (g_idx, g_m)

def sum_item_amounts(lines):
    total = Decimal("0.00")
    matched_rows = 0
    for ln in lines:
        m = ITEM_RE.match(ln.strip())
        if not m:
            continue
        amt = parse_amount(m.group("Amount"))
        total += amt
        matched_rows += 1
    return total.quantize(Q2), matched_rows

def validate_totals(lines):
    # 1) footer rows
    (s_idx, s_m), (t_idx, t_m), (g_idx, g_m) = extract_footer(lines)

    footer = {"subtotal": None, "tax": None, "total": None, "vat_rate": None,
            "subtotal_line": None, "tax_line": None, "total_line": None}

    if s_m:
        footer["subtotal"] = parse_amount(s_m.group("SubTotal"))
        footer["subtotal_line"] = lines[s_idx]
    if t_m:
        footer["tax"] = parse_amount(t_m.group("VATAmount"))
        footer["vat_rate"] = t_m.group("VATRate")
        footer["tax_line"] = lines[t_idx]
    if g_m:
        footer["total"] = parse_amount(g_m.group("Total"))
        footer["total_line"] = lines[g_idx]

    # 2) sum of item lines
    items_sum, item_rows = sum_item_amounts(lines)

    # 3) checks
    checks = {
        "items_sum": items_sum,
        "item_rows": item_rows,
        "subtotal_ok": None,
        "total_ok": None,
        "subtotal_diff": None,
        "total_diff": None
    }

    if footer["subtotal"] is not None:
        diff = (items_sum - footer["subtotal"]).quantize(Q2)
        checks["subtotal_diff"] = diff
        checks["subtotal_ok"] = abs(diff) <= EPS

    expected_total = None
    if footer["subtotal"] is not None and footer["tax"] is not None:
        expected_total = (footer["subtotal"] + footer["tax"]).quantize(Q2)
    elif footer["subtotal"] is not None:
        expected_total = footer["subtotal"]  # tax may be zero/absent
    elif footer["tax"] is not None:
        expected_total = (items_sum + footer["tax"]).quantize(Q2)
    else:
        expected_total = items_sum

    if footer["total"] is not None:
        tdiff = (expected_total - footer["total"]).quantize(Q2)
        checks["total_diff"] = tdiff
        checks["total_ok"] = abs(tdiff) <= EPS

    return {"footer": footer, "checks": checks}
# If not searchable PDF send to ocrmypdf and try to extract using regex - Done
# Send it to our LLM Model get the result -> unsatisfactory
# -----------------------------

# ==============================================================================
#  START: NEW FUNCTIONS FOR OPENAI REGEX GENERATION
# ==============================================================================
import logging
from typing import Dict, Optional

# Configure the OpenAI client using the key from settings
if settings.OPENAI_API_KEY:
    openai.api_key = settings.OPENAI_API_KEY

# def build_chat_prompt(vendor_key: str, tests: list[str]) -> str:
#     # This is the new, more detailed template
#     SUPPLIER_TEMPLATE = r'''
# Please analyze the following invoice_datas (multiple invoices of the SAME supplier) and return a SINGLE Python dict entry for this supplier in EXACTLY in the sample format:
#     {
#      "Supplier_ALLIANCE_AUTOMOTIVE": {
#         "identifier": r"ALLIANCE AUTOMOTIVE UK LV LTD",

# 	# primary pattern for main invoice line
#         "pattern_full_row": (
#             r"(?P<PartNumber>[A-Z0-9]+)\s+"            # Part number
#             r"(?P<Description>.+?)\s+"                # Description (non-greedy)
#             r"(?P<ItemCode>\d{6,})\s+"                # Item code (6+ digits)
#             r"(?P<Qty>\d+)\s+"
#             r"(?P<UnitPrice>\d+\.\d{2})\s+"
# 	        r"(?P<DiscountPer>\d+\.\d{2})\s+"
# 	        r"(?P<DiscountAmt>\d+\.\d{2})\s+"
#             r"(?P<Amount>\d+\.\d{2})\s+"
#             r"(?P<VATCode>\d+)"
#         ),      

# 	# secondary pattern for main invoice line
#         "pattern_full_row1": (
#             r"(?P<PartNumber>[A-Z0-9]+)\s+"            # Part number
#             r"(?P<Description>.+?)\s+"                # Description (non-greedy)
#             r"(?P<ItemCode>\d{6,})\s+"                # Item code (6+ digits)
#             r"(?P<Qty>\d+)\s+"
#             r"(?P<UnitPrice>\d+\.\d{2})\s+"
#             r"(?P<Amount>\d+\.\d{2})\s+"
#             r"(?P<VATCode>\d+)"
#         ),      

# 	# second line for the primary line
#         "pattern_extra_line": r"",  # Not required here

# 	# header pattern of the table
#         "header_pattern": (
#             r"Part\s+Number\s+Description\s+Qty\s+Value\s+VAT"
#         ),

#         "footer_pattern": r"VAT\s+Value\s+(?P<VATAmount>\-?\d+\.\d{2})\s*",

#         "total_pattern": r"(Credit|Invoice)\s+Total\s+(?P<Total>\-?\d+\.\d{2})",

#         "vat_pattern": (
#             r"Moms\s+(?P<VATRate>\d{1,2},\d{2})\s*%\s+av\s+"
#             r"(?P<Subtotal>\d+,\d{2})\s+(?P<VATAmount>\d+,\d{2})\s+"
#             r"(?P<Discount>\d+,\d{2})\s+(?P<VATAmount>\d+,\d{2})"
#         ),

#         "freight_pattern": (
#             r"Freight\s+\$?(?P<FreightAmt>[\d,]+\.\d{2,5})"
#         ),
#         }
#     }
# RULES:
# - Use raw Python regex strings (prefix r"..."). Escape backslashes.
# - Anchor line-level patterns with ^ and $ where appropriate.
# - configuration to properly handle line-by-line matching, ensuring each pattern matches complete individual lines
# - Amounts must support comma and dot thousands/decimals when relevant.
# - compact supplier regex configuration with empty patterns removed
# - consider parameters mentioned in the sample supplier regex
# - Keep identifiers specific enough to this vendor (e.g., name + address fragment).
# - Keep it compact, robust, and only for THIS supplier.
# - Return ONLY the dict entry (no extra commentary).
# '''
#     joined_tests = "\n\n".join(tests)
#     return (
#         f'Generate a robust supplier regex config for "{vendor_key}".\n\n'
#         f"{SUPPLIER_TEMPLATE}\n\n"
#         f"---\nINVOICE_DATA__START\n{joined_tests}\nINVOICE_DATA_END\n"
#     )

def build_chat_prompt(vendor_key: str, tests: list[str]) -> str:
    """
    Constructs a detailed, rule-based prompt for an AI to generate a regex configuration
    that is compatible with downstream validation functions, even with low-quality OCR text.
    """
    # This is the final, most robust template.
    SUPPLIER_TEMPLATE = r'''
### ROLE & OBJECTIVE ###
You are an expert Regex Engineer. Your goal is to analyze the provided raw invoice text from a single supplier and create a SINGLE Python dictionary entry. This configuration will be used by a system that parses the invoice, generates an XML file, and runs a strict validation check. Your output MUST be 100% compatible with this system's requirements.

### CORE CONSTRAINT ###
The downstream validation function uses HARDCODED field names to calculate totals. If you do not use the exact capture group names specified below, the validation will automatically fail.

---

### MANDATORY NAMING CONVENTIONS (NON-NEGOTIABLE) ###

**1. Line Item Patterns (`pattern_full_row`, `pattern_full_row1`):**
The named capture groups (`?P<name>...`) for line items MUST use these keys:
- `Amount`: **(MANDATORY)** The final total value/price for the line item.
- `Discount`: A discount amount applied to the line item.
- 'Currency': If a currency field is found make sure it is 
- Other common fields: `SlNo`, `ItemCode`, `Description`, `Qty`, `UOM`, `UnitPrice`, `HSNCode`.

**2. Totals & Footer Patterns (`footer_pattern`, `vat_pattern`, `total_pattern`, etc.):**
The named capture groups for the invoice's summary section MUST use these keys:
- `Total`: **(MANDATORY)** The final, grand total of the entire invoice.
- `VATAmount`: The total tax amount.
- `Subtotal`: The subtotal before taxes and other charges.
- `CGSTAmount`, `SGSTAmount`, `IGSTAmount`: For specific tax types if they are listed separately.
- `FreightAmt`: For shipping or freight charges.
- `RoundOff`: For any round-off adjustments.
- `Discount`: For a global discount applied to the subtotal or total.

**3. no_of_pages (Number of Pages):**
The number of pages key captures the number of pages uptil which invoice line items are found. As you are receiving the text you should return the value here as the last page number.
---

### STRATEGY FOR LOW-QUALITY OCR & GARBLED TEXT ###

This is critical for success. Invoice text is often messy.

1.  **Find Alternative Identifiers:** If the primary supplier name is missing or badly garbled in the text, DO NOT FAIL. Search for other 100% unique identifiers like a **`GST NO.`**, **`VAT No`**, **`PAN NO`**, or a unique phone number. Your `identifier` regex MUST be based on a value that is clearly present in the provided text.
2. **Ensure Currency:** Try to find currency whenever it is available it would be in different formats like DKK|USD|INR|$ etcetra.
2.  **Handle Missing Data:** If a value (like a specific tax) is unreadable or absent (e.g., `CGST 6% aoe`), **DO NOT invent a pattern for it**. Create patterns that extract only the data that is clearly visible. For instance, if `SGST` is present but `CGST` is not, your `vat_pattern` should only capture `SGSTAmount`. The system is designed to handle partial data.
3.  **Create Resilient Anchors:** Do not rely on perfect text. For `header_pattern` and `footer_pattern`, find the "least garbled" unique text that can act as a stable start/end point, even if it's in the middle of a line.
4.  **no_of_pages:** Number of pages is a mandatory field

---

### GENERAL RULES & BEST PRACTICES ###

1.  **Analyze RAW TEXT:** Base your regex on the provided raw `invoice_text` string, not the visual layout of a PDF. Pay close attention to incorrect line breaks and jumbled text.
2.  **Precision:** Anchor line-level patterns with `^` and `$` where appropriate to avoid partial matches.
3.  **Format:** Use raw Python regex strings (e.g., `r"..."`). Amounts must handle optional commas and required dots for decimals (e.g., `[\d,]+\.\d{2}`).
4.  **Compact Output:** The final dictionary should not include keys with empty patterns (e.g., `r""`).
5.  **Final Output:** Return ONLY the Python dictionary entry for the supplier. Do not include any extra text, explanations, or markdown formatting.

---
### EXAMPLE OF A CORRECTLY FORMATTED OUTPUT ###
# This example demonstrates how the mandatory naming conventions are applied.

{
"Supplier_LTIMindtree_Denmark": {
    "identifier": r"LTIMindtree Limited Denmark Branch",
    "header_pattern": r"^S\. No\.\s+Description\s+Quantity",
    "no_of_pages": r"1",
    "currency_pattern": r"Amount \((?P<Currency>[A-Z]{3})\)",
    "pattern_full_row": r"^(?P<SlNo>\d+)\s+(?P<Description>.+?)\s+(?P<Qty>\d+)\s+(?P<UOM>Person Hours)\s+(?P<UnitPrice>[\d,]+\.\d{2})\s+(?P<Amount>[\d,]+\.\d{2})$",
    "footer_pattern": r"Sub Total:\s+(?P<Subtotal>[\d,]+\.\d{2})",
    "vat_pattern": r"Export Tax/VAT[\s\d\.]+?%:\s+(?P<VATAmount>[\d,]+\.\d{2})",
    "total_pattern": r"Total:\s+(?P<Total>[\d,]+\.\d{2})"
}
}

### EXAMPLE OF ANOTHER CORRECTLY FORMATTED OUTPUT ###
# This example demonstrates how the mandatory naming conventions are applied.

"Supplier_DELOITTE_DENMARK": {
        "identifier": r"Deloitte\s+Statsautoriseret\s+Revisionspartnerselskab",
        
        "no_of_pages": r"1",

        "header_pattern": (
            r"(Fakturanummer|Afbestillingsfaktura nr|Invoice No):\s+(?P<InvoiceNo>\d+)"
        ),

        "pattern_full_row": (
            r"(?P<Description>.+?)\s+(?P<Amount>\d{1,3}(?:[\.,]\d{3})*(?:[\.,]\d{2}))\s+(?P<Currency>[A-Z]{3}|DKK|EUR)\s*$"
        ),

        "footer_pattern": (
            r"(Nettobeløb|Subtotal)\s+(?P<SubTotal>[\d.,]+)\s+(?P<Currency>[A-Z]{3}|DKK|EUR)"
        ),

        "total_pattern": (
            r"Total\s+(?P<Total>[\d.,]+)\s+(?P<Currency>[A-Z]{3}|DKK|EUR)"
        ),

        "vat_pattern": (
            r"25\.00%.*?(?P<VATAmount>[\d.,]+)\s+(?P<Currency>[A-Z]{3}|DKK|EUR)"
        )
    }
'''

#
# Add again

#

    # Join the list of invoice text examples into a single string
    joined_tests = "\n\n---\n\n".join(tests)

    # Construct the final prompt
    return (
        f'Generate a robust supplier regex config for "{vendor_key}".\n\n'
        f"{SUPPLIER_TEMPLATE}\n\n"
        f"Always mention the total number of pages as no_of_pages. Refer samples. \n"
        f"--- INVOICE DATA START ---\n"
        f"{joined_tests}\n"
        f"--- INVOICE DATA END ---\n"
    )


def try_openai_call(prompt: str, logger: logging.Logger, model: str = "gpt-4o-mini") -> Optional[str]:
    # This is the improved API call function
    if not settings.OPENAI_API_KEY:
        logger.warning("OPENAI_API_KEY not set. Skipping dynamic regex generation.")
        return None
    try:
        ver = getattr(openai, "__version__", "0.0.0")
        logger.info(f"[openai] version: {ver}")
        logger.info(f"Calling OpenAI model '{model}' for dynamic regex generation.")
        
        resp = openai.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "You are an expert at building robust regex patterns for invoice parsing."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
        )
        
        text = getattr(resp, "output_text", None)
        if text is None:
            try:
                text = resp.choices[0].message.content
            except Exception:
                text = str(resp)
        return text
    except Exception as e:
        logger.error(f"OpenAI API call failed: {e}", exc_info=True)
        return f"[OpenAI import/call failed: {e}]"


# def _parse_openai_response(response: str, logger: logging.Logger) -> Optional[Dict[str, Any]]:
#     """Safely parses the string response from OpenAI into a Python dictionary."""
#     # ... (This function remains the same as before)
#     try:
#         if "```python" in response:
#             response = response.split("```python")[1]
#         if "```" in response:
#             response = response.split("```")[0]
        
#         response = response.strip()
#         logger.info(response)
#         parsed_dict = ast.literal_eval(response)
#         logger.info(parsed_dict)
#         if isinstance(parsed_dict, dict) and len(parsed_dict) == 1:
#             return next(iter(parsed_dict.values()))
#         else:
#             logger.warning("OpenAI response was not a single-entry dictionary.")
#             return None
#     except (SyntaxError, ValueError, IndexError) as e:
#         logger.error(f"Failed to parse OpenAI response into a dictionary: {e}")
#         logger.debug(f"Raw OpenAI Response:\n{response}")
#         return None

def _parse_openai_response(response: str, logger: logging.Logger) -> Optional[Dict[str, Any]]:
    """Safely parses the string response from OpenAI into a Python dictionary."""
    try:
        if "```python" in response:
            response = response.split("```python")[1]
        if "```" in response:
            response = response.split("```")[0]
        
        response = response.strip()
        logger.info(f"Parsing AI Response: {response}")
        parsed_dict = ast.literal_eval(response)
        
        # --- CHANGE IS HERE ---
        # Return the entire parsed dictionary, not just the inner value.
        if isinstance(parsed_dict, dict) and len(parsed_dict) == 1:
            return parsed_dict['Supplier_DYNAMIC']
        # --------------------
        else:
            logger.warning("OpenAI response was not a single-entry dictionary.")
            return None
    except (SyntaxError, ValueError, IndexError) as e:
        logger.error(f"Failed to parse OpenAI response into a dictionary: {e}")
        logger.debug(f"Raw OpenAI Response:\n{response}")
        return None

def map_pydantic_to_standard_format(formatted_output, logger) -> dict:
    """
    Converts your Pydantic 'FormattedOutput' object into the application's
    standard internal dictionary format with 'line_items' and 'totals' keys.
    This version is updated with the exact camelCase attribute names.

    Args:
        formatted_output: An instance of your FormattedOutput Pydantic model.

    Returns:
        A dictionary in the standard format: {"line_items": [...], "totals": {...}}
    """
    if not formatted_output:
        return {"line_items": [], "totals": {}}

    # --- 1. Map Line Items using the correct camelCase attribute names ---
    standard_line_items = []
    
    # Access the .lineItems attribute
    if formatted_output.lineItems:
        for item in formatted_output.lineItems:
            # Map attributes like item.description, item.quantity, etc.
            standard_line_items.append({
                "Description": item.description or "N/A",
                "Qty": str(item.quantity or "1.0"),
                "UnitPrice": str(item.unitPrice or "0.0"),
                # The 'Amount' in our standard  
                "Amount": str(item.totalPrice or "0.0"),
            })

    # --- 2. Map Totals using the correct camelCase attribute names ---
    total_tax = formatted_output.totalTaxAmount or 0.0
    total_invoice = formatted_output.totalInvoiceAmount or 0.0
    
    subtotal = total_invoice - total_tax

    standard_totals = {
        "Subtotal": str(subtotal),
        "VATAmount": str(total_tax),
        "Total": str(total_invoice),
        "Currency": formatted_output.invoiceCurrency
    }
    
    # --- 3. Assemble and Return the Final Object ---
    return {
        "line_items": standard_line_items,
        "totals": standard_totals,
    }

# ==============================================================================
#  NEW: Live Streaming Extraction Pipeline (V3)
# ==============================================================================
import asyncio
import logging
from typing import Any, Dict, Optional


def _format_sse_message(step: str, status: str, message: str, data: Optional[Dict] = None) -> str:
    """Formats a dictionary into an SSE-compliant string."""
    update = {"step": step, "status": status, "message": message, "data": data or {}}
    return f"data: {json.dumps(update)}\n\n"

from typing import Any, Dict, Optional


def process_invoice_pdf_v3(pdf_path: str, logger: logging.Logger, streaming: bool = False) -> Union[Dict, AsyncGenerator[str, None]]:
    """
    Orchestrates the entire invoice processing pipeline.
    - If streaming=True, returns an async generator that yields status updates.
    - If streaming=False, returns the final extracted data dictionary (as a coroutine).
    """
    
    # This internal async generator contains the core processing logic.
    # It yields status updates as Python dictionaries.
    async def _process_logic_generator():
        if not suppliers_config:
            err_msg = "Critical Error: Supplier configuration is not available or has not loaded yet."
            logger.error(err_msg)
            yield {"step": "upload", "status": "failed", "message": err_msg}
            yield {"step": "complete", "status": "failed", "message": "Critical configuration error.", "data": {"error": err_msg}}
            return
        base_filename = os.path.basename(pdf_path)
        logger.info(f"Starting V3 process for: {base_filename}")
        
        parsed_result = None
        generated_regex_config = None
        regex_result = None

        # --- Start of Processing ---
        yield {"step": "upload", "status": "success", "message": "File received by server."}

        # Step 1: Handle Searchable vs. Non-Searchable PDFs
        yield {"step": "searchable-check", "status": "running", "message": "Checking if PDF is searchable..."}
        is_searchable = await run_in_threadpool(is_pdf_searchable, pdf_path)
        path_to_process = None

        if is_searchable:
            yield {"step": "searchable-check", "status": "success", "message": "Document is searchable."}
            path_to_process = pdf_path
        else:
            yield {"step": "searchable-check", "status": "failed", "message": "Document is not searchable."}
            yield {"step": "ocr", "status": "running", "message": "Performing OCR..."}
            temp_dir = os.path.dirname(pdf_path)
            ocr_pdf_path = os.path.join(temp_dir, f"ocr_{base_filename}")
            try:
                await run_in_threadpool(create_searchable_pdf, pdf_path, ocr_pdf_path)
                path_to_process = ocr_pdf_path
                yield {"step": "ocr", "status": "success", "message": "OCR completed successfully."}
            except Exception as e:
                logger.error(f"OCR process failed: {e}", exc_info=True)
                yield {"step": "ocr", "status": "failed", "message": f"OCR Error: {e}"}
                yield {"step": "complete", "status": "failed", "message": "Processing failed during OCR.", "data": {"error": str(e)}}
                return

        # Step 2: Attempt Regex Extraction
        if path_to_process:
            invoice_text = await run_in_threadpool(extract_text_from_pdf, path_to_process)
            if invoice_text.strip():
                try:
                    yield {"step": "static-regex", "status": "running", "message": "Attempting extraction with pre-configured suppliers..."}
                    supplier_config = await run_in_threadpool(find_supplier_config, invoice_text)
                    logger.info(f"Supplier config found? {'YES' if supplier_config else 'NO'}")
                    if supplier_config:
                        logger.info(f"Supplier identifier: {supplier_config.get('identifier')}")
                        logger.info(f"pattern_full_row: {supplier_config.get('pattern_full_row')}")

                    regex_result = await run_in_threadpool(extract_invoice_lines, path_to_process, invoice_text, supplier_config)
                    if regex_result and regex_result.get("line_items"):
                        xml_output = await run_in_threadpool(generate_invoice_xml, regex_result["line_items"], regex_result["totals"])
                        if await run_in_threadpool(validate_invoice_totals, xml_output):
                            yield {"step": "static-regex", "status": "success", "message": "Success with pre-configured regex."}
                            parsed_result = regex_result
                            parsed_result['extractionMode'] = "Machine Learning Agent"
                        else:
                            raise ValueError("Pre-configured regex failed validation.")
                    else:
                        raise ValueError("No matching supplier or line items found.")
                
                except ValueError as e:
                    yield {"step": "static-regex", "status": "failed", "message": f"{e}"}
                    yield {"step": "ai-regex", "status": "running", "message": "Attempting dynamic regex generation with AI..."}
                    
                    prompt = build_chat_prompt("Supplier_DYNAMIC", [invoice_text])
                    ai_response = await run_in_threadpool(try_openai_call, prompt, logger)
                    
                    if ai_response and not ai_response.startswith("[OpenAI"):
                        dynamic_config = _parse_openai_response(ai_response, logger)
                        if dynamic_config:
                            generated_regex_config = dynamic_config
                            dynamic_result = await run_in_threadpool(extract_invoice_lines, path_to_process, invoice_text, dynamic_config)
                            if dynamic_result and dynamic_result.get("line_items"):
                                xml_output = await run_in_threadpool(generate_invoice_xml, dynamic_result["line_items"], dynamic_result["totals"])
                                if await run_in_threadpool(validate_invoice_totals, xml_output):
                                    yield {"step": "ai-regex", "status": "success", "message": "Success with AI-generated regex."}
                                    parsed_result = dynamic_result
                                    parsed_result['extractionMode'] = "AI Agent"
                                else:
                                    yield {"step": "ai-regex", "status": "failed", "message": "AI extracted text failed validation."}
                            else:
                                yield {"step": "ai-regex", "status": "failed", "message": "AI Agent failed to extract items."}
                        else:
                            yield {"step": "ai-regex", "status": "failed", "message": "Could not parse AI response."}
                    else:
                        yield {"step": "ai-regex", "status": "failed", "message": "AI API call failed."}
        
        # Step 3: Final fallback to Document Intelligence
        if not parsed_result:
            yield {"step": "doc-intel", "status": "running", "message": "Falling back to Document Intelligence..."}
            try:
                with open(pdf_path, "rb") as f: file_content = f.read()
                pages = max(int((regex_result or {}).get("no_of_pages") or 0), 1)

                #originalcode - pages = int(regex_result["no_of_pages"]) if int(regex_result["no_of_pages"]) > 0 else 0
                #// pages_raw = regex_result.get("no_of_pages")
                # pages = int(pages_raw) if str(pages_raw).strip().isdigit() and int(pages_raw) > 0 else 0
                raw = regex_result.get("no_of_pages")
                pages = int(raw) if str(raw).strip().isdigit() else 1
                pages = max(1, pages)


                visualization_data, formatted_data, error_message = await analyze_invoice_with_azure(file_content, pages)
                if error_message or not formatted_data: raise Exception(error_message or "No data returned from Azure.")
                parsed_result = map_pydantic_to_standard_format(formatted_data, logger)
                parsed_result['extractionMode'] = "Document Intelligence"
                yield {"step": "doc-intel", "status": "success", "message": "Success with Document Intelligence."}

            except Exception as e:
                logger.error(f"Azure fallback failed: {e}", exc_info=True)
                yield {"step": "doc-intel", "status": "failed", "message": f"Azure Error: {e}"}
                yield {"step": "complete", "status": "failed", "message": "Processing failed during Azure fallback.", "data": {"error": str(e)}}
                return

        # Final Step: Yield the complete, successful result
        if parsed_result:
            if 'invoice_text' in parsed_result: del parsed_result['invoice_text']
            parsed_result['fileName'] = base_filename
            if generated_regex_config:
                pretty_config = json.dumps({k: str(v) for k, v in generated_regex_config.items()}, indent=4)
                parsed_result['generatedRegex'] = pretty_config
            
            yield {"step": "complete", "status": "success", "message": "Processing complete.", "data": parsed_result}

    # This is the streaming-specific part of the function.
    # It wraps the logic generator and formats its output for SSE.
    async def _stream_wrapper():
        async for update in _process_logic_generator():
            await asyncio.sleep(0.1) # Yield control to the event loop
            yield f"data: {json.dumps(update)}\n\n"

    # This is the non-streaming part of the function.
    async def _non_stream_wrapper():
        final_result = None
        async for update in _process_logic_generator():
            if update.get("step") == "complete":
                if update.get("status") == "success":
                    final_result = update.get("data")
                else: # Handle failure case
                    final_result = {"error": update.get("message"), "details": update.get("data")}
        return final_result

    # --- Main function logic starts here ---
    if streaming:
        # If streaming is requested, return the async generator that produces SSE messages.
        return _stream_wrapper()
    else:
        # If a single result is requested, return a coroutine that will resolve to the final data.
        return _non_stream_wrapper()
    
# Add this at the VERY END of your file
if __name__ == "__main__":
    import sys
    # Your Downloads folder path
    downloads_path = r"D:\My workspace\docintel-ms-main\app\samples"
    # Get PDF filename from user input
    if len(sys.argv) > 1:
        pdf_name = sys.argv[1]
    else:
        # List available PDFs
        pdfs = [f for f in os.listdir(downloads_path) if f.lower().endswith('.pdf')]
        print("Available PDFs:")
        for i, pdf in enumerate(pdfs, 1):
            print(f"{i}. {pdf}")
        choice = input("\nEnter number or filename: ").strip()
        if choice.isdigit():
            idx = int(choice) - 1
            pdf_name = pdfs[idx] if 0 <= idx < len(pdfs) else None
        else:
            pdf_name = choice
    if not pdf_name:
        print("No PDF selected")
        sys.exit(1)
    pdf_path = os.path.join(downloads_path, pdf_name)
    if not os.path.exists(pdf_path):
        print(f"❌ File not found: {pdf_path}")
        sys.exit(1)
    print(f"\n📄 Extracting text from: {pdf_name}")
    print("=" * 50)
    # Extract text
    text = extract_text_from_pdf(pdf_path)
    if text.strip():
        print("\n✅ Extracted Text:")
        print("=" * 50)
        print(text)
        # Save to file
        txt_path = pdf_path.replace('.pdf', '_extracted.txt')
        with open(txt_path, 'w', encoding='utf-8') as f:
            f.write(text)
        print(f"\n💾 Text saved to: {txt_path}")
    else:
        print("❌ No text extracted - PDF might be image-based (needs OCR)")
        # Try OCR if no text found
        ocr_choice = input("\nTry OCR? (y/n): ").strip().lower()
        if ocr_choice == 'y':
            ocr_pdf_path = pdf_path.replace('.pdf', '_ocr.pdf')
            create_searchable_pdf(pdf_path, ocr_pdf_path)
            text = extract_text_from_pdf(ocr_pdf_path)
            if text.strip():
                print("\n✅ OCR Text:")
                print("=" * 50)
                print(text)
                txt_path = pdf_path.replace('.pdf', '_ocr_text.txt')
                with open(txt_path, 'w', encoding='utf-8') as f:
                    f.write(text)
                print(f"\n💾 OCR text saved to: {txt_path}")
                
"""
PDF Text Extraction Script
=========================
Extracts text from PDF files using multiple methods:
  1) pdfplumber  - Fast, works well with standard text-based PDFs (and tables)
  2) pypdf       - Lightweight fallback for basic text extraction
  3) OCR (Tesseract) - Best for scanned PDFs or PDFs with encoded/embedded fonts

Auto-detects when standard extraction fails (garbled text with CID codes or control
characters) and falls back to OCR.

Python requirements:
    pip install pdfplumber pypdf pdf2image pytesseract

Windows system dependencies:
    - Poppler (for pdf2image): provides pdfinfo/pdftoppm
    - Tesseract OCR (for pytesseract): provides tesseract.exe
"""
import argparse
import sys
import re
import json
import argparse
from pathlib import Path
from typing import Dict, Any, Optional

# --- Standard text extraction libraries ---
from pypdf import PdfReader
import pdfplumber

# --- OCR-based extraction ---
from pdf2image import convert_from_path
from pdf2image.exceptions import PDFInfoNotInstalledError
import pytesseract


# =============================================================================
# Method 1: pdfplumber (best for native text PDFs with tables)
# =============================================================================
def extract_with_pdfplumber(pdf_path: Path) -> Dict[str, Any]:
    """
    Extract text and tables using pdfplumber.
    Best for: PDFs with selectable text, invoices, forms with tables.
    """
    result: Dict[str, Any] = {"method": "pdfplumber", "pages": [], "total_pages": 0}

    with pdfplumber.open(str(pdf_path)) as pdf:
        result["total_pages"] = len(pdf.pages)

        for i, page in enumerate(pdf.pages):
            page_data = {
                "page_number": i + 1,
                "text": "",
                "tables": [],
            }

            text = page.extract_text()
            if text:
                page_data["text"] = text

            tables = page.extract_tables()
            for table in tables:
                if table:
                    page_data["tables"].append(table)

            result["pages"].append(page_data)

    return result


# =============================================================================
# Method 2: pypdf (lightweight, basic text extraction)
# =============================================================================
def extract_with_pypdf(pdf_path: Path) -> Dict[str, Any]:
    """
    Extract text using pypdf.
    Best for: Simple PDFs with standard fonts.
    """
    result: Dict[str, Any] = {"method": "pypdf", "pages": [], "total_pages": 0}

    reader = PdfReader(str(pdf_path))
    result["total_pages"] = len(reader.pages)

    for i, page in enumerate(reader.pages):
        text = page.extract_text() or ""
        result["pages"].append({"page_number": i + 1, "text": text})

    return result


# =============================================================================
# Method 3: OCR with Tesseract (best for scanned/encoded-font PDFs)
# =============================================================================
def extract_with_ocr(
    pdf_path: Path,
    lang: str = "spa+eng",
    dpi: int = 300,
    poppler_path: Optional[str] = None,
    tesseract_cmd: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Extract text using OCR (Tesseract via pdf2image).

    Args:
        pdf_path: Path to the PDF file.
        lang: Tesseract language(s). Example: 'spa+eng' for Spanish + English.
        dpi: Resolution for PDF-to-image conversion (higher = better OCR, slower).
        poppler_path: Folder path that contains poppler binaries (pdfinfo/pdftoppm).
                      Example: r"C:\\poppler\\Library\\bin"
        tesseract_cmd: Full path to tesseract.exe if not in PATH.
                      Example: r"C:\\Program Files\\Tesseract-OCR\\tesseract.exe"
    """
    result: Dict[str, Any] = {"method": "ocr_tesseract", "pages": [], "total_pages": 0}

    if tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

    try:
        images = convert_from_path(
            str(pdf_path),
            dpi=dpi,
            poppler_path=poppler_path,  # can be None (then it uses PATH)
        )
    except PDFInfoNotInstalledError as e:
        hint = (
            "\n[HINT] Poppler is required for pdf2image on Windows.\n"
            "1) Download: https://github.com/oschwartz10612/poppler-windows/releases\n"
            "2) Extract (example): C:\\poppler\n"
            "3) Add to PATH: C:\\poppler\\Library\\bin\n"
            "   OR run with --poppler-path \"C:\\poppler\\Library\\bin\"\n"
        )
        raise PDFInfoNotInstalledError(str(e) + hint) from e

    result["total_pages"] = len(images)

    for i, image in enumerate(images):
        print(f"  OCR processing page {i + 1}/{len(images)}...")
        text = pytesseract.image_to_string(image, lang=lang)
        result["pages"].append({"page_number": i + 1, "text": text.strip()})

    return result


# =============================================================================
# Utility: Detect if extracted text is garbled
# =============================================================================
def is_garbled(text: str, threshold: float = 0.3) -> bool:
    """
    Detect if extracted text contains too many CID codes or control characters,
    indicating the PDF has encoded fonts that standard extraction can't handle.
    """
    if not text:
        return True

    # look for common signs of encoded/garbled output.  pdfplumber and pypdf
    # sometimes return streams of `(cid:XX)` codes when fonts are embedded
    # or, as in the sample that the user provided, a sequence of "/gNN" tokens
    # which correspond to glyph names.  Neither of these are human readable and
    # should trigger a fallback to OCR.

    cid_count = len(re.findall(r"\(cid:\d+\)", text))
    # some PDFs embed glyph names like /g28/g21/etc.  consider each occurrence
    # as indicative of garbling.
    glyph_count = len(re.findall(r"/g\d+", text))

    control_chars = sum(1 for c in text if ord(c) < 32 and c not in "\n\r\t")
    total_chars = len(text)

    if total_chars == 0:
        return True

    # weight the different signals; glyph_count is treated similarly to cid_count
    garbled_ratio = (cid_count * 6 + glyph_count * 5 + control_chars) / total_chars
    return garbled_ratio > threshold


def compare_extraction(pdf_path: Path, save_outputs: bool = True) -> Dict[str, Any]:
    """Run multiple extraction methods and compare their outputs.

    Returns a dict with texts, diffs and similarity scores. Also writes comparison
    files next to the PDF when `save_outputs` is True.
    """
    results = {}

    # run pdfplumber
    try:
        plumber = extract_with_pdfplumber(pdf_path)
        results["pdfplumber"] = "\n".join(p.get("text", "") for p in plumber.get("pages", []))
    except Exception as e:
        results["pdfplumber"] = f"[ERROR] pdfplumber failed: {e}"

    # run pypdf
    try:
        pypdf_res = extract_with_pypdf(pdf_path)
        results["pypdf"] = "\n".join(p.get("text", "") for p in pypdf_res.get("pages", []))
    except Exception as e:
        results["pypdf"] = f"[ERROR] pypdf failed: {e}"

    # force OCR (use same settings as extract_with_ocr)
    try:
        ocr_res = extract_with_ocr(pdf_path)
        results["ocr"] = "\n".join(p.get("text", "") for p in ocr_res.get("pages", []))
    except Exception as e:
        results["ocr"] = f"[ERROR] OCR failed: {e}"

    # compute diffs and similarity
    comparisons = {}
    base_name = pdf_path.stem
    out_dir = pdf_path.parent

    for key in ("pdfplumber", "pypdf"):
        a = results.get(key, "")
        b = results.get("ocr", "")
        a_lines = a.splitlines()
        b_lines = b.splitlines()
        diff = list(difflib.unified_diff(a_lines, b_lines, fromfile=key, tofile="ocr", lineterm=""))
        ratio = difflib.SequenceMatcher(None, a, b).ratio()
        comparisons[f"{key}_vs_ocr"] = {"diff": diff, "similarity": ratio, "a_len": len(a), "b_len": len(b)}

        if save_outputs:
            (out_dir / f"{base_name}_{key}.txt").write_text(a, encoding="utf-8")
            (out_dir / f"{base_name}_ocr.txt").write_text(b, encoding="utf-8")
            (out_dir / f"{base_name}_{key}_vs_ocr.diff").write_text("\n".join(diff), encoding="utf-8")

    return {"texts": results, "comparisons": comparisons}


# =============================================================================
# Smart extraction: auto-selects the best method
# =============================================================================
def smart_extract(
    pdf_path: Path,
    force_ocr: bool = False,
    ocr_lang: str = "spa+eng",
    ocr_dpi: int = 300,
    poppler_path: Optional[str] = None,
    tesseract_cmd: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Intelligently extract text from a PDF:
    1) Try pdfplumber first (fast, preserves tables).
    2) If output is garbled, fall back to OCR.
    3) (Optional) if pdfplumber fails completely, try pypdf before OCR.
    """
    if not force_ocr:
        print("[INFO] Trying pdfplumber extraction...")
        try:
            result = extract_with_pdfplumber(pdf_path)
            sample_text = result["pages"][0]["text"] if result["pages"] else ""
            if not is_garbled(sample_text):
                print("[INFO] Standard extraction succeeded (pdfplumber).")
                return result
            print("[WARN] Text appears garbled (encoded fonts detected).")
        except Exception as e:
            print(f"[WARN] pdfplumber failed: {e}")

        print("[INFO] Trying pypdf extraction...")
        try:
            result = extract_with_pypdf(pdf_path)
            sample_text = result["pages"][0]["text"] if result["pages"] else ""
            if not is_garbled(sample_text):
                print("[INFO] Standard extraction succeeded (pypdf).")
                return result
            print("[WARN] pypdf output also looks garbled.")
        except Exception as e:
            print(f"[WARN] pypdf failed: {e}")

        print("[WARN] Falling back to OCR...")

    print("[INFO] Running OCR extraction (this may take a moment)...")
    return extract_with_ocr(
        pdf_path,
        lang=ocr_lang,
        dpi=ocr_dpi,
        poppler_path=poppler_path,
        tesseract_cmd=tesseract_cmd,
    )


# =============================================================================
# Helpers
# =============================================================================
def default_pdf_in_samples(project_root: Path) -> Optional[Path]:
    """
    Try to pick a default PDF from <project_root>/samples.
    If there are multiple, pick the first alphabetically.
    """
    samples_dir = project_root / "samples"
    if not samples_dir.exists():
        return None
    pdfs = sorted(samples_dir.glob("*.pdf"))
    return pdfs[0] if pdfs else None


# =============================================================================
# Main entry point
# =============================================================================
def main() -> None:
    project_root = Path(__file__).resolve().parent  # put this script at project root

    parser = argparse.ArgumentParser(description="Extract text from a PDF with smart fallback to OCR.")
    parser.add_argument("pdf_path", nargs="?", help="Path to PDF. If omitted, uses a PDF from ./samples/ if available.")
    parser.add_argument("--ocr", action="store_true", help="Force OCR (skip pdfplumber/pypdf).")
    parser.add_argument("--json", action="store_true", help="Output full result as JSON.")
    parser.add_argument("--compare", action="store_true", help="Run comparison between pdfplumber/pypdf and OCR outputs.")
    parser.add_argument("--lang", default="spa+eng", help="Tesseract languages, e.g., spa+eng")
    parser.add_argument("--dpi", type=int, default=300, help="OCR DPI (higher = better, slower).")
    parser.add_argument("--poppler-path", default=None, help=r"Poppler bin folder (Windows), e.g. C:\poppler\Library\bin")
    parser.add_argument("--tesseract-cmd", default=None, help=r"Tesseract exe path, e.g. C:\Program Files\Tesseract-OCR\tesseract.exe")
    args = parser.parse_args()

    if args.pdf_path:
        pdf_path = Path(args.pdf_path)
    else:
        picked = default_pdf_in_samples(project_root)
        if not picked:
            print("[ERROR] No PDF path provided and no PDFs found in ./samples/")
            sys.exit(1)
        pdf_path = picked

    # Resolve relative paths from where script is executed
    if not pdf_path.is_absolute():
        pdf_path = (Path.cwd() / pdf_path).resolve()

    if not pdf_path.exists():
        print(f"[ERROR] File not found: {pdf_path}")
        sys.exit(1)

    print(f"PDF: {pdf_path}")
    print("=" * 80)

    result = smart_extract(
        pdf_path,
        force_ocr=args.ocr,
        ocr_lang=args.lang,
        ocr_dpi=args.dpi,
        poppler_path=args.poppler_path,
        tesseract_cmd=args.tesseract_cmd,
    )

    if args.compare:
        print("\n[INFO] Comparing extraction outputs (pdfplumber / pypdf) against OCR...")
        cmp_res = compare_extraction(pdf_path)
        for k, v in cmp_res["comparisons"].items():
            print(f"\n-- {k} --")
            print(f"Similarity: {v['similarity']:.3f} | a_len={v['a_len']} b_len={v['b_len']}")
            if v["diff"]:
                print("Sample diff (first 40 lines):")
                for line in v["diff"][:40]:
                    print(line)
            else:
                print("No differences detected.")
        print("\nComparison artifacts written next to the PDF (txt/.diff files).")
        sys.exit(0)

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"\nMethod used: {result['method']}")
        print(f"Total pages: {result['total_pages']}")
        print("=" * 80)

        for page in result["pages"]:
            print(f"\n{'─' * 40} Page {page['page_number']} {'─' * 40}")
            print(page["text"] if page["text"] else "[No text extracted]")

            if page.get("tables"):
                for t_idx, table in enumerate(page["tables"]):
                    print(f"\n  Table {t_idx + 1}:")
                    for row in table:
                        print(f"    {row}")

    print("\n" + "=" * 80)
    print("Extraction complete.")


if __name__ == "__main__":
    main()