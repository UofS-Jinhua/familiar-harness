from datetime import date


def parse_date(text: str) -> date:
    year, month, day = text.split("-")
    return date(int(year), int(month), int(day))


def days_between(a: str, b: str) -> int:
    return (parse_date(b) - parse_date(a)).days
