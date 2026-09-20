# _*_ coding : utf-8 _*_
"""外部系统适配层 (integration adapters).

目前包含:
    product_system   产品系统取数客户端 (http / file / mock)

这一层只负责"把外部数据拿回来", 不掺业务口径 —— 字段归一化在
tools/product_schema.py, 落库/审计在 tools/product_sync.py.
"""
from __future__ import annotations

from integrations.product_system import (          # noqa: F401
    BaseProductSystemClient,
    FileProductSystemClient,
    HttpProductSystemClient,
    MockProductSystemClient,
    ProductSystemError,
    create_client,
)

__all__ = [
    "BaseProductSystemClient", "HttpProductSystemClient",
    "FileProductSystemClient", "MockProductSystemClient",
    "ProductSystemError", "create_client",
]
