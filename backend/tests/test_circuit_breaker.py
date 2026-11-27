# -*- coding: utf-8 -*-
"""
Step 1.4 测试 - CircuitBreaker 单元测试
验证熔断/恢复的核心行为。
"""

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier


# 添加项目根目录到路径
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from backend.services import CircuitBreaker


def test_late_success_does_not_erase_an_open_circuit_cooldown(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    cb = CircuitBreaker(failure_threshold=1, recovery_timeout=60)
    cb.record_failure("alpha")
    clock["now"] = 110.0
    cb.record_success("alpha")

    assert cb.get_state("alpha")["opened_at_ts"] == 100.0
    assert cb.can_call("alpha") is False
    clock["now"] = 160.0
    assert cb.can_call("alpha") is True


def test_non_finite_recovery_timeout_falls_back(monkeypatch):
    direct = CircuitBreaker(recovery_timeout=float("inf"))
    assert direct.recovery_timeout == 300.0

    overridden = CircuitBreaker(
        recovery_timeout=12,
        source_overrides={"alpha": {"recovery_timeout": float("inf")}},
    )
    assert overridden._get_recovery_timeout("alpha") == 12

    monkeypatch.setenv("CB_ALPHA_RECOVERY_TIMEOUT", "Infinity")
    configured = CircuitBreaker(recovery_timeout=15)
    assert configured._get_recovery_timeout("alpha") == 15


def test_half_open_allows_only_one_concurrent_probe_and_recovers_sequentially(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    cb = CircuitBreaker(failure_threshold=1, recovery_timeout=10, half_open_success_threshold=2)
    cb.record_failure("alpha")
    clock["now"] = 110.0
    workers_ready = Barrier(4)

    def acquire(_index):
        workers_ready.wait(timeout=5)
        return cb.can_call("alpha")

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(acquire, range(4))).count(True) == 1
    assert cb.get_state("alpha")["can_call"] is False
    assert cb.can_call("beta") is True

    cb.record_success("alpha")
    assert cb.get_state("alpha")["half_open_successes"] == 1
    assert cb.get_state("alpha")["can_call"] is True
    cb.record_success("alpha")
    assert cb.get_state("alpha")["state"] == "HALF_OPEN"
    assert cb.can_call("alpha") is True
    cb.record_failure("alpha")
    assert cb.get_state("alpha")["half_open_successes"] == 0
    assert cb.can_call("alpha") is False

    clock["now"] = 120.0
    for _ in range(2):
        assert cb.can_call("alpha") is True
        cb.record_success("alpha")
    assert cb.get_state("alpha")["state"] == "CLOSED"


def test_late_call_completion_cannot_take_over_active_probe(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    cb = CircuitBreaker(failure_threshold=1, recovery_timeout=10)
    late_success = cb.acquire_call("alpha")
    late_failure = cb.acquire_call("alpha")
    first_failure = cb.acquire_call("alpha")
    first_failure.finish(False)
    clock["now"] = 110.0
    probe = cb.acquire_call("alpha")

    late_success.finish(True)
    late_failure.finish(False)
    assert cb.get_state("alpha")["state"] == "HALF_OPEN"
    assert cb.get_state("alpha")["can_call"] is False

    probe.finish(True)
    probe.finish(False)
    assert cb.get_state("alpha")["state"] == "CLOSED"
    assert cb.get_state("alpha")["failures"] == 0


def test_open_after_threshold():
    """连续失败达到阈值后应进入 OPEN 状态并拒绝调用"""
    cb = CircuitBreaker(failure_threshold=2, recovery_timeout=10)

    assert cb.can_call("alpha")
    cb.record_failure("alpha")
    assert cb.can_call("alpha"), "未达到阈值前仍可调用"

    cb.record_failure("alpha")
    state = cb.get_state("alpha")
    assert state["state"] == "OPEN"
    assert cb.can_call("alpha") is False, "OPEN 状态下应短路调用"

    print("[OK] 达到阈值后进入 OPEN 状态")


def test_recover_after_timeout():
    """超时后应进入 HALF_OPEN，成功一次即关闭"""
    cb = CircuitBreaker(failure_threshold=1, recovery_timeout=1, half_open_success_threshold=1)
    cb.record_failure("beta")

    assert cb.can_call("beta") is False
    time.sleep(1.1)
    assert cb.can_call("beta"), "超时后应允许探测调用 (HALF_OPEN)"

    cb.record_success("beta")
    state = cb.get_state("beta")
    assert state["state"] == "CLOSED"
    assert cb.can_call("beta")

    print("[OK] 超时后探测成功自动关闭")


def test_reset_on_success():
    """成功应重置失败计数和状态"""
    cb = CircuitBreaker(failure_threshold=3, recovery_timeout=5)
    cb.record_failure("gamma")
    cb.record_success("gamma")

    state = cb.get_state("gamma")
    assert state["state"] == "CLOSED"
    assert state["failures"] == 0
    assert cb.can_call("gamma")

    print("[OK] 成功调用后状态重置")


def test_cooldown_survives_wall_clock_jump_forward(monkeypatch):
    """OPEN 冷却用 time.time() 测区间：系统时钟前跳（w32time 大步进/手动改时/
    VM 恢复快照）把 opened_at_ts 变成"很久以前"，elapsed>=recovery_timeout
    立刻判真——刚熔断的上游源被放进 HALF_OPEN 探测，对已知故障源
    retry-storm；后跳则熔断永不恢复。区间计时必须用单调钟
    （同 23310e7 llm_config cooldown_until 修复类）。"""
    wall = {"t": 1_000_000.0}
    monkeypatch.setattr(time, "time", lambda: wall["t"])

    cb = CircuitBreaker(failure_threshold=1, recovery_timeout=60)
    cb.record_failure("alpha")

    wall["t"] += 3600.0  # 冷却中段系统时钟前跳 1 小时

    assert cb.can_call("alpha") is False, "墙钟前跳不得提前解除熔断"
    assert cb.get_state("alpha")["state"] == "OPEN"


def run_all_tests():
    """运行全部测试"""
    print("=" * 60)
    print("CircuitBreaker 单元测试")
    print("=" * 60)
    print()

    tests = [
        ("达到阈值后打开", test_open_after_threshold),
        ("超时探测恢复", test_recover_after_timeout),
        ("成功重置计数", test_reset_on_success),
    ]

    results = {}
    for name, func in tests:
        try:
            func()
            results[name] = True
        except Exception as exc:
            print(f"[FAIL] {name} 失败: {type(exc).__name__}")
            results[name] = False

    print()
    print("=" * 60)
    print("测试结果汇总")
    print("=" * 60)
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")

    all_passed = all(results.values())
    if all_passed:
        print("\nCircuitBreaker 测试全部通过")
    else:
        print("\n部分测试未通过")

    return all_passed


if __name__ == "__main__":
    success = run_all_tests()
    sys.exit(0 if success else 1)
