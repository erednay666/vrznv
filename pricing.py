"""Pricing helpers for the vrznv China-buyout Telegram bot."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

RUB_PER_CNY = Decimal("14.5")
COMMISSION_RATE = Decimal("0.075")
SHIPPING_PER_KG = Decimal("800")
CENT = Decimal("0.01")


@dataclass(frozen=True)
class PriceBreakdown:
    goods_rub: Decimal
    commission_rub: Decimal
    shipping_rub: Decimal
    total_rub: Decimal


def calculate_total(price_cny: Decimal, weight_kg: Decimal) -> PriceBreakdown:
    """Calculate an indicative total using the configured public rates."""
    if price_cny <= 0:
        raise ValueError("Цена товара должна быть больше нуля.")
    if weight_kg <= 0:
        raise ValueError("Вес должен быть больше нуля.")

    goods = (price_cny * RUB_PER_CNY).quantize(CENT, rounding=ROUND_HALF_UP)
    commission = (goods * COMMISSION_RATE).quantize(CENT, rounding=ROUND_HALF_UP)
    shipping = (weight_kg * SHIPPING_PER_KG).quantize(CENT, rounding=ROUND_HALF_UP)
    total = (goods + commission + shipping).quantize(CENT, rounding=ROUND_HALF_UP)
    return PriceBreakdown(goods, commission, shipping, total)


def parse_positive_decimal(raw: str, field_name: str) -> Decimal:
    """Parse a positive decimal; accepts comma or dot as decimal separator."""
    normalized = raw.strip().replace(" ", "").replace(",", ".")
    try:
        value = Decimal(normalized)
    except Exception as exc:
        raise ValueError(f"Не получилось распознать {field_name}. Введи число, например 400 или 1,2.") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{field_name.capitalize()} должно быть числом больше нуля.")
    return value


def format_money(value: Decimal) -> str:
    """Format RUB with spaces as thousands separators and comma decimals."""
    rounded = value.quantize(CENT, rounding=ROUND_HALF_UP)
    rendered = f"{rounded:,.2f}".replace(",", " ").replace(".", ",")
    if rendered.endswith(",00"):
        rendered = rendered[:-3]
    return rendered


def format_decimal(value: Decimal) -> str:
    rendered = format(value.normalize(), "f")
    return rendered.replace(".", ",")
