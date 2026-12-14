"""Choose a future UK publishing slot while respecting history and ledger state."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def _publish_times(config: dict) -> tuple[ZoneInfo, list[tuple[str, str]]]:
    zone = ZoneInfo(str(config.get("timezone", "Europe/London")))
    raw_times = config.get("publish_times_local", ["09:00", "18:00"])
    if not isinstance(raw_times, list) or not 1 <= len(raw_times) <= 2:
        raise ValueError("scheduler must configure one or two daily publishing times")
    times = sorted({datetime.strptime(str(value), "%H:%M").time() for value in raw_times})
    if len(times) != len(raw_times):
        raise ValueError("scheduler publish_times_local contains duplicate slots")
    slots = [(value.strftime("%H:%M"), "morning" if index == 0 else "evening")
             for index, value in enumerate(times)]
    return zone, slots


def slot_for_publish_at(publish_at, config: dict) -> dict[str, str]:
    """Return the UK-local day and ledger slot that match a scheduled instant."""
    zone, times = _publish_times(config)
    parsed = publish_at if isinstance(publish_at, datetime) else datetime.fromisoformat(
        str(publish_at).replace("Z", "+00:00")
    )
    if parsed.tzinfo is None:
        raise ValueError("publish_at must include a timezone")
    local = parsed.astimezone(zone)
    local_time = local.strftime("%H:%M")
    match = next((slot for value, slot in times if value == local_time), None)
    if match is None:
        local_minutes = local.hour * 60 + local.minute
        nearest = min(
            times,
            key=lambda item: abs(
                (int(item[0][:2]) * 60 + int(item[0][3:])) - local_minutes
            ),
        )
        match = nearest[1]
    return {"day": local.date().isoformat(), "slot": match, "local_time": local_time}


def next_available_publish_slot(config: dict, history_records: list[dict],
                                ledger_days: dict, *, now: datetime | None = None,
                                after_publish_at: str | None = None,
                                requested_slot: str | None = None,
                                owner_run_id: str | None = None) -> dict[str, str] | None:
    """Find the first future slot not used or reserved by another publishing run."""
    zone, times = _publish_times(config)
    if requested_slot is not None and requested_slot not in {"morning", "evening"}:
        raise ValueError("requested publishing slot must be morning or evening")
    target_per_day = int(config.get("target_uploads_per_day", len(times)))
    minimum_gap = float(config.get("minimum_publish_gap_hours", 0))
    if target_per_day < 1 or minimum_gap < 0:
        raise ValueError("scheduler daily limit or minimum gap is invalid")

    now = (now or datetime.now(zone)).astimezone(zone)
    if after_publish_at:
        after = datetime.fromisoformat(str(after_publish_at).replace("Z", "+00:00"))
        if after.tzinfo is None:
            raise ValueError("retry publish time must include a timezone")
        now = max(now, after.astimezone(zone))
    earliest = now + timedelta(minutes=30)
    occupied_instants: list[datetime] = []
    occupied_dates: dict[str, set[str]] = {}
    occupied_slots: set[tuple[str, str]] = set()

    for index, record in enumerate(history_records):
        if not isinstance(record, dict):
            raise ValueError("upload history contains a malformed publishing record")
        status = record.get("status")
        if isinstance(status, dict):
            if status.get("privacyStatus") in {"deleted", "failed", "cancelled"}:
                continue
            publish_at = status.get("publishAt") or record.get("publishedAt")
        else:
            if str(status or "").casefold() in {"failed", "cancelled", "deleted"}:
                continue
            publish_at = record.get("publish_at") or record.get("publishedAt")
        if not publish_at:
            continue
        try:
            instant = datetime.fromisoformat(str(publish_at).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("upload history contains an invalid publish time") from exc
        if instant.tzinfo is None:
            raise ValueError("upload history contains a timezone-free publish time")
        local = instant.astimezone(zone)
        occupied_instants.append(local)
        identity = str(record.get("video_id") or record.get("id") or
                       f"history:{local.isoformat()}:{index}")
        occupied_dates.setdefault(local.date().isoformat(), set()).add(identity)
        local_time = local.strftime("%H:%M")
        match = next((slot for value, slot in times if value == local_time), None)
        if match:
            occupied_slots.add((local.date().isoformat(), match))

    blocked_slots: set[tuple[str, str]] = set()
    slot_local_times = {slot: time_text for time_text, slot in times}
    for key, entry in ledger_days.items():
        if not isinstance(entry, dict):
            continue
        if "#" in str(key):
            day, slot = str(key).rsplit("#", 1)
        else:
            day, slot = str(key), "morning"
        if slot not in {"morning", "evening"}:
            continue
        status = str(entry.get("status", ""))
        attempt = entry.get("upload_attempt")
        owner_reservation = (owner_run_id and entry.get("run_id") == owner_run_id
                             and status == "in_progress" and not attempt)
        if status in {"succeeded", "uploading", "uncertain"} or (
                status == "in_progress" and not owner_reservation) or attempt:
            blocked_slots.add((day, slot))
            identity = str(entry.get("video_id") or f"ledger:{day}#{slot}")
            occupied_dates.setdefault(day, set()).add(identity)
            reserved_time = slot_local_times.get(slot)
            if reserved_time:
                try:
                    occupied_instants.append(datetime.combine(
                        datetime.fromisoformat(day).date(),
                        datetime.strptime(reserved_time, "%H:%M").time(),
                        tzinfo=zone,
                    ))
                except ValueError:
                    raise ValueError("daily upload ledger contains an invalid reserved date") from None
            attempt_time = (attempt or {}).get("publish_at") if isinstance(attempt, dict) else None
            if attempt_time:
                try:
                    instant = datetime.fromisoformat(str(attempt_time).replace("Z", "+00:00"))
                    if instant.tzinfo:
                        occupied_instants.append(instant.astimezone(zone))
                except ValueError:
                    pass
        elif owner_reservation:
            # Allow the wrapper's own reservation, while counting it toward the daily cap.
            occupied_dates.setdefault(day, set()).add(f"ledger:{day}#{slot}")

    for day_offset in range(366):
        candidate_day = now.date() + timedelta(days=day_offset)
        day_key = candidate_day.isoformat()
        for index, (time_text, slot_name) in enumerate(times):
            if day_offset == 0 and requested_slot == "evening" and slot_name == "morning":
                continue
            local_time = datetime.strptime(time_text, "%H:%M").time()
            candidate = datetime.combine(candidate_day, local_time, tzinfo=zone)
            if candidate <= earliest or (day_key, slot_name) in occupied_slots:
                continue
            entry = ledger_days.get(day_key if slot_name == "morning"
                                    else f"{day_key}#evening")
            owner_reservation = bool(
                isinstance(entry, dict) and owner_run_id
                and entry.get("run_id") == owner_run_id
                and entry.get("status") == "in_progress"
                and not entry.get("upload_attempt")
            )
            if (day_key, slot_name) in blocked_slots and not owner_reservation:
                continue
            daily_count = len(occupied_dates.get(day_key, set()))
            if owner_reservation:
                daily_count -= 1
            if daily_count >= target_per_day:
                continue
            if any(abs((candidate.astimezone(timezone.utc)
                        - item.astimezone(timezone.utc)).total_seconds()) < minimum_gap * 3600
                   for item in occupied_instants):
                continue
            return {
                "publish_at": candidate.astimezone(timezone.utc).isoformat(
                    timespec="seconds").replace("+00:00", "Z"),
                "day": day_key,
                "slot": slot_name,
                "local_time": time_text,
            }
    return None
