from loguru import logger
from typing import Dict

from cython_extensions.geometry import (
    cy_distance_to,
    cy_distance_to_squared,
    cy_towards,
)
from cython_extensions.units_utils import (
    cy_center,
    cy_closer_than,
    cy_closest_to,
    cy_sorted_by_distance_to,
)
from sc2.bot_ai import BotAI
from sc2.ids.ability_id import AbilityId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

from bottato.enemy import Enemy
from bottato.enums import (
    ArmyMode,
    CustomEffectTargetArea,
    CustomEffectType,
    Tactic,
)
from bottato.log_helper import LogHelper
from bottato.map.map import Map
from bottato.micro.base_unit_micro import BaseUnitMicro
from bottato.micro.custom_effect import CustomEffect
from bottato.mixins import GeometryMixin, timed, timed_async
from bottato.squad.enemy_intel import EnemyIntel
from bottato.tactics import Tactics
from bottato.unit_reference_helper import UnitReferenceHelper
from bottato.unit_types import UnitTypes


class StructureMicro(BaseUnitMicro, GeometryMixin):
    def __init__(self, bot: BotAI, tactics: Tactics) -> None:
        self.bot: BotAI = bot
        self.tactics: Tactics = tactics
        self.enemy: Enemy = tactics.enemy
        self.map: Map = tactics.map
        self.intel: EnemyIntel = tactics.intel
        self.building_destinations: Dict[int, Point2 | None] = {}
        self.building_in_position_times: Dict[int, float | None] = {}
        self.last_scan_time: float = 0
        self.last_lift_for_unstuck: Dict[int, float] = {}
        self.recently_lowered_depots: Dict[int, float] = {}


    @timed_async
    async def execute(self, army_ratio: float, stuck_units: Units, iteration: int):
        # logger.debug("adjust_supply_depots_for_enemies step")
        self.adjust_supply_depots_for_enemies()
        await self.attack_with_structures()
        await self.move_command_centers(iteration)
        await self.move_ramp_barracks(army_ratio)
        await self.move_proxy_barracks()
        self.scan()
        await self.untrap_stuck_units(stuck_units)
        await self.move_production_facilities()

    def get_building_destinations(self) -> Dict[int, Point2]:
        return {tag: dest for tag, dest in self.building_destinations.items() if dest is not None}

    @timed
    def adjust_supply_depots_for_enemies(self):
        # Raise depots when enemies are nearby (unless holding bottom of ramp against a worker rush)
        distance_threshold = 5
        if self.tactics.is_active(Tactic.WORKER_RUSH_DEFENCE):
            # not able to build wall, lower the wall to aid escape
            if self.bot.structures((UnitTypeId.SUPPLYDEPOT, UnitTypeId.SUPPLYDEPOTLOWERED, UnitTypeId.BARRACKS)).amount < 3:
                # lower all depots during worker rush to not trap own units
                for depot in self.bot.structures(UnitTypeId.SUPPLYDEPOT).ready:
                    depot(AbilityId.MORPH_SUPPLYDEPOT_LOWER)
                    self.recently_lowered_depots[depot.tag] = self.bot.time
                return
            elif self.bot.enemy_units.amount > 0:
                # keep raised
                for depot in self.bot.structures(UnitTypeId.SUPPLYDEPOTLOWERED).ready:
                    depot(AbilityId.MORPH_SUPPLYDEPOT_RAISE)
                    self.recently_lowered_depots[depot.tag] = self.bot.time
                return


        for depot in self.bot.structures(UnitTypeId.SUPPLYDEPOTLOWERED).ready:
            for enemy_unit in self.bot.enemy_units:
                if enemy_unit.is_flying:
                    continue
                enemy_distance = self.distance(enemy_unit, depot)
                if enemy_distance < distance_threshold + 1:
                    # fake effect to tell units to get off the depot
                    BaseUnitMicro.custom_effects_to_avoid.append(CustomEffect(CustomEffectType.BUILDING_FOOTPRINT,
                                                                            CustomEffectTargetArea.GROUND,
                                                                            depot.position, depot.radius,
                                                                            self.bot.time, 1))
                if enemy_distance < distance_threshold - 2:
                    depot(AbilityId.MORPH_SUPPLYDEPOT_RAISE)
                    break

        # Lower depots when no enemies are nearby
        for depot in self.bot.structures(UnitTypeId.SUPPLYDEPOT).ready:
            if depot.tag in BaseUnitMicro.depots_raised_for_tank_passage:
                continue
            for enemy_unit in self.bot.enemy_units:
                if enemy_unit.is_flying:
                    continue
                if self.distance(enemy_unit, depot) < distance_threshold:
                    break
            else:
                depot(AbilityId.MORPH_SUPPLYDEPOT_LOWER)
                self.recently_lowered_depots[depot.tag] = self.bot.time

    @timed_async
    async def attack_with_structures(self):
        turrets = self.bot.structures({UnitTypeId.AUTOTURRET, UnitTypeId.BUNKER, UnitTypeId.PLANETARYFORTRESS}).ready
        for turret in turrets:
            logger.debug(f"turret {turret} attacking")
            await self._attack_something(turret, 0, move_position=turret.position)

    # @timed
    # should more structures fly away or is it better for them to stay and die to delay the enemy
    # def retreat_from_threats(self):
    #     flyable_structures = self.bot.structures.of_type(UnitTypes.FLYABLE_STRUCTURE_TYPES).ready
    #     for structure in flyable_structures:
    #         threats = self.bot.enemy_units.filter(lambda enemy: enemy.type_id not in UnitTypes.NON_THREATS)
    #         threats = self.enemy.threats_to_friendly_unit(structure, attack_range_buffer=2)
    #         if threats:
    #             nearby_enemies = Units(cy_closer_than(threats, 15, structure.position), bot_object=self.bot)
    #             if nearby_enemies:
    #                 threats = nearby_enemies.filter(lambda enemy: UnitTypes.can_attack_ground(enemy))
    #                 if threats:
    #                     structure.move(Point2(cy_towards(self.bot.main_base_ramp.top_center, self.bot.start_location, 5)))
    #                     break

    @timed_async
    async def move_command_centers(self, iteration: int):
        gas_buildings = self.bot.structures(UnitTypeId.REFINERY).filter(lambda r: r.vespene_contents > 0)
        for cc in self.bot.structures((UnitTypeId.COMMANDCENTER, UnitTypeId.COMMANDCENTERFLYING, UnitTypeId.ORBITALCOMMAND, UnitTypeId.ORBITALCOMMANDFLYING)).ready:
            if cc.is_flying:
                destination = self.building_destinations.get(cc.tag, None)
                if destination:
                    all_townhalls = (self.bot.townhalls + self.bot.enemy_structures).filter(lambda u: u.tag != cc.tag)
                    building_at_destination = Units(cy_closer_than(all_townhalls, 5, destination), bot_object=self.bot)
                    if building_at_destination.amount > 0:
                        # spot was taken, find a new one
                        destination = None
                if destination is None:
                    destination = self.map.get_next_expansion()
                    self.building_destinations[cc.tag] = destination
                    if destination is None:
                        cc(AbilityId.LAND, cc.position)
                        continue

                threats = self.bot.enemy_units.filter(lambda enemy: enemy.type_id not in UnitTypes.NON_THREATS) \
                    + self.bot.enemy_structures.filter(lambda enemy: enemy.type_id in UnitTypes.OFFENSIVE_STRUCTURE_TYPES)
                
                if cc.health_percentage < 0.3:
                    bunker = self.bot.structures(UnitTypeId.BUNKER)
                    if bunker:
                        if threats:
                            cc.move(Point2(cy_towards(bunker.first.position, Point2(cy_center(threats)), -2)))
                        else:
                            cc.move(bunker.first.position)
                    else:
                        cc.move(Point2(cy_towards(self.bot.main_base_ramp.top_center, self.bot.start_location, 5)))
                elif threats:
                    nearby_enemies = Units(cy_closer_than(threats, 15, cc.position), bot_object=self.bot)
                    if nearby_enemies:
                        threats = nearby_enemies.filter(lambda enemy: UnitTypes.can_attack_air(enemy))
                        if cc.health_percentage < 0.9:
                            bunker = self.bot.structures(UnitTypeId.BUNKER)
                            if bunker:
                                if threats:
                                    cc.move(Point2(cy_towards(bunker.first.position, Point2(cy_center(threats)), -2)))
                                else:
                                    cc.move(bunker.first.position)
                            else:
                                cc.move(Point2(cy_towards(self.bot.main_base_ramp.top_center, self.bot.start_location, 5)))
                        elif threats:
                            cc.move(self.bot.main_base_ramp.top_center)
                        else:
                            cc.move(destination)
                        continue
                if cc.position == destination:
                    BaseUnitMicro.add_custom_effect(CustomEffectType.BUILDING_FOOTPRINT,
                                                    CustomEffectTargetArea.GROUND,
                                                    cc.position, cc.radius + 0.5,
                                                    self.bot.time, 0.5)
                    cc(AbilityId.LAND, destination)
                else:
                    cc.move(destination)
            else:
                if cc.tag in self.building_destinations:
                    del self.building_destinations[cc.tag]
                is_mined_out = cc.type_id == UnitTypeId.ORBITALCOMMAND \
                    and not self.member_is_closer_than(cc, self.bot.mineral_field, 15) \
                    and not self.member_is_closer_than(cc, gas_buildings, 15)
                if is_mined_out:
                    cc(AbilityId.LIFT)
                    LogHelper.log_to_db("cc move", f"{cc.position}")
                    return
                for expansion_location in self.bot.expansion_locations_list:
                    if cy_distance_to(cc.position, expansion_location) < 5:
                        break
                else:
                    cc(AbilityId.LIFT)
                    return
                if cc.health_percentage < 0.8 and self.bot.enemy_units:
                    LogHelper.add_log(f"Health low on {cc}, checking for nearby threats before landing")
                    threats = self.enemy.threats_to_friendly_unit(cc, attack_range_buffer=2)
                    if threats:
                        # threats = nearby_enemies.filter(lambda enemy: UnitTypes.can_attack_ground(enemy))
                        # if threats:
                        LogHelper.add_log(f"Lifting {cc} due to nearby threats {threats}")
                        self.building_destinations[cc.tag] = cc.position
                        # queuing orders always breaks, so alternate cancels until orders are empty then lift
                        if len(cc.orders) > 0 and cc.orders[0].ability.id == AbilityId.COMMANDCENTERTRAIN_SCV:
                            LogHelper.add_log(f"Cancelling queued SCV train to lift {cc}")
                            cc(AbilityId.CANCEL_LAST)
                        elif len(cc.orders) > 0 and cc.orders[0].ability.id in (AbilityId.UPGRADETOORBITAL_ORBITALCOMMAND,
                                                                                AbilityId.UPGRADETOPLANETARYFORTRESS_PLANETARYFORTRESS):
                            LogHelper.add_log(f"Cancelling queued upgrade to lift {cc}")
                            cc(AbilityId.CANCEL)
                        else:
                            LogHelper.add_log(f"Lifting {cc} to move to safety")
                            cc(AbilityId.LIFT)

    async def move_production_facilities(self):
        flying_facilities = self.bot.structures.filter(lambda s: s.is_flying or s.type_id in (UnitTypeId.BARRACKSFLYING, UnitTypeId.FACTORYFLYING, UnitTypeId.STARPORTFLYING))
        landed_facilties = self.bot.structures.filter(lambda s: not s.is_flying and s.type_id in (UnitTypeId.BARRACKS, UnitTypeId.FACTORY, UnitTypeId.STARPORT) and s.is_ready)
        no_addon_facilities = landed_facilties.filter(lambda f: not f.has_add_on)
        unclaimed_addons = self.bot.structures((UnitTypeId.REACTOR, UnitTypeId.TECHLAB))
        LogHelper.add_log(f"unclaimed addons {unclaimed_addons}")
        for unclaimed_addon in unclaimed_addons:
            if flying_facilities:
                nearest_facility = cy_closest_to(unclaimed_addon.add_on_land_position, flying_facilities)
                distance = cy_distance_to_squared(nearest_facility.position, unclaimed_addon.add_on_land_position)
                if distance < 400:
                    self.building_destinations[nearest_facility.tag] = unclaimed_addon.add_on_land_position
                    await self.move_structure(nearest_facility)
                    flying_facilities.remove(nearest_facility)
            elif no_addon_facilities:
                nearest_facility = cy_closest_to(unclaimed_addon.add_on_land_position, no_addon_facilities)
                distance = cy_distance_to_squared(nearest_facility.position, unclaimed_addon.add_on_land_position)
                if distance < 400:
                    self.building_destinations[nearest_facility.tag] = unclaimed_addon.add_on_land_position
                    await self.move_structure(nearest_facility)
                    no_addon_facilities.remove(nearest_facility)
            else:
                break
        for facility in flying_facilities:
            if facility.is_flying:
                await self.move_structure(facility)

        if self.bot.time < 240:
            return
        for facility in landed_facilties:
            is_wall_structure = facility.type_id == UnitTypeId.BARRACKS \
                and cy_distance_to_squared(facility.position, self.bot.main_base_ramp.top_center) < 16
            if not is_wall_structure and facility.health_percentage < 0.8 and self.bot.enemy_units:
                if len(facility.orders) > 0 and facility.orders[0].progress > 0.7:
                    continue  # don't lift if building is almost done
                LogHelper.add_log(f"Health low on {facility}, checking for nearby threats before moving")
                threats = self.enemy.threats_to_friendly_unit(facility, attack_range_buffer=2)
                if threats:
                    await self.move_structure(facility)            
            else:
                if facility.tag in self.building_destinations:
                    del self.building_destinations[facility.tag]

    ramp_barracks: Unit | None = None
    @timed_async
    async def move_ramp_barracks(self, army_ratio: float):
        # Check if natural townhall is in position
        natural_townhalls = cy_closer_than(self.bot.townhalls, 1, self.map.natural_position)
        if not natural_townhalls:
            return

        if self.ramp_barracks is None:
            barracks = cy_closer_than(self.bot.structures([UnitTypeId.BARRACKS, UnitTypeId.BARRACKSFLYING]).ready, 5, self.bot.main_base_ramp.top_center)
            if barracks:
                self.ramp_barracks = barracks[0]
        else:
            try:
                self.ramp_barracks = UnitReferenceHelper.get_updated_unit(self.ramp_barracks)
            except UnitReferenceHelper.UnitNotFound:
                self.ramp_barracks = None
            
        if self.ramp_barracks is None:
            return

        if self.ramp_barracks.tag in self.last_lift_for_unstuck:
            # barracks was lifted to free units, handled elsewhere
            return

        desired_position = self.building_destinations.get(self.ramp_barracks.tag)
        if desired_position is None:
            desired_position = self.bot.main_base_ramp.barracks_correct_placement
            self.building_destinations[self.ramp_barracks.tag] = desired_position

        is_in_position = self.ramp_barracks.position == desired_position and not self.ramp_barracks.is_flying
        if not is_in_position:
            if cy_closer_than(self.bot.enemy_units, 25, self.ramp_barracks.position) and not self.ramp_barracks.is_flying:
                # don't lift if enemies are nearby
                return
            
            await self.move_structure(self.ramp_barracks)

    async def move_proxy_barracks(self):
        if self.tactics.proxy_barracks:
            proxy_is_active = self.tactics.is_active(Tactic.PROXY_BARRACKS)
            if not proxy_is_active:
                move_complete = await self.move_structure(self.tactics.proxy_barracks)
                if move_complete:
                    LogHelper.add_log("Proxy barracks moved back to main base")
                    self.tactics.proxy_barracks = None

    async def move_structure(self, structure: Unit) -> bool:
        if structure.tag in self.bot.unit_tags_received_action:
            LogHelper.add_log(f"Skipping move for {structure} as it has already received an action this frame")
            return False
        destination = self.building_destinations.get(structure.tag)
        if destination is None:
            destination = await self.get_unit_placement(structure)
            if destination is None:
                LogHelper.add_log(f"Unable to find placement for {structure.type_id}, skipping move")
                return False
            self.building_destinations[structure.tag] = destination
            LogHelper.add_log(f"Found placement for {structure.type_id}, moving to {destination}")
        distance = destination.manhattan_distance(structure.position)
        if distance >= 1:
            self.building_in_position_times[structure.tag] = None
            if structure.is_flying:
                # structure.move(destination)
                await self.scout(structure, destination)
                LogHelper.add_log(f"moving {structure.type_id} to {destination}")
                if distance < 5 and (structure.tag not in self.last_lift_for_unstuck or self.bot.time - self.last_lift_for_unstuck[structure.tag] > 5):
                    # clear the landing zone
                    BaseUnitMicro.add_custom_effect(CustomEffectType.BUILDING_FOOTPRINT,
                                                    CustomEffectTargetArea.GROUND,
                                                    destination, structure.radius,
                                                    self.bot.time, 0.5)
            else:
                if len(structure.orders) > 0 and structure.orders[0].ability.id == AbilityId.COMMANDCENTERTRAIN_SCV:
                    LogHelper.add_log(f"Cancelling unit training to lift {structure}")
                    structure(AbilityId.CANCEL_LAST)
                elif len(structure.orders) > 0 and structure.orders[0].ability.id in (AbilityId.UPGRADETOORBITAL_ORBITALCOMMAND,
                                                                        AbilityId.UPGRADETOPLANETARYFORTRESS_PLANETARYFORTRESS):
                    LogHelper.add_log(f"Cancelling structure upgrade to lift {structure}")
                    structure(AbilityId.CANCEL)
                else:
                    LogHelper.add_log(f"Lifting {structure} to move to destination")
                    structure(AbilityId.LIFT)
        else:
            if structure.is_flying:
                if structure.tag not in self.last_lift_for_unstuck or self.bot.time - self.last_lift_for_unstuck[structure.tag] > 5:
                    BaseUnitMicro.add_custom_effect(CustomEffectType.BUILDING_FOOTPRINT,
                                                    CustomEffectTargetArea.GROUND,
                                                    destination, structure.radius,
                                                    self.bot.time, 0.5)
                in_position_time = self.building_in_position_times.get(structure.tag)
                if in_position_time is None:
                    self.building_in_position_times[structure.tag] = self.bot.time
                    LogHelper.add_log(f"{structure} in position at {destination}, waiting to land")
                elif self.bot.time - in_position_time > 2 and not await self.bot.can_place_single(UnitTypeId.BARRACKS, destination):
                    # unable to land, find new position
                    type_id = structure.unit_alias if structure.unit_alias else structure.type_id
                    new_destination = self.building_destinations[structure.tag] = await self.bot.find_placement(type_id, destination, placement_step=1, addon_place=True)
                    self.building_in_position_times[structure.tag] = None
                    if new_destination:
                        await self.move(structure, new_destination, force_move=True)
                else:
                    structure(AbilityId.LAND, destination)
            else:
                # landed in position
                self.building_destinations[structure.tag] = None
                self.building_in_position_times[structure.tag] = None
                return True
        return False

    async def get_unit_placement(self, unit: Unit, near: Point2 | None = None) -> Point2 | None:
        if near is None:
            near_anchor = unit
            if self.bot.townhalls:
                near_anchor = cy_closest_to(unit.position, self.bot.townhalls)
            near = near_anchor.position.towards(unit.position, 10)
        if unit.type_id in (UnitTypeId.BARRACKS, UnitTypeId.BARRACKSFLYING):
            return await self.bot.find_placement(UnitTypeId.BARRACKS, near, placement_step=1, addon_place=True)
        elif unit.type_id in (UnitTypeId.FACTORY, UnitTypeId.FACTORYFLYING):
            return await self.bot.find_placement(UnitTypeId.FACTORY, near, placement_step=1, addon_place=True)
        elif unit.type_id in (UnitTypeId.STARPORT, UnitTypeId.STARPORTFLYING):
            return await self.bot.find_placement(UnitTypeId.STARPORT, near, placement_step=1, addon_place=True)
        return None

    @timed_async
    async def untrap_stuck_units(self, stuck_units: Units):
        """Lift up barracks/factories/starports if stuck units are touching them."""        
        liftable_structures = self.bot.structures([
            UnitTypeId.BARRACKS,
            UnitTypeId.FACTORY,
            UnitTypeId.STARPORT,
            UnitTypeId.BARRACKSFLYING,
            UnitTypeId.FACTORYFLYING,
            UnitTypeId.STARPORTFLYING
        ]).ready
        
        raised_depots = self.bot.structures(UnitTypeId.SUPPLYDEPOT).ready + self.bot.structures(UnitTypeId.SUPPLYDEPOTLOWERED).filter(lambda d: self.recently_lowered_depots.get(d.tag, 0) + 0.5 > self.bot.time)
        for structure in liftable_structures:
            if structure.tag in self.last_lift_for_unstuck:
                time_since_last_lift = self.bot.time - self.last_lift_for_unstuck[structure.tag]
                if time_since_last_lift < 2:
                    continue  # recently lifted, skip
                if structure.is_flying:
                    await self.move_structure(structure)
                    # structure(AbilityId.LAND, self.building_destinations[structure.tag])
                else:
                    del self.last_lift_for_unstuck[structure.tag]
                    if structure.tag in self.building_destinations:
                        del self.building_destinations[structure.tag]
            # Check if any stuck unit is touching this structure
            if not structure.is_flying:
                # Don't lift if currently building something
                if structure.orders and structure.orders[0].progress > 0.0:
                    continue
                if cy_closer_than(raised_depots, 3, structure.position):
                    # Don't lift if a raised depot is nearby, as it indicates enemies are nearby
                    continue
                for stuck_unit in stuck_units:
                    # Unit is touching if distance is less than sum of radii
                    distance = cy_distance_to(structure.position, stuck_unit.position)
                    if distance < (structure.radius + stuck_unit.radius + 1.0):
                        LogHelper.log_to_db("debug", f"Lifting {structure} to untrap unit")
                        self.last_lift_for_unstuck[structure.tag] = self.bot.time
                        if structure.has_add_on:
                            self.building_destinations[structure.tag] = structure.position
                        else:
                            unit_type = structure.unit_alias if structure.unit_alias else structure.type_id
                            new_position = await self.bot.find_placement(unit_type, structure.position, placement_step=1, addon_place=True)
                            if new_position:
                                self.building_destinations[structure.tag] = new_position
                            else:
                                self.building_destinations[structure.tag] = structure.position
                        structure(AbilityId.LIFT)
                        break

    @timed
    def scan(self):
        time_since_scan = self.bot.time - self.last_scan_time
        if time_since_scan < 9:
            return
        orbital_with_energy = None
        for orbital in self.bot.structures(UnitTypeId.ORBITALCOMMAND).ready:
            if orbital.energy >= 50:
                orbital_with_energy = orbital
                break
        else:
            return
        need_detection = self.enemy.things_needing_detection(include_visible=False)

        if not need_detection:
            # scan when attacking and enemy is older than 50 seconds and scan is available
            if self.tactics.army_mode == ArmyMode.ATTACKING and self.tactics.intel.army_ratio < 2.0 and self.tactics.intel.avg_enemy_age > 30:
                visible_army = self.bot.enemy_units.exclude_type(UnitTypes.NON_THREATS)
                if visible_army:
                    most_grouped_enemy, enemy_group = self.get_most_grouped_unit(visible_army, self.bot)
                    if len(enemy_group) >= 5:
                        scan_position = cy_towards(most_grouped_enemy.position, self.bot.start_location, -8)
                        orbital_with_energy(AbilityId.SCANNERSWEEP_SCAN, Point2(scan_position))
                        self.last_scan_time = self.bot.time
            return

        ravens = self.bot.units(UnitTypeId.RAVEN)
        enemies_to_scan = Units([], self.bot)
        air_attackers = None
        ground_attackers = None
        # identify all candidates that don't have a raven nearby and have attackers in position
        for enemy in need_detection:
            attackers = None
            # check for nearby raven
            if self.enemy.get_units_closer_than(enemy, ravens, 15).exists:
                continue

            # check for attackers in position
            if isinstance(enemy, Unit) and enemy.is_flying:
                if air_attackers is None:
                    air_attackers = self.bot.all_own_units.filter(lambda u: UnitTypes.can_attack_air(u))
                attackers = air_attackers
            else:
                if ground_attackers is None:
                    ground_attackers = self.bot.all_own_units.filter(lambda u: UnitTypes.can_attack_ground(u))
                attackers = ground_attackers
            if not attackers:
                continue
            if isinstance(enemy, Unit):
                attackers = self.enemy.threats_to(enemy, attackers, ignore_can_be_attacked=True)
                # scan if there is more than a single marine available to attack
                if attackers.amount > 1 or attackers.exclude_type(UnitTypeId.MARINE).amount > 0:
                    enemies_to_scan.append(enemy)

        # scan when attacking and enemy is older than 50 seconds and scan is available
        # if self.tactics.army_mode == ArmyMode.ATTACKING and self.tactics.intel.avg_enemy_age > 50 and time_since_scan > 30:
        #     LogHelper.add_log(f"Scanning to detect {enemies_to_scan}")
        #     visible_army = self.bot.enemy_units.exclude_type(UnitTypes.NON_THREATS)
        #     scan_position = None
        #     if visible_army:
        #         sorted_army = cy_sorted_by_distance_to(visible_army, self.bot.start_location)
        #         furthest_enemy = sorted_army[-1]
        #         scan_position = furthest_enemy.position.towards(self.bot.start_location, -7)

        #     if scan_position:
        #         orbital_with_energy(AbilityId.SCANNERSWEEP_SCAN, scan_position)
        #         self.last_scan_time = self.bot.time
        #         return

        # drop one scan per step 
        if enemies_to_scan:
            LogHelper.add_log(f"Scanning to detect {enemies_to_scan}")
            _, grouped_enemies = self.get_most_grouped_unit(enemies_to_scan, self.bot, 13)
            scan_position = self.get_midrange_point(grouped_enemies)
            orbital_with_energy(AbilityId.SCANNERSWEEP_SCAN, scan_position)
            self.last_scan_time = self.bot.time