"""Общие правила безопасной доставки во внешние каналы."""
import random
import time

import httpx


class DeliveryUnknownError(RuntimeError):
    """Запрос мог быть принят, но подтверждение не получено: повтор вслепую опасен."""


def safe_transport_error(error: httpx.RequestError) -> bool:
    """До установки соединения запрос не отправлен, поэтому повтор безопасен."""
    return isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


def pause_before_retry(attempt: int, retry_after=None):
    """429 ждёт указание сервера; ошибки соединения получают backoff с jitter."""
    if retry_after is None:
        delay = min(2 ** attempt, 20) + random.uniform(0, 0.25)
    else:
        delay = max(0.0, float(retry_after)) + 1
    time.sleep(delay)
