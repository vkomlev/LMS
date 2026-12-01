"""tsk-511/512/513 — схемы перерывов, начислений и ручной цены."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

ChargeStatus = Literal["open", "closed"]


class BreakRead(BaseModel):
    id: int
    student_id: int
    full_name: Optional[str] = None
    starts_on: date
    ends_on: date
    note: Optional[str] = None
    created_at: Optional[datetime] = None
    #: Сколько занятий этот перерыв сейчас гасит — чтобы последствие было видно.
    paused_lessons: int = 0


class BreakWriteRequest(BaseModel):
    """Границы включительные: «с 10 по 24» закрывает и 10-е, и 24-е."""

    starts_on: date
    ends_on: date
    note: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _range_is_sane(self) -> "BreakWriteRequest":
        if self.ends_on < self.starts_on:
            raise ValueError("Конец перерыва не может быть раньше начала")
        return self


class BreakCreateRequest(BreakWriteRequest):
    student_id: int


class ChargeRead(BaseModel):
    """Начисление за месяц с расшифровкой: из чего сложилась сумма."""

    id: int
    student_id: int
    full_name: Optional[str] = None
    group_id: int
    group_name: str
    period: date
    #: Что сказал расчёт по тарифу и расписанию.
    calculated_minor: int
    #: Сумма, поставленная руками на этот месяц. Пусто — считается расчётом.
    manual_minor: Optional[int] = None
    #: Переносы с прошлых месяцев и ручные поправки, со знаком.
    adjustments_minor: int = 0
    adjustment_details: Optional[str] = None
    #: Итог: (ручная либо расчётная) + поправки.
    total_minor: int
    expected_lessons: int
    break_lessons: int
    #: Занятий месяца до прихода ученика — вычитается наравне с перерывом
    #: (tsk-630). Знаменатель доли — по-прежнему `expected_lessons`.
    not_started_lessons: int = 0
    #: Занятий, которые сетка месяца предполагала, а их не было — за них не
    #: берут денег (tsk-756). Вычитается наравне с перерывом и «до прихода».
    missing_lessons: int = 0
    #: Занятий месяца на днях ПОСЛЕ ухода ученика — зеркало «до прихода»
    #: (tsk-804). Вычитается наравне с остальными тремя.
    after_leave_lessons: int = 0
    status: ChargeStatus
    closed_at: Optional[datetime] = None
    #: У ученика стоит ручная ЦЕНА (не сумма месяца) — расчёт её не перебивает.
    has_price_override: bool = False
    override_minor: Optional[int] = None
    #: tsk-010, факт оплаты. Не хранится в начислении, а считается по платежам.
    paid_minor: int = 0
    #: Чек приложен, решения маркетолога ещё нет. Долгом не считается.
    pending_minor: int = 0
    due_minor: int = 0
    #: Пришло больше начисленного — видно отдельно, а не прячется в «оплачено».
    overpaid_minor: int = 0
    #: Срок вышел, а деньги так и не пришли — повод напомнить.
    is_overdue: bool = False
    #: Среди подтверждённых платежей месяца есть отмеченный руками (tsk-1040):
    #: маркетолог поставил деньги сам, не через чек/шлюз — на такое стоит
    #: смотреть внимательнее (сумма, ученик не перепутаны).
    has_manual_payment: bool = False
    #: tsk-1579: id подтверждённого ручного платежа — чтобы маркетолог мог сбросить
    #: отметку прямо с экрана начислений (reverse, tsk-1022). Пусто — сбрасывать
    #: нечего: ручной подтверждённый платёж отсутствует (или он единственный и
    #: уже сброшен).
    manual_payment_id: Optional[int] = None
    #: tsk-1194: остаток, принятый как уход без оплаты. Не долг: в итоги,
    #: напоминания и рассылки не входит. 0 — исхода нет либо остаток оплачен.
    written_off_minor: int = 0
    written_off_at: Optional[datetime] = None


class ManualAmountRequest(BaseModel):
    amount_minor: int = Field(ge=0)


class PriceOverrideRead(BaseModel):
    id: int
    student_id: int
    full_name: Optional[str] = None
    group_id: int
    group_name: str
    price_minor: int
    note: Optional[str] = None
    ends_on: Optional[date] = Field(
        default=None,
        description=(
            "Последний месяц действия цены; пусто — бессрочно. Цена применяется "
            "к месяцу, если срок не раньше его первого числа (tsk-866)"
        ),
    )


class PriceOverrideRequest(BaseModel):
    student_id: int
    group_id: int
    price_minor: int = Field(ge=0)
    note: Optional[str] = Field(default=None, max_length=500)
    ends_on: Optional[date] = Field(
        default=None,
        description=(
            "Последний месяц действия цены. Пусто — бессрочно: так и надо, если "
            "это договорённость о цене. Временную фиксацию («сумма августа перед "
            "выпуском») закрывайте датой — примечание словами уже один раз не "
            "сработало, и цена пережила выпуск ученика (tsk-866)"
        ),
    )


class ClosePeriodRequest(BaseModel):
    period: date

    @model_validator(mode="after")
    def _is_month_start(self) -> "ClosePeriodRequest":
        if self.period.day != 1:
            raise ValueError("Период — первое число месяца")
        return self


class RecalculateResult(BaseModel):
    period: date
    touched: int
    #: tsk-1194: строки прошедшего месяца, которые не пересчитаны, потому что
    #: месяц закрыт или по нему уже платили. Решает человек, а не пересчёт.
    skipped_locked: int = 0


class BlockHoldRead(BaseModel):
    """Отсрочка блокировки за неоплату (tsk-744)."""

    id: int
    student_id: int
    student_name: Optional[str] = None
    until: date
    reason: str
    created_by: Optional[int] = None
    created_by_name: Optional[str] = None
    created_at: datetime
    cancelled_at: Optional[datetime] = None
    #: Действует прямо сейчас. Считает сервер: «сегодня» у него и у браузера
    #: ученика — разные дни в разных поясах, а гейт доступа идёт по серверному.
    is_active: bool


class BlockHoldRequest(BaseModel):
    """Отложить блокировку ученику до дня включительно.

    Причина обязательна и здесь, и в сервисе, и в CHECK таблицы: строка
    «отложено» без объяснения через месяц не отличается от ошибки. Верхнюю
    границу срока проверяет сервис — она зависит от «сегодня», которого схема
    не знает.
    """

    student_id: int
    until: date
    reason: str = Field(min_length=1, max_length=500)
