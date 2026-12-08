"""US Land Acquisitions agent.

Deterministic GIS/buy-box filtering of vacant-land parcels, a Florida
county liquidity scanner, and a Google Sheets handoff. All numbers and
filters are deterministic; the LLM only reads listing notes.
"""
from .router import router

__all__ = ["router"]
