from typing import Dict

from sc2.bot_ai import BotAI
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.position import Point2
from sc2.unit import Unit

from bottato.building.special_locations import SpecialLocations
from bottato.economy.production import Production
from bottato.economy.workers import Workers
from bottato.enums import BuildResponseCode, BuildType
from bottato.mixins import GeometryMixin
from bottato.tactics import Tactics


class BuildStep(GeometryMixin):
    unit_in_charge: Unit | None = None
    check_idle: bool = False
    last_cancel_time: float = -10
    start_time: float = 0.0
    completed_time: float | None = None
    is_in_progress: bool = False
    interrupted_count: int = 0

    def __init__(self, unit_type: UnitTypeId | UpgradeId, bot: BotAI, workers: Workers,
                 production: Production, tactics: Tactics) -> None:
        self.bot = bot
        self.workers = workers
        self.production = production
        self.tactics = tactics
        self.map = self.tactics.map

        self.friendly_name = unit_type.name
        self.builder_type: set[UnitTypeId] = self.production.get_builder_type(unit_type)
        if unit_type == UnitTypeId.REFINERYRICH:
            self.cost = bot.calculate_cost(UnitTypeId.REFINERY)
            self.supply_cost = 0
        else:
            self.cost = bot.calculate_cost(unit_type)
            if isinstance(unit_type, UpgradeId) or self.builder_type == UnitTypeId.SCV:
                self.supply_cost = 0
            else:
                self.supply_cost = bot.calculate_supply_cost(unit_type)

    # def __repr__(self) -> str:
    #     return ""

    def update_references(self):
        pass

    def draw_debug_box(self):
        pass

    def is_unit_type(self, unit_type_id: UnitTypeId | UpgradeId) -> bool:
        return False
    
    def is_unit_production_facility(self) -> bool:
        return False

    def is_upgrade_type(self, upgrade_id: UpgradeId) -> bool:
        return False

    def is_unit(self) -> bool:
        return False
    
    def get_unit_type_id(self) -> UnitTypeId:
        return UnitTypeId.NOTAUNIT
    
    def get_upgrade_type_id(self) -> UpgradeId:
        return UpgradeId.NULL

    def get_type(self) -> UnitTypeId | UpgradeId:
        unit_type = self.get_unit_type_id()
        if unit_type == UnitTypeId.NOTAUNIT:
            return self.get_upgrade_type_id()
        return unit_type
    
    def get_structure_being_built(self) -> Unit | None:
        return None
    
    def is_same_structure(self, structure: Unit) -> bool:
        return False
    
    def set_unit_being_built(self, unit: Unit):
        pass
    
    def manhattan_distance(self, point: Point2) -> float:
        return 9999
    
    def has_position_reserved(self) -> bool:
        return False

    def get_position(self) -> Point2 | None:
        return None
    
    def get_readiness_to_build(self) -> float:
        return 1.0

    async def execute(self, special_locations: SpecialLocations,
                      detected_enemy_builds: Dict[BuildType, float],
                      floating_building_destinations: Dict[int, Point2]
                      ) -> BuildResponseCode:
        # override in subclasses
        return BuildResponseCode.FAILED

    def cancel_construction(self):
        pass

    async def is_interrupted(self) -> bool:
        return False
