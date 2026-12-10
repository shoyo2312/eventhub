"""One error body for the whole API (docs/api.md section 1.1)."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException

_HTTP_CODES = {
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    503: "SERVICE_UNAVAILABLE",
}


class AppError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details
        self.headers = headers


def not_found(what: str = "Resource") -> AppError:
    return AppError(404, "NOT_FOUND", f"{what} not found.")


def forbidden(message: str = "You are not allowed to do this.") -> AppError:
    return AppError(403, "FORBIDDEN", message)


def invalid_state(message: str) -> AppError:
    return AppError(409, "INVALID_STATE", message)


def validation_error(message: str, fields: list[dict[str, Any]] | None = None) -> AppError:
    return AppError(422, "VALIDATION_ERROR", message, {"fields": fields or []})


def idempotency_key_reused() -> AppError:
    return validation_error(
        "This Idempotency-Key was already used for a different request.",
        [{"loc": ["header", "Idempotency-Key"], "message": "already used"}],
    )


def _body(code: str, message: str, details: dict[str, Any] | None = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {"error": error}


def install(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        body = _body(exc.code, exc.message, exc.details)
        return JSONResponse(body, status_code=exc.status, headers=exc.headers)

    @app.exception_handler(RedisError)
    async def _redis_down(_: Request, exc: RedisError) -> JSONResponse:
        # Only the waiting room needs Redis; caching and rate limits carry on without it.
        body = _body("SERVICE_UNAVAILABLE", "The waiting room is unavailable. Please try again.")
        return JSONResponse(body, status_code=503)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [{"loc": [str(p) for p in e["loc"]], "message": e["msg"]} for e in exc.errors()]
        body = _body("VALIDATION_ERROR", "Request is invalid.", {"fields": fields})
        return JSONResponse(body, status_code=422)

    @app.exception_handler(HTTPException)
    async def _http(_: Request, exc: HTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, "ERROR")
        return JSONResponse(
            _body(code, str(exc.detail)), status_code=exc.status_code, headers=exc.headers
        )

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        # Starlette still re-raises afterwards, so the server logs the traceback.
        body = _body("INTERNAL_ERROR", "Something went wrong on our side. Please try again.")
        return JSONResponse(body, status_code=500)
