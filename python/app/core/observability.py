"""统一配置应用日志，确保结构化事件实际写入标准错误输出。"""

from __future__ import annotations

import logging
import sys
from typing import TextIO


def configure_logging(stream: TextIO | None = None) -> None:
    """为 `app.*` 日志器安装单一输出处理器。"""
    logger = logging.getLogger("app")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        if getattr(handler, "agi_saber_handler", False):
            logger.removeHandler(handler)
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    setattr(handler, "agi_saber_handler", True)
    logger.addHandler(handler)
