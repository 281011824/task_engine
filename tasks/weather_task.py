"""示例 2 — 需要外部依赖的任务：天气抓取（模拟）。

演示 __init__ 接受注入依赖、run_once 产生异常后指数退避。
"""

from __future__ import annotations

import random

from task_engine import ThreadService


class WeatherTask(ThreadService):
    """每 5 秒从 weather_api 取温度，偶尔模拟异常触发退避。"""

    name = "weather"

    def __init__(
        self,
        *,
        weather_api=None,
        city: str = "beijing",
        simulate_flake: bool = True,
        flake_probability: float = 0.3,
        rng: random.Random | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._rng = rng if rng is not None else random.Random()
        self.api = weather_api  # 依赖注入（registry 反射匹配同名参数）
        if self.api is None:
            self.api = _MockWeatherAPI(rng=self._rng)
        self.city = city
        self._simulate_flake = simulate_flake
        self._flake_probability = flake_probability

    def run_once(self):
        # 30% 概率抛异常，演示指数退避
        if self._simulate_flake and self._rng.random() < self._flake_probability:
            raise RuntimeError(f"weather api timeout for {self.city}")

        temp = self.api.fetch(self.city)
        self.last_result = {"city": self.city, "temp": temp}
        self.logger.info("%s = %.1f°C", self.city, temp)

    def idle_seconds(self) -> float:
        return 5.0


class _MockWeatherAPI:
    """模拟的外部 API（实际项目里换成真 HTTP/DB 调用）。"""

    def __init__(self, rng: random.Random | None = None) -> None:
        self._rng = rng if rng is not None else random.Random()

    def fetch(self, city: str) -> float:
        return 10 + self._rng.random() * 20
