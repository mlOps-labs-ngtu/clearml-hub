import uvicorn

from routes import create_app
from s3store import S3Store
from settings import Settings


def build_app() -> object:
    """Собирает приложение FastAPI.

    ``auth`` пока не существует (Task 6) — передаём None.
    """
    settings = Settings()
    store = S3Store(settings)
    return create_app(settings, store, auth=None)


if __name__ == "__main__":
    settings = Settings()
    store = S3Store(settings)
    if settings.s3_ensure_bucket:
        store.ensure_bucket()
    uvicorn.run(create_app(settings, store, auth=None), host=settings.host, port=settings.port)
