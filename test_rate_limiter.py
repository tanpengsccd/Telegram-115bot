#!/usr/bin/env python3
"""
测试 115 API 速率限制器
验证真实发包间隔是否符合 1请求/秒 的限制（P2-01: 初始化 logger 并硬断言 5/5 成功与真实发包间隔）
"""
import sys
import os
import time
from unittest.mock import MagicMock

# 添加路径
current_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(os.path.join(current_dir, 'app'))
sys.path.append(os.path.join(current_dir, 'app', 'utils'))
sys.path.append(os.path.join(current_dir, 'app', 'core'))

# 导入 API 类
import init
from app.core.open_115 import OpenAPI_115


def test_rate_limiter():
    """测试速率限制器（隔离外网请求，真实验证 5 次连续调用 100% 成功与 1 req/s 发包间隔）"""
    old_logger = getattr(init, "logger", None)
    if old_logger is None:
        class _StubLogger:
            class _Inner:
                level = 20
            logger = _Inner()
            def debug(self, *a, **k): pass
            def info(self, *a, **k): pass
            def warn(self, *a, **k): pass
            def warning(self, *a, **k): pass
            def error(self, *a, **k): pass
        init.logger = _StubLogger()
    try:
        api = OpenAPI_115.create_empty()
        api.set_tokens("mock_access_token_rl", "mock_refresh_token_rl", persist=False)

        send_times = []

        class _FakeResp:
            status_code = 200
            text = '{"state": true, "code": 0, "data": {"user_id": 10001}}'

            def json(self):
                return {"state": True, "code": 0, "data": {"user_id": 10001}}

        def _fake_http(*args, **kwargs):
            send_times.append(time.monotonic())
            return _FakeResp()

        api._session.request = _fake_http
        api._session.get = _fake_http
        api._session.post = _fake_http

        test_requests = 5
        success_count = 0
        test_start_time = time.monotonic()

        for _ in range(test_requests):
            result = api.get_user_info()
            assert isinstance(result, dict) and result.get("user_id") == 10001, f"unexpected result: {result!r}"
            success_count += 1

        total_test_time = time.monotonic() - test_start_time
        assert success_count == test_requests
        assert len(send_times) == test_requests

        intervals = [send_times[i] - send_times[i - 1] for i in range(1, len(send_times))]
        min_expected_time = (test_requests - 1) * 0.95
        assert total_test_time >= min_expected_time, (
            f"rate limiter too fast: total={total_test_time:.3f}s < {min_expected_time:.3f}s, intervals={intervals}"
        )
        assert all(iv >= 0.90 for iv in intervals), f"rate limiter interval < 0.90s: {intervals}"
    finally:
        init.logger = old_logger


if __name__ == "__main__":
    test_rate_limiter()
    print("✓ 速率限制器测试全部通过")
    sys.exit(0)
