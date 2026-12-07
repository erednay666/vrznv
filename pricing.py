"""Тарифы vrznv: курс, доставка и расчёт стоимости."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

# Курс: 16 рублей за 1 юань. Комиссия отключена.
RUB_PER_CNY = Decimal("16")
COMMISSION_RATE = Decimal("0")
SHIPPING_PER_KG = Decimal("800")


@dataclass(frozen=True)
class Breakdown:
    goods_rub: Decimal
    commission_rub: Decimal
    shipping_rub: Decimal
    total_rub: Decimal


def parse_positive_decimal(raw: str, field: str) -> Decimal:
    text = (raw or "").strip().replace(",", ".").replace(" ", "")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"{field}: не похоже на число. Введи, например, 400 или 0,8.")
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{field}: число должно быть больше нуля.")
    return value


def calculate_total(price_cny: Decimal, weight_kg: Decimal) -> Breakdown:
    goods = price_cny * RUB_PER_CNY
    commission = goods * COMMISSION_RATE
    shipping = weight_kg * SHIPPING_PER_KG
    return Breakdown(
        goods_rub=goods,
        commission_rub=commission,
        shipping_rub=shipping,
        total_rub=goods + commission + shipping,
    )


def format_decimal(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", ",")


def format_money(value: Decimal) -> str:
    whole = int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return f"{whole:,}".replace(",", " ")