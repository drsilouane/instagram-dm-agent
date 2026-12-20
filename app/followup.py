"""When a silent customer may be contacted again: Instagram's time limits and Algerian night hours."""

from datetime import datetime, time, timedelta

from .brain import ALGIERS

HOUR = 3600
MARGIN = 600  # stay clear of the exact limit
DAY_STARTS, DAY_ENDS = time(9, 0), time(22, 0)


def closing_time(last_user_at: float, ad_message_at: float | None) -> float:
    """Until when Instagram accepts a message.

    24 hours after the customer's last message. For people who wrote from an ad, Meta says the limit
    "may" last 7 days from that message, so those are tried and a refusal is accepted.
    """
    closes = last_user_at + 24 * HOUR
    if ad_message_at is not None:
        closes = max(closes, ad_message_at + 7 * 24 * HOUR)
    return closes - MARGIN


def due_time(last_user_at: float, hours: float) -> float:
    """`hours` after the customer's last message, moved out of the night (22:00 to 9:00)."""
    moment = datetime.fromtimestamp(last_user_at + hours * HOUR, ALGIERS)
    if DAY_STARTS <= moment.time() < DAY_ENDS:
        return moment.timestamp()
    if 12 <= hours < 24:  # waiting for the morning would miss the 24-hour limit: go before the night
        day = moment.date() if moment.time() >= DAY_ENDS else moment.date() - timedelta(days=1)
        return datetime.combine(day, time(21, 30), ALGIERS).timestamp()
    day = moment.date() + timedelta(days=1) if moment.time() >= DAY_ENDS else moment.date()
    return datetime.combine(day, DAY_STARTS, ALGIERS).timestamp()
