"""Versioned knowledge document storage.

The File row continues to own the uploaded bytes (the authoritative original).
These tables add immutable version history, explicit attachment relations,
per-knowledge index state and idempotent update records without changing the
existing upload or knowledge-file contracts.
"""

from __future__ import annotations

from open_webui.internal.db import Base
from sqlalchemy import BigInteger, Column, ForeignKey, Index, Integer, Text, UniqueConstraint


class KnowledgeDocument(Base):
    __tablename__ = 'knowledge_document'

    file_id = Column(Text, ForeignKey('file.id', ondelete='CASCADE'), primary_key=True)
    current_version = Column(Text, nullable=True)
    source_hash = Column(Text, nullable=True)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)


class KnowledgeDocumentVersion(Base):
    __tablename__ = 'knowledge_document_version'

    id = Column(Text, primary_key=True)
    file_id = Column(Text, ForeignKey('file.id', ondelete='CASCADE'), nullable=False)
    version = Column(Text, nullable=False)
    content = Column(Text, nullable=False)
    content_sha256 = Column(Text, nullable=False)
    source = Column(Text, nullable=True)
    created_at = Column(BigInteger, nullable=False)

    __table_args__ = (
        UniqueConstraint('file_id', 'version', name='uq_knowledge_document_version_file_version'),
        Index('ix_knowledge_document_version_file_id', 'file_id'),
    )


class KnowledgeDocumentAttachment(Base):
    __tablename__ = 'knowledge_document_attachment'

    id = Column(Text, primary_key=True)
    file_id = Column(Text, ForeignKey('file.id', ondelete='CASCADE'), nullable=False)
    knowledge_id = Column(Text, ForeignKey('knowledge.id', ondelete='CASCADE'), nullable=False)
    version = Column(Text, nullable=False)
    ref = Column(Text, nullable=False)
    target_file_id = Column(Text, nullable=True)
    alt = Column(Text, nullable=True)
    status = Column(Text, nullable=False)
    ordinal = Column(Integer, nullable=False, default=0)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)

    __table_args__ = (
        Index('ix_knowledge_document_attachment_file_knowledge', 'file_id', 'knowledge_id'),
        Index('ix_knowledge_document_attachment_target', 'target_file_id'),
        Index('ix_knowledge_document_attachment_knowledge', 'knowledge_id'),
    )


class KnowledgeDocumentIndex(Base):
    __tablename__ = 'knowledge_document_index'

    id = Column(Text, primary_key=True)
    file_id = Column(Text, ForeignKey('file.id', ondelete='CASCADE'), nullable=False)
    knowledge_id = Column(Text, ForeignKey('knowledge.id', ondelete='CASCADE'), nullable=False)
    version = Column(Text, nullable=True)
    state = Column(Text, nullable=False)
    error = Column(Text, nullable=True)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)

    __table_args__ = (
        UniqueConstraint('file_id', 'knowledge_id', name='uq_knowledge_document_index_file_knowledge'),
        Index('ix_knowledge_document_index_file_id', 'file_id'),
        Index('ix_knowledge_document_index_knowledge_id', 'knowledge_id'),
    )


class KnowledgeDocumentUpdate(Base):
    __tablename__ = 'knowledge_document_update'

    id = Column(Text, primary_key=True)
    file_id = Column(Text, ForeignKey('file.id', ondelete='CASCADE'), nullable=False)
    knowledge_id = Column(Text, nullable=False)
    request_id = Column(Text, nullable=False)
    expected_version = Column(Text, nullable=False)
    content_sha256 = Column(Text, nullable=False)
    result_version = Column(Text, nullable=False)
    created_at = Column(BigInteger, nullable=False)

    __table_args__ = (
        UniqueConstraint('file_id', 'request_id', name='uq_knowledge_document_update_file_request'),
        Index('ix_knowledge_document_update_file_id', 'file_id'),
    )
