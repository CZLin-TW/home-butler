"""Shared settings for the Hub 2 refresh manager."""
DEFAULT_POLL_INTERVAL = 60
# SwitchBot allows 10,000 requests a day for the whole account; the rest is left for controls and other devices.
DAILY_READS = 9000


def poll_interval(value):
    """Accept whole seconds only, including integral values from NumberSelector."""
    if type(value) not in (int, float) or not 60 <= value <= 3600 or int(value) != value:
        raise ValueError("invalid_poll_interval")
    return int(value)


def shortest_interval(hubs):
    """The shortest interval that keeps this many hubs within DAILY_READS."""
    return max(60, -(-hubs * 86400 // DAILY_READS))


def check_daily_reads(hubs, interval):
    if interval < shortest_interval(hubs):
        raise ValueError("too_many_reads")
