# Event Registration System API

This is a small take-home assessment implementation for an event registration API. It uses only the Python standard library and SQLite, so it can run without installing third-party packages.

## Features

- Create events with unique names, positive seat counts, and future dates.
- Register users for events.
- Prevent full-event overbooking with a transaction and write lock.
- Treat duplicate registration requests for the same active user/event as idempotent.
- Cancel registrations so seats become available again.
- List events with available seats and active registration totals.
- Filter upcoming events and sort by event date.
- Persist data between runs in `event_registration.db`.

## Run

```bash
python app.py
```

The API starts on:

```text
http://127.0.0.1:8000
```

## Run Tests

```bash
python tests.py
```

## API

### Health Check

```http
GET /health
```

### Create Event

```http
POST /events
Content-Type: application/json

{
  "name": "Python Meetup",
  "total_seats": 50,
  "event_date": "2026-07-20T18:00:00Z"
}
```

### View Events

```http
GET /events?sort=date&upcoming=true
```

Query options:

- `sort=date` sorts by event date.
- `sort=id` sorts by creation order.
- `upcoming=true` returns only events whose date is still in the future.

### Register User

```http
POST /registrations
Content-Type: application/json

{
  "user_name": "Ayesha",
  "event_id": 1
}
```

### Cancel Registration

```http
POST /registrations/cancel
Content-Type: application/json

{
  "user_name": "Ayesha",
  "event_id": 1
}
```

### View Active Registrations

```http
GET /events/1/registrations
```

## Notes On Edge Cases

- Event names are unique case-insensitively.
- Active registration uniqueness is enforced by a partial SQLite unique index on `event_id` and `lower(user_name)`.
- Registration and cancellation use `BEGIN IMMEDIATE` transactions, plus an application-level write lock, so concurrent requests cannot observe stale seat counts and overbook.
- Repeating the same registration request returns the original active registration instead of creating a duplicate.
- Repeating a cancellation request is safe and reports that no active registration exists.
