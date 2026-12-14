"""Domain layer: framework-free business rules.

Modules in this package must not import FastAPI, SQLAlchemy, provider SDKs or
MCP libraries. They are pure Python and fully testable without network access.
"""
