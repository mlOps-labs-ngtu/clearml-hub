from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import UploadFile
from starlette.status import HTTP_404_NOT_FOUND, HTTP_413_CONTENT_TOO_LARGE

from s3store import S3Store
from settings import Settings


def _normalize_key(name: str) -> str | None:
    """Нормализация имени поля multipart-формы до ключа S3.

    Ведёт себя как safe_join в оригинале fileserver: пустое имя или путь
    с компонентом ``..`` недопустимы — возвращаем None (404).
    """
    key = name.lstrip("/")
    if not key or any(part == ".." for part in key.split("/")):
        return None
    return key


def create_app(settings: Settings, store: S3Store, auth: object | None = None) -> FastAPI:
    """Фабрика приложения шлюза.

    ``auth`` — заглушка под AuthHandler из Task 6 (импортировать ещё нечего).
    """
    app = FastAPI(title="clearml-s3-gateway")

    @app.middleware("http")
    async def reject_content_encoding(request: Request, call_next):
        enc = request.headers.get("content-encoding")
        if enc:
            return Response(
                content=f"Content encoding is not supported ({enc})",
                status_code=415,
                media_type="text/plain",
            )
        return await call_next(request)

    @app.middleware("http")
    async def enforce_max_upload_size(request: Request, call_next):
        if settings.max_upload_size_mb > 0:
            limit = settings.max_upload_size_mb * 1024 * 1024
            content_length = request.headers.get("content-length")
            if content_length is not None and int(content_length) > limit:
                return Response(status_code=HTTP_413_CONTENT_TOO_LARGE)
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins.split(","),
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.post("/")
    async def upload(request: Request) -> JSONResponse:
        form = await request.form()
        # Двухпроходная запись: сначала валидация всех ключей, затем запись,
        # чтобы traversal-поле не оставляло частичную запись в S3.
        items: list[tuple[str, UploadFile]] = []
        for field_name, value in form.multi_items():
            # В multipart-форме каждый элемент — UploadFile; str встречается
            # только в application/x-www-form-urlencoded — такие пропускаем.
            if not isinstance(value, UploadFile):
                continue
            key = _normalize_key(field_name)
            if key is None:
                return JSONResponse(
                    status_code=HTTP_404_NOT_FOUND,
                    content="Not Found",
                )
            items.append((key, value))
        keys: list[str] = []
        for key, value in items:
            store.put(key, value.file)
            keys.append(key)
        return JSONResponse(keys, status_code=200)

    @app.get("/")
    async def ping() -> Response:
        return Response(content="OK", status_code=200, media_type="text/plain")

    return app