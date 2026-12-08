"""R10F1 read-only Research Lab status endpoint.

SECURITY: This router MUST be included with Depends(require_bounty_access)
in core/src/main.py. It never directly accesses Docker or elevates privileges.
"""
from fastapi import APIRouter
from core.bounty_catalog.research_lab_status_r10f1 import read_snapshot

router = APIRouter(prefix="/api/bounty-agent/research-lab", tags=["Bounty Research Lab"])


@router.get("/status")
def status() -> dict:
    return read_snapshot()
