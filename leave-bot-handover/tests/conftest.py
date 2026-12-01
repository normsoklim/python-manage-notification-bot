"""Tests swap functions on shared modules for fakes; put everything back after each test."""
import pytest

from app import attendance_client, external, telegram_bot

PATCHED = {
    telegram_bot: ["send_request_alert", "alert_dev", "notify_completed", "notify_failed", "_application"],
    attendance_client: ["make_client"],
}


@pytest.fixture(autouse=True)
def restore_patched_attributes():
    saved = {(mod, name): getattr(mod, name) for mod, names in PATCHED.items() for name in names}
    yield
    for (mod, name), value in saved.items():
        setattr(mod, name, value)
    telegram_bot._locks.clear()  # asyncio locks must not leak between event loops
    external._locks.clear()
