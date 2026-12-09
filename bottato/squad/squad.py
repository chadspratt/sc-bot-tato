from __future__ import annotations

from loguru import logger
from typing import Dict, Tuple

from sc2.bot_ai import BotAI
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

from bottato.unit_reference_helper import UnitReferenceHelper
from bottato.unit_types import UnitTypes


class Squad():
    def __init__(
        self,
        bot: BotAI,
        name: str = "",
        color: Tuple[int, int, int] = (0, 255, 0),
    ):
        self.bot = bot
        self.color = color
        self.name = name

        self.units: Units = Units([], bot_object=bot)

    def draw_debug_box(self):
        return

    def __repr__(self) -> str:
        unit_counts = UnitTypes.count_units_by_type(self.units)
        return f"BaseSquad({self.name},{unit_counts})"

    def update_references(self):
        self.units = UnitReferenceHelper.get_updated_units(self.units)

    @property
    def is_empty(self) -> bool:
        return len(self.units) == 0

    @property
    def position(self) -> Point2:
        return self.units.center

    def remove(self, unit: Unit):
        logger.debug(f"Removing {unit} from {self.name} squad")
        try:
            self.units.remove(unit)
            if self.name == "unassigned":
                pass
        except ValueError:
            logger.debug("Unit not found in squad")

    def remove_by_tag(self, unit_tag: int):
        for unit in self.units:
            if unit.tag == unit_tag:
                self.remove(unit)
                break

    def recruit(self, new_unit: Unit):
        for unit in self.units:
            if unit.tag == new_unit.tag:
                return
        self.units.append(new_unit)

    def recruit_all(self, new_units: Units):
        for new_unit in new_units:
            for unit in self.units:
                if unit.tag == new_unit.tag:
                    continue
            self.units.append(new_unit)

    def transfer(self, unit: Unit, to_squad: Squad):
        self.remove(unit)
        to_squad.recruit(unit)

    def transfer_all(self, to_squad: Squad):
        for unit in [u for u in self.units]:
            self.transfer(unit, to_squad)

    # def transfer_by_type(self, unit_type: UnitTypeId, to_squad: BaseSquad) -> bool:
    #     for unit in self.units:
    #         if unit.type_id == unit_type:
    #             self.transfer(unit, to_squad)
    #             return True
    #     return False

    def unit_count(self, unit: Unit) -> int:
        _has = sum([1 for u in self.units if u.type_id is unit.type_id])
        logger.debug(f"{self.name} squad has {_has} {unit.type_id.name}")
        return _has
