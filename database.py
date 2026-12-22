from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

import config

SQLALCHEMY_DATABASE_URL = config.DATABASE_URL
# Render, Heroku and some Neon snippets use "postgres://", which SQLAlchemy 2 no longer accepts.
if SQLALCHEMY_DATABASE_URL.startswith("postgres://"):
    SQLALCHEMY_DATABASE_URL = "postgresql://" + SQLALCHEMY_DATABASE_URL[len("postgres://"):]

IS_SQLITE = SQLALCHEMY_DATABASE_URL.startswith("sqlite")
connect_args = {"check_same_thread": False} if IS_SQLITE else {}
# pool_pre_ping: serverless Postgres (Neon) closes idle connections; check before use.
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args=connect_args, pool_pre_ping=not IS_SQLITE)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def init_db():
    """Creates the tables in the database."""
    Base.metadata.create_all(bind=engine)

def get_db():
    """Opens a database session for FastAPI and closes it when done."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()