"""What real orders on 2026-12-24 taught: a new order is not in Kalshi's lists
for one to three seconds, and prices are not whole cents."""
import asyncio

import pytest

import kalshi_api
import trader


def test_an_accepted_order_is_looked_for_until_it_shows_up(monkeypatch):
    answers = [[], [], [{"client_order_id": "c", "order_id": "o"}]]
    slept = []

    async def ask(*_a, **_k):
        return {"orders": answers.pop(0)}

    async def sleep(sec):
        slept.append(sec)
    monkeypatch.setattr(kalshi_api, "_routes_to_paper", lambda *_a: False)
    monkeypatch.setattr(kalshi_api, "_signed_request", ask)
    monkeypatch.setattr(kalshi_api.asyncio, "sleep", sleep)
    assert asyncio.run(kalshi_api.find_order_by_client_id("c"))["order_id"] == "o"
    assert len(slept) == 3


def test_absent_is_only_said_after_longer_than_the_slowest_real_order():
    assert sum(kalshi_api.LOOKUP_WAITS_SEC) > 3.0


@pytest.mark.parametrize("count,cost,avg", [(1, "0.957000", 95.7), (1, "0.003000", 0.3), (10, "1.230000", 12.3)])
def test_an_order_is_booked_at_its_real_price(count, cost, avg):
    p = trader._parse_kalshi_order({"fill_count_fp": f"{count}.00", "taker_fill_cost_dollars": cost,
                                    "initial_count_fp": f"{count}.00", "remaining_count_fp": "0.00"})
    assert p["avg_cents"] == pytest.approx(avg)
