from __future__ import annotations

from loguru import logger
from typing import Dict, Tuple

from cython_extensions.geometry import cy_distance_to, cy_towards
from cython_extensions.units_utils import cy_center, cy_closest_to
from sc2.bot_ai import BotAI
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2, Point3
from sc2.unit import Unit
from sc2.units import Units

from bottato.enemy import Enemy
from bottato.enums import SquadFormationType, UnitMicroType
from bottato.log_helper import LogHelper
from bottato.map.map import Map
from bottato.micro.base_unit_micro import BaseUnitMicro
from bottato.micro.micro_factory import MicroFactory
from bottato.mixins import GeometryMixin, timed, timed_async
from bottato.squad.formation import ParentFormation
from bottato.squad.squad import Squad


class FormationSquad(Squad, GeometryMixin):
    def __init__(
        self,
        bot: BotAI,
        enemy: Enemy,
        map: Map,
        name: str,
        color: Tuple[int, int, int] = (0, 255, 0),
    ):
        super().__init__(bot, name, color)
        self.enemy = enemy
        self.map = map
        self.orders = []
        self._destination: Point2 | None = None
        self.previous_position: Point2 | None = None
        # self.targets: Units = Units([], bot_object=self.bot)
        self.parent_formation: ParentFormation = ParentFormation(self.bot, self.map)
        self.destination_facing: float | None = None
        self.last_ungrouped_time: float = -5
        self.executed_positions: Dict[int, Point2] = {}

    # def __repr__(self):
    #     return f"FormationSquad({self.name},{len(self.units)} units, {len(self.parent_formation.formations)} formations)"

    @timed
    def draw_debug_box(self):
        if self.parent_formation.front_center:
            self.bot.client.debug_sphere_out(self.convert_point2_to_3(self.parent_formation.front_center, self.bot), 1.5, (0, 255, 255))
            if self.parent_formation.destination:
                self.bot.client.debug_sphere_out(self.convert_point2_to_3(self.parent_formation.destination, self.bot), 1.5, (255, 0, 255))

            previous_point3: Point3 = self.convert_point2_to_3(self.parent_formation.front_center, self.bot)
            if self.parent_formation.path:
                i = 0
                self.bot.client.debug_text_3d(f"{i};{previous_point3}", previous_point3, (255, 255, 255), size=9)
                for point in self.parent_formation.path:
                    i += 1
                    next_point3: Point3 = self.convert_point2_to_3(point, self.bot)
                    self.bot.client.debug_line_out(previous_point3, next_point3, (255, 50, 50))
                    self.bot.client.debug_sphere_out(next_point3, 0.7, (255, 50, 50))
                    self.bot.client.debug_text_3d(f"{i};{next_point3}", next_point3, (255, 255, 255), size=10)
                    previous_point3 = next_point3
            if self._destination:
                destination3: Point3 = self.convert_point2_to_3(self._destination, self.bot)
                self.bot.client.debug_line_out(previous_point3, destination3, (255, 50, 50))
                self.bot.client.debug_sphere_out(destination3, 0.5, (255, 50, 50))

    @property
    def position(self) -> Point2:
        if self.parent_formation.front_center:
            return self.parent_formation.front_center
        elif self.units:
            return Point2(cy_center(self.units))
        return self.bot.start_location

    def transfer(self, unit: Unit, to_squad: Squad):
        super().transfer(unit, to_squad)
        self.update_formation(reset=True)

    def transfer_all(self, to_squad: Squad):
        super().transfer_all(to_squad)
        self.update_formation(reset=True)

    def recruit(self, new_unit: Unit):
        super().recruit(new_unit)
        self.update_formation(reset=True)

    def get_report(self) -> str:
        has = len(self.units)
        return f"{self.name}({has})"

    @timed
    def update_formation(self, reset=False):
        # decide formation(s)
        if reset:
            self.parent_formation.clear()
        if not self.parent_formation.formations:
            unit_type_offsets = {
                UnitTypeId.MARINE: 0,
                UnitTypeId.BANSHEE: 0,
                UnitTypeId.VIKINGFIGHTER: 0,
                UnitTypeId.VIKINGASSAULT: 1,
                UnitTypeId.MARAUDER: 1.5,
                UnitTypeId.REAPER: 1.5,
                UnitTypeId.HELLION: 2,
                UnitTypeId.WIDOWMINE: 2.5,
                UnitTypeId.CYCLONE: 3,
                UnitTypeId.BATTLECRUISER: 3.4,
                UnitTypeId.GHOST: 4.5,
                UnitTypeId.THOR: 4.5,
                UnitTypeId.SIEGETANK: 4.5,
                UnitTypeId.RAVEN: 5,
                UnitTypeId.MEDIVAC: 5,
                UnitTypeId.LIBERATOR: 6,
            }
            for unit_type, y_offset in unit_type_offsets.items():
                self.add_unit_formation(unit_type, -y_offset)

        logger.debug(f"squad {self.name} formation: {self.parent_formation}")

    def add_unit_formation(self, unit_type: UnitTypeId, y_offset: int) -> bool:
        units: Units
        if unit_type in (UnitTypeId.WIDOWMINEBURROWED, UnitTypeId.WIDOWMINE):
            units = self.units.of_type((UnitTypeId.WIDOWMINEBURROWED, UnitTypeId.WIDOWMINE))
        elif unit_type in (UnitTypeId.SIEGETANKSIEGED, UnitTypeId.SIEGETANK):
            units = self.units.of_type((UnitTypeId.SIEGETANKSIEGED, UnitTypeId.SIEGETANK))
        elif unit_type in (UnitTypeId.THOR, UnitTypeId.THORAP):
            units = self.units.of_type((UnitTypeId.THOR, UnitTypeId.THORAP))
        elif unit_type in (UnitTypeId.LIBERATOR, UnitTypeId.LIBERATORAG):
            units = self.units.of_type((UnitTypeId.LIBERATOR, UnitTypeId.LIBERATORAG))
        elif unit_type in (UnitTypeId.HELLION, UnitTypeId.HELLIONTANK):
            units = self.units.of_type((UnitTypeId.HELLION, UnitTypeId.HELLIONTANK))
        else:
            units = self.units.of_type(unit_type)
        if units:
            if units.first.is_flying:
                self.parent_formation.add_formation(SquadFormationType.LINE, units.tags, Point2((0, y_offset)), unit_radius=units[0].radius)
            else:
                self.parent_formation.add_formation(SquadFormationType.COLUMNS, units.tags, Point2((0, y_offset)), unit_radius=units[0].radius)
            return True
        return False

    @timed_async
    async def move(self, destination: Point2, facing_position: Point2 | None = None, force_move: bool = False):
        if not self.units:
            return

        if not self.is_grouped:
            self._destination = await self.get_regroup_position(destination)
        else:
            self._destination = destination

        most_grouped_unit, grouped_units = self.get_most_grouped_unit(self.units, self.bot, 10)
        if facing_position is None:
            if destination == self.position:
                facing_position = destination + (destination - most_grouped_unit.position)
            else:
                facing_position = destination + (destination - self.position)
        self.destination_facing = self.get_facing(destination, facing_position)

        do_harass = self.units.amount < 5

        # 1/3 of total command execution time
        formation_positions = self.parent_formation.get_unit_destinations(self._destination, self.units, grouped_units, self.destination_facing)

        logger.debug(f"squad {self.name} moving from {self.position} to {self._destination} with {formation_positions.values()}")
        for unit in self.units:
            if unit.tag in formation_positions:
                if unit.tag in self.bot.unit_tags_received_action:
                    continue
                if formation_positions[unit.tag] is None:
                    continue
                # don't spam duplicate move commands
                previous_position = self.executed_positions.get(unit.tag, None)
                micro: BaseUnitMicro = MicroFactory.get_unit_micro(unit)
                micro_func = micro.harass if do_harass else micro.move
                # 1/3 of total command execution time
                if await micro_func(unit, formation_positions[unit.tag], force_move, previous_position=previous_position) == UnitMicroType.MOVE:
                    self.executed_positions[unit.tag] = formation_positions[unit.tag]
                elif unit.tag in self.executed_positions:
                    del self.executed_positions[unit.tag]

    @timed
    def is_grouped(self) -> bool:
        if self.bot.time - self.last_ungrouped_time < 2:
            # give it a couple seconds to regroup before checking again
            return False
        if self.units:
            squad_size = self.units.amount
            desired_radius = 10 if squad_size > 20 else 5 if squad_size > 10 else 3
            most_grouped_unit, grouped_units = self.get_most_grouped_unit(self.units, self.bot, desired_radius)
            if most_grouped_unit:
                distance_limit = 18 ** 2
                units_out_of_formation = self.units.filter(lambda u: u.age == 0 and u.tag not in grouped_units.tags and u.distance_to_squared(most_grouped_unit) > distance_limit)
                if len(units_out_of_formation) / len(self.units) < 0.4:
                    return True
                else:
                    self.last_ungrouped_time = self.bot.time
        return False
    
    @timed_async
    async def get_regroup_position(self, target_position: Point2) -> Point2:
        LogHelper.add_log(f"{self.name} regrouping")
        sieged_tanks = self.bot.units.of_type(UnitTypeId.SIEGETANKSIEGED).filter(lambda u: u.distance_to_squared(self.position) < 225)
        army_center: Point2
        if sieged_tanks:
            # regroup on sieged tanks so as not to abandon them
            army_center = cy_closest_to(target_position, sieged_tanks).position
        else:
            army_center = cy_closest_to(target_position, self.units).position
            # back off if too close to enemy
            closest_enemy = army_center.closest(self.bot.enemy_units) if self.bot.enemy_units else None
            remaining_distance = 15 - cy_distance_to(closest_enemy.position, army_center) if closest_enemy else 0
            if remaining_distance > 0:
                path = self.map.get_path_points(army_center, self.bot.start_location)
                i = 0
                while i + 1 < len(path):
                    army_center = path[i + 1]
                    next_node_distance = cy_distance_to(path[i], path[i + 1])
                    remaining_distance -= next_node_distance
                    if remaining_distance < 0:
                        army_center = Point2(cy_towards(path[i + 1], path[i], -remaining_distance))
                        break
                    i += 1
        return army_center
