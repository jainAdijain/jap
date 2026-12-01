from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class ResumeRef(BaseModel):
    id: UUID
    original_name: str
    uploaded_at: datetime


class FrozenJd(BaseModel):
    """The JD as it was when the attempt started (G5)."""

    title: str
    text: str
    posting_url: str
    source: str
    captured_at: datetime | None


class FieldOut(BaseModel):
    key: str
    label: str
    type: str
    required: bool
    options: list[str]
    max_chars: int | None
    # Where the value came from: profile:<field>, resume, answer_bank, drafted, you, or ""
    filled_from: str
    value: str


class PendingOut(BaseModel):
    """A question only I can answer (Needs input, U15)."""

    key: str
    label: str
    reason: str
    options: list[str] = []
    blocked: bool = False  # a CAPTCHA or a file: can't be answered here
    draft_failed: bool = False  # a free-text question the writer model couldn't draft
    finish: bool = False  # the picture puzzle: I finish the filled form on my computer (A7)


class ClaimOut(BaseModel):
    """One claim the letter makes about me and where the resume says it (C3)."""

    claim: str
    found: bool
    evidence: str


class CoverLetterOut(BaseModel):
    text: str
    words: int
    source: str  # generated (JAP wrote it) or you (I wrote or edited it)
    as_file: bool  # the form takes a file: the PDF is uploaded; else the text is pasted
    has_pdf: bool
    claims: list[ClaimOut]


class ApplicationOut(BaseModel):
    id: UUID
    listing_id: UUID
    status: str
    mode: str
    created_at: datetime
    updated_at: datetime
    resume: ResumeRef | None
    jd: FrozenJd | None
    fields: list[FieldOut]
    pending: list[PendingOut]
    cover_letter_text: str | None
    cover_letter: CoverLetterOut | None
    error: str | None
    review_reason: str | None = None  # why Automatic mode left it for me (A3)
    submitted_at: datetime | None
    email_sent_at: datetime | None
    has_screenshot: bool
    has_trace: bool
    # Failed after Submit was pressed, outcome unknown: Retry asks me to check first
    submit_pressed: bool = False
    # Finish now (A7): pressed and waiting for a computer's helper, or opened by it
    finish_requested_at: datetime | None = None
    finish_opened_at: datetime | None = None
    finish_helper_id: UUID | None = None


class LiveOut(BaseModel):
    """Finish now inside JAP (A7, PRD 1.44): the state of the job's live form."""

    state: Literal["none", "loading", "ready", "sent", "closed", "failed"]
    message: str
    width: int
    height: int
    seq: int


class LiveInput(BaseModel):
    """One pointer, wheel or key event from the panel, in the page's own pixels."""

    kind: Literal["down", "move", "up", "wheel", "key", "text"]
    x: float = 0
    y: float = 0
    dx: float = 0
    dy: float = 0
    key: str = Field(default="", max_length=20)
    text: str = Field(default="", max_length=500)


class FinishNowIn(BaseModel):
    """Which computer opens the form (A7, PRD 1.43); none means any connected one."""

    helper_id: UUID | None = None


class FinishHelperOut(BaseModel):
    """A computer that opens Finish now forms (A7, PRD 1.43). Never its key."""

    id: UUID
    name: str
    platform: str | None
    connected: bool
    last_seen_at: datetime | None
    created_at: datetime


class FinishHelperIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class FinishHelperAdded(FinishHelperOut):
    """Shown once, when the computer is added: its key and the commands that use it."""

    key: str
    api_url: str


class HelperJob(BaseModel):
    id: UUID
    company: str
    title: str


class HelperPoll(BaseModel):
    """What a computer's helper gets when it asks for work (api/helper.py)."""

    helper_id: UUID
    name: str
    ui_url: str
    open: list[HelperJob]


class HelperDoneIn(BaseModel):
    screenshot_png_base64: str | None = Field(default=None, max_length=20_000_000)


class AnswersIn(BaseModel):
    """Edited answers while Ready for review (C5), by field key."""

    answers: dict[str, str] = Field(default_factory=dict, max_length=200)
    # The cover letter, edited (C5); it replaces the letter in every cover letter field.
    cover_letter: str | None = Field(default=None, max_length=10_000)


class AnswerQuestionsIn(AnswersIn):
    """Answers to Needs input questions, and whether to keep them in the answer bank."""

    save_to_bank: bool = True


class RetryIn(BaseModel):
    """I checked the employer's site: the earlier Submit did not go through."""

    checked: bool = False


class ApplyQueued(BaseModel):
    listing_id: UUID
    queued: bool
