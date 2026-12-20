import uvicorn
from fastapi import FastAPI

from routes import create_app
from s3store import S3Store
from settings import Settings


def build_app() -> tuple[FastAPI, Settings]:
    """Собирает приложение FastAPI и настройки.

    AuthHandler строится внутри create_app при settings.auth_enabled (Task 6).
    """
    settings = Settings()
    store = S3Store(settings)
    if settings.s3_ensure_bucket:
        store.ensure_bucket()
    app = create_app(settings, store)
    return app, settings


if __name__ == "__main__":
    app, settings = build_app()
    uvicorn.run(app, host=settings.host, port=settings.port)
