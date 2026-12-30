"""纯标准库 5 段 Cron 表达式解析与本机时区下次触发时间计算（零 I/O 与外部依赖）"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

# 支持的 Cron 简写别名
_CRON_ALIASES: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_DOW_NAMES: dict[str, int] = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}


def _parse_field_atom(
    token: str,
    *,
    min_val: int,
    max_val: int,
    names: dict[str, int] | None,
    field_label: str,
) -> int:
    """解析 Cron 单个数值或英文缩写（如 mon / jan），越界时抛出 ValueError"""
    cleaned = token.strip().lower()
    if names and cleaned in names:
        val = names[cleaned]
    else:
        if not cleaned.isdigit():
            raise ValueError(f"Invalid {field_label} value '{token}' in cron expression.")
        val = int(cleaned)
    if val < min_val or val > max_val:
        raise ValueError(
            f"{field_label} value {val} out of range [{min_val}, {max_val}] in cron expression."
        )
    return val


def _parse_cron_field(
    raw: str,
    *,
    min_val: int,
    max_val: int,
    names: dict[str, int] | None = None,
    fold_seven_to_zero: bool = False,
    field_label: str,
) -> frozenset[int]:
    """解析单个 5 段 Cron 字段，支持 *、列表、区间与步长"""
    text = raw.strip()
    if not text:
        raise ValueError(f"Empty {field_label} field in cron expression.")

    values: set[int] = set()
    for part in text.split(","):
        piece = part.strip()
        if not piece:
            raise ValueError(f"Empty item in {field_label} field '{raw}'.")

        step = 1
        if "/" in piece:
            base, step_str, *rest = piece.split("/")
            if rest or not step_str.strip().isdigit():
                raise ValueError(f"Invalid step syntax '{piece}' in {field_label} field.")
            step = int(step_str.strip())
            if step <= 0:
                raise ValueError(f"Step must be >= 1 in {field_label} field '{piece}'.")
        else:
            base = piece

        base = base.strip()
        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            start_s, end_s, *rest = base.split("-")
            if rest:
                raise ValueError(f"Invalid range syntax '{piece}' in {field_label} field.")
            start = _parse_field_atom(
                start_s,
                min_val=min_val,
                max_val=max_val,
                names=names,
                field_label=field_label,
            )
            end = _parse_field_atom(
                end_s,
                min_val=min_val,
                max_val=max_val,
                names=names,
                field_label=field_label,
            )
            if start > end:
                raise ValueError(
                    f"Range start {start} > end {end} in {field_label} field '{piece}'."
                )
        else:
            start = _parse_field_atom(
                base,
                min_val=min_val,
                max_val=max_val,
                names=names,
                field_label=field_label,
            )
            # 带步长的单值（如 5/15）按标准 Vixie Cron 展开到字段上限，否则仅取该单值
            end = max_val if "/" in piece else start

        for v in range(start, end + 1, step):
            values.add(0 if (fold_seven_to_zero and v == 7) else v)

    if not values:
        raise ValueError(f"No matching values for {field_label} field '{raw}'.")
    return frozenset(values)


@dataclass(frozen=True)
class CronSchedule:
    """已解析的标准 5 段 Cron 表达式（按本机时区匹配与计算下次触发时间）"""

    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool

    def matches_day(self, year: int, month: int, day: int) -> bool:
        """按标准 Vixie Cron 语义判断某一天是否匹配（日与周同时受限时取并集）"""
        if month not in self.months:
            return False
        dom_ok = day in self.days_of_month
        # Python weekday(): 周一=0..周日=6；标准 Cron: 周日=0, 周一=1..周六=6
        cron_dow = (datetime(year, month, day).weekday() + 1) % 7
        dow_ok = cron_dow in self.days_of_week
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def matches(self, dt: datetime) -> bool:
        """判断给定本机时间所属分钟是否命中本 Cron 规则"""
        return (
            dt.minute in self.minutes
            and dt.hour in self.hours
            and self.matches_day(dt.year, dt.month, dt.day)
        )

    def next_after(self, dt: datetime) -> datetime | None:
        """计算严格晚于 dt 的下一次本机触发时间（最多向后检索 4 年以覆盖闰年）"""
        base = dt if dt.tzinfo is not None else dt.astimezone()
        tz = base.tzinfo
        assert tz is not None

        start = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
        year = start.year
        month = start.month
        day = start.day
        hour = start.hour
        minute = start.minute
        max_year = base.year + 4

        sorted_months = sorted(self.months)
        sorted_hours = sorted(self.hours)
        sorted_minutes = sorted(self.minutes)

        while year <= max_year:
            next_months = [m for m in sorted_months if m >= month]
            if not next_months:
                year += 1
                month = sorted_months[0]
                day = 1
                hour = sorted_hours[0]
                minute = sorted_minutes[0]
                continue
            if next_months[0] != month:
                month = next_months[0]
                day = 1
                hour = sorted_hours[0]
                minute = sorted_minutes[0]

            days_in_month = calendar.monthrange(year, month)[1]
            matched_day: int | None = None
            for d in range(day, days_in_month + 1):
                if self.matches_day(year, month, d):
                    matched_day = d
                    break
            if matched_day is None:
                month += 1
                if month > 12:
                    year += 1
                    month = 1
                day = 1
                hour = sorted_hours[0]
                minute = sorted_minutes[0]
                continue
            if matched_day != day:
                day = matched_day
                hour = sorted_hours[0]
                minute = sorted_minutes[0]

            next_hours = [h for h in sorted_hours if h >= hour]
            if not next_hours:
                day += 1
                if day > days_in_month:
                    month += 1
                    if month > 12:
                        year += 1
                        month = 1
                    day = 1
                hour = sorted_hours[0]
                minute = sorted_minutes[0]
                continue
            if next_hours[0] != hour:
                hour = next_hours[0]
                minute = sorted_minutes[0]

            next_minutes = [m for m in sorted_minutes if m >= minute]
            if not next_minutes:
                hour += 1
                minute = sorted_minutes[0]
                if hour > 23:
                    day += 1
                    if day > days_in_month:
                        month += 1
                        if month > 12:
                            year += 1
                            month = 1
                        day = 1
                    hour = sorted_hours[0]
                continue

            minute = next_minutes[0]
            # 校验该墙钟时间在目标时区中真实存在（夏令时春跳跳过不存在的分钟）
            candidate = datetime(year, month, day, hour, minute, tzinfo=tz)
            roundtrip = candidate.astimezone(UTC).astimezone(tz)
            if (
                roundtrip.year == year
                and roundtrip.month == month
                and roundtrip.day == day
                and roundtrip.hour == hour
                and roundtrip.minute == minute
                and candidate > base
            ):
                return candidate

            # 跳过夏令时不存在的分钟并继续下一分钟
            minute += 1
            if minute > 59:
                hour += 1
                minute = 0
                if hour > 23:
                    day += 1
                    if day > days_in_month:
                        month += 1
                        if month > 12:
                            year += 1
                            month = 1
                        day = 1
                    hour = 0

        return None


def parse_cron_expression(expression: str) -> CronSchedule:
    """解析标准 5 段 Cron 表达式或 @hourly / @daily / @weekly / @monthly 简写"""
    raw = expression.strip()
    if not raw:
        raise ValueError("Cron schedule expression must not be empty.")
    expanded = _CRON_ALIASES.get(raw.lower(), raw)
    parts = expanded.split()
    if len(parts) != 5:
        raise ValueError(
            f"Invalid cron expression '{expression}': expected 5 fields "
            "(minute hour day month weekday) or an alias (@hourly/@daily/@weekly/@monthly)."
        )
    min_raw, hour_raw, dom_raw, mon_raw, dow_raw = parts
    minutes = _parse_cron_field(min_raw, min_val=0, max_val=59, field_label="minute")
    hours = _parse_cron_field(hour_raw, min_val=0, max_val=23, field_label="hour")
    days_of_month = _parse_cron_field(dom_raw, min_val=1, max_val=31, field_label="day-of-month")
    months = _parse_cron_field(
        mon_raw,
        min_val=1,
        max_val=12,
        names=_MONTH_NAMES,
        field_label="month",
    )
    days_of_week = _parse_cron_field(
        dow_raw,
        min_val=0,
        max_val=7,
        names=_DOW_NAMES,
        fold_seven_to_zero=True,
        field_label="day-of-week",
    )
    return CronSchedule(
        expression=raw,
        minutes=minutes,
        hours=hours,
        days_of_month=days_of_month,
        months=months,
        days_of_week=days_of_week,
        dom_restricted=not dom_raw.startswith("*"),
        dow_restricted=not dow_raw.startswith("*"),
    )
