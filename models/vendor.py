"""The validated vendor contract handed to the sink."""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


class VendorProfile(BaseModel):
    """A normalized vendor (seller), as built by ``pipeline.normalization``."""

    vendor_id: str = Field(min_length=1, description="Marketplace seller ID")
    name: str = Field(min_length=1, description="Display or legal name")
    url: Optional[str] = Field(default=None, description="Seller page URL")
    cnpj: Optional[str] = Field(default=None, description="Brazilian company ID, as shown")
    storefront_url: Optional[str] = None
    extracted_phones: List[str] = Field(default_factory=list, description="E.164 phones")
    extracted_emails: List[str] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("extracted_phones", "extracted_emails")
    @classmethod
    def _unique(cls, values: List[str]) -> List[str]:
        return list(dict.fromkeys(value for value in values if value))
