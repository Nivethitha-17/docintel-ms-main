from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class LineItemDetail(BaseModel):
    """Represents a single line item from the invoice, matching the Excel columns."""
    item: Optional[str] = Field(None, alias="Item")
    description: Optional[str] = Field(None, alias="Description")
    quantity: Optional[float] = Field(None, alias="Quantity")
    unitPrice: Optional[float] = Field(None, alias="Unit Price")
    totalPrice: Optional[float] = Field(None, alias="Total Price")
    tax: Optional[float] = Field(None, alias="Tax")

class FormattedOutput(BaseModel):
    """The final, structured output matching the user's required format."""
    invoiceNumber: Optional[str] = Field(None, alias="Invoice #")
    invoiceDate: Optional[str] = Field(None, alias="Invoice Date")
    poNumber: Optional[str] = Field(None, alias="PO Number")
    paymentTerms: Optional[str] = Field(None, alias="Payment Terms")
    dueDate: Optional[str] = Field(None, alias="Due Date")
    totalInvoiceAmount: Optional[float] = Field(None, alias="Total Invoice Amount")
    vendorName: Optional[str] = Field(None, alias="Vendor Name")
    vendorAddress: Optional[str] = Field(None, alias="Vendor Address")
    customerName: Optional[str] = Field(None, alias="Customer Name")
    customerAddress: Optional[str] = Field(None, alias="Customer Address")
    shippingAddress: Optional[str] = Field(None, alias="Shipping Address")
    billingAddress: Optional[str] = Field(None, alias="Billing Address")
    totalTaxAmount: Optional[float] = Field(None, alias="Total Tax Amount")
    discount: Optional[float] = Field(None, alias="Discount")
    roundoff: Optional[float] = Field(None, alias="Roundoff")
    invoiceCurrency: Optional[str] = Field(None, alias="Currency")
    lineItems: List[LineItemDetail] = Field(..., alias="Line Items")
    

class AnalysisResponse(BaseModel):
    """The complete response sent back to the frontend."""
    errorMessage: Optional[str] = None
    formattedData: Optional[FormattedOutput] = None
    visualizationData: Dict[str, Any]

class BasicAuthRequest(BaseModel):
    user_name: str
    password: str
    