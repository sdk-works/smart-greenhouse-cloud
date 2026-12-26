from urllib.parse import urlparse, unquote
from pathlib import PurePosixPath
from fastapi import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from app.core.config import settings
from app.core.platform_policy import current_principal


class PlatformMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if not settings.UNIFIED_PLATFORM_ENABLED:
            return await call_next(request)
        token = current_principal.set(None)
        try:
            path = request.url.path
            public = {"/api/v1/auth/login", "/api/v1/auth/init-admin"}
            # Ingestion has its separate machine secret, never a human session.
            machine = path == "/api/v1/camera-photos/ingest"
            if (path.startswith("/api/v1/") or path.startswith("/uploads/")) and path not in public and not machine:
                from app.api.auth import get_current_user
                authorization = request.headers.get("authorization")
                if not authorization and path.startswith(("/api/v1/images/", "/api/v1/camera-photos/", "/api/v1/photo-catalog/")):
                    query_token = request.query_params.get("token")
                    if query_token:
                        authorization = "Bearer " + query_token
                if request.method not in {"GET", "HEAD", "OPTIONS"} and not authorization:
                    if request.headers.get("x-platform") != "1" and request.headers.get("x-workbench") != "1":
                        raise HTTPException(403, "缺少请求校验头")
                    origin = request.headers.get("origin")
                    if origin and urlparse(origin).netloc != request.headers.get("host"):
                        raise HTTPException(403, "请求来源不匹配")
                user = await get_current_user(authorization=authorization, request=request)
                if path.startswith("/uploads/"):
                    user._platform_principal.require("images.read")
                    from app.core.database import AsyncSessionLocal
                    from app.models.models import Image
                    from sqlalchemy import select, or_
                    filename = PurePosixPath(unquote(path)).name
                    async with AsyncSessionLocal() as db:
                        images = (await db.execute(select(Image).where(or_(
                            Image.storage_url.endswith("/" + filename),
                            Image.thumbnail_url.endswith("/" + filename))))).scalars().all()
                    if not any(unquote(urlparse(u).path) == unquote(path) for image in images
                               for u in [image.storage_url, image.thumbnail_url] if u):
                        raise HTTPException(404, "图片不存在")
            return await call_next(request)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        finally:
            current_principal.reset(token)
