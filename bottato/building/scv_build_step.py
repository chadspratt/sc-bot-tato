from loguru import logger
from typing import Dict, List

from cython_extensions.geometry import cy_distance_to, cy_distance_to_squared
from cython_extensions.type_checking.wrappers import cy_towards
from cython_extensions.units_utils import cy_closer_than, cy_closest_to
from sc2.bot_ai import BotAI
from sc2.data import Race
from sc2.ids.ability_id import AbilityId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.position import Point2
from sc2.protocol import ConnectionAlreadyClosedError, ProtocolError
from sc2.unit import Unit
from sc2.unit_command import UnitCommand
from sc2.units import Units

from bottato.building.build_step import BuildStep
from bottato.building.special_locations import SpecialLocations
from bottato.economy.production import Production
from bottato.economy.workers import Workers
from bottato.enums import (
    BuildResponseCode,
    BuildType,
    ExpansionSelection,
    Tactic,
    UnitMicroType,
    WorkerJobType,
)
from bottato.log_helper import LogHelper
from bottato.magic_numbers import MagicNumbers as MN
from bottato.map.destructibles import BUILDING_RADIUS
from bottato.micro.base_unit_micro import BaseUnitMicro
from bottato.micro.micro_factory import MicroFactory
from bottato.mixins import GeometryMixin, timed, timed_async
from bottato.tactics import Tactics
from bottato.tech_tree import TECH_TREE
from bottato.unit_reference_helper import UnitReferenceHelper
from bottato.unit_types import UnitTypes


