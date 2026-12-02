"""The agreed HTTP JSON envelope, without freezing a business error dictionary."""

from collections.abc import Mapping
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from app.core.i18n import i18n


class _BaseJSONResponse(JSONResponse):
    default_success: bool = False
    default_status_code: int = 200
    default_msg: str = ""

    def __init__(
        self,
        data: Any = None,
        msg: str | None = None,
        code: int | None = None,
        *,
        status_code: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        http_status = self.default_status_code if status_code is None else status_code
        self.success = self.default_success
        self.code = http_status if code is None else code
        source = self.default_msg if msg is None else msg
        self.msg = i18n.message(source)
        self.log_reason = source if not self.success and i18n.source_key(source) else None
        self.data = data
        payload: dict[str, Any] = {
            "success": self.success,
            "code": self.code,
            "msg": self.msg,
        }
        if data is not None:
            payload["data"] = jsonable_encoder(data)
        super().__init__(content=payload, status_code=http_status, headers=headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.success:
            state = scope.setdefault("state", {})
            state["http_error_code"] = self.code
            if self.log_reason is not None:
                state["http_error_reason"] = self.log_reason
        await super().__call__(scope, receive, send)


class JSONResponseSuccess(_BaseJSONResponse):
    default_success = True
    default_status_code = 200
    default_msg = "请求成功"


class JSONResponseFail(_BaseJSONResponse):
    default_status_code = 400
    default_msg = "请求失败"


class JSONResponseError(_BaseJSONResponse):
    default_status_code = 500
    default_msg = "处理失败"
