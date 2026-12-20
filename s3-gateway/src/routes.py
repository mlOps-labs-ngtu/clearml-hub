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

    Ведёт себя как safe_join в оригинале fileserver: путь с компонентом
    ``..`` недопустим — возвращаем None (404). Пустое имя НЕ недопустимо:
    оригинал upload() пропускает его (``if not filename: continue``),
    что обрабатывается вызывающей стороной.
    """
    key = name.lstrip("/")
    if any(part == ".." for part in key.split("/")):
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
            # server-заголовок проставляем вручную: этот ранний return
            # выполняется ниже add_server_header в стеке middleware.
            return Response(
                content=f"Content encoding is not supported ({enc})",
                status_code=415,
                media_type="text/plain",
                headers={"server": "clearml"},
            )
        return await call_next(request)

    @app.middleware("http")
    async def enforce_max_upload_size(request: Request, call_next):
        if settings.max_upload_size_mb > 0:
            limit = settings.max_upload_size_mb * 1024 * 1024
            content_length = request.headers.get("content-length")
            if content_length is not None and int(content_length) > limit:
                # server-заголовок вручную: ранний return ниже
                # add_server_header в стеке middleware.
                return Response(status_code=HTTP_413_CONTENT_TOO_LARGE,
                                headers={"server": "clearml"})
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins.split(","),
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def add_server_header(request: Request, call_next):
        # Оригинал (after_request): server: clearml на каждом ответе.
        response = await call_next(request)
        response.headers["server"] = "clearml"
        return response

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
            # Оригинал upload(): `if not filename: continue` — пустое имя
            # поля пропускается молча, остальные файлы сохраняются.
            if not field_name:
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
            # put блокирующий (S3 I/O) — не блокируем event loop.
            await run_in_threadpool(store.put, key, value.file)
            keys.append(key)
        return JSONResponse(keys, status_code=200)

    @app.get("/")
    async def ping(request: Request) -> Response:
        # Как в оригинале ping(): валидируем только если токен-present.
        if auth is not None and auth.get_token(request):
            await run_in_threadpool(auth.validate, request)
        return Response(content="OK", status_code=200, media_type="text/plain")

    # GET + HEAD: клиент ClearML storage/helper.exists_file() делает
    # session.head(url); оригинальный Werkzeug-роут GET автоматом
    # обслуживает и HEAD (uvicorn/h11 скрывают тело для HEAD).
    @app.api_route("/{path:path}", methods=["GET", "HEAD"])
    async def download(request: Request, path: str) -> Response:
        if auth is not None:
            await run_in_threadpool(auth.validate, request)
        key = _normalize_key(path)
        if key is None:
            return JSONResponse(
                status_code=HTTP_404_NOT_FOUND,
                content="Not Found",
            )
        # head блокирующий (S3 I/O) — не блокируем event loop.
        head = await run_in_threadpool(store.head, key)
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

        # Тело тянем только для GET; HEAD отвечает статусом+заголовками.
        headers: dict = {}
        if request.method != "HEAD":
            try:
                body, headers = await run_in_threadpool(store.get, key, byte_range)
            except ClientError as e:
                if e.response.get("Error", {}).get("Code", "") == "InvalidRange":
                    return Response(
                        status_code=HTTP_416_RANGE_NOT_SATISFIABLE,
                        headers={"Content-Range": f"bytes */{content_length}"},
                    )
                raise

        # Как в оригинале download(): mimetype = octet-stream при gzip-
        # энцидинге; send_from_directory(mimetype=None) сам угадывает по
        # расширению и по умолчанию отдаёт application/octet-stream.
        basename = key.rsplit("/", 1)[-1]
        mimetype, encoding = mimetypes.guess_type(basename)
        if encoding is not None:
            mimetype = "application/octet-stream"
        elif mimetype is None:
            mimetype = "application/octet-stream"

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

        # HEAD: статус + заголовки, тело не отдаётся (exists_file клиента).
        if request.method == "HEAD":
            return Response(
                status_code=status_code,
                headers=response_headers,
                media_type=mimetype,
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
        # head/delete блокирующие (S3 I/O) — не блокируем event loop.
        head = await run_in_threadpool(store.head, key)
        if head is None:
            # Как в оригинале: текст через abort(Response(...)).
            return Response(
                content=f"File {path} not found",
                status_code=HTTP_404_NOT_FOUND,
                media_type="text/plain",
            )
        await run_in_threadpool(store.delete, key)
        # Оригинал: return json.dumps(str(path)) — сырой путь, не нормализованный.
        return Response(
            content=json.dumps(path),
            status_code=200,
            media_type="application/json",
        )

    @app.post("/delete_many")
    async def delete_many(request: Request) -> JSONResponse:
        if auth is not None:
            await run_in_threadpool(auth.validate, request)
        # Оригинал: get_json(force=True, silent=False); !body -> 400.
        try:
            body = await request.json()
        except Exception:
            return Response(
                content="Json payload is missing",
                status_code=400,
                media_type="text/plain",
            )
        if not body:
            return Response(
                content="Json payload is missing",
                status_code=400,
                media_type="text/plain",
            )
        files = body.get("files")
        # Оригинал: `if not files: abort(Response("files are missing", 400))`.
        # Плюс: files обязан быть списком (иначе итерация побайтовая / TypeError).
        if not files or not isinstance(files, list):
            return Response(
                content="files are missing",
                status_code=400,
                media_type="text/plain",
            )

        # Оригинал batch_delete(): deleted = {raw_file: unquoted_path},
        # errors = defaultdict(list), ключ — сообщение.
        deleted: dict[str, str] = {}
        errors: dict[str, list[str]] = {}

        def record_error(msg: str, file_: str) -> None:
            errors.setdefault(msg, []).append(file_)

        for file in files:
            path = urllib.parse.unquote_plus(file)
            if not path or not path.strip("/"):
                # Пустой путь — опасен (удаление всех данных компании).
                record_error("Empty path not allowed", file)
                continue
            # Traversal (safe_join -> None в оригинале) — как "Not found".
            if any(part == ".." for part in path.split("/")):
                record_error("Not found", file)
                continue
            # head/list/delete блокирующие (S3 I/O) — не блокируем event loop.
            head = await run_in_threadpool(store.head, path)
            if head is None:
                # Каталог = префикс: удаляем все объекты по префиксу "path/".
                keys = await run_in_threadpool(store.list_prefix, f"{path}/")
                if keys:
                    await run_in_threadpool(store.delete_keys, keys)
                    deleted[file] = str(path)
                    continue
                record_error("Not found", file)
                continue
            await run_in_threadpool(store.delete, path)
            deleted[file] = str(path)

        return JSONResponse({"deleted": deleted, "errors": errors}, status_code=200)

    return app
