
from pydantic import BaseModel


class EmailRequest(BaseModel):
    recipients: list[str] | None = None
    subject: str | None = None


class EmailResponse(BaseModel):
    status: str
    recipients: list[str]
    delivered_via: str
    path: str | None = None
    message: str | None = None
