# routes/dashboard_routes.py
#
# FastAPI routes for the right-docked dashboard panel integration.
#
# Exposes:
#   GET /api/dashboards/config
#       JSON: {"enabled": bool, "panels": [{id, label, url, icon}, ...]}
#       Consumed by static/js/init.js to render the menu items and
#       wire up the iframe panels.
#
#   GET /api/dashboards/{panel_id}/popout
#       Redirects to the panel's external URL. Used by the panel
#       header's "Pop out" button as a fallback when iframe
#       embedding is blocked.
#
#   GET /api/dashboards/menu-html
#       HTML fragment containing the sidebar list items and icon-rail
#       buttons for every enabled panel. The fragment is designed to
#       be injected into the existing static index.html via a single
#       mount point. The fragment is empty when the feature is
#       disabled, so injecting it is a safe no-op.
from __future__ import annotations

import logging
from typing import List

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from src import dashboards

log = logging.getLogger("odysseus.routes.dashboards")

router = APIRouter(prefix="/api/dashboards", tags=["dashboards"])


@router.get("/config")
async def config() -> JSONResponse:
    """JSON description of every enabled panel. The front-end reads
    this on page load and renders the menu items dynamically."""
    return JSONResponse(
        {
            "enabled": dashboards.is_enabled(),
            "panels": dashboards.panels(),
        }
    )


@router.get("/{panel_id}/popout")
async def popout(panel_id: str) -> RedirectResponse:
    """Redirect to the panel's external URL. Useful when iframe
    embedding is blocked by the upstream service."""
    for p in dashboards.panels():
        if p["id"] == panel_id:
            return RedirectResponse(url=p["url"], status_code=307)
    raise HTTPException(status_code=404, detail="unknown panel")


@router.get("/menu-html", response_class=HTMLResponse)
async def menu_html(request: Request) -> HTMLResponse:
    """HTML fragment with the sidebar list items + icon-rail buttons
    for every enabled panel. Designed to be injected into static
    index.html at a single mount point — see static/index.html for
    where the mount lives."""
    if not dashboards.is_enabled():
        return HTMLResponse("")
    items: List[str] = []
    for p in dashboards.panels():
        pid = p["id"]
        label = p["label"]
        # Sidebar list item — matches the .list-item pattern used
        # by the rest of the Tools section. The click handler is
        # wired up in static/js/init.js.
        items.append(
            f'<div class="list-item" id="tool-{pid}-btn" '
            f'title="Open {label} on the right" role="button" '
            f'tabindex="0" aria-pressed="false" aria-expanded="false">'
            f'<span class="list-item-icon">{p["icon"]}</span>'
            f'<span class="list-item-label">{label}</span>'
            f"</div>"
        )
    # Icon rail button — only useful if the page actually has an
    # icon rail (it does, see static/index.html).
    rail: List[str] = []
    for p in dashboards.panels():
        pid = p["id"]
        label = p["label"]
        rail.append(
            f'<button class="icon-rail-btn" id="rail-{pid}" '
            f'title="{label} (opens in the right panel)" '
            f'aria-label="{label}" aria-pressed="false" aria-expanded="false">'
            f"{p['icon']}"
            f"</button>"
        )
    return HTMLResponse("\n".join(items) + "\n" + "\n".join(rail))


def setup_dashboard_routes() -> APIRouter:
    """Return the dashboard router. App calls
    `app.include_router(setup_dashboard_routes())`."""
    return router
