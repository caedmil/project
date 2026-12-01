"""Анализ признаков разбора результатов студентов по расписанию занятий.

Бэкап содержит только последнее состояние и updated.t, а не историю версий.
Поэтому модуль сообщает о признаках, а не доказывает смысл изменения.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, time

from .config import Config
from .models import DEFAULT_TIMEZONE, MS_IN_HOUR, ParsedObject, ParseResult, resolve_timezone

SCHEDULE: tuple[tuple[int, time, time], ...] = (
    (1, time(8, 30), time(10, 0)),
    (2, time(10, 15), time(11, 45)),
    (3, time(12, 5), time(13, 35)),
    (4, time(14, 5), time(15, 35)),
    (5, time(15, 55), time(17, 25)),
    (6, time(17, 40), time(19, 10)),
    (7, time(19, 20), time(20, 50)),
)


@dataclass(slots=True)
class TeacherGuess:
    author_id: int | None
    status: str
    confidence: str
    edited_existing_counts: dict[int, int]


@dataclass(slots=True)
class LessonFinding:
    frame_id: str
    frame_label: str
    lesson_label_number: str | None
    local_date: str
    slot_number: int
    start_iso: str
    end_iso: str
    status: str
    confidence: str
    preparation_iso: str | None
    image_uploads: int
    first_image_iso: str | None
    reviewed_material_iso: str | None
    reviewed_object_ids: list[str]
    teacher_author_id: int | None
    explanation: str
    limitations: list[str]
    # Время создания содержимого фрейма (фрейм + его объекты).
    frame_created_iso: str | None = None
    # Для импортированных фреймов: массовый created.t и его доля (уверенность в импорте).
    bulk_created_iso: str | None = None
    bulk_share: float | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _local(ms: float, timezone: str) -> datetime:
    tz, _ = resolve_timezone(timezone)
    return datetime.fromtimestamp(ms / 1000.0, tz=tz)


def _descendants(frame: ParsedObject, by_id: dict[str, ParsedObject]) -> list[ParsedObject]:
    children: dict[str, list[ParsedObject]] = defaultdict(list)
    for obj in by_id.values():
        if obj.parent_id:
            children[obj.parent_id].append(obj)
    result: list[ParsedObject] = []
    stack = list(children.get(frame.object_id, []))
    seen = {frame.object_id}
    while stack:
        obj = stack.pop()
        if obj.object_id in seen:
            continue
        seen.add(obj.object_id)
        result.append(obj)
        stack.extend(children.get(obj.object_id, []))
    return result


def infer_teacher_author(
    objects: list[ParsedObject], threshold_ms: int, override_author_id: int | None = None
) -> TeacherGuess:
    """Оценить автора по работе со старым контентом и неимпортным добавлениям.

    Фото, созданные в учебные окна, не повышают рейтинг автора: это могут быть
    загрузки студентов. Timestamp-кластеры массового импорта также исключаются.
    """
    if override_author_id is not None:
        return TeacherGuess(override_author_id, "configured", "medium", {})

    ts_counts = Counter(obj.created_t for obj in objects if obj.created_t is not None)
    bulk_threshold = max(5, int(len(objects) * 0.1))
    bulk_times = {stamp for stamp, count in ts_counts.items() if count >= bulk_threshold}
    counts: Counter[int] = Counter()
    for obj in objects:
        delta = obj.edit_delta_ms()
        if obj.updated_a is not None and delta is not None and delta > threshold_ms:
            counts[obj.updated_a] += 1
        if obj.created_a is None or obj.created_t is None or obj.created_t in bulk_times:
            continue
        if obj.type == "image" or obj.type == "frame":
            continue
        counts[obj.created_a] += 1

    ordered = counts.most_common()
    if not ordered:
        return TeacherGuess(None, "unknown", "low", {})
    leader, count = ordered[0]
    runner_up = ordered[1][1] if len(ordered) > 1 else 0
    clear_leader = count >= 3 and (runner_up == 0 or count >= 2 * runner_up)
    status = "inferred" if clear_leader else "ambiguous"
    confidence = "medium" if clear_leader else "low"
    return TeacherGuess(leader if clear_leader else None, status, confidence, dict(counts))


def _lesson_slot(moment: datetime) -> tuple[int, datetime, datetime] | None:
    local_time = moment.timetz().replace(tzinfo=None)
    for number, begins, ends in SCHEDULE:
        if begins <= local_time < ends:
            return (
                number,
                datetime.combine(moment.date(), begins, tzinfo=moment.tzinfo),
                datetime.combine(moment.date(), ends, tzinfo=moment.tzinfo),
            )
    return None


def _utc_ms(moment: datetime) -> float:
    return moment.timestamp() * 1000.0


def _frame_quality(items: list[ParsedObject]) -> bool:
    """True when the frame subtree's creation timestamps are import-like."""
    created = [obj.created_t for obj in items if obj.created_t is not None]
    if len(created) < 3:
        return False
    counts = Counter(created)
    top_share = counts.most_common(1)[0][1] / len(created)
    spread_hours = (max(created) - min(created)) / MS_IN_HOUR
    return (
        top_share >= 0.9
        or (counts.most_common(1)[0][1] >= 5 and top_share >= 0.75)
        or (len(counts) <= 3 and spread_hours < 0.1)
    )


