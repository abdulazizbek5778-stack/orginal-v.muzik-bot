import time
from typing import Any


class TTLCache:
    """
    Qidiruv natijalarini vaqtinchalik xotirada saqlash uchun oddiy TTL kesh.
    Bir xil so'rov qayta yuborilganda API'ga ortiqcha so'rov yubormaydi.
    """

    def __init__(self, ttl_seconds: int = 600, max_size: int = 500) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_size = max_size
        self._store: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any | None:
        """Keshdan qiymatni oladi; muddati tugagan bo'lsa o'chiradi."""
        normalized = key.strip().lower()
        item = self._store.get(normalized)
        if item is None:
            return None
        expires_at, value = item
        if time.monotonic() > expires_at:
            self._store.pop(normalized, None)
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        """Qiymatni keshga yozadi; limitdan oshsa eng eskisini o'chiradi."""
        normalized = key.strip().lower()
        if len(self._store) >= self.max_size and normalized not in self._store:
            oldest_key = min(self._store, key=lambda k: self._store[k][0])
            self._store.pop(oldest_key, None)
        self._store[normalized] = (time.monotonic() + self.ttl_seconds, value)

    def clear_expired(self) -> int:
        """Muddati tugagan kesh yozuvlarini tozalaydi (30 kunlik barqarorlik uchun)."""
        now = time.monotonic()
        expired = [k for k, (exp, _) in self._store.items() if now > exp]
        for k in expired:
            self._store.pop(k, None)
        return len(expired)
