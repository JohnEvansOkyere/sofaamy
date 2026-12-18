"""ORM models for the current Sofaamy product.

SQLite supports local operation; hosted environments use the same portable
model contract with PostgreSQL as described in the Architecture Blueprint.
"""
from datetime import datetime
from sqlalchemy import String, Integer, Float, DateTime, ForeignKey, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .database import Base


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(40))   # rep|supervisor|accounts|procurement|factory|qa|management
    phone: Mapped[str] = mapped_column(String(40), default="")


class Client(Base):
    __tablename__ = "clients"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    contact: Mapped[str] = mapped_column(String(120), default="")
    phone: Mapped[str] = mapped_column(String(40), default="")
    location: Mapped[str] = mapped_column(String(160), default="")
    type: Mapped[str] = mapped_column(String(20), default="company")
    jobs = relationship("Job", back_populates="client")
    projects = relationship("Project", back_populates="client")


class Lead(Base):
    """An enquiry before it becomes a client project.

    Its classification fields (source, project/product type, customer size,
    sales executive, city) are the dimensions the dashboard breaks down by,
    so they are recorded once here rather than re-entered for reporting.
    """
    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_number: Mapped[str] = mapped_column(String(30), unique=True)
    name: Mapped[str] = mapped_column(String(160))
    contact_name: Mapped[str] = mapped_column(String(120), default="")
    phone: Mapped[str] = mapped_column(String(40), default="")
    email: Mapped[str] = mapped_column(String(160), default="")
    site: Mapped[str] = mapped_column(String(200), default="")
    city: Mapped[str] = mapped_column(String(80), default="")
    source: Mapped[str] = mapped_column(String(60), default="")
    project_type: Mapped[str] = mapped_column(String(60), default="")
    product_type: Mapped[str] = mapped_column(String(60), default="")
    customer_size: Mapped[str] = mapped_column(String(40), default="")
    sales_executive: Mapped[str] = mapped_column(String(120), default="")
    estimated_value: Mapped[float] = mapped_column(Float, default=0.0)  # GHS
    stage: Mapped[str] = mapped_column(String(30), default="enquiry")
    lost_reason: Mapped[str] = mapped_column(String(160), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    expected_close: Mapped[str] = mapped_column(String(20), default="")
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), nullable=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    quoted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Material(Base):
    __tablename__ = "materials"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    category: Mapped[str] = mapped_column(String(40))
    unit: Mapped[str] = mapped_column(String(12))
    unit_price: Mapped[float] = mapped_column(Float, default=0.0)  # GHS
    stock: Mapped[float] = mapped_column(Float, default=0.0)
    reorder_level: Mapped[float] = mapped_column(Float, default=0.0)


class Project(Base):
    """A client project containing multiple independently quoted items."""
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_number: Mapped[str] = mapped_column(String(30), unique=True)
    name: Mapped[str] = mapped_column(String(160))
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), nullable=True)
    location: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(20), default="draft")
    product_family: Mapped[str] = mapped_column(String(30), default="frame")
    product_system: Mapped[str] = mapped_column(String(80), default="")
    workflow_status: Mapped[str] = mapped_column(
        String(40), default="measurement_received")
    extraction_method: Mapped[str] = mapped_column(String(20), default="manual")
    drawing_method: Mapped[str] = mapped_column(String(20), default="configurator")
    drawing_release_percent: Mapped[float] = mapped_column(Float, default=80.0)
    released_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    released_to_qc_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    released_to_qc_by: Mapped[str] = mapped_column(String(120), default="")
    released_to_technical_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    released_to_technical_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    client = relationship("Client", back_populates="projects")
    items = relationship("DesignRecord", back_populates="project")
    quotes = relationship("Quote", back_populates="project")
    jobs = relationship("Job", back_populates="project")
    extractions = relationship(
        "TechnicalExtraction", back_populates="project",
        cascade="all, delete-orphan")
    drawing_tasks = relationship(
        "DrawingTask", back_populates="project",
        cascade="all, delete-orphan")
    production_releases = relationship(
        "ProductionRelease", back_populates="project",
        cascade="all, delete-orphan")
    workflow_events = relationship(
        "WorkflowEvent", back_populates="project",
        cascade="all, delete-orphan")


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_number: Mapped[str] = mapped_column(String(30), unique=True)  # SOF-YYYY-NNN
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"))
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    product: Mapped[str] = mapped_column(String(120))
    stage: Mapped[str] = mapped_column(String(30), default="pending")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    paid: Mapped[str] = mapped_column(String(10), default="0%")
    value: Mapped[float] = mapped_column(Float, default=0.0)   # GHS contract value
    deposit_percent: Mapped[float] = mapped_column(Float, default=80.0)
    driver: Mapped[str] = mapped_column(String(80), default="")
    vehicle: Mapped[str] = mapped_column(String(40), default="")
    dn_number: Mapped[str] = mapped_column(String(30), default="")  # delivery note
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    client = relationship("Client", back_populates="jobs")
    project = relationship("Project", back_populates="jobs")
    quotes = relationship("Quote", back_populates="job")