def _label_numbers(label: str | None) -> list[int]:
    """Extract lesson sequence numbers from a frame label."""
    if not label:
        return []
    match = re.search(
        r"(?:пара|практика|praktika|practice)\s*(\d+)\s*[-–—-]\s*(\d+)",
        label,
        re.IGNORECASE,
    )
    if match:
        first, last = int(match.group(1)), int(match.group(2))
        return list(range(min(first, last), max(first, last) + 1))
    match = re.search(r"(?:пара|практика|praktika|practice)\s*(\d+)", label, re.IGNORECASE)
    return [int(match.group(1))] if match else []


def _compress_ranges(numbers: set[int]) -> list[str]:
    """Render sorted lesson numbers as compact contiguous ranges."""
    if not numbers:
        return []
    ordered = sorted(numbers)
    ranges: list[tuple[int, int]] = []
    start = previous = ordered[0]
    for number in ordered[1:]:
        if number == previous + 1:
            previous = number
            continue
        ranges.append((start, previous))
        start = previous = number
    ranges.append((start, previous))
    return [str(first) if first == last else f"{first}-{last}" for first, last in ranges]


def _range_label(numbers: list[int]) -> str:
    """``[1,2,3] -> "1-3"``, ``[9] -> "9"``."""
    if not numbers:
        return ""
    if len(numbers) == 1:
        return str(numbers[0])
    return f"{min(numbers)}-{max(numbers)}"


def _bulk_stats(items: list[ParsedObject]) -> tuple[float | None, float | None]:
    """Самый частый created.t и его доля (для уверенности в импорте)."""
    created = [obj.created_t for obj in items if obj.created_t is not None]
    if not created:
        return None, None
    bulk_ms, count = Counter(created).most_common(1)[0]
    return bulk_ms, count / len(created)


def _format_dt(ms: float, timezone: str) -> str:
    """``20:00 01.12.2026`` — время для блоков по парам."""
    return _local(ms, timezone).strftime("%H:%M %d.%m.%Y")


