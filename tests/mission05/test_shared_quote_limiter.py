from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.mission04.request_limiter import SharedQuoteLimiter


def test_workers_serialize_quote_calls_and_space_their_starts(tmp_path):
    now = [100.0]
    delays = []

    def sleep(seconds):
        delays.append(seconds)
        now[0] += seconds

    path = tmp_path / "quote-limit.sqlite3"
    first = SharedQuoteLimiter(path, clock=lambda: now[0], sleep=sleep)
    second = SharedQuoteLimiter(path, clock=lambda: now[0], sleep=sleep)
    assert first.call(lambda: "first") == "first"
    assert second.call(lambda: "second") == "second"
    assert delays == pytest.approx([1.1])


def test_rate_limit_is_recorded_even_when_request_fails(tmp_path):
    now = [100.0]
    delays = []
    limiter = SharedQuoteLimiter(
        tmp_path / "quote-limit.sqlite3", clock=lambda: now[0],
        sleep=lambda seconds: delays.append(seconds),
    )
    with pytest.raises(RuntimeError):
        limiter.call(lambda: (_ for _ in ()).throw(RuntimeError("request failed")))
    limiter.call(lambda: None)
    assert delays == pytest.approx([1.1])


def test_quote_lock_is_held_until_network_call_finishes(tmp_path):
    path = tmp_path / "quote-limit.sqlite3"
    first = SharedQuoteLimiter(path, interval_seconds=1, sleep=lambda _delay: None)
    second = SharedQuoteLimiter(path, interval_seconds=1, sleep=lambda _delay: None)
    entered, release, second_entered = Event(), Event(), Event()

    def long_request():
        entered.set()
        assert release.wait(5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(first.call, long_request)
        assert entered.wait(5)
        two = pool.submit(second.call, second_entered.set)
        assert not second_entered.wait(0.1)
        release.set()
        one.result(timeout=5)
        two.result(timeout=5)
    assert second_entered.is_set()
