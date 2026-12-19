from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator
import html
import ipaddress
import json
import logging
import socket
import crawler
import os
from pathlib import Path
from urllib.parse import urlparse
from providers import get_providers_catalog, verify_api_key
from dotenv import load_dotenv

# Load the single repo-root .env regardless of the working directory.
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logger = logging.getLogger("visuallens")

_SSRF_ERROR = "Requests to private or reserved addresses are not allowed"


def _is_blocked_ip(ip_str: str) -> bool:
    """True if the address is private, loopback, reserved, or link-local."""
    ip = ipaddress.ip_address(ip_str)
    return ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local


def _check_ssrf(url: str) -> None:
    """Raise ValueError if the URL's host is, or resolves to, a private/reserved address.

    Covers both IP literals and domain names. Resolving the hostname and checking
    every returned address defends against DNS-rebinding to internal or
    cloud-metadata endpoints.
    """
    host = (urlparse(url).hostname or "").strip()
    if not host:
        raise ValueError("Invalid URL: missing host")

    # IP literal supplied directly.
    try:
        if _is_blocked_ip(host):
            raise ValueError(_SSRF_ERROR)
        return
    except ValueError as exc:
        if _SSRF_ERROR in str(exc):
            raise
        # Not an IP literal — fall through to hostname resolution.

    # localhost and its subdomains never reach DNS but must still be blocked.
    lowered = host.lower()
    if lowered == "localhost" or lowered.endswith(".localhost"):
        raise ValueError(_SSRF_ERROR)

    try:
        resolved = socket.getaddrinfo(host, None)
    except socket.gaierror:
        # Unresolvable host — let the browser surface the failure naturally.
        return
    for info in resolved:
        if _is_blocked_ip(info[4][0]):
            raise ValueError(_SSRF_ERROR)


app = FastAPI(
    title="VisualLens API",
    description="AI-powered Visual Regression Testing Agent",
    version="0.1.0",
)

_allowed_origins_raw = os.environ.get("ALLOWED_ORIGINS", "http://localhost:3000")
_allowed_origins = [o.strip() for o in _allowed_origins_raw.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Requested-With"],
)

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


os.makedirs("static/screenshots", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

class AuthRequest(BaseModel):
    url: str
    browser_type: str = "chromium"

    @field_validator("url")
    @classmethod
    def url_must_be_http(cls, v: str) -> str:
        v = v.strip()
        if not v.startswith(("http://", "https://")):
            v = f"https://{v}"
        _check_ssrf(v)
        return v

class VerifyKeyRequest(BaseModel):
    provider_id: str
    api_key: str

class CrawlRequest(BaseModel):
    url: str
    max_pages: int = 5
    target_browser: str = "all"
    provider_id: str = ""
    api_key: str = ""
    model_id: str = ""

    @field_validator("url")
    @classmethod
    def url_must_be_http(cls, v: str) -> str:
        v = v.strip()
        if not v.startswith(("http://", "https://")):
            v = f"https://{v}"
        _check_ssrf(v)
        return v

    @field_validator("max_pages")
    @classmethod
    def clamp_max_pages(cls, v: int) -> int:
        return max(1, min(v, 50))

_ROOT_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VisualLens API</title>
<style>
  :root {{ color-scheme: light dark; --bg: #f8fafc; --card: #ffffff; --fg: #0f172a;
          --muted: #64748b; --border: #e2e8f0; --accent: #4f46e5; --ok: #16a34a; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg: #0b1120; --card: #111827; --fg: #e5e7eb; --muted: #94a3b8;
            --border: #1f2937; --accent: #818cf8; --ok: #4ade80; }}
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px;
         background: var(--bg); color: var(--fg);
         font: 15px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }}
  main {{ width: 100%; max-width: 420px; background: var(--card); border: 1px solid var(--border);
         border-radius: 12px; padding: 28px; }}
  h1 {{ margin: 0 0 4px; font-size: 20px; font-weight: 600; }}
  p {{ margin: 0; color: var(--muted); }}
  .status {{ display: inline-flex; align-items: center; gap: 8px; margin: 20px 0;
            font-size: 13px; color: var(--muted); }}
  .dot {{ width: 8px; height: 8px; border-radius: 50%; background: var(--ok); }}
  nav {{ display: flex; gap: 12px; }}
  a {{ flex: 1; text-align: center; padding: 9px 12px; border-radius: 8px; text-decoration: none;
      font-weight: 500; border: 1px solid var(--border); color: var(--fg); }}
  a.primary {{ background: var(--accent); border-color: var(--accent); color: #fff; }}
  a:hover {{ opacity: .9; }}
</style>
</head>
<body>
<main>
  <h1>VisualLens API</h1>
  <p>Backend for AI-powered visual error detection.</p>
  <div class="status"><span class="dot"></span>Running &middot; v{version}</div>
  <nav>
    <a class="primary" href="{app_url}">Open app</a>
    <a href="/docs">API docs</a>
  </nav>
</main>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def read_root() -> str:
    app_url = _allowed_origins[0] if _allowed_origins else "http://localhost:3000"
    return _ROOT_PAGE.format(version=html.escape(app.version), app_url=html.escape(app_url, quote=True))

@app.get("/api/providers")
def get_providers():
    """Return the full provider catalog with vision models."""
    return get_providers_catalog()

@app.post("/api/providers/verify")
async def verify_provider_key(req: VerifyKeyRequest):
    """Verify an API key against a provider."""
    result = await verify_api_key(req.provider_id, req.api_key)
    return result

@app.post("/api/auth/start")
async def start_interactive_auth(req: AuthRequest):
    result = await crawler.launch_interactive_login(req.url, req.browser_type)
    return result

@app.post("/api/crawl/start")
async def start_crawl(req: CrawlRequest):
    result = await crawler.run_headless_crawler(
        req.url, req.max_pages, req.target_browser, req.model_id, req.api_key
    )
    return result

@app.post("/api/crawl/stream")
async def stream_crawl(req: CrawlRequest):
    async def event_generator():
        try:
            async for result in crawler.stream_headless_crawler(
                req.url, req.max_pages, req.target_browser, req.model_id, req.api_key
            ):
                yield f"data: {json.dumps(result)}\n\n"
        except Exception as e:
            logger.error("Crawl stream failed: %s", e, exc_info=True)
            error_payload = {
                "status": "error",
                "browser": "unknown",
                "error": "An error occurred during crawling. See backend logs for details.",
            }
            yield f"data: {json.dumps(error_payload)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