class Payment(Base):
    """A payment received against a job — deposit / balance / other.
    The 50% deposit gate reads from here."""
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"))
    kind: Mapped[str] = mapped_column(String(20), default="deposit")   # deposit|balance|other
    method: Mapped[str] = mapped_column(String(20), default="momo")    # momo|bank|cash|cheque
    amount: Mapped[float] = mapped_column(Float, default=0.0)          # GHS
    ref: Mapped[str] = mapped_column(String(60), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Event(Base):
    """Activity log — every state change in the system, shown on the
    dashboard feed and each job's timeline."""
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"), nullable=True)
    who: Mapped[str] = mapped_column(String(80), default="System")
    kind: Mapped[str] = mapped_column(String(20), default="system")  # stage|payment|qc|dispatch|quote|stock|system
    note: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class QcCheck(Base):
    """Quality inspection at the QA stage — pass advances, rework holds."""
    __tablename__ = "qc_checks"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"))
    result: Mapped[str] = mapped_column(String(10))                  # pass|rework
    score: Mapped[int] = mapped_column(Integer, default=100)
    notes: Mapped[str] = mapped_column(String(300), default="")
    checklist: Mapped[str] = mapped_column(Text, default="[]")       # JSON list of {item, ok}
    inspector: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class StockMove(Base):
    """Inventory movement — negative = issued to a job, positive = received."""
    __tablename__ = "stock_moves"
    id: Mapped[int] = mapped_column(primary_key=True)
    material_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    delta: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(String(120), default="")
    job_number: Mapped[str] = mapped_column(String(30), default="")
    extraction_id: Mapped[int | None] = mapped_column(
        ForeignKey("technical_extractions.id"), nullable=True)
    extraction_revision: Mapped[int | None] = mapped_column(
        Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class DesignRecord(Base):
    """A saved configurator design — full JSON so it can be reopened,
    duplicated and re-used (EvA's saved templates)."""
    __tablename__ = "designs"
    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(60), default="")
    name: Mapped[str] = mapped_column(String(160))
    client_name: Mapped[str] = mapped_column(String(160), default="")
    qty: Mapped[int] = mapped_column(Integer, default=1)
    location: Mapped[str] = mapped_column(String(200), default="")
    total: Mapped[float] = mapped_column(Float, default=0.0)  # GHS grand total
    design_json: Mapped[str] = mapped_column(Text)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    project = relationship("Project", back_populates="items")
    quotes = relationship("Quote", back_populates="design")


class Quote(Base):
    __tablename__ = "quotes"
    id: Mapped[int] = mapped_column(primary_key=True)
    quote_number: Mapped[str] = mapped_column(String(30), unique=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"), nullable=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    design_id: Mapped[int | None] = mapped_column(ForeignKey("designs.id"), nullable=True)
    extraction_id: Mapped[int | None] = mapped_column(
        ForeignKey("technical_extractions.id"), nullable=True)
    # Extra approved extractions bundled into this quote beyond extraction_id
    # (JSON list of ids), for a project with several items whose materials are
    # combined into one client quote. Empty for a single-item quote.
    extra_extraction_ids: Mapped[str] = mapped_column(Text, default="[]")
    client_name: Mapped[str] = mapped_column(String(160))
    product: Mapped[str] = mapped_column(String(160))
    # design config (from the configurator)
    width_mm: Mapped[int] = mapped_column(Integer, default=0)
    height_mm: Mapped[int] = mapped_column(Integer, default=0)
    panels: Mapped[int] = mapped_column(Integer, default=1)
    opening: Mapped[str] = mapped_column(String(30), default="fixed")
    glass: Mapped[str] = mapped_column(String(30), default="clear")
    total: Mapped[float] = mapped_column(Float, default=0.0)  # GHS
    pricing_mode: Mapped[str] = mapped_column(String(10), default="auto")
    deposit_percent: Mapped[float] = mapped_column(Float, default=80.0)
    status: Mapped[str] = mapped_column(String(20), default="Draft")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    job = relationship("Job", back_populates="quotes")
    project = relationship("Project", back_populates="quotes")
    design = relationship("DesignRecord", back_populates="quotes")
    extraction = relationship("TechnicalExtraction", back_populates="quotes")


class TechnicalExtraction(Base):
    """A revision-controlled material take-off prepared before quotation.

    It is product-neutral: Frame, Frameless and Balustrade all use this record,
    while the method states whether the rows were generated, manual or hybrid.
    """
    __tablename__ = "technical_extractions"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    # Which project item (configurator design) this take-off is for. Null on
    # older records made before per-item scoping — those keep behaving as one
    # project-wide chain. A project with several items needs one independent
    # extraction chain per item, since each item is its own product/profile.
    design_id: Mapped[int | None] = mapped_column(
        ForeignKey("designs.id"), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    method: Mapped[str] = mapped_column(String(20), default="manual")
    recipe_status: Mapped[str] = mapped_column(String(20), default="manual")
    status: Mapped[str] = mapped_column(String(20), default="draft")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(80), default="")
    approved_by: Mapped[str] = mapped_column(String(80), default="")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    project = relationship("Project", back_populates="extractions")
    design = relationship("DesignRecord")
    items = relationship(
        "ExtractionItem", back_populates="extraction",
        cascade="all, delete-orphan")
    drawing_tasks = relationship("DrawingTask", back_populates="extraction")
    quotes = relationship("Quote", back_populates="extraction")


class ExtractionItem(Base):
    __tablename__ = "extraction_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    extraction_id: Mapped[int] = mapped_column(
        ForeignKey("technical_extractions.id"))
    code: Mapped[str] = mapped_column(String(60), default="")
    material: Mapped[str] = mapped_column(String(180))
    category: Mapped[str] = mapped_column(String(50), default="Material")
    quantity: Mapped[float] = mapped_column(Float, default=1.0)
    unit: Mapped[str] = mapped_column(String(20), default="pcs")
    unit_price: Mapped[float] = mapped_column(Float, default=0.0)
    source: Mapped[str] = mapped_column(String(20), default="manual")
    notes: Mapped[str] = mapped_column(String(240), default="")
    extraction = relationship("TechnicalExtraction", back_populates="items")


class DrawingTask(Base):
    """The handoff to either the built-in configurator or AutoCAD."""
    __tablename__ = "drawing_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    design_id: Mapped[int | None] = mapped_column(
        ForeignKey("designs.id"), nullable=True)
    extraction_id: Mapped[int | None] = mapped_column(
        ForeignKey("technical_extractions.id"), nullable=True)
    quote_id: Mapped[int | None] = mapped_column(
        ForeignKey("quotes.id"), nullable=True)
    method: Mapped[str] = mapped_column(String(20), default="configurator")
    status: Mapped[str] = mapped_column(String(30), default="assigned")
    assigned_to: Mapped[str] = mapped_column(String(100), default="")
    brief: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    project = relationship("Project", back_populates="drawing_tasks")
    design = relationship("DesignRecord")
    extraction = relationship("TechnicalExtraction", back_populates="drawing_tasks")
    revisions = relationship(
        "DrawingRevision", back_populates="task",
        cascade="all, delete-orphan")


