"""同一 profile 的采样必须串行：并发 run 抢同一浏览器窗口会互相干扰。"""

import threading
import time

from geo.observations.executor import profile_sampling_lock


def test_profile_lock_serializes_same_profile():
    lock = profile_sampling_lock("profile-lock-test")
    state = {"active": 0, "max_active": 0}
    guard = threading.Lock()

    def worker():
        with lock:
            with guard:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            time.sleep(0.05)
            with guard:
                state["active"] -= 1

    ts = [threading.Thread(target=worker) for _ in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert state["max_active"] == 1


def test_different_profiles_do_not_block():
    a, b = profile_sampling_lock("p-a"), profile_sampling_lock("p-b")
    assert a is not b
    with a:
        assert b.acquire(timeout=0.1)
        b.release()
