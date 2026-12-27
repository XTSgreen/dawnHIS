"""医嘱剂量与包装/计价单位换算辅助。"""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING

from apps.kernel import facade as kernel

QUANT = Decimal("0.0001")


def default_authorized_qty(dose, total_doses, pack_dose) -> Decimal:
    """按医嘱临床剂量与目录包装剂量换算默认授权/发药数量。"""
    doses = Decimal(int(total_doses or 1))
    strength = Decimal(str(pack_dose if pack_dose is not None else "1"))
    if strength <= 0 or strength == Decimal("1"):
        return (Decimal(str(dose)) * doses).quantize(QUANT)
    converted = kernel.registry.vocabularies.convert_dose_to_dispense_qty(
        Decimal(str(dose)) * doses, None, pack_strength=strength,
    )
    return converted.to_integral_value(rounding=ROUND_CEILING).quantize(QUANT)