class DrawingRevision(Base):
    """One immutable submission of client and/or factory drawing outputs."""
    __tablename__ = "drawing_revisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    drawing_task_id: Mapped[int] = mapped_column(ForeignKey("drawing_tasks.id"))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(30), default="under_review")
    notes: Mapped[str] = mapped_column(Text, default="")
    submitted_by: Mapped[str] = mapped_column(String(80), default="")
    approved_by: Mapped[str] = mapped_column(String(80), default="")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    task = relationship("DrawingTask", back_populates="revisions")
    files = relationship(
        "DrawingFile", back_populates="revision",
        cascade="all, delete-orphan")
    production_releases = relationship(
        "ProductionRelease", back_populates="drawing_revision")


class DrawingFile(Base):
    __tablename__ = "drawing_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    drawing_revision_id: Mapped[int] = mapped_column(
        ForeignKey("drawing_revisions.id"))
    kind: Mapped[str] = mapped_column(String(30))
    filename: Mapped[str] = mapped_column(String(180))
    stored_name: Mapped[str] = mapped_column(String(220), unique=True)
    content_type: Mapped[str] = mapped_column(String(100), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    checksum_sha256: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    revision = relationship("DrawingRevision", back_populates="files")


class ProductionRelease(Base):
    """Frozen factory authorization tied to one approved E/Q/R chain."""
    __tablename__ = "production_releases"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    design_id: Mapped[int | None] = mapped_column(
        ForeignKey("designs.id"), nullable=True)
    release_number: Mapped[str] = mapped_column(String(60), default="")
    status: Mapped[str] = mapped_column(String(20), default="current")
    extraction_id: Mapped[int | None] = mapped_column(
        ForeignKey("technical_extractions.id"), nullable=True)
    extraction_revision: Mapped[int | None] = mapped_column(
        Integer, nullable=True)
    quote_id: Mapped[int | None] = mapped_column(
        ForeignKey("quotes.id"), nullable=True)
    quotation_number: Mapped[str] = mapped_column(String(40), default="")
    drawing_revision_id: Mapped[int] = mapped_column(
        ForeignKey("drawing_revisions.id"))
    drawing_revision_number: Mapped[int | None] = mapped_column(
        Integer, nullable=True)
    file_manifest: Mapped[str] = mapped_column(Text, default="[]")
    released_by: Mapped[str] = mapped_column(String(80))
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    project = relationship("Project", back_populates="production_releases")
    design = relationship("DesignRecord")
    drawing_revision = relationship(
        "DrawingRevision", back_populates="production_releases")


class WorkflowEvent(Base):
    """Project-level audit trail before and alongside the factory Job."""
    __tablename__ = "workflow_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    who: Mapped[str] = mapped_column(String(80), default="System")
    kind: Mapped[str] = mapped_column(String(30), default="workflow")
    note: Mapped[str] = mapped_column(String(400), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    project = relationship("Project", back_populates="workflow_events")


# ── WhatsApp quote agent ────────────────────────────────────────────────────
# One conversation per customer WhatsApp number. Every inbound/outbound
# message is kept, and every agent proposal is an AgentDraft that a rep must
# approve before anything reaches the customer.

class WaConversation(Base):
    __tablename__ = "wa_conversations"
    id: Mapped[int] = mapped_column(primary_key=True)
    wa_id: Mapped[str] = mapped_column(String(40), unique=True)  # customer phone, E.164 digits
    profile_name: Mapped[str] = mapped_column(String(120), default="")
    # open | awaiting_rep | awaiting_customer | quoted | handoff | closed
    status: Mapped[str] = mapped_column(String(30), default="open")
    spec_json: Mapped[str] = mapped_column(Text, default="")  # latest extracted items
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id"), nullable=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    # coarse lock so two webhook deliveries never run the agents twice at once
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # a rep is handling this chat: the agent stays quiet until handed back
    agent_paused: Mapped[int] = mapped_column(Integer, default=0)
    paused_by: Mapped[str] = mapped_column(String(80), default="")
    # why a person is needed now; empty when nobody needs to act
    escalation: Mapped[str] = mapped_column(Text, default="")
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    messages = relationship("WaMessage", back_populates="conversation",
                            order_by="WaMessage.id")
    drafts = relationship("AgentDraft", back_populates="conversation",
                          order_by="AgentDraft.id")


class WaMessage(Base):
    __tablename__ = "wa_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("wa_conversations.id"))
    direction: Mapped[str] = mapped_column(String(4))  # in | out
    wa_message_id: Mapped[str | None] = mapped_column(String(120), unique=True, nullable=True)
    kind: Mapped[str] = mapped_column(String(20), default="text")  # text|image|document|audio|other
    text: Mapped[str] = mapped_column(Text, default="")
    media_mime: Mapped[str] = mapped_column(String(80), default="")
    media_b64: Mapped[str] = mapped_column(Text, default="")
    processed: Mapped[int] = mapped_column(Integer, default=0)  # 1 once the agents have read it
    sent_by: Mapped[str] = mapped_column(String(80), default="")  # rep name for outbound
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    conversation = relationship("WaConversation", back_populates="messages")


class AgentDraft(Base):
    __tablename__ = "agent_drafts"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("wa_conversations.id"))
    kind: Mapped[str] = mapped_column(String(20))  # ask_details | quote | handoff | reply
    # pending | sent | rejected | superseded | send_failed
    status: Mapped[str] = mapped_column(String(20), default="pending")
    message: Mapped[str] = mapped_column(Text, default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")  # items, totals, agent trace
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    needs_attention: Mapped[int] = mapped_column(Integer, default=0)
    reviewed_by: Mapped[str] = mapped_column(String(80), default="")
    review_note: Mapped[str] = mapped_column(Text, default="")
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    conversation = relationship("WaConversation", back_populates="drafts")
