import json
import logging
from dataclasses import asdict, dataclass
from hashlib import sha256

from fastapi import HTTPException, Request

from clearml.backend_api import Session

from settings import Settings

log = logging.getLogger(__name__)

# Путь импорта Session отличается от оригинального fileserver
# (clearml_agent.backend_api.Session): пакет clearml_agent отдельно не
# устанавливается, Session живёт в пакете clearml.


@dataclass
class TokenInfo:
    company: str
    user: str | None


class FileserverSession(Session):
    @property
    def client(self):
        return "fileserver"

    @client.setter
    def client(self, _):
        # do not allow the base class to override the client
        pass


class AuthHandler:
    """Эмуляция авторизации fileserver: Bearer/cookie + redis-кэш + apiserver."""

    def __init__(self, settings: Settings, redis_client):
        self.settings = settings
        self.redis = redis_client

    def _make_session(self):
        # Создаётся лениво один раз на токен-проверку; выделен ради моков.
        return FileserverSession(
            api_key=self.settings.service_user_key,
            secret_key=self.settings.service_secret_key,
            host=self.settings.api_server_host,
            initialize_logging=False,
        )

    def _validate_and_get_token_info(self, token: str) -> TokenInfo:
        token_hash = sha256(token.encode()).hexdigest() if len(token) > 256 else token
        key = f"token_{token_hash}"
        token_data = self.redis.get(key)
        if token_data:
            return TokenInfo(**json.loads(token_data))

        try:
            res = self._make_session().send_request(
                service="auth", action="validate_token", json={"token": token}
            )

            if res.status_code == 500:
                log.error("Error validating token")
                raise HTTPException(
                    status_code=500,
                    detail=f"Internal error (status={res.status_code})",
                )
            elif res.status_code != 200:
                log.error("Error validating token")
                raise HTTPException(status_code=res.status_code)

            data = res.json()["data"]
            if not data["valid"]:
                log.error(f"Error validating token: {data.get('msg')}")
                raise HTTPException(status_code=401, detail=data.get("msg"))

            info = TokenInfo(
                company=data.get("company", "unknown"),
                user=data.get("user"),
            )

            self.redis.setex(
                key,
                self.settings.auth_tokens_cache_threshold_sec,
                json.dumps(asdict(info)),
            )

            return info

        except HTTPException:
            raise
        except Exception:
            log.exception("Failed decoding token")
            raise HTTPException(status_code=500)

    def validate(self, request: Request) -> None:
        token = self.get_token(request)
        if not token:
            log.error("Error getting token")
            raise HTTPException(status_code=401)

        self._validate_and_get_token_info(token)

    def get_token(self, request: Request) -> str | None:
        auth_header = request.headers.get("Authorization")
        if auth_header:
            if not auth_header.startswith("Bearer "):
                log.error("Only bearer token authorization is supported")
                raise HTTPException(
                    status_code=401,
                    detail="Only bearer token authorization is supported",
                )
            token = auth_header.partition(" ")[2]
            return token

        for cookie_name in self.settings.auth_cookie_names:
            cookie = request.cookies.get(cookie_name)
            if not cookie:
                continue
            return cookie

        return None
