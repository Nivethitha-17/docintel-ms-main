import logging
import re
from typing import Any, Dict, Optional

from azure.ai.documentintelligence.aio import DocumentIntelligenceClient
from azure.core.credentials import AzureKeyCredential

from .schemas import FormattedOutput, LineItemDetail
from .settings import settings

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

async def analyze_invoice_with_azure(invoice_file_content: bytes, page_count=1):
    """
    Asynchronously analyzes an invoice using Azure Document Intelligence.
    Returns visualization data, and either formatted data or an error message.
    """
    client = DocumentIntelligenceClient(
        endpoint=settings.AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT,
        credential=AzureKeyCredential(settings.AZURE_DOCUMENT_INTELLIGENCE_KEY)
    )
    
    async with client:
        try:
            #original code - poller = await client.begin_analyze_document(
            #     logger.info(f"Azure pages param being sent: {page_count!r}"),
            #     "prebuilt-invoice",
            #     invoice_file_content,
            #     content_type="application/octet-stream",
            #     pages=page_count
            # )
            pages_raw = page_count
            pages_str = None

            if str(pages_raw).strip().isdigit() and int(pages_raw) >= 1:
               pages_str = f"1-{int(pages_raw)}"

            kwargs = dict(
               content_type="application/octet-stream",
            )

            if pages_str:
              kwargs["pages"] = pages_str

            poller = await client.begin_analyze_document(
            "prebuilt-invoice",
            invoice_file_content,   # THIS is the required `body`
            **kwargs
          )


            result = await poller.result()

            if not result.documents:
                logger.error("Azure analysis returned no documents.")
                return None, None, "Azure service returned no documents."

            result_dict = result.as_dict()
            document_dict = result_dict.get("documents", [{}])[0]
            
            logger.info(f"Successfully analyzed document with confidence: {document_dict.get('confidence')}")

            raw_result_for_visualization = document_dict
            
            try:
                custom_formatted_data = _convert_to_custom_format(document_dict)
                return raw_result_for_visualization, custom_formatted_data, None
            except Exception as e:
                logger.error(f"Failed to convert API response to custom format: {e}", exc_info=True)
                return raw_result_for_visualization, None, f"Error formatting data: {e}"

        except Exception as e:
            logger.error(f"An error occurred during Azure analysis: {e}", exc_info=True)
            raise

def _get_value_from_field_dict(field: Optional[Dict]) -> Any:
    """
    Safely extracts the most appropriate value from a field dictionary,
    prioritizing structured 'value' fields over 'content'.
    """
    if not field:
        return None

    # The DI Studio response uses 'type', while the SDK's as_dict() may use 'kind'. We check for both.
    field_type = field.get('type') or field.get('kind')
    content = field.get('content')
    
    # Check for specific value keys like valueString, valueNumber, etc. first.
    value = None
    if field_type == 'string':
        value = field.get('valueString') or field.get('value')
    elif field_type == 'date':
        value = field.get('valueDate') or field.get('value')
    elif field_type == 'number':
        value = field.get('valueNumber') or field.get('value')
    elif field_type == 'integer':
        value = field.get('valueInteger') or field.get('value')
    elif field_type == 'currency':
        value_currency = field.get('valueCurrency') or field.get('value')
        if value_currency and 'amount' in value_currency:
            return value_currency.get('amount')
    elif field_type == 'address':
        return content

    if value is not None:
        return value

    # Fallback to parsing content if a structured value is not found
    if field_type == 'currency' and content:
        numeric_parts = re.findall(r'[\d\.\,]+', content)
        if numeric_parts:
            try:
                return float(numeric_parts[-1].replace(',', ''))
            except (ValueError, IndexError):
                pass
    
    return content

