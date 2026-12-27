"""結構化日誌與敏感資訊遮罩。"""
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import threading
import traceback

_PATTERNS = (
    (re.compile(r'(?i)\b(OAuth\s+)([^\s"\',;}\]]+)'), r"\1***"),
    (re.compile(r'(?i)(auth-token\s*=\s*)([^\s"\',;&}\]]+)'), r"\1***"),
    (re.compile(r'(?i)("auth_token"\s*:\s*")([^"]+)(")'), r"\1***\3"),
    (re.compile(r'(?i)(?<![A-Za-z0-9_-])(token=)([^&\s"\'<>]+)'), r"\1***"),
    (re.compile(r'(?i)(?<![A-Za-z0-9_-])(sig=)([^&\s"\'<>]+)'), r"\1***"),
    (re.compile(r'(?i)(dpapi:)([^\s"\',;&}\]]+)'), r"\1***"),
)

_LOCK = threading.Lock()
_BASE_LOGGER = logging.getLogger("livekeeper")
if not _BASE_LOGGER.handlers:
    _BASE_LOGGER.addHandler(logging.NullHandler())


def redact_secrets(text: str) -> str:
    """遮罩字串中的憑證、簽章與加密權杖。"""
    if not text:
        return text
    result = str(text)
    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)
    return result


class _RedactFilter(logging.Filter):
    """在寫入日誌前遮罩訊息與例外堆疊中的敏感資訊。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_secrets(rendered)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = "".join(traceback.format_exception(*record.exc_info)).rstrip()
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_secrets(record.stack_info)
        return True


def setup_logging(data_dir: str) -> logging.Logger:
    """設定 livekeeper 輪轉檔案日誌 (含敏感資訊遮罩)，重複呼叫具冪等性。"""
    log_dir = os.path.join(data_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.abspath(os.path.join(log_dir, "livekeeper.log"))

    with _LOCK:
        logger = logging.getLogger("livekeeper")
        logger.setLevel(logging.INFO)
        logger.propagate = False

        existing = [h for h in logger.handlers if getattr(h, "_livekeeper_rotating", False)]
        for handler in existing:
            if os.path.abspath(getattr(handler, "baseFilename", "")) == log_path:
                return logger
            logger.removeHandler(handler)
            try:
                handler.close()
            except OSError:
                pass

        handler = RotatingFileHandler(
            log_path,
            maxBytes=1_048_576,
            backupCount=3,
            encoding="utf-8",
        )
        handler._livekeeper_rotating = True
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        redact_filter = _RedactFilter()
        handler.addFilter(redact_filter)
        logger.addHandler(handler)
        if not any(isinstance(f, _RedactFilter) for f in logger.filters):
            logger.addFilter(redact_filter)
        return logger


def get_logger(name: str = "livekeeper") -> logging.Logger:
    """取得指定名稱的 logger (即使尚未呼叫 setup_logging 亦可安全使用)。"""
    return logging.getLogger(name)
