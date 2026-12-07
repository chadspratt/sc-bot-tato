from typing import Dict, List, Tuple

from cython_extensions.general_utils import cy_in_pathing_grid_burny
from cython_extensions.geometry import (
    cy_distance_to,
    cy_distance_to_squared,
    cy_towards,
)
from cython_extensions.units_utils import cy_closer_than
from sc2.bot_ai import BotAI
from sc2.data import Race, race_townhalls
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

from bottato.enemy import Enemy
from bottato.enums import BuildType, ExpansionSelection
from bottato.log_helper import LogHelper
from bottato.map.map import Map
from bottato.mixins import GeometryMixin
from bottato.squad.scouting_location import ScoutingLocation
from bottato.unit_reference_helper import UnitReferenceHelper
from bottato.unit_types import UnitTypes


class EnemyIntel(GeometryMixin):
    def __init__(self, bot: BotAI, map: Map, enemy: Enemy):
        self.bot = bot
        self.map = map
        self.enemy = enemy

        self.initial_scout_completed: bool = False
        self.enemy_main_scouted: bool = False
        self.type_positions_seen: Dict[UnitTypeId, List[Point2]] = {}
        self.first_building_time: Dict[UnitTypeId, float] = {}
        self.enemy_race: Race = self.bot.enemy_race
        self.enemy_builds_detected: Dict[BuildType, float] = {}
        self.proxy_buildings: Units = Units([], self.bot)
        self.enemy_drop_transports: Units = Units([], self.bot)
        self.enemy_drop_locations: List[Tuple[Point2, float]] = []
        self.army_ratio: float = 1.0
        self.avg_enemy_age: float = 0.0
        self.main_army_staging_location: Point2 = self.bot.start_location

        self.scouting_locations: List[ScoutingLocation] = list()
        for expansion_location in self.bot.expansion_locations_list:
            self.scouting_locations.append(ScoutingLocation(expansion_location, Point2(cy_towards(expansion_location, self.bot.game_info.map_center, -5))))
        self.enemy_base_built_times: Dict[Point2, float] = {self.bot.enemy_start_locations[0]: 0.0}

    def mark_initial_scout_complete(self):
        self.initial_scout_completed = True
    def mark_enemy_main_scouted(self):
        self.enemy_main_scouted = True

    async def update(self):
        self.enemy_drop_transports = UnitReferenceHelper.get_updated_units(self.enemy_drop_transports)
        self.catalog_visible_units()
        self.update_proxy_buildings()
        await self.detect_enemy_builds()
        self.update_enemy_drop_locations()

    def catalog_visible_units(self):
        """Catalog all visible enemy units and buildings"""
        # Count buildings by type
        for unit in self.bot.enemy_structures + self.bot.enemy_units:
            self.add_type(unit)
        
        # Detect race if not already confirmed
        if self.enemy_race == Race.Random:
            if self.bot.all_enemy_units:
                self.enemy_race = self.bot.all_enemy_units[0].race
        elif LogHelper.enemy_race is None:
            self.enemy.enemy_race = self.enemy_race
            LogHelper.enemy_race = self.enemy_race

    def add_type(self, unit: Unit):
        if unit.type_id not in self.type_positions_seen:
            self.type_positions_seen[unit.type_id] = [unit.position]
            LogHelper.log_to_db('Enemy type seen', unit.type_id.name)
        elif unit.is_structure and unit.position not in self.type_positions_seen[unit.type_id]:
            # store position for every structure
            self.type_positions_seen[unit.type_id].append(unit.position)

        if unit.type_id not in self.first_building_time:
            # Skip main base townhalls so first_building_time shows expansion timing
            is_main_base_townhall = False
            if unit.type_id in race_townhalls[self.enemy_race]:
                # Check if townhall is at enemy main base location
                is_main_base_townhall = unit.position.distance_to(self.bot.enemy_start_locations[0]) < 10
            
            if not is_main_base_townhall:
                start_time: float = self.get_structure_start_time(unit)
                self.first_building_time[unit.type_id] = start_time
                LogHelper.add_log(f"EnemyIntel: first {unit.type_id} started at time {start_time:.1f}")
                LogHelper.log_to_db('Enemy type started', unit.type_id.name, start_time)

    def get_structure_start_time(self, structure: Unit) -> float:
        return self.bot.time - structure.build_progress * structure._type_data.cost.time / 22.4 # type: ignore

    def get_structure_end_time(self, structure: Unit) -> float:
        return self.bot.time + (1 - structure.build_progress) * structure._type_data.cost.time / 22.4 # type: ignore

    def update_location_visibility(self, scout_units: List[Unit]):
        enemy_townhalls = self.bot.enemy_structures.of_type(race_townhalls[self.bot.enemy_race])

        # add new townhalls to known enemy bases
        for townhall in enemy_townhalls:
            if townhall.position not in self.enemy_base_built_times:
                self.enemy_base_built_times[townhall.position] = self.bot.time
                self.newest_enemy_base = townhall.position

        for location in self.scouting_locations:
            if self.bot.is_visible(location.scouting_position):
                location.last_seen = self.bot.time

            for townhall in enemy_townhalls:
                if location.expansion_position.manhattan_distance(townhall.position) < 10:
                    location.is_occupied_by_enemy = True
                    break
            else:
                # no townhall found at this location
                if location.is_occupied_by_enemy:
                    location.is_occupied_by_enemy = False
                    for position in self.enemy_base_built_times:
                        if position.manhattan_distance(location.expansion_position) < 10:
                            del self.enemy_base_built_times[position]
                            break
                    if self.newest_enemy_base and location.expansion_position.manhattan_distance(self.newest_enemy_base) < 10:
                        self.newest_enemy_base = None
                        max_time = -1
                        for position, build_time in self.enemy_base_built_times.items():
                            if build_time > max_time:
                                max_time = build_time
                                self.newest_enemy_base = position

            for scout in scout_units:
                if scout.position.manhattan_distance(location.scouting_position) < 1:
                    location.last_visited = self.bot.time
                    break

    def get_newest_enemy_base(self) -> Point2 | None:
        max_time = -1
        for position, build_time in self.enemy_base_built_times.items():
            if build_time > max_time:
                max_time = build_time
                self.newest_enemy_base = position
        return self.newest_enemy_base

    def get_next_enemy_expansion_scout_locations(self) -> List[ScoutingLocation]:
        next_locations: List[ScoutingLocation] = []
        # return next location in each order since they may differ
        for location in self.map.enemy_expansion_orders[ExpansionSelection.CLOSEST]:
            if not location.is_occupied_by_enemy:
                next_locations.append(location)
                break
        for location in self.map.enemy_expansion_orders[ExpansionSelection.AWAY_FROM_ENEMY]:
            if not location.is_occupied_by_enemy:
                next_locations.append(location)
                break
        return next_locations

    async def detect_enemy_builds(self):
        if self.enemy_race == Race.Random:
            return
        if BuildType.PROXY not in self.enemy_builds_detected and self.proxy_detected():
            await LogHelper.add_chat("proxy suspected")
            self.add_detected_build(BuildType.PROXY)
            self.add_detected_build(BuildType.RUSH)

        num_workers_for_rush = 3 if self.enemy_race == Race.Protoss else 2
        if BuildType.WORKER_RUSH not in self.enemy_builds_detected and self.bot.time < 70:
            rushing_enemy_workers = self.bot.enemy_units.filter(
                lambda u: cy_distance_to(u.position, self.bot.start_location) - 15 < cy_distance_to(u.position, self.bot.enemy_start_locations[0]))
            if rushing_enemy_workers.amount >= num_workers_for_rush:
                await LogHelper.add_chat("worker rush detected")
                self.add_detected_build(BuildType.WORKER_RUSH)
                self.add_detected_build(BuildType.RUSH)

        # Detect early expansion for any race
        if BuildType.EARLY_EXPANSION not in self.enemy_builds_detected:
            # if self.bot.time > 60:
            #     await LogHelper.add_chat("early expansion detected")
            #     self.add_detected_build(BuildType.EARLY_EXPANSION)
            # XXX uncomment above for testing
            for th_type in race_townhalls[self.enemy_race]:
                start_time = self.first_building_time.get(th_type, 9999)
                if start_time <= 70:
                    await LogHelper.add_chat("early expansion detected")
                    self.add_detected_build(BuildType.EARLY_EXPANSION, start_time)
                    break
        elif BuildType.EARLY_THIRD_BASE not in self.enemy_builds_detected:
            # Detect early third base for any race
            number_of_bases = 0
            for th_type in race_townhalls[self.enemy_race]:
                number_of_bases += self.number_seen(th_type)
            if number_of_bases >= 3 and self.bot.time < 150:  # Adjust the number of bases as needed
                await LogHelper.add_chat("early third base detected")
                self.add_detected_build(BuildType.EARLY_THIRD_BASE)

        if self.enemy_race == Race.Zerg:
            early_pool = self.first_building_time.get(UnitTypeId.SPAWNINGPOOL, 9999) < 40
            no_gas = self.initial_scout_completed and self.number_seen(UnitTypeId.EXTRACTOR) == 0
            no_expansion = BuildType.EARLY_EXPANSION not in self.enemy_builds_detected and self.initial_scout_completed and self.bot.time >= 85 and self.number_seen(UnitTypeId.HATCHERY) == 1
            zergling_rush = self.enemy.get_total_count_of_type_seen(UnitTypeId.ZERGLING) >= 8 and self.bot.time < 180
            spire_detected = self.number_seen(UnitTypeId.SPIRE) > 0
            roach_rush = self.first_building_time.get(UnitTypeId.ROACHWARREN, 9999) < 90
            if early_pool:
                await LogHelper.add_chat("early pool detected")
                self.add_detected_build(BuildType.RUSH)
                self.add_detected_build(BuildType.ZERGLING_RUSH)
            if no_gas:
                await LogHelper.add_chat("no gas detected")
            if no_expansion:
                await LogHelper.add_chat("no expansion detected")
                self.add_detected_build(BuildType.RUSH)
            if zergling_rush:
                await LogHelper.add_chat("zergling rush detected")
                self.add_detected_build(BuildType.RUSH)
                self.add_detected_build(BuildType.ZERGLING_RUSH)
            if spire_detected:
                await LogHelper.add_chat("spire detected")
                self.add_detected_build(BuildType.SPIRE)
            if roach_rush:
                await LogHelper.add_chat("roach rush detected")
                self.add_detected_build(BuildType.ROACH_RUSH)
        elif self.enemy_race == Race.Terran:
            # no_expansion = self.number_seen(UnitTypeId.COMMANDCENTER) == 1 and self.initial_scout.completed
            early_battlecruiser = self.bot.time < 360 and \
                (self.number_seen(UnitTypeId.FUSIONCORE) > 0 or
                 self.number_seen(UnitTypeId.BATTLECRUISER) > 0)
            multiple_barracks = not self.initial_scout_completed and self.number_seen(UnitTypeId.BARRACKS) > 1
            multiple_reapers = self.bot.enemy_units(UnitTypeId.REAPER).amount >= 2 and self.bot.time < 180
            multiple_starports = self.bot.enemy_structures(UnitTypeId.STARPORT).amount >= 2 and self.bot.time < 300
            if early_battlecruiser:
                await LogHelper.add_chat("battlecruiser rush detected")
                self.add_detected_build(BuildType.BATTLECRUISER_RUSH)
                self.add_detected_build(BuildType.PROXY)
            if self.number_seen(UnitTypeId.BATTLECRUISER) > 0:
                await LogHelper.add_chat("battlecruiser detected")
                self.add_detected_build(BuildType.BATTLECRUISER)
            if multiple_barracks:
                await LogHelper.add_chat("multiple early barracks detected")
                self.add_detected_build(BuildType.RUSH)
            if multiple_reapers:
                await LogHelper.add_chat("multiple reapers detected")
                self.add_detected_build(BuildType.MULTIPLE_REAPER)
            if multiple_starports:
                await LogHelper.add_chat("multiple starports detected")
                self.add_detected_build(BuildType.MULTIPLE_STARPORTS)
            # if no_expansion:
            #     await LogHelper.add_chat("no expansion detected")
        else:
            # Protoss
            lots_of_gateways = not self.initial_scout_completed and self.number_seen(UnitTypeId.GATEWAY) > 2
            no_expansion = BuildType.EARLY_EXPANSION not in self.enemy_builds_detected and self.initial_scout_completed and self.bot.time > 125 and self.number_seen(UnitTypeId.NEXUS) == 1
            stargate_detected = self.number_seen(UnitTypeId.STARGATE) > 0
            fleet_beacon = self.number_seen(UnitTypeId.FLEETBEACON) > 0
            early_forge = self.first_building_time.get(UnitTypeId.FORGE, 9999) < 45
            early_stargate = self.first_building_time.get(UnitTypeId.STARGATE, 9999) < 150
            if lots_of_gateways:
                await LogHelper.add_chat("lots of gateways detected")
            if no_expansion:
                await LogHelper.add_chat("no expansion detected")
            if stargate_detected:
                await LogHelper.add_chat("stargate detected")
                self.add_detected_build(BuildType.STARGATE)
            if fleet_beacon:
                await LogHelper.add_chat("fleet beacon detected")
                self.add_detected_build(BuildType.FLEET_BEACON)
            if early_forge:
                await LogHelper.add_chat("cannon rush detected")
                self.add_detected_build(BuildType.CANNON_RUSH)
            if early_stargate:
                await LogHelper.add_chat("early stargate detected")
                self.add_detected_build(BuildType.EARLY_STARGATE)
            if lots_of_gateways or no_expansion:
                self.add_detected_build(BuildType.RUSH)
            
            enemy_military = self.bot.enemy_units.exclude_type(UnitTypes.WORKER_TYPES)
            if self.bot.time < 180 and len(enemy_military) > 0 and len(cy_closer_than(enemy_military, 30, self.bot.start_location)) > 5:
                await LogHelper.add_chat("early army detected near base")
                self.add_detected_build(BuildType.RUSH)

    initial_build_types = set((BuildType.RUSH, BuildType.WORKER_RUSH, BuildType.PROXY, BuildType.CANNON_RUSH, BuildType.ZERGLING_RUSH, BuildType.ROACH_RUSH, BuildType.SPIRE, BuildType.MULTIPLE_STARPORTS, BuildType.BATTLECRUISER_RUSH, BuildType.FLEET_BEACON, BuildType.CANNON_RUSH, BuildType.EARLY_STARGATE))
    def initial_build_is_detected(self) -> bool:
        return len(self.initial_build_types.intersection(self.enemy_builds_detected)) > 0

    def number_seen(self, unit_type: UnitTypeId | List[UnitTypeId]) -> int:
        if isinstance(unit_type, list):
            return sum(len(self.type_positions_seen.get(ut, [])) for ut in unit_type)
        return len(self.type_positions_seen.get(unit_type, []))

    def add_detected_build(self, build_type: BuildType, start_time: float | None = None):
        if build_type not in self.enemy_builds_detected:
            self.enemy_builds_detected[build_type] = start_time if start_time is not None else self.bot.time
            LogHelper.log_to_db('Enemy build detected', build_type.name)

    def proxy_detected(self) -> bool:
        if BuildType.WORKER_RUSH in self.enemy_builds_detected or BuildType.EARLY_EXPANSION in self.enemy_builds_detected:
            # these trigger scouting to stop so can't apply proxy detection logic. also probably not a proxy
            return False
        if self.enemy_race == Race.Random or self.bot.time > 120:
            return False
        if self.proxy_buildings:
            return True
        if self.enemy_race == Race.Zerg:
            # are zerg proxy a thing?
            return False
        if self.enemy_race == Race.Terran:
            if self.bot.enemy_units(UnitTypeId.BATTLECRUISER) and self.number_seen(UnitTypeId.STARPORT) == 0:
                return True
            return self.enemy_main_scouted and self.number_seen(UnitTypeId.BARRACKS) == 0
        if self.bot.time >= 75:
            enemy_worker_count = self.enemy.get_total_count_of_type_seen(list(UnitTypes.WORKER_TYPES))
            if enemy_worker_count <= 15:
                # missing workers
                return True
        return self.bot.time > 100 and self.number_seen(UnitTypeId.GATEWAY) == 0
    
    def update_enemy_drop_locations(self):
        for transport in self.bot.enemy_units.of_type({UnitTypeId.MEDIVAC, UnitTypeId.WARPPRISM}):
            if transport not in self.enemy_drop_transports:
                if self.closest_distance_squared(transport, self.bot.townhalls) > 225:
                    # not near a base, not a drop
                    continue
                # exclude units that suddenly appeared since the transport was probably carrying them
                appeared_from_the_fog_enemies = self.bot.enemy_units.filter(
                    lambda u: u.type_id not in {UnitTypeId.MEDIVAC, UnitTypeId.WARPPRISM} and u.tag not in self.enemy.suddenly_seen_units.tags)
                if appeared_from_the_fog_enemies:
                    nearby_allies = cy_closer_than(appeared_from_the_fog_enemies, 5, transport.position)
                    if nearby_allies:
                        # transport is not alone, not a drop
                        continue
                if cy_in_pathing_grid_burny(self.bot.game_info.pathing_grid.data_numpy, transport.position):
                    self.enemy_drop_transports.append(transport)
                    i = len(self.enemy_drop_locations) - 1
                    already_recorded = False
                    while i >= 0:
                        drop_position, _ = self.enemy_drop_locations[i]
                        if cy_distance_to_squared(transport.position, drop_position) < 36:
                            self.enemy_drop_locations[i] = (drop_position, self.bot.time)
                            LogHelper.add_log(f"Updated enemy drop location at {drop_position}")
                            already_recorded = True
                            break
                        i -= 1
                    if not already_recorded:
                        self.enemy_drop_locations.append((transport.position, self.bot.time))
                        LogHelper.log_to_db("Enemy drop detected", str(transport.position))

    def get_recent_drop_locations(self, within_seconds: float) -> List[Point2]:
        recent_drops: List[Point2] = []
        i = len(self.enemy_drop_locations) - 1
        for drop_position, drop_time in self.enemy_drop_locations:
            if self.bot.time - drop_time <= within_seconds:
                recent_drops.append(drop_position)
        return recent_drops

    def update_proxy_buildings(self):
        i = len(self.proxy_buildings) - 1
        while i >= 0:
            if self.bot.is_visible(self.proxy_buildings[i].position):
                try:
                    self.proxy_buildings[i] = UnitReferenceHelper.get_updated_unit(self.proxy_buildings[i])
                except Exception as e:
                    LogHelper.add_log(f"proxy building no longer detected: {self.proxy_buildings[i]}")
                    self.proxy_buildings.remove(self.proxy_buildings[i])
            i -= 1

        if self.bot.time < 420:
            enemy_main = self.map.enemy_expansion_orders[ExpansionSelection.CLOSEST][0]
            scouted_structures = self.bot.enemy_structures.filter(lambda s: s.is_visible)
            for structure in scouted_structures:
                if structure.position.manhattan_distance(self.bot.start_location) > structure.position.manhattan_distance(enemy_main.expansion_position):
                    continue
                for proxy_structure in self.proxy_buildings:
                    if structure.type_id == proxy_structure.type_id and structure.position.manhattan_distance(proxy_structure.position) < 1:
                        break
                else:
                    if structure.type_id in (UnitTypeId.PYLON, UnitTypeId.PHOTONCANNON) and cy_distance_to_squared(structure.position, self.bot.start_location) < 225:
                        # cannon rush, don't flag as a "proxy"
                        continue
                    if structure.type_id not in (UnitTypeId.PLANETARYFORTRESS, UnitTypeId.BUNKER):
                        self.proxy_buildings.append(structure)
                        LogHelper.add_log(f"proxy building detected: {structure}")
