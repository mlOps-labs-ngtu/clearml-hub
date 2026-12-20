import json
import mimetypes
import re
import urllib.parse

from botocore.exceptions import ClientError
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.status import (
    HTTP_206_PARTIAL_CONTENT,
    HTTP_404_NOT_FOUND,
    HTTP_413_CONTENT_TOO_LARGE,
    HTTP_416_RANGE_NOT_SATISFIABLE,
)

from redis import StrictRedis

from auth import AuthHandler
from s3store import S3Store
from settings import Settings


_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


def _parse_byte_range(header: str | None) -> tuple[int, int] | None:
    """Парсинг заголовка Range вида ``bytes=start-end`` / ``bytes=start-`` / ``bytes=-suffix``.

    Возвращает (start, end) включительно либо None, если заголовок
    непарсящийся — в этом случае Range игнорируется и отдаётся весь объект.
    """
    if not header:
        return None
    match = _RANGE_RE.match(header.strip())
    if not match:
        return None
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return None  # "bytes=-" — без suffix, невалидно
    if start_s:
        start = int(start_s)
        end = int(end_s) if end_s else None
        return start, end  # end=None означает "до конца" — резолвится по Content-Length
    # bytes=-suffix: последние `suffix` байт; start резолвится по Content-Length
    return -int(end_s), None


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

    ``auth`` — AuthHandler (Task 6) или None; при None авторизация отключена
    (все маршруты открыты).
    """
    app = FastAPI(title="clearml-s3-gateway")

    if auth is None and settings.auth_enabled:
        # Продакшн-путь: handler строится здесь со своим redis-клиентом.
        auth = AuthHandler(
            settings,
            StrictRedis(
                host=settings.redis_host,
                port=settings.redis_port,
                password=settings.redis_password,
            ),
        )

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
        if auth is not None:
            # validate блокирующий (redis/HTTP) — не блокируем event loop.
            await run_in_threadpool(auth.validate, request)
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
    async def ping(request: Request) -> Response:
        # Как в оригинале ping(): валидируем только если токен-present.
        if auth is not None and auth.get_token(request):
            await run_in_threadpool(auth.validate, request)
        return Response(content="OK", status_code=200, media_type="text/plain")

    @app.get("/{path:path}")
    async def download(request: Request, path: str) -> Response:
        if auth is not None:
            await run_in_threadpool(auth.validate, request)
        key = _normalize_key(path)
        if key is None:
            return JSONResponse(
                status_code=HTTP_404_NOT_FOUND,
                content="Not Found",
            )
        head = store.head(key)
        if head is None:
            return JSONResponse(
                status_code=HTTP_404_NOT_FOUND,
                content="Not Found",
            )
        content_length = int(head["content_length"])

        # Парсинг Range: непарсящийся заголовок игнорируем (200 целиком);
        # для bytes=start- и bytes=-suffix резолвим конец по Content-Length.
        byte_range: str | None = None
        status_code = 200
        range_spec = _parse_byte_range(request.headers.get("range"))
        if range_spec is not None:
            start, end = range_spec
            if start < 0:
                start = max(0, content_length + start)
                end = content_length - 1
            else:
                end = content_length - 1 if end is None else min(end, content_length - 1)
            if start > end or start >= content_length:
                return Response(
                    status_code=HTTP_416_RANGE_NOT_SATISFIABLE,
                    headers={"Content-Range": f"bytes */{content_length}"},
                )
            byte_range = f"bytes={start}-{end}"
            status_code = HTTP_206_PARTIAL_CONTENT

        try:
            body, headers = store.get(key, byte_range=byte_range)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code", "") == "InvalidRange":
                return Response(
                    status_code=HTTP_416_RANGE_NOT_SATISFIABLE,
                    headers={"Content-Range": f"bytes */{content_length}"},
                )
            raise

        # Как в оригинале fileserver: mimetype не угадываем для gzip-энкодинга.
        basename = key.rsplit("/", 1)[-1]
        mimetype, encoding = mimetypes.guess_type(basename)
        if encoding is not None:
            mimetype = None

        response_headers: dict[str, str] = {}
        if byte_range is not None and "Content-Length" in headers:
            response_headers["Content-Length"] = str(headers["Content-Length"])
            if "Content-Range" in headers:
                response_headers["Content-Range"] = headers["Content-Range"]
        else:
            response_headers["Content-Length"] = str(content_length)
        if settings.disable_browser_caching:
            response_headers.update(
                {"Pragma": "no-cache", "Cache-Control": "no-cache", "Expires": "0"}
            )
        else:
            response_headers["Cache-Control"] = (
                f"public, max-age={settings.cache_timeout_sec}"
            )
        if "download" in request.query_params:
            response_headers["Content-Disposition"] = (
                f'attachment; filename="{basename}"'
            )

        return StreamingResponse(
            body,
            status_code=status_code,
            headers=response_headers,
            media_type=mimetype,
        )

    @app.delete("/{path:path}")
    async def delete(request: Request, path: str) -> Response:
        if auth is not None:
            await run_in_threadpool(auth.validate, request)
        key = _normalize_key(path)
        if key is None:
            return JSONResponse(
                status_code=HTTP_404_NOT_FOUND,
                content="Not Found",
            )
        head = store.head(key)
        if head is None:
            # Как в оригинале: текст через abort(Response(...)).
            return Response(
                content=f"File {path} not found",
                status_code=HTTP_404_NOT_FOUND,
                media_type="text/plain",
            )
        store.delete(key)
        # Тело = JSON-строка пути (Content-Type: application/json).
        return Response(
            content=json.dumps(key),
            status_code=200,
            media_type="application/json",
        )

    @app.post("/delete_many")
    async def delete_many(request: Request) -> JSONResponse:
        if auth is not None:
            await run_in_threadpool(auth.validate, request)
        body = await request.json()
        files = body.get("files") or []
        deleted: dict[str, str] = {}
        errors: dict[str, str] = {}
        for raw_path in files:
            # Уринаём путь, как в оригинале batch_delete().
            path = urllib.parse.unquote_plus(raw_path)
            if not path.strip():
                errors[path] = "Empty path not allowed"
                continue
            # Traversal не раскрываем и ничего не удаляем.
            if any(part == ".." for part in path.split("/")):
                errors[path] = "Not found"
                continue
            if store.head(path) is not None:
                store.delete(path)
                deleted[path] = path
                continue
            # Каталог = префикс: удаляем все объекты по префиксу "path/".
            keys = store.list_prefix(f"{path}/")
            if keys:
                store.delete_keys(keys)
                deleted[path] = path
            else:
                errors[path] = "Not found"
        return JSONResponse({"deleted": deleted, "errors": errors}, status_code=200)

    return app