def analyze_lessons(
    parsed: ParseResult,
    config: Config | None = None,
) -> tuple[TeacherGuess, list[LessonFinding]]:
    """Сгруппировать события фреймов по реальным временным слотам.

    Кандидат занятия появляется только если внутри фрейма есть image,
    созданный в одном из расписанных интервалов. Материал, созданный до начала
    пары, считается затронутым, если предполагаемый преподаватель правил его
    или добавлял новые объекты в любое время ПОСЛЕ окончания пары (окно не
    ограничено: тот же день, неделя, месяц — не важно). Новые изображения не
    считаются правками старого материала.
    """
    config = config or Config.defaults()
    timezone = config.timezone_name
    threshold = config.threshold_real_ms
    teacher = infer_teacher_author(
        parsed.objects, threshold, config.analysis.teacher_author_id
    )
    by_id = {obj.object_id: obj for obj in parsed.objects}
    findings: list[LessonFinding] = []
    frames_by_id = {obj.object_id: obj for obj in parsed.objects if obj.type == "frame"}
    imported_lesson_numbers: set[int] = set()
    for candidate_frame in frames_by_id.values():
        candidate_items = _descendants(candidate_frame, by_id)
        if _frame_quality(candidate_items):
            imported_lesson_numbers.update(_label_numbers(candidate_frame.label))

    for frame in (obj for obj in parsed.objects if obj.type == "frame"): 
        items = _descendants(frame, by_id)
        all_created_ts = [
            obj.created_t
            for obj in items
            if obj.created_t is not None
        ]
        if frame.created_t is not None:
            all_created_ts.append(frame.created_t)
        frame_created_ms = min(all_created_ts) if all_created_ts else None
        frame_created_iso = (
            _local(frame_created_ms, timezone).isoformat(timespec="minutes")
            if frame_created_ms is not None
            else None
        )
        bulk_ms, bulk_share = _bulk_stats(items)
        bulk_created_iso = (
            _local(bulk_ms, timezone).isoformat(timespec="minutes")
            if bulk_ms is not None
            else None
        )
        frame_imported = _frame_quality(items)
        frame_lesson_numbers = _label_numbers(frame.label)
        if frame_lesson_numbers and all(
            number in imported_lesson_numbers for number in frame_lesson_numbers
        ):
            frame_imported = True
        if frame_lesson_numbers and not _frame_quality(items):
            frame_imported = False
        images_by_slot: dict[tuple[date, int], list[ParsedObject]] = defaultdict(list)
        for obj in items:
            if obj.type != "image" or obj.created_t is None:
                continue
            moment = _local(obj.created_t, timezone)
            slot = _lesson_slot(moment)
            if slot is not None:
                images_by_slot[(moment.date(), slot[0])].append(obj)

        for (lesson_date, slot_number), images in sorted(images_by_slot.items()):
            _, starts_at, ends_at = next(s for s in SCHEDULE if s[0] == slot_number)
            tzinfo = _local(images[0].created_t or 0.0, timezone).tzinfo
            start = datetime.combine(lesson_date, starts_at, tzinfo=tzinfo)
            end = datetime.combine(lesson_date, ends_at, tzinfo=tzinfo)
            start_ms, end_ms = _utc_ms(start), _utc_ms(end)

            prep = [
                obj.created_t
                for obj in items
                if obj.created_t is not None
                and start_ms - 24 * MS_IN_HOUR <= obj.created_t < start_ms
                and not frame_imported
            ]
            preparation_iso = (
                _local(min(prep), timezone).isoformat(timespec="minutes") if prep else None
            )

            first_image_ms = min(obj.created_t for obj in images if obj.created_t is not None)
            # Правки ранее созданного материала после окончания пары (без окна).
            old_material_updates = [
                obj
                for obj in items
                if obj.created_t is not None
                and obj.updated_t is not None
                and obj.created_t < start_ms
                and obj.updated_t > end_ms
                and obj.updated_a is not None
                and teacher.author_id is not None
                and obj.updated_a == teacher.author_id
                and obj.updated_t > obj.created_t
            ]
            # Добавления преподавателем объектов (не изображений) после пары.
            post_lesson_additions = [
                obj
                for obj in items
                if obj.type not in ("image", "frame")
                and obj.created_t is not None
                and obj.created_t > end_ms
                and obj.created_a is not None
                and teacher.author_id is not None
                and obj.created_a == teacher.author_id
            ]
            old_material_updates.sort(key=lambda obj: (obj.updated_t or 0.0, obj.object_id))
            review_objects = old_material_updates + post_lesson_additions
            has_update = bool(review_objects)
            limitations = [
                "Бэкап хранит только последнее updated.t: не видна старая версия и нельзя доказать содержание изменения."
            ]
            if teacher.author_id is None:
                limitations.append("Не удалось уверенно определить автора-преподавателя по правкам старых объектов.")
            if frame_imported:
                limitations.append("created.t фрейма выглядит пакетным импортом; подготовка до пары может быть не восстановлена.")

            if frame_imported:
                status = "not_analyzable_imported"
                confidence = "low"
                explanation = "Временные метки фрейма похожи на пакетный импорт; нельзя надёжно привязать объекты к занятию."
                review_iso = None
                review_ids = []
            elif has_update:
                status = "review_signs_found"
                confidence = "medium" if teacher.status in {"inferred", "configured"} else "low"
                explanation = "После окончания пары преподаватель редактировал или добавлял объекты на фрейме."
                review_iso = (
                    _local(max(obj.updated_t or 0.0 for obj in review_objects), timezone).isoformat(timespec="minutes")
                )
                review_ids = [obj.object_id for obj in review_objects]
            else:
                status = "no_review_signs_found"
                confidence = "medium" if teacher.status in {"inferred", "configured"} else "low"
                explanation = "Изображения появились во время занятия, но изменений материала преподавателем после пары не найдено."
                review_iso = None
                review_ids = []
            if parsed.is_truncated:
                confidence = "low"
                limitations.append("Бэкап обрезан; часть событий могла отсутствовать.")

            label_range = re.search(r"(?:пара|практика|praktika|practice)\s*(\d+)\s*[-–—-]\s*(\d+)", frame.label or "", re.IGNORECASE)
            label_single = re.search(r"(?:пара|практика|praktika|practice)\s*(\d+)", frame.label or "", re.IGNORECASE)
            label_number = (
                f"{label_range.group(1)}-{label_range.group(2)}"
                if label_range
                else label_single.group(1) if label_single else None
            )
            findings.append(
                LessonFinding(
                    frame_id=frame.object_id,
                    frame_label=frame.label or "Без названия",
                    lesson_label_number=label_number,
                    local_date=lesson_date.isoformat(),
                    slot_number=slot_number,
                    start_iso=start.isoformat(timespec="minutes"),
                    end_iso=end.isoformat(timespec="minutes"),
                    status=status,
                    confidence=confidence,
                    preparation_iso=preparation_iso,
                    image_uploads=len(images),
                    first_image_iso=_local(first_image_ms, timezone).isoformat(timespec="minutes"),
                    reviewed_material_iso=review_iso,
                    reviewed_object_ids=review_ids,
                    teacher_author_id=teacher.author_id,
                    explanation=explanation,
                    limitations=limitations,
                    frame_created_iso=frame_created_iso,
                    bulk_created_iso=bulk_created_iso if frame_imported else None,
                    bulk_share=bulk_share if frame_imported else None,
                )
            )
    findings.sort(
        key=lambda f: (
            min(_label_numbers(f.frame_label), default=10**9),
            f.local_date,
            f.slot_number,
            f.frame_label.casefold(),
        )
    )
    return teacher, findings


