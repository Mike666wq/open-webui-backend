"""Durable work, a deployment-wide worker lease and committed vector generations."""

from open_webui.internal.db import Base
from sqlalchemy import BigInteger, Column, ForeignKey, Integer, Text


class Job(Base):
    __tablename__ = 'knowledge_index_job'
    job_id = Column(Text, primary_key=True)
    knowledge_id = Column(Text, nullable=False)
    user_id = Column(Text, nullable=False)
    active_key = Column(Text, unique=True)
    created = Column(BigInteger, nullable=False)
    status = Column(Text, nullable=False)
    total = Column(Integer, nullable=False)
    completed = Column(Integer, nullable=False, default=0)
    failed = Column(Integer, nullable=False, default=0)

    def public(self):
        return {k: getattr(self, k) for k in ('job_id', 'knowledge_id', 'status', 'total', 'completed', 'failed')}


class Item(Base):
    __tablename__ = 'knowledge_index_item'
    job_id = Column(Text, ForeignKey('knowledge_index_job.job_id', ondelete='CASCADE'), primary_key=True)
    file_id = Column(Text, primary_key=True)
    version = Column(Text, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    available = Column(BigInteger, nullable=False, default=0)


class Lease(Base):
    __tablename__ = 'knowledge_index_lease'
    id = Column(Integer, primary_key=True)
    token = Column(Text)
    until = Column(BigInteger, nullable=False)


class Generation(Base):
    __tablename__ = 'knowledge_index_generation'
    collection = Column(Text, primary_key=True)
    file_id = Column(Text, primary_key=True)
    token = Column(Text, nullable=False)
