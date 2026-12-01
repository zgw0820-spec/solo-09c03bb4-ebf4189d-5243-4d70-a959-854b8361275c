"""请求/响应模型与路径校验。"""
from __future__ import annotations

import re
from enum import Enum

from pydantic import BaseModel, field_validator

#: 管理 API 保留前缀，业务规则不得占用（否则与发布/查询接口冲突）。
RESERVED_PREFIX = "/__admin__"

_TEAM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_FORBIDDEN_PATH_CHARS = re.compile(r"[\s?#]")


class MatchType(str, Enum):
    exact = "exact"
    prefix = "prefix"


def validate_team(team: str) -> str:
    if not _TEAM_RE.match(team):
        raise ValueError(
            "team must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
        )
    return team


def validate_path(value: str) -> str:
    """规则路径规范：以 / 开头、无空段、无尾斜杠（根 / 除外）、不占用保留前缀。"""
    if not value.startswith("/"):
        raise ValueError("path must start with '/'")
    if len(value) > 1 and value.endswith("/"):
        raise ValueError("path must not end with '/' (except root '/')")
    if "//" in value:
        raise ValueError("path must not contain empty segments ('//')")
    if _FORBIDDEN_PATH_CHARS.search(value):
        raise ValueError("path must not contain whitespace, '?' or '#'")
    if value == RESERVED_PREFIX or value.startswith(RESERVED_PREFIX + "/"):
        raise ValueError(f"path range {RESERVED_PREFIX} is reserved for the admin API")
    return value


class RuleIn(BaseModel):
    """发布请求中的一条规则。"""

    path: str
    match: MatchType
    backend: str

    @field_validator("path")
    @classmethod
    def _path_ok(cls, v: str) -> str:
        return validate_path(v)

    @field_validator("backend")
    @classmethod
    def _backend_ok(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("backend must be a non-empty name")
        return v


class PublishRequest(BaseModel):
    """整组替换：空列表表示清空该团队的全部规则。"""

    rules: list[RuleIn]