def _convert_to_custom_format(document_dict: dict) -> FormattedOutput:
    """
    Transforms the analyzed document dictionary into the user-specified Pydantic model.
    This version is updated to correctly parse the TaxDetails array from the 2024-11-30 GA schema.
    """
    
    fields = document_dict.get("fields", {})

    def get_field_value(field_name):
        """Wrapper to get a field by name and then extract its value."""
        return _get_value_from_field_dict(fields.get(field_name))

    # --- START: NEW, SCHEMA-ALIGNED TAX CALCULATION ---
    
    total_tax_value = 0.0

    # Strategy 1: Prioritize the top-level TotalTax field if it exists and is valid.
    # This is the most reliable value if provided by the model.
    total_tax_from_azure = get_field_value("TotalTax")
    if isinstance(total_tax_from_azure, (int, float)):
        total_tax_value = total_tax_from_azure
        logger.info(f"Using primary 'TotalTax' field from Azure: {total_tax_value}")
    else:
        # Strategy 2: If TotalTax is not found, iterate through the TaxDetails array and sum the amounts.
        # This correctly handles invoices with multiple tax lines (e.g., CGST + SGST).
        tax_details_field = fields.get("TaxDetails")
        tax_list = (tax_details_field.get('value') or tax_details_field.get('valueArray')) if tax_details_field else []
        
        if tax_list:
            logger.info("'TotalTax' field not found. Summing amounts from 'TaxDetails' array.")
            calculated_tax_sum = 0.0
            for tax_item_dict in tax_list:
                tax_props = tax_item_dict.get('value') or tax_item_dict.get('valueObject', {})
                tax_amount = _get_value_from_field_dict(tax_props.get("Amount"))
                if isinstance(tax_amount, (int, float)):
                    calculated_tax_sum += tax_amount
            total_tax_value = calculated_tax_sum
        else:
            logger.warning("Neither 'TotalTax' nor a 'TaxDetails' array was found. Defaulting total tax to 0.")
            total_tax_value = 0.0
            
    # --- END: NEW TAX CALCULATION ---

    invoice_total_field = fields.get("InvoiceTotal")
    invoice_currency = None
    
    if invoice_total_field and isinstance(invoice_total_field.get('valueCurrency'), dict):
        invoice_currency = invoice_total_field['valueCurrency'].get('currencyCode')

    line_items = []
    items_field = fields.get("Items")
    item_list = (items_field.get('value') or items_field.get('valueArray')) if items_field else []
    
    if item_list:
        for item_field_dict in item_list:
            item_props = item_field_dict.get('value') or item_field_dict.get('valueObject', {})
            if not item_props: continue
            
            if _get_value_from_field_dict(item_props.get("Amount")) is not None:
                # Create a dictionary for each line item using aliases from the schema
                line_item_data = {
                    "Item": _get_value_from_field_dict(item_props.get("ProductCode")),
                    "Description": _get_value_from_field_dict(item_props.get("Description")),
                    "Quantity": _get_value_from_field_dict(item_props.get("Quantity")),
                    "Unit Price": _get_value_from_field_dict(item_props.get("UnitPrice")),
                    "Total Price": _get_value_from_field_dict(item_props.get("Amount")),
                    "Tax": _get_value_from_field_dict(item_props.get("Tax"))
                }
                line_items.append(LineItemDetail.model_validate(line_item_data))


    invoice_total = get_field_value("InvoiceTotal")
    sub_total = get_field_value("SubTotal")
    roundoff_value = None

    # Recalculate roundoff with the new, more accurate total_tax_value
    if all(isinstance(val, (int, float)) for val in [invoice_total, sub_total, total_tax_value]):
        roundoff_value = round(invoice_total - (sub_total + total_tax_value), 2)
    else:
        roundoff_value = get_field_value("RoundingAdjustment")

    # --- MODIFIED: Build a dictionary using aliases first ---
    invoice_data_dict = {
        "Invoice #": get_field_value("InvoiceId"),
        "Invoice Date": get_field_value("InvoiceDate"),
        "PO Number": get_field_value("PurchaseOrder"),
        "Payment Terms": get_field_value("PaymentTerm"),
        "Due Date": get_field_value("DueDate"),
        "Total Tax Amount": total_tax_value,
        "Total Invoice Amount": invoice_total,
        "Vendor Name": get_field_value("VendorName"),
        "Vendor Address": get_field_value("VendorAddress"),
        "Customer Name": get_field_value("CustomerName"),
        "Customer Address": get_field_value("CustomerAddress"),
        "Shipping Address": get_field_value("ShippingAddress"),
        "Billing Address": get_field_value("BillingAddress"),
        "Discount": get_field_value("TotalDiscount"),
        "Roundoff": roundoff_value,
        "Line Items": line_items, # Pass the list of Pydantic objects
        "Currency": invoice_currency
    }

    # Use model_validate to create the object from the dictionary, ensuring aliases are handled
    formatted_data = FormattedOutput.model_validate(invoice_data_dict)
    
    # Use .model_dump() for Pydantic v2
    logger.info(formatted_data.model_dump(by_alias=True)) # Use by_alias=True for logging
    
    return formatted_data