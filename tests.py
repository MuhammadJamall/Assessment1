from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import ApiError, EventService


def future_date(days: int = 1) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


class EventServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = EventService(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def create_event(self, seats: int = 2, name: str = "Demo") -> dict:
        return self.service.create_event(
            {"name": name, "total_seats": seats, "event_date": future_date()}
        )

    def test_create_event_validates_inputs(self) -> None:
        with self.assertRaises(ApiError) as total_seats_error:
            self.service.create_event(
                {"name": "Invalid", "total_seats": 0, "event_date": future_date()}
            )
        self.assertEqual(total_seats_error.exception.message, "total_seats must be greater than 0")

        with self.assertRaises(ApiError) as date_error:
            self.service.create_event(
                {
                    "name": "Past",
                    "total_seats": 10,
                    "event_date": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
                }
            )
        self.assertEqual(date_error.exception.message, "event_date must be in the future")

    def test_event_names_are_unique_case_insensitive(self) -> None:
        self.create_event(name="Launch")
        with self.assertRaises(ApiError) as duplicate_error:
            self.create_event(name="launch")
        self.assertEqual(duplicate_error.exception.message, "event name must be unique")

    def test_registration_and_cancellation_update_seat_counts(self) -> None:
        event = self.create_event(seats=1)

        registration = self.service.register_user({"event_id": event["id"], "user_name": "Ali"})
        self.assertEqual(registration["status"], "active")
        self.assertEqual(self.service.get_event(event["id"])["available_seats"], 0)

        cancelled = self.service.cancel_registration({"event_id": event["id"], "user_name": "Ali"})
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.service.get_event(event["id"])["available_seats"], 1)
        self.assertEqual(self.service.list_active_registrations(event["id"]), [])

    def test_duplicate_registration_is_idempotent(self) -> None:
        event = self.create_event(seats=2)
        first = self.service.register_user({"event_id": event["id"], "user_name": "Sara"})
        second = self.service.register_user({"event_id": event["id"], "user_name": "sara"})

        self.assertEqual(first["registration_id"], second["registration_id"])
        self.assertEqual(self.service.get_event(event["id"])["total_registrations"], 1)

    def test_full_event_rejects_new_user(self) -> None:
        event = self.create_event(seats=1)
        self.service.register_user({"event_id": event["id"], "user_name": "A"})

        with self.assertRaises(ApiError) as full_error:
            self.service.register_user({"event_id": event["id"], "user_name": "B"})
        self.assertEqual(full_error.exception.message, "event is full")

    def test_concurrent_registration_does_not_overbook(self) -> None:
        event = self.create_event(seats=5)

        def register(index: int) -> bool:
            try:
                self.service.register_user({"event_id": event["id"], "user_name": f"User {index}"})
                return True
            except ApiError:
                return False

        with ThreadPoolExecutor(max_workers=20) as executor:
            results = list(executor.map(register, range(20)))

        self.assertEqual(sum(results), 5)
        self.assertEqual(self.service.get_event(event["id"])["available_seats"], 0)
        self.assertEqual(self.service.get_event(event["id"])["total_registrations"], 5)

    def test_list_events_can_filter_upcoming_and_sort_by_date(self) -> None:
        later = self.service.create_event(
            {"name": "Later", "total_seats": 10, "event_date": future_date(3)}
        )
        sooner = self.service.create_event(
            {"name": "Sooner", "total_seats": 10, "event_date": future_date(1)}
        )

        events = self.service.list_events(sort="date", upcoming_only=True)
        self.assertEqual([event["id"] for event in events], [sooner["id"], later["id"]])


if __name__ == "__main__":
    unittest.main()