class SCVBuildStep(BuildStep):
    unit_type_id: UnitTypeId
    position: Point2 | None = None
    unit_being_built: Unit | None = None
    geysir: Unit | None = None
    worker_in_position_time: float | None = None
    no_position_count: int = 0
    claimed_geysers: Dict[int, float] = {}
    cancel_count: int = 0

    def __init__(self, unit_type_id: UnitTypeId, bot: BotAI, workers: Workers, production: Production, tactics: Tactics) -> None:
        super().__init__(unit_type_id, bot, workers, production, tactics)
        if unit_type_id == UnitTypeId.REFINERYRICH:
            unit_type_id = UnitTypeId.REFINERY
        self.unit_type_id = unit_type_id

    def __repr__(self) -> str:
        builder = self.unit_in_charge if self.unit_in_charge else self.builder_type
        target = ""
        if self.unit_being_built:
            target = f"{self.unit_being_built} {self.unit_being_built.build_progress}"
        else:
            target = self.unit_type_id.name

        return f"{target}-built by {builder}"

    def update_references(self):
        logger.debug(f"unit in charge: {self.unit_in_charge}")
        target_unit = self.unit_being_built if self.unit_being_built else self.geysir
        # update unit_in_charge which may have been swapped by the worker manager
        if self.position and (self.unit_type_id != UnitTypeId.REFINERY or target_unit):
            for assignment in self.workers.assignments_by_job[WorkerJobType.BUILD]:
                if assignment.target_position == self.position and assignment.unit_available and not assignment.on_attack_break:
                    self.unit_in_charge = assignment.unit
                    break
            else:
                self.unit_in_charge = None
            # self.unit_in_charge = self.workers.get_builder(self.position, self.unit_type_id, target_unit)
        else:
            self.unit_in_charge = None
        if self.geysir:
            try:
                self.geysir = UnitReferenceHelper.get_updated_unit(self.geysir)
            except UnitReferenceHelper.UnitNotFound:
                self.geysir = None
        if self.unit_being_built:
            previous_build_progress = self.unit_being_built.build_progress
            try:
                self.unit_being_built = UnitReferenceHelper.get_updated_unit(self.unit_being_built)
                if self.unit_being_built.build_progress != previous_build_progress and self.start_time == 0.0:
                    self.start_time = self.bot.time
            except UnitReferenceHelper.UnitNotFound:
                self.unit_being_built = None

    @timed
    def draw_debug_box(self):
        if self.unit_in_charge is not None:
            self.bot.client.debug_sphere_out(self.unit_in_charge, 1, (255, 130, 0))
            if self.position:
                self.bot.client.debug_line_out(self.unit_in_charge, self.convert_point2_to_3(self.position, self.bot), (255, 130, 0))
            if self.unit_type_id:
                self.bot.client.debug_text_world(
                    self.unit_type_id.name, self.unit_in_charge.position3d)
        if self.position:
            self.bot.client.debug_box2_out(self.convert_point2_to_3(self.position, self.bot), 0.5)
            if self.unit_type_id is not None:
                self.bot.client.debug_text_world(
                    self.unit_type_id.name, self.convert_point2_to_3(self.position, self.bot)
                )
    
    def is_unit_type(self, unit_type_id: UnitTypeId | UpgradeId) -> bool:
        if isinstance(unit_type_id, UpgradeId):
            return False
        if unit_type_id in (UnitTypeId.REFINERY, UnitTypeId.REFINERYRICH):
            return self.unit_type_id in (UnitTypeId.REFINERY, UnitTypeId.REFINERYRICH)
        return self.unit_type_id == unit_type_id
    
    def is_unit_production_facility(self) -> bool:
        return self.unit_type_id in (
            UnitTypeId.BARRACKS,
            UnitTypeId.FACTORY,
            UnitTypeId.STARPORT,
        )

    def get_unit_type_id(self) -> UnitTypeId:
        return self.unit_type_id
    
    def get_structure_being_built(self) -> Unit | None:
        return self.unit_being_built
    
    def set_unit_being_built(self, unit: Unit):
        self.unit_being_built = unit
        self.set_position(unit.position)

    def set_position(self, position: Point2 | None):
        self.position = position
        if self.unit_in_charge:
            self.workers.update_target_position(self.unit_in_charge, self.position)
    
    def is_same_structure(self, structure: Unit) -> bool:
        if self.unit_being_built and self.unit_being_built.tag == structure.tag:
            return True
        if self.position and self.bot.distance_math_hypot_squared(structure.position, self.position) < 2.25: # 1.5 squared
            return True
        return False
    
    def manhattan_distance(self, point: Point2) -> float:
        if self.position:
            return self.position.manhattan_distance(point)
        return 9999
    
    def has_position_reserved(self) -> bool:
        return self.position is not None and self.unit_being_built is None

    def get_position(self) -> Point2 | None:
        return self.position
    
    def get_readiness_to_build(self) -> float:
        if self.unit_type_id in TECH_TREE:
            readiness = 1.0
            for requirement in TECH_TREE[self.unit_type_id]:
                readiness = min(readiness, self.bot.structure_type_build_progress(requirement))
            return readiness
        return 1.0

    async def execute(self, special_locations: SpecialLocations, detected_enemy_builds: Dict[BuildType, float], floating_building_destinations: Dict[int, Point2]) -> BuildResponseCode:
        response = await self.execute_scv_build(special_locations, detected_enemy_builds, floating_building_destinations)
            
        if response == BuildResponseCode.SUCCESS:
            self.is_in_progress = True
        return response
    
    @timed_async
    async def execute_scv_build(self, special_locations: SpecialLocations, detected_enemy_builds: Dict[BuildType, float], floating_building_destinations: Dict[int, Point2]) -> BuildResponseCode:
        if self.unit_type_id == UnitTypeId.REFINERYRICH:
            self.unit_type_id = UnitTypeId.REFINERY
        if self.unit_being_built:
            self.set_position(self.unit_being_built.position)
            if self.start_time == 0:
                self.start_time = self.bot.time
        else:
            if self.unit_type_id == UnitTypeId.REFINERY:
                if self.geysir is None:
                    # Vespene targets unit to build instead of position
                    self.geysir: Unit | None = self.get_geysir()
                    if self.geysir is None:
                        return BuildResponseCode.NO_LOCATION
                    self.set_position(self.geysir.position)
            else:
                find_new_position = self.position is None or self.is_proxy_barracks() or self.build_not_starting()
                if self.unit_type_id == UnitTypeId.BUNKER and not find_new_position and self.position is not None:
                    existing_bunkers = self.bot.structures(UnitTypeId.BUNKER)
                    if self.member_is_closer_than(self.position, existing_bunkers, 5):
                        find_new_position = True
                if find_new_position:
                    self.set_position(await self.find_placement(self.unit_type_id, special_locations, detected_enemy_builds, floating_building_destinations))

        if self.position is None:
            self.no_position_count += 1
            return BuildResponseCode.NO_LOCATION
                
        self.set_position(self.position)

        build_despite_enemies = (
            self.tactics.is_active(Tactic.WORKER_RUSH_DEFENCE)
            and self.unit_type_id in (UnitTypeId.SUPPLYDEPOT, UnitTypeId.BARRACKS)
        )

        self.unit_in_charge = self.workers.get_builder(self.position, self.unit_type_id, self.geysir)
        if self.unit_in_charge is None:
            return BuildResponseCode.NO_BUILDER

        micro: BaseUnitMicro = MicroFactory.get_unit_micro(self.unit_in_charge)
        if await micro._retreat(self.unit_in_charge, 0.8) == UnitMicroType.RETREAT:
            LogHelper.add_log(f"Builder {self.unit_in_charge} retreating instead of building {self.unit_type_id} at {self.position} due to nearby enemies")
            return BuildResponseCode.TOO_CLOSE_TO_ENEMY

        if build_despite_enemies and self.bot.enemy_units:
            closest_enemy = cy_closest_to(self.unit_in_charge.position, self.bot.enemy_units)
            if not self.unit_being_built:
                if self.position_is_between(closest_enemy.position, self.unit_in_charge.position, self.position):
                    # enemy is closer to the build site than the unit, try to flank around them
                    flank_position = micro.get_circle_around_position(self.unit_in_charge, closest_enemy.position, self.position)
                    self.unit_in_charge.move(flank_position)
                    LogHelper.add_log(f"Flanking builder from {self.unit_in_charge.position} to {flank_position} to avoid enemy at {closest_enemy.position}")
                    return BuildResponseCode.TOO_CLOSE_TO_ENEMY
        else:
            safe_range = 1.5 if build_despite_enemies else 10
            threats = self.bot.enemy_units.filter(
                lambda u: u.type_id not in UnitTypes.WORKER_TYPES \
                    and UnitTypes.can_attack_ground(u))
            enemy_is_close = self.tactics.enemy.get_units_closer_than(self.unit_in_charge, threats, safe_range).exists \
                or self.tactics.enemy.get_units_closer_than(self.position, threats, safe_range).exists
            if enemy_is_close:
                return BuildResponseCode.TOO_CLOSE_TO_ENEMY

        build_response: bool | UnitCommand
        if self.unit_being_built:
            build_response = self.unit_in_charge.smart(self.unit_being_built)
        else:
            if self.unit_type_id == UnitTypeId.REFINERY and self.geysir:
                build_response = self.unit_in_charge.build_gas(self.geysir)
            else:
                queue_order = False
                build_response = self.unit_in_charge.build(
                    self.unit_type_id, self.position, queue=queue_order
                )

        if build_response:
            self.start_time = self.bot.time
            return BuildResponseCode.SUCCESS
        return BuildResponseCode.FAILED
    
    def is_proxy_barracks(self) -> bool:
        return self.unit_type_id == UnitTypeId.BARRACKS \
            and self.tactics.is_active(Tactic.PROXY_BARRACKS) \
            and self.bot.structures(UnitTypeId.BARRACKS).amount < 2 \
            and self.bot.time < 180
    
    def build_not_starting(self) -> bool:
        return self.start_time != 0 and self.bot.time - self.start_time > 3 and self.has_been_affordable()

    def has_been_affordable(self) -> bool:
        return self.bot.minerals >= self.cost.minerals + 10 and (self.cost.vespene == 0 or self.bot.vespene >= self.cost.vespene + 10)
    
    @timed_async
    async def position_worker(self,
                              special_locations: SpecialLocations,
                              detected_enemy_builds: Dict[BuildType, float],
                              flying_building_destinations: Dict[int, Point2]):
        if UnitTypeId.SCV in self.builder_type:
            if self.unit_type_id == UnitTypeId.REFINERYRICH:
                self.unit_type_id = UnitTypeId.REFINERY
            if self.position is None:
                if self.unit_type_id == UnitTypeId.REFINERY:
                    # Vespene targets unit to build instead of position
                    self.geysir: Unit | None = self.get_geysir()
                    if self.geysir is None:
                        return
                    self.set_position(self.geysir.position)
                else:
                    new_position = await self.find_placement(self.unit_type_id, special_locations, detected_enemy_builds, flying_building_destinations)
                    self.set_position(new_position)
            if self.position:
                if self.unit_in_charge is None:
                    self.unit_in_charge = self.workers.get_builder(self.position, self.unit_type_id, self.geysir)
                if self.unit_in_charge and not self.unit_in_charge.is_constructing_scv:
                    unit_micro = MicroFactory.get_unit_micro(self.unit_in_charge)
                    await unit_micro.scout(self.unit_in_charge, self.position)
    
    attempted_expansion_positions = {}
    @timed_async
    async def find_placement(self,
                            unit_type_id: UnitTypeId,
                            special_locations: SpecialLocations,
                            detected_enemy_builds: Dict[BuildType, float],
                            flying_building_destinations: Dict[int, Point2]) -> Point2 | None:
        new_build_position: Point2 | None = None
        if unit_type_id == UnitTypeId.COMMANDCENTER:
            new_build_position = await self.find_command_center_placement(special_locations, flying_building_destinations)
        elif unit_type_id == UnitTypeId.BUNKER:
            new_build_position = await self.find_bunker_placement(detected_enemy_builds)
        elif unit_type_id == UnitTypeId.MISSILETURRET:
            new_build_position = await self.find_missile_turret_placement()
        elif unit_type_id == UnitTypeId.SUPPLYDEPOT and self.bot.supply_cap < 45 and self.bot.enemy_race != Race.Terran:
            new_build_position = await self.find_depot_placement_for_visibility(special_locations)
        elif self.is_proxy_barracks():
            new_build_position = await self.find_proxy_barracks_placement(detected_enemy_builds)
        else:
            new_build_position = await self.find_generic_placement(unit_type_id, special_locations, flying_building_destinations)

        if new_build_position:
            if self.bot.all_enemy_units:
                threats = self.bot.all_enemy_units.filter(lambda u: UnitTypes.can_attack_ground(u) and u.type_id not in UnitTypes.WORKER_TYPES)
                if threats and cy_closer_than(threats, 10, new_build_position):
                    logger.debug(f"found enemy near proposed build position {new_build_position}, rejecting")
                    return None
                
            if unit_type_id == UnitTypeId.COMMANDCENTER and BuildType.RUSH not in detected_enemy_builds:
                if new_build_position in self.attempted_expansion_positions:
                    self.attempted_expansion_positions[new_build_position] += 1
        return new_build_position
    
    @timed_async
    async def find_command_center_placement(self, special_locations: SpecialLocations, flying_building_destinations: Dict[int, Point2]) -> Point2 | None:
        # modified from bot_ai get_next_expansion
        sorted_expansions = self.map.expansion_orders[ExpansionSelection.CLOSEST]
        available_expansions: List[Point2] = []
        mined_out_count = 0
        for location in sorted_expansions:
            def is_near_to_expansion(t: Unit):
                return cy_distance_to(t.position, location.expansion_position) < self.bot.EXPANSION_GAP_THRESHOLD

            if any(map(is_near_to_expansion, self.bot.townhalls)):
                # already taken
                continue

            has_minerals = self.member_is_closer_than(location.expansion_position, self.bot.mineral_field, 15)
            if not has_minerals:
                mined_out_count += 1
                # mined out (and orbital relocated), don't count it as available
                continue

            # check that position hasn't already been attempted too many times
            if location.expansion_position not in self.attempted_expansion_positions:
                self.attempted_expansion_positions[location.expansion_position] = 0

            available_expansions.append(location.expansion_position)

        if not available_expansions:
            LogHelper.add_log("No valid expansions found. attempted_expansion_positions: {self.attempted_expansion_positions}")
            self.attempted_expansion_positions.clear()
            return None

        LogHelper.add_log(f"Expansions to check: {available_expansions}")
        used_expansion_count = len(self.bot.expansion_locations_list) - len(available_expansions) - mined_out_count
        # skip past spots that are reserved for a cc that is out of position (flying)
        next_expansion_index = self.bot.townhalls.amount - used_expansion_count
        if next_expansion_index >= len(available_expansions):
            # already have enough CCs for every base
            return None
        new_build_position = available_expansions[next_expansion_index]

        bunkers = self.bot.structures(UnitTypeId.BUNKER)
        if bunkers and bunkers.closest_distance_to(new_build_position) < 10:
            # build on-site if there is already a bunker nearby
            pass
        else:
            # build at nearest occupied expansion
            nearest_occupied_expansion = cy_closest_to(new_build_position, self.bot.townhalls) if self.bot.townhalls else None
            if nearest_occupied_expansion and new_build_position:
                nearest_occupied_position = nearest_occupied_expansion.position
                # check along three vectors, one directly toward new_build_position and two that are angled away from it
                candidates = [nearest_occupied_position, nearest_occupied_position, nearest_occupied_position]
                perpendicular_offsets = [0, 0.5, -0.5]

                vector = (new_build_position - nearest_occupied_position).normalized
                perpendicular_vector = Point2((-vector.y, vector.x))

                start_terrain_height = self.bot.get_terrain_height(nearest_occupied_position)
                unchecked_remain = True
                max_steps = 20
                steps_taken = 0
                while unchecked_remain and steps_taken < max_steps:
                    unchecked_remain = False
                    steps_taken += 1
                    for i in range(3):
                        candidate = candidates[i]
                        if abs(self.bot.get_terrain_height(candidate) - start_terrain_height) <= 0.1:
                            unchecked_remain = True
                            candidate = candidates[i] + vector + perpendicular_vector * perpendicular_offsets[i]
                            candidates[i] = candidate
                sorted_candidates = sorted(candidates, key=lambda p: cy_distance_to_squared(p, new_build_position)) # type: ignore

                for candidate in sorted_candidates:
                    # back up so it won't select a spot on other side of gap
                    candidate = Point2(cy_towards(candidate, nearest_occupied_position, distance=2))
                    building_placement = await self.bot.find_placement(
                        UnitTypeId.COMMANDCENTER,
                        near=candidate,
                        max_distance=5,
                        placement_step=1,
                    )
                    if building_placement:
                        new_build_position = building_placement
                        break
                else:
                    LogHelper.add_log(f"Could not find CC placement near existing base at {new_build_position}, trying generic placement")
                    building_placement = await self.find_generic_placement(UnitTypeId.COMMANDCENTER, special_locations, flying_building_destinations)
                    if building_placement:
                        new_build_position = building_placement
        return new_build_position
    
    @timed_async
    async def find_bunker_placement(self, detected_enemy_builds: Dict[BuildType, float]) -> Point2 | None:
        new_build_position: Point2 | None = None
        candidate: Point2
        natural_is_in_place = len(cy_closer_than(self.bot.structures, 2, self.map.natural_position)) > 0
        if BuildType.RUSH in detected_enemy_builds and self.bot.structures.of_type(UnitTypeId.BARRACKS) \
                and not self.bot.structures.of_type(UnitTypeId.BUNKER) \
                and not natural_is_in_place \
                and self.no_position_count == 0:
            # try to build near edge of high ground towards natural
            # high_ground_height = self.bot.get_terrain_height(self.bot.start_location)
            candidates = await SpecialLocations.get_bunker_positions(self.bot)
            # candidates = [(depot_position + ramp_barracks.position) / 2 for depot_position in self.bot.main_base_ramp.corner_depots]
            candidate = min(candidates, key=lambda p: cy_distance_to_squared(self.bot.start_location, p))
        elif len(cy_closer_than(self.bot.structures.of_type(UnitTypeId.BUNKER), 15, self.map.natural_position)) == 0:
            ramp_position: Point2 = self.bot.main_base_ramp.bottom_center
            # enemy_start: Point2 = self.bot.enemy_start_locations[0]
            ramp_to_natural_vector = (self.map.natural_position - ramp_position).normalized
            ramp_to_natural_perp_vector = Point2((-ramp_to_natural_vector.x, ramp_to_natural_vector.y))
            toward_natural = ramp_position + ramp_to_natural_vector * 3
            candidates = [toward_natural + ramp_to_natural_perp_vector * 3, toward_natural - ramp_to_natural_perp_vector * 3]
            candidates.sort(key=lambda p: cy_distance_to_squared(p, self.bot.game_info.map_center))
            candidate = candidates[0]
        else:
            # find_placement only supports first 2 bunkers, later bunkers are queued with a position already in mind
            return None
        retry_count = 0
        # bunker grid radius + cc radius: 1.5 + 2.5 = 4
        while not new_build_position or GeometryMixin.grid_distance(new_build_position, self.map.natural_position) < 4:
            if retry_count > 5:
                new_build_position = None
                break
            new_build_position = await self.bot.find_placement(
                UnitTypeId.BUNKER,
                near=candidate,
                placement_step=retry_count + 1)
            retry_count += 1

        if new_build_position is not None:
            bunkers = self.bot.structures.of_type(UnitTypeId.BUNKER)
            closest_bunker = cy_closest_to(new_build_position, bunkers) if bunkers else None
            if closest_bunker and cy_distance_to(closest_bunker.position, new_build_position) <= 5:
                # already have a bunker near this position
                return

        return new_build_position
    
    @timed_async
    async def find_missile_turret_placement(self) -> Point2 | None:
        new_build_position: Point2 | None = None
        bases = self.bot.structures.of_type({UnitTypeId.COMMANDCENTER, UnitTypeId.ORBITALCOMMAND, UnitTypeId.PLANETARYFORTRESS})
        turrets = self.bot.structures.of_type(UnitTypeId.MISSILETURRET)
        for base in bases:
            if not turrets or self.closest_distance_squared(base, turrets) > 100: # 10 squared
                new_build_position = await self.bot.find_placement(
                    UnitTypeId.MISSILETURRET,
                    near=Point2(cy_towards(base.position, self.bot.game_info.map_center, distance=-4)),
                    placement_step=2,
                )
                break
        return new_build_position
    
    @timed_async
    async def find_depot_placement_for_visibility(self, special_locations: SpecialLocations) -> Point2 | None:
        new_build_position: Point2 | None = None
        if self.tactics.is_active(Tactic.WORKER_RUSH_DEFENCE) and self.bot.structures.of_type(UnitTypeId.SUPPLYDEPOT).amount == 2:
            # try to build near edge of high ground towards natural
            new_build_position = self.bot.main_base_ramp.depot_in_middle
        elif not special_locations.is_blocked:
            new_build_position = special_locations.find_placement(UnitTypeId.SUPPLYDEPOT)
        if new_build_position is None:
            new_build_position = await self.map.get_non_visible_position_in_main()
        return new_build_position
    
    @timed_async
    async def find_proxy_barracks_placement(self, detected_enemy_builds: Dict[BuildType, float]) -> Point2 | None:
        new_build_position: Point2 | None = None
        proxy_base_index = 2
        if detected_enemy_builds[BuildType.EARLY_EXPANSION] < 50:
            # very fast expansion, they might go for a fast third and discover the proxy so use 4th instead
            proxy_base_index = 3
        new_build_position = self.map.enemy_expansion_orders[ExpansionSelection.CLOSEST][proxy_base_index].expansion_position
        LogHelper.add_log(f"Proxy barracks position: {new_build_position}")
        return new_build_position
    
    @timed_async
    async def find_generic_placement(self, unit_type_id: UnitTypeId, special_locations: SpecialLocations, flying_building_destinations: Dict[int, Point2]) -> Point2 | None:
        logger.debug(f"finding placement for {unit_type_id}")
        new_build_position: Point2 | None = None
        if unit_type_id == UnitTypeId.REFINERYRICH:
            unit_type_id = UnitTypeId.REFINERY
        if (
                not self.tactics.is_active(Tactic.WALL_IS_BUILT)
                and unit_type_id in (UnitTypeId.SUPPLYDEPOT, UnitTypeId.BARRACKS)
                and len(cy_closer_than(self.bot.townhalls.exclude_type(UnitTypeId.COMMANDCENTERFLYING), 2, self.bot.start_location)) > 0
                and not special_locations.is_blocked
            ):
            new_build_position = special_locations.find_placement(unit_type_id)
        addon_place = unit_type_id in (
            UnitTypeId.BARRACKS,
            UnitTypeId.FACTORY,
            UnitTypeId.STARPORT,
        )
        prefer_earlier_bases = unit_type_id in (
            UnitTypeId.SUPPLYDEPOT,
            UnitTypeId.BARRACKS,
            UnitTypeId.FACTORY,
            UnitTypeId.STARPORT,
            UnitTypeId.ENGINEERINGBAY,
            UnitTypeId.GHOSTACADEMY,
            UnitTypeId.FUSIONCORE,
            UnitTypeId.ARMORY,
        )
        build_away_from_map_center = unit_type_id in UnitTypes.TECH_STRUCTURE_TYPES
        distance_towards_map_center = -10 if build_away_from_map_center else 8
        max_distance = 20
        retry_count = 0
        while new_build_position is None:
            try:
                townhalls = self.bot.townhalls.filter(lambda th: th.is_ready and not th.is_flying)
                if townhalls:
                    expansion_positions = self.map.expansion_orders[ExpansionSelection.CLOSEST]

                    occupied_expansions = [ep.expansion_position for ep in expansion_positions if any(cy_closer_than(townhalls, 2, ep.expansion_position))]
                    if prefer_earlier_bases and retry_count < 2 and len(occupied_expansions) > 1:
                        occupied_expansions = occupied_expansions[:-1]
                        
                    for expansion_position in occupied_expansions:
                        toward_position = self.bot.game_info.map_center
                        if expansion_position == self.bot.start_location:
                            # build perpendicular to ramp to limit blockage
                            base_to_ramp_vector = self.bot.main_base_ramp.top_center - self.bot.start_location
                            perpendicular_positions = [self.bot.start_location + p for p in self.get_perpendicular_vectors(base_to_ramp_vector)]
                            toward_position = toward_position.closest(perpendicular_positions)
                        new_build_position = await self.bot.find_placement(
                            unit_type_id,
                            near=expansion_position.towards_with_random_angle(toward_position, distance=distance_towards_map_center, max_difference=1.6),
                            placement_step=2,
                            addon_place=addon_place,
                            max_distance=max_distance,
                        )
                        if new_build_position is not None:
                            break
                else:
                    new_build_position = await self.bot.find_placement(
                        unit_type_id,
                        near=self.bot.start_location,
                        placement_step=2,
                        addon_place=addon_place,
                        max_distance=max_distance,
                    )
            except (ConnectionAlreadyClosedError, ConnectionResetError, ProtocolError):
                return None
            if new_build_position:
                # don't build near edge to avoid trapping units
                edge_distance = self.map.get_distance_from_edge(new_build_position.rounded)
                if edge_distance <= 3:
                    # accept defeat, is ok to do it sometimes
                    new_build_position = None
            if new_build_position:
                new_build_radius = BUILDING_RADIUS[unit_type_id]
                for tag, destination in flying_building_destinations.items():
                    flying_building = self.bot.structures.find_by_tag(tag)
                    if not flying_building:
                        continue
                    flying_building_radius = BUILDING_RADIUS[flying_building.type_id]
                    grid_distance = GeometryMixin.grid_distance(new_build_position, destination)
                    if grid_distance < new_build_radius + flying_building_radius:
                        new_build_position = None
                        break
            # don't build production between townhalls and resources
            if new_build_position and addon_place and self.bot.townhalls:
                nearest_townhall = cy_closest_to(new_build_position, self.bot.townhalls)
                addon_position = new_build_position.offset(Point2((2.5, -0.5)))
                if self.bot.mineral_field:
                    nearest_minerals = cy_closest_to(new_build_position, self.bot.mineral_field)
                    minerals_are_near = cy_distance_to_squared(new_build_position, nearest_minerals.position) <= 9 \
                        or cy_distance_to_squared(addon_position, nearest_minerals.position) <= 9
                    if minerals_are_near and (self.position_is_between(new_build_position, nearest_townhall.position, nearest_minerals.position) \
                    or self.position_is_between(addon_position, nearest_minerals.position, nearest_townhall.position)):
                        new_build_position = None
                if new_build_position and self.bot.vespene_geyser:
                    nearest_gas = cy_closest_to(new_build_position, self.bot.vespene_geyser)
                    gas_is_near = cy_distance_to_squared(new_build_position, nearest_gas.position) <= 9 \
                        or cy_distance_to_squared(addon_position, nearest_gas.position) <= 9
                    if gas_is_near and (self.position_is_between(new_build_position, nearest_townhall.position, nearest_gas.position) \
                    or self.position_is_between(addon_position, nearest_gas.position, nearest_townhall.position)):
                        new_build_position = None
            if new_build_position is None:
                max_distance += 1
                retry_count += 1
                if retry_count > 25:
                    LogHelper.add_log(f"Could not find placement for {unit_type_id} after {retry_count} retries, giving up")
                    # give up
                    break
        return new_build_position

    def get_geysir(self) -> Unit | None:
        if self.bot.townhalls:
            vespene_geysirs = Units([], self.bot)
            if self.bot.townhalls.ready:
                vespene_geysirs = self.bot.vespene_geyser.in_distance_of_group(
                    distance=10, other_units=self.bot.townhalls.ready
                ).filter(lambda g: g.tag not in self.claimed_geysers or self.bot.time - self.claimed_geysers[g.tag] > 10)
            if len(self.bot.gas_buildings) == len(vespene_geysirs):
                # no empty near ready townhalls, include in-progress townhalls
                vespene_geysirs = self.bot.vespene_geyser.in_distance_of_group(
                    distance=10, other_units=self.bot.townhalls
                ).filter(lambda g: g.tag not in self.claimed_geysers)
            if len(self.bot.gas_buildings) == len(vespene_geysirs):
                return None
            if self.bot.gas_buildings and vespene_geysirs:
                vespene_geysirs = vespene_geysirs.filter(
                    lambda geysir: self.bot.gas_buildings.closest_distance_to(geysir) > 1)
            if vespene_geysirs:
                nearby_position = self.unit_in_charge.position if self.unit_in_charge else self.bot.start_location
                closest = cy_closest_to(nearby_position, vespene_geysirs)
                self.claimed_geysers[closest.tag] = self.bot.time
                return closest
        return None

    unit_types_to_finish_despite_enemies = {
        UnitTypeId.BUNKER,
        UnitTypeId.COMMANDCENTER,
        UnitTypeId.ORBITALCOMMAND,
        UnitTypeId.PLANETARYFORTRESS,
        UnitTypeId.BARRACKS,
        UnitTypeId.FACTORY,
        UnitTypeId.STARPORT,
    }
    @timed_async
    async def is_interrupted(self) -> bool:
        interrupted = False
        if self.unit_in_charge is None:
            if self.unit_being_built and self.unit_being_built not in self.bot.structures_without_construction_SCVs:
                for worker in self.bot.workers:
                    if worker.is_constructing_scv and worker.orders and worker.orders[0].target == self.unit_being_built.tag:
                        self.workers.update_assignment(worker, WorkerJobType.BUILD, self.unit_being_built)
                        self.unit_in_charge = worker
                        break
        if self.unit_in_charge is None:
            interrupted = True
            LogHelper.add_log(f"{self} interrupted due to no worker")
        elif self.position is None:
            interrupted = True
            LogHelper.add_log(f"{self} interrupted due to no position")
        else:
            if self.unit_in_charge.tag in self.workers.assignments_by_worker \
                    and self.workers.assignments_by_worker[self.unit_in_charge.tag].on_attack_break \
                    and not self.unit_in_charge.is_constructing_scv:
                self.set_interrupted()
                LogHelper.add_log(f"{self} interrupted due to worker being reassigned to attack")
                return True
            if self.start_time == 0.0 or self.bot.time - self.start_time < 0.5:
                return False

            flee_enemies = True
            if self.unit_being_built and (self.unit_being_built.build_progress > 0.6 and 
                    self.unit_type_id in self.unit_types_to_finish_despite_enemies
                    or self.bot.time < 105 and self.tactics.is_active(Tactic.WALL_IS_BUILT) and cy_distance_to_squared(self.unit_being_built.position, self.bot.main_base_ramp.top_center) < 25):
                danger_distance = self.unit_being_built.radius + 0.5
                flee_enemies = False
                if not self.tactics.is_active(Tactic.WORKER_RUSH_DEFENCE) and cy_closer_than(self.bot.enemy_units, danger_distance, self.unit_in_charge.position):
                    LogHelper.add_log(f"{self} interrupted due to wanting to stay inside wall")
                    interrupted = True
            else:
                micro: BaseUnitMicro = MicroFactory.get_unit_micro(self.unit_in_charge)
                if await micro._retreat(self.unit_in_charge, 0.8) == UnitMicroType.RETREAT:
                    interrupted = True
                    LogHelper.add_log(f"{self} interrupted due to retreating worker {self.unit_in_charge}")

            if not interrupted and not self.unit_in_charge.is_constructing_scv and self.unit_being_built:
                if self.unit_being_built in self.bot.structures_without_construction_SCVs:
                    self.unit_in_charge.smart(self.unit_being_built)
                else:
                    for worker in self.bot.workers:
                        # fix worker assignments if a different worker is building this
                        if worker.is_constructing_scv and worker.orders and worker.orders[0].target == self.unit_being_built.tag:
                            self.workers.update_assignment(worker, WorkerJobType.BUILD, self.unit_being_built)
                            self.workers.set_as_idle(self.unit_in_charge)
                            self.unit_in_charge = worker
                            break
                    else:
                        if self.unit_type_id == UnitTypeId.REFINERY and self.geysir:
                            if self.bot.gas_buildings and self.bot.gas_buildings.closest_distance_to(self.geysir) > 1:
                                self.unit_in_charge(
                                    self.bot.game_data.units[self.unit_type_id.value].creation_ability.id, # type: ignore
                                    target=self.geysir,
                                    queue=False,
                                    subtract_cost=False,
                                    can_afford_check=False,
                                )
                            else:
                                interrupted = True
                                LogHelper.add_log(f"{self} interrupted due to unit not constructing")
                        else:
                            # position might not be buildable, can't trust can_place_single
                            interrupted = True
                            LogHelper.add_log(f"{self} interrupted due to unit not constructing")
            if not interrupted:
                if self.unit_being_built is None:
                    if self.unit_in_charge.is_constructing_scv:
                        order_target: int | Point2 | None = self.unit_in_charge.orders[0].target
                        if isinstance(order_target, int):
                            # refinery and in-progress targets unit, convert tag to position
                            try:
                                order_target = self.bot.all_units.by_tag(order_target).position
                            except KeyError:
                                order_target = None
                        # set missing unit_being_built using worker's order
                        if isinstance(order_target, Point2):
                            if order_target == self.position:
                                in_progress_structures = self.bot.structures.filter(lambda s: not s.is_ready)
                                if in_progress_structures:
                                    construction = cy_closer_than(in_progress_structures, 1, order_target)
                                    if construction and construction[0].type_id == self.unit_type_id:
                                        self.unit_being_built = construction[0]
                                        self.set_position(construction[0].position)
                                        return False
                    elif self.has_been_affordable():
                        interrupted = True
                        LogHelper.add_log(f"{self} interrupted due to unit not constructing and no unit_being_built")
                    elif cy_distance_to_squared(self.unit_in_charge.position, self.position) < 9 and \
                            self.worker_in_position_time is None and self.bot.can_afford(self.unit_type_id):
                        self.worker_in_position_time = self.bot.time
                    elif self.worker_in_position_time is not None and self.bot.time - self.worker_in_position_time > 5 and \
                            self.has_been_affordable():
                        # position may be blocked
                        interrupted = True
                        LogHelper.add_log(f"{self} interrupted due to unit waiting too long")
                elif self.unit_in_charge.is_idle:
                    self.unit_in_charge.smart(self.unit_being_built)
            if not interrupted and flee_enemies:
                # check for interruption due to nearby enemies
                if cy_distance_to(self.position, self.bot.start_location) < 15:
                    # don't interrupt builds in main base
                    return False
                threats = self.bot.all_enemy_units.filter(
                    lambda u: UnitTypes.can_attack_ground(u) \
                        and u.type_id not in UnitTypes.WORKER_TYPES)
                if threats:
                    enemy_is_close = self.tactics.enemy.get_units_closer_than(self.unit_in_charge, threats, 12).exists
                    if not enemy_is_close:
                        return False
                    if self.unit_in_charge:
                        interrupted = True
                        LogHelper.add_log(f"{self} interrupted due threats")

        if interrupted:
            self.set_interrupted()
        return interrupted
    
    def set_interrupted(self):
        if self.unit_in_charge:
            self.workers.set_as_idle(self.unit_in_charge)
        if self.unit_type_id != UnitTypeId.BUNKER and self.unit_being_built is None:
            self.set_position(None)
            self.geysir = None
        self.worker_in_position_time = None
        self.unit_in_charge = None
        self.start_time = 0.0

    def cancel_construction(self):
        logger.debug(f"canceling build of {self.unit_being_built}")
        if self.unit_being_built and self.unit_being_built.age != 0:
            try:
                self.unit_being_built = UnitReferenceHelper.get_updated_unit(self.unit_being_built)
            except UnitReferenceHelper.UnitNotFound:
                self.unit_being_built = None
        if self.unit_being_built:
            self.cancel_count += 1
            self.unit_being_built(AbilityId.CANCEL_BUILDINPROGRESS)
            self.unit_being_built = None
        self.last_cancel_time = self.bot.time
        if self.unit_in_charge:
            self.workers.update_assignment(self.unit_in_charge, WorkerJobType.IDLE, None)
            self.unit_in_charge = None
        self.set_position(None)
        self.geysir = None
        self.worker_in_position_time = None
        self.is_in_progress = False
        self.check_idle = False
        self.start_time = 0.0
        self.completed_time = None
