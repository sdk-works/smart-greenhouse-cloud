from sqlalchemy import Column, String, JSON, DateTime, ForeignKey
from sqlalchemy.sql import func
from app.core.database import Base


class PlatformAccess(Base):
    __tablename__ = "platform_user_access"
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    capabilities = Column(JSON, nullable=False, default=list)
    # NULL = all greenhouses within the account company, [] = none.
    greenhouse_ids = Column(JSON, nullable=True)
    ai_role = Column(String(24), nullable=False, default="employee")
    ai_domains = Column(JSON, nullable=False, default=list)
    updated_by = Column(String(36), ForeignKey("users.id"), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
