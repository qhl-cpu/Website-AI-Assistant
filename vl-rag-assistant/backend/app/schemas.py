import re
from typing import List, Literal, Optional

from pydantic import UUID4, BaseModel, Field, field_validator, model_validator


MAX_CHAT_HISTORY_MESSAGES = 60
MAX_CHAT_HISTORY_CHARS = 60000


class ChatMessage(BaseModel):
    # Only user and assistant turns belong in client-provided conversation history.
    role: Literal["user", "assistant"]

    # Keep individual turns bounded so a public request cannot create an
    # unexpectedly large model prompt.
    content: str = Field(..., min_length=1, max_length=4000)

    @field_validator("content")
    @classmethod
    def normalize_content(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Message content cannot be blank.")

        return value


# Request body for the /chat endpoint.
# The frontend sends this when a user asks the assistant a question.
class ChatRequest(BaseModel):
    # User's message/question.
    # Required and limited to keep public requests within a reasonable size.
    message: str = Field(..., min_length=1, max_length=2000)

    # Optional ID for tracking one conversation session.
    session_id: Optional[str] = Field(default=None, max_length=128)
    # Independent random ID for aggregate counts. It is never used for follow-ups.
    analytics_id: UUID4 | None = None
    contact_status: Literal["available", "dismissed", "submitted"] = "available"
    # Whether the previous assistant reply actually included the follow-up action.
    follow_up_offered: bool = False

    # Knowledge revision used to produce the supplied conversation history.
    knowledge_version: Optional[str] = Field(default=None, max_length=64)

    # Completed turns from this session, oldest first. The current user message
    # stays in `message` and must not be repeated here.
    history: List[ChatMessage] = Field(
        default_factory=list,
        max_length=MAX_CHAT_HISTORY_MESSAGES,
    )

    @field_validator("message")
    @classmethod
    def normalize_message(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Message cannot be blank.")

        return value

    @model_validator(mode="after")
    def limit_total_history_size(self):
        total_chars = sum(len(message.content) for message in self.history)

        if total_chars > MAX_CHAT_HISTORY_CHARS:
            raise ValueError(
                "Conversation history is too large. Start a new conversation."
            )

        return self


# One source document/chunk used to support the generated answer.
class Source(BaseModel):
    # Unique source ID, usually the chunk_id from our processed data.
    source_id: str

    # Page title, such as "Botox" or "Sofwave".
    title: str

    # Original WordPress page URL.
    url: str

    # Optional section label, such as "overview", "procedure", or "faq".
    section_type: Optional[str] = None

    # Optional retrieval similarity score.
    score: Optional[float] = None


class InlineLink(BaseModel):
    # Start (inclusive) and end (exclusive) as Unicode code point offsets in answer.
    start: int
    end: int
    url: str


# Response body for the /chat endpoint.
# The backend returns this after generating an answer.
class ChatResponse(BaseModel):
    # Final answer shown to the user.
    answer: str

    # List of sources used to support the answer.
    sources: List[Source]

    inline_links: List[InlineLink] = Field(default_factory=list)
    knowledge_version: Optional[str] = None
    history_reset: bool = False
    request_contact: bool = False
    show_booking: bool = False


class FollowUpRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(default="", max_length=254)
    phone: str = Field(default="", max_length=40)
    consent: Literal[True]
    # A visitor can reopen the form after the previous conversation expires.
    history: List[ChatMessage] = Field(default_factory=list, max_length=MAX_CHAT_HISTORY_MESSAGES)

    @field_validator("session_id", "name", "email", "phone", mode="before")
    @classmethod
    def trim_fields(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        if value and not re.fullmatch(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+", value):
            raise ValueError("Enter a valid email address.")
        return value

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        if value and (not re.fullmatch(r"\+?[0-9\s().-]+", value)
                      or not 7 <= len(re.sub(r"\D", "", value)) <= 15):
            raise ValueError("Enter a valid phone number with 7 to 15 digits.")
        return value

    @model_validator(mode="after")
    def validate_follow_up(self):
        if not self.email and not self.phone:
            raise ValueError("Enter an email address or phone number.")
        if sum(len(message.content) for message in self.history) > MAX_CHAT_HISTORY_CHARS:
            raise ValueError("Conversation history is too large.")
        if self.history and not any(message.role == "user" for message in self.history):
            raise ValueError("A visitor message is required for a follow-up.")
        return self


class FollowUpResponse(BaseModel):
    saved: bool = True


# Request body for the /search endpoint.
# Used to test vector search directly without generating an AI answer.
class SearchRequest(BaseModel):
    # Search query. Required and limited to a reasonable public request size.
    query: str = Field(..., min_length=1, max_length=2000)

    # Number of search results to return.
    # Defaults to 8.
    # Must be between 1 and 20.
    top_k: int = Field(default=8, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def normalize_query(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Query cannot be blank.")

        return value


# One result returned by vector search.
class SearchResult(BaseModel):
    # Similarity score from vector search.
    score: float

    # Unique chunk ID from the processed chunk file/vector database.
    chunk_id: str

    # Source page title.
    title: str

    # Source page URL.
    url: str

    # Optional section label for the chunk.
    section_type: Optional[str] = None

    # Short text preview for debugging/search display.
    text_preview: str


# Response body for the /search endpoint.
class SearchResponse(BaseModel):
    # List of retrieved search results.
    results: List[SearchResult]
