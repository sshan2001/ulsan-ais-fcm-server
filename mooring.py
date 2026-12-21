"""Shared oil buoy positions used for both labeling and motion decisions."""

from dataclasses import dataclass


@dataclass(frozen=True)
class OilBuoy:
    name: str
    center: tuple[float, float]
    radius_m: int

    @property
    def label(self) -> str:
        return f"{self.name} 부이"


# Southern S-OIL SPM = pilot NO.1, northern = NO.2.
OIL_BUOYS = (
    OilBuoy("SK_B#2", (35.438800, 129.393400), 350),
    OilBuoy("SK_B#3", (35.429500, 129.393300), 350),
    # 울산항 항로표지 현황도 (2025-10-31), B56(B호) and B55(A호).
    OilBuoy("S.OIL_B#1", (35.396666667, 129.393083333), 400),
    OilBuoy("S.OIL_B#2", (35.407027778, 129.395416667), 400),
)
BY_LABEL = {buoy.label: buoy for buoy in OIL_BUOYS}
