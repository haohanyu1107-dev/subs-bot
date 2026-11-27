import time
from collections import deque


class ProbePageLimiter:
    # 探测页 code 是 py{订阅id} 这种可枚举形式，接口本身无鉴权。
    # 按来源 IP 限速，避免被逐个扫出来读取别人的探测结果。
    def __init__(self, per_ip_per_minute: int = 12, global_per_minute: int = 120) -> None:
        self.per_ip = int(per_ip_per_minute)
        self.global_cap = int(global_per_minute)
        self._hits: dict[str, deque] = {}
        self._all: deque = deque()

    def _trim(self, dq: deque, now: float) -> None:
        while dq and now - dq[0] > 60.0:
            dq.popleft()

    def allow(self, ip: str) -> bool:
        now = time.time()
        self._trim(self._all, now)
        if len(self._all) >= self.global_cap:
            return False
        dq = self._hits.get(ip)
        if dq is None:
            dq = deque()
            self._hits[ip] = dq
            if len(self._hits) > 4000:
                for k in [k for k, v in self._hits.items() if not v][:1000]:
                    self._hits.pop(k, None)
        self._trim(dq, now)
        if len(dq) >= self.per_ip:
            return False
        dq.append(now)
        self._all.append(now)
        return True


PROBE_LIMITER = ProbePageLimiter()