def lesson_report_payload(
    parsed: ParseResult, teacher: TeacherGuess, findings: list[LessonFinding]
) -> dict[str, object]:
    return {
        "board": parsed.board_name,
        "meta": {
            "source_path": parsed.source_path,
            "source_kind": parsed.source_kind,
            "objects_total": len(parsed.objects),
            "is_truncated": parsed.is_truncated,
        },
        "teacher_author": asdict(teacher),
        "lessons": [item.to_dict() for item in findings],
        "limitations": [
            "Выводы основаны на одном snapshot; факт изменения содержания без истории версий/diff не доказать.",
            "Загрузка изображения во время пары — признак появления материала, не доказательство авторства студента.",
        ],
    }


def _reformat_iso(iso: str) -> str:
    """``2026-12-01T20:00+05:00`` -> ``20:00 01.12.2026``."""
    moment = datetime.fromisoformat(iso)
    return moment.strftime("%H:%M %d.%m.%Y")


def _import_confidence_word(share: float | None) -> str | None:
    if share is None:
        return None
    if share >= 0.9:
        return "высокая"
    if share >= 0.75:
        return "средняя"
    return "низкая"


def render_lesson_text(
    parsed: ParseResult,
    teacher: TeacherGuess,
    findings: list[LessonFinding],
    timezone: str = DEFAULT_TIMEZONE,
) -> str:
    """Вывод по парам: импортированные — одним блоком, остальные — с разбором."""
    lines = [f"Доска: {parsed.board_name or 'без названия'}", "Анализ пар:"]
    if teacher.author_id is not None:
        marker = " (задан в конфигурации)" if teacher.status == "configured" else " (предположение по активности)"
        lines.append(f"Предполагаемый преподаватель: автор {teacher.author_id}{marker}")
    else:
        lines.append("Предполагаемый преподаватель: определить надёжно не удалось")

    by_id = {obj.object_id: obj for obj in parsed.objects}

    # Импортированные фреймы: label, номера пар (если есть), время и доля.
    imported_frames: list[dict[str, object]] = []
    for frame in (obj for obj in parsed.objects if obj.type == "frame"):
        items = _descendants(frame, by_id)
        if not _frame_quality(items):
            continue
        bulk_ms, share = _bulk_stats(items)
        display = _format_dt(bulk_ms, timezone) if bulk_ms is not None else None
        imported_frames.append(
            {
                "label": frame.label or "Без названия",
                "numbers": _label_numbers(frame.label),
                "display": display,
                "share": share,
            }
        )
    for item in findings:
        if item.status != "not_analyzable_imported":
            continue
        display = (
            _reformat_iso(item.bulk_created_iso)
            if item.bulk_created_iso
            else None
        )
        imported_frames.append(
            {
                "label": item.frame_label,
                "numbers": _label_numbers(item.frame_label),
                "display": display,
                "share": item.bulk_share,
            }
        )

    # Неимпортированные фреймы с разбором.
    analyzed: dict[str, list[LessonFinding]] = defaultdict(list)
    for item in findings:
        if item.status == "not_analyzable_imported":
            continue
        analyzed[item.frame_id].append(item)
    # Номера, заявленные неимпортированными фреймами, из импорта убираем.
    analyzed_numbers: set[int] = set()
    for frame_findings in analyzed.values():
        for item in frame_findings:
            analyzed_numbers.update(_label_numbers(item.frame_label))
    numbered_imported: dict[int, dict[str, object]] = {}
    for entry in imported_frames:
        for number in entry["numbers"]:
            if number not in analyzed_numbers:
                numbered_imported[number] = entry

    has_blocks = bool(numbered_imported) or any(
        entry["numbers"] for entry in imported_frames
    ) or bool(analyzed)
    if not has_blocks:
        lines.extend([
            "Занятия с изображениями, добавленными внутри заданных временных интервалов, не найдены.",
            "Это не означает, что преподаватель не работал: snapshot не содержит полной истории событий.",
        ])
        if parsed.is_truncated:
            lines.append("Предупреждение: бэкап обрезан, часть событий могла отсутствовать.")
        return "\n".join(lines)

    # Блоки импортированных диапазонов (сливаются соседние пары с одним временем).
    ordered_imported = sorted(numbered_imported)
    index = 0
    while index < len(ordered_imported):
        number = ordered_imported[index]
        entry = numbered_imported[number]
        display = entry["display"]
        end_index = index
        while (
            end_index + 1 < len(ordered_imported)
            and ordered_imported[end_index + 1] == ordered_imported[end_index] + 1
            and numbered_imported[ordered_imported[end_index + 1]]["display"] == display
        ):
            end_index += 1
        group_numbers = ordered_imported[index : end_index + 1]
        share = max(
            (
                numbered_imported[n]["share"]
                for n in group_numbers
                if numbered_imported[n]["share"] is not None
            ),
            default=None,
        )
        lines.append(f"Пара {_range_label(group_numbers)} импорт")
        if display:
            lines.append(f"Все создано в одно время: {display}")
        confidence = _import_confidence_word(share)
        if confidence:
            percent = f"{share * 100:.0f}%" if share is not None else ""
            lines.append(f"Уверенность в импорте: {confidence} ({percent} объектов)")
        index = end_index + 1

    # Импортированные фреймы без номеров пар — группируются по времени создания.
    unnumbered_imported: dict[str, list[tuple[str, float | None]]] = defaultdict(list)
    for entry in imported_frames:
        if entry["numbers"]:
            continue
        unnumbered_imported[str(entry["display"])].append(
            (str(entry["label"]), entry["share"])
        )
    for display in sorted(unnumbered_imported):
        labels, shares = zip(*unnumbered_imported[display], strict=False)
        unique_labels = list(dict.fromkeys(labels))
        if len(unique_labels) == 1:
            lines.append(f"Фрейм «{unique_labels[0]}» импорт")
        else:
            shown = ", ".join(f"«{label}»" for label in unique_labels[:3])
            rest = len(unique_labels) - 3
            suffix = f" и ещё {rest}" if rest > 0 else ""
            lines.append(f"Фреймы {shown}{suffix}: импорт (всего {len(unique_labels)})")
        if display != "None":
            lines.append(f"Все создано в одно время: {display}")
        valid_shares = [share for share in shares if share is not None]
        if valid_shares:
            share = max(valid_shares)
            confidence = _import_confidence_word(share)
            if confidence:
                percent = f"{share * 100:.0f}%"
                lines.append(f"Уверенность в импорте: {confidence} ({percent} объектов)")

    # Блоки неимпортированных пар по фреймам, в порядке номеров пар.
    def _frame_min_number(frame_id: str) -> int:
        frame = by_id.get(frame_id)
        numbers = _label_numbers(frame.label) if frame else []
        return min(numbers, default=10**9)

    for frame_id in sorted(analyzed, key=_frame_min_number):
        frame_findings = analyzed[frame_id]
        frame = by_id.get(frame_id)
        numbers = sorted(
            {number for item in frame_findings for number in _label_numbers(item.frame_label)}
        )
        if numbers:
            lines.append(f"Пара {_range_label(numbers)} Не импортирована")
        else:
            lines.append(f"Фрейм «{frame.label or 'Без названия'}» (номер пары не указан)")
        created_ts: list[float] = []
        if frame is not None and frame.created_t is not None:
            created_ts.append(frame.created_t)
        if frame is not None:
            created_ts.extend(
                obj.created_t
                for obj in _descendants(frame, by_id)
                if obj.created_t is not None
            )
        if created_ts:
            lines.append(f"Время создания пары: {_format_dt(min(created_ts), timezone)}")
        lesson_times: list[str] = []
        for item in frame_findings:
            slot = next(s for s in SCHEDULE if s[0] == item.slot_number)
            lesson_times.append(
                f"{slot[1].strftime('%H:%M')}-{slot[2].strftime('%H:%M')} ({item.local_date})"
            )
        if lesson_times:
            lines.append("Время когда пара велась: " + ", ".join(sorted(set(lesson_times))))
            total_images = sum(item.image_uploads for item in frame_findings)
            lines.append(f"Изображения студентов добавлены во время пары: {total_images}")
        worked = any(item.status == "review_signs_found" for item in frame_findings)
        if worked:
            lines.append("Работа с результатами студентов велась")
            lines.append(
                "Преподаватель редактировал или добавлял объекты на фрейме после окончания пары"
            )
        else:
            lines.append("Работа с результатами студентов не велась")
            lines.append(
                "Изменений материала преподавателем после окончания пары не найдено"
            )

    if parsed.is_truncated:
        lines.append("Предупреждение: бэкап обрезан, часть событий могла отсутствовать.")
    lines.append("Примечание: отсутствие признаков не доказывает отсутствие работы; snapshot не содержит истории версий.")
    return "\n".join(lines)
