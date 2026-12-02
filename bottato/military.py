from loguru import logger
from typing import Dict, List, Tuple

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
from sc2.data import Race
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

from bottato.counter_units import CounterUnits
from bottato.enums import ArmyMode, BuildType, ExpansionSelection, Tactic
from bottato.log_helper import LogHelper
from bottato.micro.micro_factory import MicroFactory
from bottato.mixins import DebugMixin, GeometryMixin, timed, timed_async
from bottato.squad.bunker import Bunker
from bottato.squad.formation_squad import FormationSquad
from bottato.squad.harass_squad import HarassSquad
from bottato.squad.hunting_squad import HuntingSquad
from bottato.squad.hunting_squad_type import HUNTING_SQUAD_TYPES
from bottato.squad.medivac_drop_squad import MedivacDropSquad
from bottato.squad.squad import Squad
from bottato.squad.stuck_rescue import StuckRescue
from bottato.tactics import Tactics
from bottato.unit_reference_helper import UnitReferenceHelper
from bottato.unit_types import UnitTypes


class Military(GeometryMixin, DebugMixin):
    def __init__(self, bot: BotAI, tactics: Tactics) -> None:
        self.bot = bot
        self.tactics = tactics
        self.enemy = tactics.enemy
        self.map = tactics.map
        self.intel = tactics.intel

        self.squads: List[Squad] = []
        self.squads_by_unit_tag: Dict[int, Squad | None] = {}
        self.created_squad_type_counts: Dict[int, int] = {}
        self.offense_start_supply = 200
        self.offense_started = False
        self.status_message = ""
        self.units_by_tag: Dict[int, Unit] = {}
        self.enemies_in_base: Units = Units([], self.bot)
        self.last_damage_taken_time: Dict[int, float] = {}  # unit_tag -> game_time
        self.anti_banshee_units: Units | None = None
        self.aborted_attack_count: int = 0
        # special squads
        self.main_army = FormationSquad(
            bot=bot,
            enemy=self.enemy,
            map=self.map,
            color=self.random_color(),
            name='main',
        )
        self.last_defense_time: float = 0.0
        self.top_ramp_bunker = Bunker(self.bot,  self.enemy,  1)
        self.natural_bunker = Bunker(self.bot,  self.enemy,  2)
        self.bunkers = [self.top_ramp_bunker, self.natural_bunker]
        self.stuck_rescue = StuckRescue(self.bot, self.main_army, self.squads_by_unit_tag)
        self.reaper_harass = HarassSquad(self.bot, name="reaper harass", tactics=self.tactics)
        self.banshee_harass = HarassSquad(self.bot, name="banshee harass", tactics=self.tactics)
        self.medivac_drop: MedivacDropSquad | None = None
        self.medivac_drop_disband_cooldown = 60.0
        self.medivac_drop_last_disband: float = 0.0
        self.hunter_squads: Dict[str, HuntingSquad] = {}
        self.squads.append(self.main_army)
        self.squads.append(self.top_ramp_bunker)
        self.squads.append(self.natural_bunker)
        self.squads.append(self.stuck_rescue)
        self.squads.append(self.reaper_harass)
        self.squads.append(self.banshee_harass)

    def add_to_main(self, unit: Unit) -> None:
        self.main_army.recruit(unit)
        self.squads_by_unit_tag[unit.tag] = self.main_army

    def transfer(self, unit: Unit, from_squad: Squad, to_squad: Squad) -> None:
        if from_squad != to_squad:
            from_squad.transfer(unit, to_squad)
            self.squads_by_unit_tag[unit.tag] = to_squad
            if to_squad not in self.squads:
                self.squads.append(to_squad)

    def transfer_all(self, from_squad: Squad, to_squad: Squad) -> None:
        for unit in [unit for unit in from_squad.units]:
            self.transfer(unit, from_squad, to_squad)

    async def rescue_stuck_units(self, stuck_units: List[Unit], path_checking_position: Point2 | None):
        await self.stuck_rescue.rescue(stuck_units, path_checking_position)
        if self.stuck_rescue.transport:
            self.transfer(self.stuck_rescue.transport, self.main_army, self.stuck_rescue)
        else:
            self.transfer_all(self.stuck_rescue, self.main_army)

    @timed_async
    async def manage_squads(self):
        self.main_army.draw_debug_box()

        await self.manage_special_squads()

        enemy_squads = self.enemy.squads
        enemy_squads_with_distance: List[Tuple[float, Squad]] = []
        if self.bot.townhalls.exists:
            for s in enemy_squads:
                squad_position = s.position
                closest_base = self.closest_unit_to_unit(squad_position, self.bot.townhalls)
                enemy_squads_with_distance.append((cy_distance_to_squared(squad_position, closest_base.position), s))
            enemy_squads_with_distance.sort(key=lambda s: s[0])

        countered_squad_count = await self.defend_base(enemy_squads_with_distance)
        countered_squads = enemy_squads_with_distance[:countered_squad_count]
        uncountered_squads = enemy_squads_with_distance[countered_squad_count:]
        enemies_in_base = Units([], self.bot)
        enemies_outside_base = Units([], self.bot)
        for _, squad in countered_squads:
            enemies_in_base.extend(squad.units)
        for distance, squad in uncountered_squads:
            if distance < 625:
                enemies_in_base.extend(squad.units)
            else:
                enemies_outside_base.extend(squad.units)

        # self.enemies_in_base = await self.get_enemies_in_base()
        await self.harass(enemies_in_base)
        # if enemies_in_base(UnitTypeId.NYDUSCANAL):
        #     return  # nydus response handled in get_enemies_in_base, don't conflict with it
        # defend_with_main_army, countered_enemies = await self.counter_enemies_in_base()
        
        self.intel.army_ratio = self.calculate_army_ratio(self.main_army.units)
        # self.intel.army_ratio = self.calculate_army_ratio(self.main_army.units.copy(), enemies_outside_base)
        # enemies_in_base_ratio = self.calculate_army_ratio(enemies_in_base)
        self.intel.avg_enemy_age = self.enemy.get_average_enemy_age()
        required_ratio_for_offense = 1.2 + self.intel.avg_enemy_age * 0.005
        # # don't launch an early attack with bad intel
        # if self.intel.avg_enemy_age > 100 and self.bot.time < 480:
        #     required_ratio_for_offense = 100
        punish_early_third = BuildType.EARLY_THIRD_BASE in self.intel.enemy_builds_detected and self.bot.time < 300
        if punish_early_third:
            required_ratio_for_offense = 0.8
        elif self.last_defense_time > self.bot.time - 90:
            required_ratio_for_offense *= 2.0

        ignore_ratio_threshold = min(185, 160 + self.aborted_attack_count * 5)
        army_is_big_enough = self.intel.army_ratio > required_ratio_for_offense \
            or self.bot.supply_used > ignore_ratio_threshold \
            or self.offense_started and self.intel.army_ratio > required_ratio_for_offense - 0.5
        army_is_grouped = self.main_army.is_grouped()
        mount_offense = army_is_big_enough

        if not enemies_in_base and self.intel.proxy_buildings and self.main_army.units.amount > 2:
            # if proxy buildings detected, mount offense even if army is small
            mount_offense = True
        elif self.tactics.is_active(Tactic.WORKER_RUSH_COUNTER_ATTACK):
            await LogHelper.add_chat("counterattacking worker rush")
            # launch a counterattack, probably needs more nuance to not continue suiciding if attack fails
            mount_offense = True
        elif mount_offense and not punish_early_third: # previously 600
            military_scouts = self.bot.units([UnitTypeId.REAPER, UnitTypeId.VIKINGFIGHTER]) + self.banshee_harass.units
            reaper_is_alive = military_scouts.of_type(UnitTypeId.REAPER).exists
            military_size = self.bot.units.exclude_type([UnitTypeId.SCV, UnitTypeId.MULE]).amount
            enemy_is_one_basing = len(self.intel.enemy_base_built_times) < 2 and self.bot.time < 480
            if (military_scouts.amount == 0 or military_size < 10) and self.bot.time < 420:
                # wait for a scout to attack
                mount_offense = False
            elif self.bot.supply_used < 50 and not reaper_is_alive or enemy_is_one_basing: # previously 110
                mount_offense = False
        if self.tactics.is_active(Tactic.PROXY_BARRACKS) and self.bot.units(UnitTypeId.MARINE).amount > 3:
            # if enemy expands early, attack early, but not into units that hard-counter marines
            if not self.tactics._enemy_has_marine_counters():
                mount_offense = True
                LogHelper.add_log(f"proxy barracks: mounting offense due to early expansion and lack of marine counters")
        # if not mount_offense and enemies_in_base and self.intel.army_ratio > 1.0:
        #     defend_with_main_army = True

        if self.offense_started and not mount_offense:
            self.aborted_attack_count += 1
        self.offense_started = mount_offense

        previous_mode = self.tactics.army_mode
        if mount_offense:
            self.tactics.army_mode = ArmyMode.ATTACKING
        elif enemies_in_base:
            self.tactics.army_mode = ArmyMode.DEFENDING
            self.last_defense_time = self.bot.time
        else:
            self.tactics.army_mode = ArmyMode.STAGING
        if self.tactics.army_mode != previous_mode:
            LogHelper.add_log(f"army mode changed from {previous_mode} to {self.tactics.army_mode}\narmy ratio/required {self.intel.army_ratio:.2f}/{required_ratio_for_offense:.2f}, avg enemy age {self.intel.avg_enemy_age:.2f}, enemies in base {self.enemies_in_base.amount}")
    
        self.status_message = f"m{self.bot.minerals}, g{self.bot.vespene}, s{self.bot.supply_used}/{self.bot.supply_cap}, army ratio {self.intel.army_ratio:.2f}, avg enemy age {self.intel.avg_enemy_age:.2f}\nbigger: {army_is_big_enough}, grouped: {army_is_grouped}\nattacking: {mount_offense}\ndefending: {enemies_in_base.exists}"
        self.bot.client.debug_text_screen(self.status_message, (0.01, 0.01))

        bunkers = Units([b.structure for b in self.bunkers if b.structure], self.bot)
        if bunkers:
            forward_bunker: Unit = self.map.get_closest_unit_by_path(bunkers, self.bot.enemy_start_locations[0])
            # Reapers jump cliffs and bypass bunkers — marines should chase them instead
            reapers_in_base = self.enemies_in_base and any(
                e.type_id == UnitTypeId.REAPER for e in self.enemies_in_base
            )
            for bunker in self.bunkers:
                if not bunker.structure:
                    continue
                keep_occupied = False
                if self.bot.time < 600:
                    is_closest = bunker.structure.tag == forward_bunker.tag
                    keep_occupied=(not mount_offense and is_closest and not reapers_in_base)
                await self.manage_bunker(bunker, self.enemies_in_base, keep_occupied=keep_occupied)

        if self.main_army.units:
            self.main_army.draw_debug_box()
            self.main_army.update_formation()
            offense_squad_count = 0
            if mount_offense:
                if len(self.intel.proxy_buildings) > 0 and self.bot.time < 420:
                    LogHelper.add_log(f"squad {self.main_army.name} clearing proxy buildings")
                    target_position = cy_closest_to(self.main_army.position, self.intel.proxy_buildings).position
                    await self.main_army.move(target_position)
                    return
                else:
                    for _, enemy_squad in uncountered_squads:
                        offense_squad = self.fill_counter_squad(enemy_squad.units, f"offense{offense_squad_count}")
                        if offense_squad is None:
                            continue
                        offense_squad_count += 1
                        await offense_squad.move(enemy_squad.units[0].position)
                        LogHelper.add_log(f"attacking {enemy_squad} at {enemy_squad.units[0].position} with {offense_squad}")
                    if self.main_army.units:
                        army_target = self.get_offense_target_position()
                        await self.main_army.move(army_target)
            else:
                await self.move_army_to_staging_location()

    @timed_async
    async def get_enemies_in_base(self) -> Units:
        enemies_in_base = Units([], self.bot)
        base_structures = self.bot.structures.filter(lambda unit: unit.type_id != UnitTypeId.AUTOTURRET and unit != self.tactics.proxy_barracks)
        if self.bot.enemy_race in (Race.Zerg, Race.Random):
            nydus_canals = self.bot.enemy_structures.of_type(UnitTypeId.NYDUSCANAL)
            nydus_canals = cy_sorted_by_distance_to(nydus_canals, self.bot.start_location)
            if nydus_canals and self.closest_distance_squared(nydus_canals[0], base_structures) < 625 and self.main_army.units:
                LogHelper.add_log(f"attacking nydus canals in base: {nydus_canals}")
                # put massive priority on killing nydus canals near base
                if self.main_army.position._distance_squared(nydus_canals[0].position) > 225:
                    await self.main_army.move(nydus_canals[0].position, force_move=True)
                else:
                    await self.main_army.move(nydus_canals[0].position)
                return Units(nydus_canals, self.bot)
        
        enemy_units = self.bot.enemy_units
        if self.main_army.units.amount < 3:
            enemy_units = enemy_units.exclude_type(UnitTypes.NON_THREATS)

        enemies_in_base.extend(enemy_units.filter(lambda unit: self.closest_distance_squared(unit, base_structures) < 625))
        enemies_in_base.extend(enemy_units.filter(lambda unit: self.intel.main_army_staging_location._distance_squared(unit.position) < 625))
        out_of_view_in_base = []
        for enemy in self.enemy.recent_out_of_view():
            if self.closest_distance_squared(self.enemy.predicted_positions[enemy.tag], base_structures) < 625:
                out_of_view_in_base.append(enemy)
        enemies_in_base.extend(out_of_view_in_base)

        logger.debug(f"enemies in base {enemies_in_base}")
        return enemies_in_base

    @timed_async
    async def defend_base(self, enemy_squads: List[Tuple[float, Squad]]) -> int:
        # clear existing squads
        for squad in list(self.squads):
            if squad.name.startswith("defense") or squad.name.startswith("offense"):
                self.transfer_all(squad, self.main_army)
                self.squads.remove(squad)

        army_count = self.main_army.units.amount
        if army_count < 5 or self.bot.townhalls.amount < 2:
            ramp_barracks = self.bot.structures(UnitTypeId.BARRACKS).filter(lambda b: cy_distance_to_squared(b.position, self.bot.main_base_ramp.top_center) < 25)
            if ramp_barracks:
                LogHelper.add_log(f"squad {self.main_army.name} staging behind ramp barracks")
                behind_barracks_position = cy_towards(ramp_barracks.first.position, self.bot.main_base_ramp.top_center, -1)
                await self.main_army.move(Point2(behind_barracks_position), force_move=army_count < 5)
                return 0

        stay_in_base = self.bot.time < 300 and self.bot.units((UnitTypeId.SIEGETANK, UnitTypeId.SIEGETANKSIEGED)).amount == 0

        defense_squad_count = 0
        # assign squads to counter enemies that are alone or in small groups
        for distance, enemy_squad in enemy_squads:
            if distance > 625:
                break
            if BuildType.RUSH in self.intel.enemy_builds_detected and self.bot.units.exclude_type(UnitTypeId.SCV).amount < 10:
                # don't send out units if getting rushed and army is small
                break
            if not self.main_army.units.exists:
                break

            enemies = enemy_squad.units
            if stay_in_base:
                # until we get a tank, don't engage ground enemies outside the main until they reach the ramp
                main_base_height = self.bot.get_terrain_height(self.bot.start_location)
                enemies = enemies.filter(lambda e: e.is_flying or abs(self.bot.get_terrain_height(e) - main_base_height) < 1 and cy_distance_to_squared(e.position, self.bot.main_base_ramp.top_center) < 9)

                if not enemies.exists:
                    continue

            defense_squad = self.fill_counter_squad(enemies, f"defense{defense_squad_count}")
            if defense_squad is None:
                continue
            defense_squad_count += 1

            await defense_squad.move(enemies[0].position)
            LogHelper.add_log(f"defending against {enemy_squad} at {enemies[0].position} with {defense_squad}")

        return defense_squad_count

    def fill_counter_squad(self, enemies: Units, squad_name: str) -> FormationSquad | None:
        enemy_counts = UnitTypes.count_units_by_type(enemies)
        desired_counters = CounterUnits.get_counters(enemy_counts, use_raw_values=True)
        if not desired_counters:
            return None

        sorted_counters: List[Tuple[float, UnitTypeId]] = []
        for counter_type in desired_counters.keys():
            sorted_counters.append((desired_counters[counter_type], counter_type))
        # sort counters by (most_needed, smallest_supply)
        sorted_counters.sort(key=lambda c: (c[0], -1 * UnitTypes.get_supply_cost(c[1])), reverse=True)

        enemy_position = enemies[0].position
        counter_squad = FormationSquad(self.bot, self.enemy, self.map, name=squad_name)

        missing_supply = 0
        for desired_count, unit_type in sorted_counters:
            if desired_count <= 0:
                break
            while desired_count >= 0.4:
                available_units = self.main_army.units.of_type(unit_type).filter(lambda u: u.health_percentage > 0.4)
                if available_units:
                    self.transfer(self.closest_unit_to_unit(enemy_position, available_units), self.main_army, counter_squad)
                    desired_count -= 1
                else:
                    missing_supply += desired_count * UnitTypes.get_supply_cost(unit_type)
                    break

            # go back through the list and fill in any missing units with other desirable types
        for desired_count, unit_type in sorted_counters:
            if missing_supply <= 0:
                break
            if desired_count <= 0:
                break
            unit_supply = UnitTypes.get_supply_cost(unit_type)
            while missing_supply > 0:
                available_units = self.main_army.units.of_type(unit_type).filter(lambda u: u.health_percentage > 0.4)
                if available_units:
                    self.transfer(self.closest_unit_to_unit(enemy_position, available_units), self.main_army, counter_squad)
                    missing_supply -= unit_supply
                else:
                    break

        return counter_squad

    @timed_async
    async def counter_enemies_in_base(self) -> tuple[bool, Dict[int, FormationSquad]]:
        defend_with_main_army = False
        countered_enemies: Dict[int, FormationSquad] = {}
        # clear existing defense squads
        for squad in list(self.squads):
            if squad.name.startswith("defense"):
                self.transfer_all(squad, self.main_army)
                self.squads.remove(squad)

        defense_squad_count = 0

        stay_in_base = self.bot.time < 300 and self.bot.units((UnitTypeId.SIEGETANK, UnitTypeId.SIEGETANKSIEGED)).amount == 0
        if stay_in_base:
            # until we get a tank, don't engage ground enemies outside the main until they reach the ramp
            main_base_height = self.bot.get_terrain_height(self.bot.start_location)
            self.enemies_in_base = self.enemies_in_base.filter(lambda e: e.is_flying or abs(self.bot.get_terrain_height(e) - main_base_height) < 1 and cy_distance_to_squared(e.position, self.bot.main_base_ramp.top_center) < 9)

        # assign squads to counter enemies that are alone or in small groups
        for enemy in self.enemies_in_base:
            if BuildType.RUSH in self.intel.enemy_builds_detected and len(self.main_army.units) < 10:
                # don't send out units if getting rushed and army is small
                defend_with_main_army = True
                break
            elif defend_with_main_army:
                break

            if enemy.tag in countered_enemies:
                continue

            enemy_group = [e for e in self.enemies_in_base
                            if e.tag not in countered_enemies
                            and (enemy.tag == e.tag or self.distance(enemy, e) < 8)]
            nonthreats_excluded = [e for e in enemy_group if e.type_id not in UnitTypes.NON_THREATS]

            defense_squad = FormationSquad(self.bot, self.enemy, self.map, name=f"defense{defense_squad_count}")
            defense_squad_count += 1

            desired_counters = CounterUnits.get_counter_list(Units(enemy_group, self.bot))
            if not desired_counters:
                continue
            for unit_type in desired_counters:
                available_units = self.main_army.units.of_type(unit_type).filter(lambda u: u.health_percentage > 0.4)
                if available_units:
                    self.transfer(self.closest_unit_to_unit(enemy, available_units), self.main_army, defense_squad)
                else:
                    # a full composition was not assigned, disband the squad and defend with main army
                    self.transfer_all(defense_squad, self.main_army)
                    if len(nonthreats_excluded) > 0:
                        # respond to overlords but don't dedicate entire army
                        defend_with_main_army = True
                    break
            else:
                # a full composition was assigned
                for e in enemy_group:
                    countered_enemies[e.tag] = defense_squad
                await defense_squad.move(self.enemy.predicted_positions[enemy.tag])
                LogHelper.add_log(f"defending against {enemy_group} at {enemy.position} with {defense_squad}")
                break
        return defend_with_main_army, countered_enemies

    @timed_async
    async def manage_bunker(self, bunker: Bunker, enemies_in_base: Units, keep_occupied: bool = False):
        if not bunker.structure:
            self.empty_bunker(bunker)
            return

        if self.tactics.is_active(Tactic.PROXY_BARRACKS):
            self.empty_bunker(bunker)
            return
        for passenger in bunker.structure.passengers:
            if passenger.type_id == UnitTypeId.SCV:
                # SCV accidentally entered bunker, remove them
                self.empty_bunker(bunker)
                return

        is_currently_occupied = len(bunker.structure.passengers) > 0
        is_occupied_by_healthy_unit = any(u.health_percentage == 1.0 for u in bunker.units)
        buffer = 2 if is_currently_occupied else 1
        if self.bot.townhalls.filter(lambda th: th.is_ready and not th.is_flying).amount < 2:
            buffer += 3  # be more cautious with only one base
        visible_enemies = enemies_in_base.filter(lambda unit: unit.age == 0 and unit.type_id not in (UnitTypeId.ADEPTPHASESHIFT,))
        enemy_distance_to_bunker = float('inf')
        enemy_is_in_range = False
        enemy_is_almost_in_range = False

        if visible_enemies:
            closest_enemy = self.closest_unit_to_unit(bunker.structure, visible_enemies)
            enemy_distance_to_bunker = closest_enemy.distance_to_squared(bunker.structure)
            bunker_range = self.enemy.get_attack_range_with_buffer_squared(bunker.structure, closest_enemy, buffer)
            if enemy_distance_to_bunker < bunker_range + 4:
                enemy_is_almost_in_range = True
            if enemy_distance_to_bunker < bunker_range:
                enemy_is_in_range = True

        if not (keep_occupied or enemy_is_almost_in_range):
            # no enemies nearby but maybe was recently attacked
            do_empty = is_occupied_by_healthy_unit
            if not do_empty:
                last_attacked = self.last_damage_taken_time.get(bunker.structure.tag, 0)
                recently_attacked = self.bot.time - last_attacked < 60
                do_empty = not recently_attacked
            if do_empty:
                if is_currently_occupied:
                    self.empty_bunker(bunker)
                return

        # add units to bunker
        for unit in bunker.units:
            try:
                unit = UnitReferenceHelper.get_updated_unit(unit)
                # unit didn't enter bunker, maybe got stuck behind wall
                if unit.distance_to_squared(bunker.structure) <= 40:
                    unit.smart(bunker.structure)
                else:
                    micro = MicroFactory.get_unit_micro(unit)
                    await micro.move(unit, bunker.structure.position, force_move=True)
            except Exception:
                pass

        cargo_max = bunker.structure.cargo_max
        cargo_used = bunker.structure.cargo_used
        cargo_assigned = cargo_used + sum(u.cargo_size for u in bunker.units)

        cargo_remaining = cargo_max - cargo_assigned
        if cargo_assigned < cargo_max:
            for squad in self.squads:
                if squad == self.main_army or squad.name.startswith("defense"):
                    valid_units = squad.units.of_type({UnitTypeId.MARINE, UnitTypeId.MARAUDER, UnitTypeId.GHOST})
                    injured_units = cy_sorted_by_distance_to(valid_units.filter(lambda u: u.health_percentage < 1.0), bunker.structure.position)
                    healthy_units = cy_sorted_by_distance_to(valid_units.filter(lambda u: u.health_percentage == 1.0), bunker.structure.position)
                    # the desired behavior is to leave the bunker to engage the enemy and then kite back to the bunker
                    # the implementation is to only put units in the bunker if there are injured
                    # this function is only controlling whether units should enter the bunker or leave
                    # so while healthy units might retreat to the bunker, it should only accept them if the enemy is in range
                    if keep_occupied or enemy_is_almost_in_range:
                        # send injured to bunker if enemy is almost in range
                        for injured in injured_units:
                            if cargo_remaining <= 0:
                                return
                            cargo_remaining -= self.add_to_bunker(bunker, injured, visible_enemies)
                    if keep_occupied or enemy_is_in_range:
                        # send healthy if enemy is in range and there is remaining space
                        for healthy in healthy_units:
                            if cargo_remaining <= 0:
                                return
                            cargo_remaining -= self.add_to_bunker(bunker, healthy, visible_enemies)

    def add_to_bunker(self, bunker: Bunker, unit: Unit, enemies: Units) -> int:
        if unit.cargo_size == 0 or bunker.structure is None:
            return 0
        closest_enemy = self.closest_unit_to_unit(unit, enemies) if enemies else None
        if not (closest_enemy and self.position_is_between(closest_enemy.position, unit.position, bunker.structure.position)):
            self.transfer(unit, self.main_army, bunker)
            unit.smart(bunker.structure)
            LogHelper.add_log(f"adding unit {unit} to bunker {bunker.structure}")
            return unit.cargo_size
        return 0    

    def empty_bunker(self, bunker: Bunker, destination: Unit | None = None):
        for unit in bunker.units:
            self.squads_by_unit_tag[unit.tag] = self.main_army
        # self.bunker.transfer_all(self.main_army)
        bunker.empty(destination)

    @timed_async
    async def harass(self, enemies_in_base: Units):
        if BuildType.PROXY in self.intel.enemy_builds_detected and self.bot.enemy_units(UnitTypeId.REAPER) and self.bot.time < 300:
            # stop harass during proxy reaper rush
            self.transfer_all(self.reaper_harass, self.main_army)
        elif not self.reaper_harass.units:
            # transfer a reaper from main army to harass squad
            reapers = self.main_army.units(UnitTypeId.REAPER)
            if reapers:
                self.transfer(reapers[0], self.main_army, self.reaper_harass)

        if not self.anti_banshee_units:
            # keep stale units once we detect them so we don't lose the flag to not harass
            self.anti_banshee_units = self.bot.enemy_units((UnitTypeId.VIKINGFIGHTER, UnitTypeId.PHOENIX, UnitTypeId.MUTALISK))
        anti_air_in_base = enemies_in_base.filter(lambda u: UnitTypes.can_attack_air(u))
        if self.anti_banshee_units:
            if self.banshee_harass.units:
                LogHelper.add_log("moving banshee to main squad due to counter units")
                self.transfer_all(self.banshee_harass, self.main_army)
        elif len(enemies_in_base) >= 3 and anti_air_in_base.amount <= 2:
            # defend base instead of harassing, or too dangerous to harass
            LogHelper.add_log("moving banshee to main squad due to enemies in base")
            self.transfer_all(self.banshee_harass, self.main_army)
        elif self.banshee_harass.units.amount < 2 and (self.bot.enemy_race != Race.Terran or BuildType.RUSH in self.intel.enemy_builds_detected):
            # transfer a banshee from main army to harass squad
            banshees = self.main_army.units(UnitTypeId.BANSHEE)
            if banshees:
                LogHelper.add_log("moving banshee to harass squad")
                self.transfer(banshees[0], self.main_army, self.banshee_harass)

        await self.reaper_harass.harass(self.intel)
        await self.banshee_harass.harass(self.intel)
        await self.manage_medivac_drop()

    @timed_async
    async def manage_medivac_drop(self):
        """Create and manage a medivac drop harass squad when conditions are met."""
        enemy_threats = self.bot.enemy_units.exclude_type(UnitTypes.NON_THREATS)
        medivacs = self.main_army.units.of_type(UnitTypeId.MEDIVAC).filter(
            lambda m: not GeometryMixin.member_is_closer_than(m, enemy_threats, 15)
        )
        marines = self.main_army.units.of_type(UnitTypeId.MARINE).filter(
            lambda m: not GeometryMixin.member_is_closer_than(m, enemy_threats, 15)
        )
        # form from medivac and marines that aren't currently near a battle

        if self.medivac_drop is None:
            if self.bot.time < self.medivac_drop_last_disband + self.medivac_drop_disband_cooldown:
                return
            # Create new drop squad when we have enough medivacs and marines
            if medivacs.amount >= 3 and marines.amount >= 18:
                self.medivac_drop = MedivacDropSquad(self.bot, name="medivac drop", tactics=self.tactics)
                medivac_unit = medivacs.first
                # Transfer 1 medivac and 6 healthiest marines
                self.transfer(medivac_unit, self.main_army, self.medivac_drop)
                sorted_marines = sorted(marines, key=lambda m: (-m.health,
                                                                cy_distance_to_squared(m.position,
                                                                                    medivac_unit.position)))
                for marine in sorted_marines[:MedivacDropSquad.MARINES_PER_DROP]:
                    self.transfer(marine, self.main_army, self.medivac_drop)
                self.squads.append(self.medivac_drop)
                LogHelper.add_log("medivac drop squad created")
        elif self.medivac_drop.is_disbanding:
            if self.medivac_drop.units.amount == 0:
                self.medivac_drop_last_disband = self.bot.time
                self.medivac_drop = None
                return
            # Wait until units are loaded, then transfer back
            drop_medivac = self.medivac_drop.medivac_unit
            marines_aboard = drop_medivac and not self.medivac_drop.marines
            if marines_aboard and drop_medivac:
                self.transfer_all(self.medivac_drop, self.main_army)
                self.squads.remove(self.medivac_drop)
                self.medivac_drop_last_disband = self.bot.time
                self.medivac_drop = None
                LogHelper.add_log("medivac drop squad disbanded")
            else:
                await self.medivac_drop.harass(self.intel)
            return
        else:
            await self.medivac_drop.harass(self.intel)
            return

    @timed_async
    async def manage_special_squads(self):
        if self.tactics.is_active(Tactic.WORKER_RUSH_COUNTER_ATTACK):
            # don't distract from counterattack with special squads
            return
        for squad_type in HUNTING_SQUAD_TYPES.get(self.intel.enemy_race, []):
            if self.bot.time < squad_type.start_time:
                continue
            if squad_type.name not in self.hunter_squads:
                 cls = squad_type.squad_class
                 self.hunter_squads[squad_type.name] = cls(self.bot, self.tactics, squad_type.name, (255, 0, 255))
                 LogHelper.add_log(f"created hunting squad {self.hunter_squads[squad_type.name].name}")
                 self.squads.append(self.hunter_squads[squad_type.name])
            hunter_squad = self.hunter_squads[squad_type.name]

            if UnitTypeId.MEDIVAC in squad_type.target_types and UnitTypeId.BATTLECRUISER in self.intel.type_positions_seen:
                self.transfer_all(hunter_squad, self.main_army)
                continue

            units_to_transfer = []
            for unit_type, desired_count in squad_type.unit_composition.items():
                current_count = hunter_squad.units.of_type(unit_type).amount
                if current_count < desired_count:
                    available_units = self.main_army.units.of_type(unit_type)
                    for unit in available_units:
                        if current_count >= desired_count:
                            break
                        units_to_transfer.append(unit)
                        current_count += 1
                    else:
                        # don't partially form squads
                        units_to_transfer.clear()
                        break

            for unit in units_to_transfer:
                self.transfer(unit, self.main_army, hunter_squad)
            if hunter_squad.units:
                await hunter_squad.hunt(squad_type.target_types)

    @timed
    def get_offense_target_position(self) -> Point2:
        army_position = self.main_army.position
        target_position: Point2

        closest_structure = cy_closest_to(army_position, self.bot.enemy_structures) if self.bot.enemy_structures else None

        if closest_structure:
            target_position = closest_structure.position
        else:
            newest_enemy_base = self.intel.get_newest_enemy_base()
            if newest_enemy_base:
                target_position = newest_enemy_base
            else:
                target_position = self.bot.enemy_start_locations[0]
        return target_position

    @timed_async
    async def move_army_to_staging_location(self):
        newest_enemy_base = self.intel.get_newest_enemy_base()
        # generally a retreat due to being outnumbered
        enemy_position = newest_enemy_base if newest_enemy_base else self.bot.enemy_start_locations[0]
        bunker_staging_location: Point2 | None = None
        if self.tactics.is_active(Tactic.PROXY_BARRACKS):
            self.intel.main_army_staging_location = self.map.enemy_expansion_orders[ExpansionSelection.CLOSEST][2].expansion_position
            LogHelper.add_log(f"squad {self.main_army} staging near proxy barracks")
        elif BuildType.RUSH in self.intel.enemy_builds_detected and len(self.bot.townhalls) < 3 and len(self.main_army.units) < 16:
            ramp_depots = self.bot.structures(UnitTypeId.SUPPLYDEPOT).filter(lambda depot: depot.position.manhattan_distance(self.bot.main_base_ramp.top_center) < 5)
            if len(ramp_depots) >= 2:
                # depots are raised, crowd around ramp to defend
                self.intel.main_army_staging_location = self.bot.main_base_ramp.top_center
                LogHelper.add_log(f"squad {self.main_army} staging at main base ramp due to raised depots")
            else:
                self.intel.main_army_staging_location = Point2(cy_towards(self.bot.main_base_ramp.top_center, self.bot.start_location, 5))
                LogHelper.add_log(f"squad {self.main_army} staging near main base ramp with small army")
        elif BuildType.RUSH in self.intel.enemy_builds_detected and len(self.bot.townhalls) <= 3 and self.intel.army_ratio < 1.0:
            self.intel.main_army_staging_location = Point2(cy_towards(self.map.natural_position, self.bot.main_base_ramp.bottom_center, 5))
            LogHelper.add_log(f"squad {self.main_army} staging near natural with smaller army ratio")
        elif len(self.bot.townhalls) > 1:
            sorted_bases = self.map.sort_units_by_path_distance(enemy_position, self.bot.townhalls)
            closest_base = sorted_bases[0]
            second_closest_base = sorted_bases[1]
            path = self.map.get_path_points(second_closest_base.position, closest_base.position)
            backtrack_distance = 7
            i = 0
            while backtrack_distance > 0 and i + 1 < len(path):
                next_node_distance = cy_distance_to(path[i], path[i + 1])
                if backtrack_distance <= next_node_distance:
                    self.intel.main_army_staging_location = Point2(cy_towards(path[i], path[i + 1], backtrack_distance))
                    LogHelper.add_log(f"squad {self.main_army} staging between closest bases to enemy")
                    break
                backtrack_distance -= next_node_distance
                i += 1

            bunkers = self.bot.structures(UnitTypeId.BUNKER)
            if bunkers and self.intel.army_ratio < 0.8:
                closest_bunker = cy_closest_to(self.intel.main_army_staging_location, bunkers)
                bunker_staging_location = closest_bunker.position
                LogHelper.add_log(f"squad {self.main_army} staging near bunker")
        else:
            self.intel.main_army_staging_location = Point2(cy_towards(self.bot.start_location, enemy_position, 5))
            LogHelper.add_log(f"squad {self.main_army} staging near only base")
        # force move is used for retreating. don't use if already near staging location
        staging_location = bunker_staging_location if bunker_staging_location else self.intel.main_army_staging_location
        force_move = self.main_army.position._distance_squared(staging_location) >= 225
        # check if enemies are along path to staging location, if so don't force move
        if force_move and self.bot.enemy_units:
            path = self.map.get_path_points(self.main_army.position, staging_location)
            enemies_to_avoid = self.bot.enemy_units.filter(lambda unit: unit.type_id not in UnitTypes.NON_THREATS)
            for point in path[1:5]:
                close_enemies = cy_closer_than(enemies_to_avoid, 8, point)
                if close_enemies:
                    force_move = False
                    break
        await self.main_army.move(staging_location, self.bot.game_info.map_center, force_move=force_move)

    @timed_async
    async def regroup(self, target_position: Point2):
        LogHelper.add_log(f"main_army regrouping")
        sieged_tanks = self.bot.units.of_type(UnitTypeId.SIEGETANKSIEGED).filter(lambda u: u.distance_to_squared(self.main_army.position) < 225)
        army_center: Point2
        if sieged_tanks:
            # regroup on sieged tanks so as not to abandon them
            army_center = cy_closest_to(target_position, sieged_tanks).position
        else:
            army_center = cy_closest_to(target_position, self.main_army.units).position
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
        await self.main_army.move(army_center, target_position)

    passenger_stand_ins: Dict[UnitTypeId, Unit] = {}
    damage_by_type_cache_friendly: Dict[UnitTypeId, Dict[UnitTypeId, float]] = {}
    damage_by_type_cache_enemy: Dict[UnitTypeId, Dict[UnitTypeId, float]] = {}
    damage_by_type_cache_timestamp: float = 0.0
    # XXX why does this fluctuate
    @timed
    def calculate_army_ratio(self, friendlies: Units, enemies_in_base: Units | None = None) -> float:
        # create copy so we can add passengers to list without breaking things
        friendlies = friendlies.copy()
        # update in case new upgrades have finished
        if self.bot.time - self.damage_by_type_cache_timestamp > 20:
            self.damage_by_type_cache_friendly.clear()
            self.damage_by_type_cache_enemy.clear()
            self.damage_by_type_cache_timestamp = self.bot.time

        # account for rebuilt units earlier in game when they make up a bigger portion
        enemies = enemies_in_base
        if enemies is None:
            # seconds_since_killed = min(60, 60 - (self.bot.time - 270) // 2)
            last_enemy_killed_time = self.enemy.last_enemy_killed_time(military_only=True)
            max_seconds_since_killed = self.bot.time - last_enemy_killed_time + 60
            enemies = self.enemy.get_army(max_seconds_since_killed=max_seconds_since_killed).filter(lambda unit: not unit.is_structure)
        # friendlies = self.main_army.units.copy()
        for friendly in friendlies + self.top_ramp_bunker.units + self.natural_bunker.units:
            if hasattr(friendly, "build_progress"):
                self.passenger_stand_ins[friendly.type_id] = friendly
        medivacs = friendlies.of_type(UnitTypeId.MEDIVAC)
        for medivac in medivacs:
            if medivac.passengers:
                for passenger in medivac.passengers:
                    friendlies.append(passenger)
        for bunker in self.bunkers:
            if bunker.structure and bunker.structure.passengers:
                for passenger in bunker.structure.passengers:
                    friendlies.append(passenger)

        if not enemies:
            return 10.0
        if not friendlies:
            return 0.1

        friendly_damage: float = self.calculate_total_damage(friendlies, enemies, self.damage_by_type_cache_friendly)
        enemy_damage: float = self.calculate_total_damage(enemies, friendlies, self.damage_by_type_cache_enemy)

        friendly_health: float = sum([unit.health for unit in friendlies])
        medivac_energy = sum([unit.energy for unit in medivacs if unit.energy > 15])
        friendly_health += medivac_energy * 4
        enemy_health: float = sum([unit.health + unit.shield * 0.95 for unit in enemies])

        enemy_strength: float = enemy_damage / max(friendly_health, 1)
        friendly_strength: float = friendly_damage / max(enemy_health, 1)

        return friendly_strength / max(enemy_strength, 0.0001)

    @timed
    def calculate_total_damage(self, attackers: Units, targets: Units, damage_by_type_cache: Dict[UnitTypeId, Dict[UnitTypeId, float]]) -> float:
        attackers_by_type = UnitTypes.group_units_by_type(attackers, use_common_type=False)
        targets_by_type = UnitTypes.group_units_by_type(targets, use_common_type=False)
        self.calculate_damage_by_type(attackers_by_type, targets_by_type, damage_by_type_cache)

        total_damage: float = 0.0

        # calculate average damage vs all target types
        for attacker_type, attacker_list in attackers_by_type.items():
            total_damage_for_type = 0.0
            total_count = 0
            for target_type, target_list in targets_by_type.items():
                if target_type not in damage_by_type_cache[attacker_type]:
                    logger.warning(f"missing dps for {attacker_type} vs {target_type}")
                    logger.warning(f"damage_by_type_cache: {damage_by_type_cache}")
                dps = damage_by_type_cache[attacker_type][target_type]
                total_damage_for_type += dps * len(target_list)
                total_count += len(target_list) 
                if attacker_type in (UnitTypeId.SIEGETANK, UnitTypeId.SIEGETANKSIEGED):
                    total_damage_for_type += dps * len(target_list) # approximate splash damage
            average_damage = total_damage_for_type / total_count if total_count > 0 else 0.0
            # add total average damage for all attackers of this type
            total_damage += average_damage * len(attacker_list)
        return total_damage

    @timed
    def calculate_damage_by_type(self, attackers: Dict[UnitTypeId, List[Unit]], targets: Dict[UnitTypeId, List[Unit]], damage_by_type_cache: Dict[UnitTypeId, Dict[UnitTypeId, float]]):
        # calculate dps vs each target type if not already cached
        for attacker_type, attacker_list in attackers.items():
            if attacker_type not in damage_by_type_cache:
                damage_by_type_cache[attacker_type] = {}
            for target_type, target_list in targets.items():
                if target_type not in damage_by_type_cache[attacker_type]:
                    attacker = next((attacker for attacker in attacker_list if hasattr(attacker, 'build_progress')), attacker_list[0])
                    target = next((target for target in target_list if hasattr(target, 'build_progress')), target_list[0])
                    # passengers always have base_build -1, use stand-in unit for calculations
                    if not hasattr(attacker, 'build_progress'):
                        try:
                            attacker = self.passenger_stand_ins[attacker_type]
                        except KeyError:
                            logger.warning(f"missing stand-in for passenger attacker type {attacker_type}")
                            logger.warning(f" stand-ins {self.passenger_stand_ins}")
                            damage_by_type_cache[attacker_type][target_type] = 5.0
                            continue
                    if not hasattr(target, 'build_progress'):
                        try:
                            target = self.passenger_stand_ins[target_type]
                        except KeyError:
                            logger.warning(f"missing stand-in for passenger target type {target_type}")
                            damage_by_type_cache[attacker_type][target_type] = 5.0
                            continue
                    dps = UnitTypes.dps(attacker, target)
                    if attacker.movement_speed > target.movement_speed:
                        dps *= 1.1  # bonus for faster units
                    if UnitTypes.range_vs_target(attacker, target) > UnitTypes.range_vs_target(target, attacker):
                        dps *= 1.1  # bonus for more range
                    damage_by_type_cache[attacker_type][target_type] = dps

    def get_non_passenger_from_list(self, unit_list: List[Unit]) -> Unit | None:
        for unit in unit_list:
            if hasattr(unit, "build_progress"):
                return unit
        return None

    @timed
    def simulate_battle(self):
        remaining_dps: Dict[int, float] = {}
        remaining_health: Dict[int, float] = {}

        unmatched_enemies: Units = self.enemy.get_recent_enemies().filter(lambda unit: not unit.is_structure)
        unmatched_friendlies: Units = self.bot.units.copy()
        unattackable_enemies: Units = Units([], bot_object=self.bot).filter(lambda unit: not unit.armor < 10)
        unattackable_friendly_tags = unmatched_friendlies.tags

        # simulate all units attacking each other
        # do multiple passes until one side has no units left
        while unmatched_enemies and unmatched_friendlies:
            logger.debug(f"enemies: {unmatched_enemies}")
            logger.debug(f"friendlies: {unmatched_friendlies}")
            remaining_enemies: Units = unmatched_enemies.copy()
            remaining_friendlies: Units = unmatched_friendlies.copy()
            unmatched_enemies.clear()
            unmatched_friendlies.clear()
            remaining_dps.clear()
            enemy_unit: Unit
            for enemy_unit in remaining_enemies:
                if enemy_unit.is_hallucination:
                    continue
                # init enemy health
                if enemy_unit.tag not in remaining_health:
                    logger.debug(f"adding enemy with health {enemy_unit} - {enemy_unit.health}")
                    remaining_health[enemy_unit.tag] = enemy_unit.health
                elif remaining_health[enemy_unit.tag] <= 0:
                    # will be useful when doing multiple passes
                    continue
                enemy_can_be_attacked = False

                # match to friendlies that can attack them
                for friendly_unit in remaining_friendlies:
                    # init friendly health
                    if friendly_unit.tag not in remaining_health:
                        logger.debug(f"adding friendly with health {friendly_unit} - {friendly_unit.health}")
                        remaining_health[friendly_unit.tag] = friendly_unit.health
                    elif remaining_health[friendly_unit.tag] <= 0:
                        continue

                    if UnitTypes.can_attack_target(friendly_unit, enemy_unit):
                        enemy_can_be_attacked = True
                        # init friendly dps
                        if friendly_unit.tag not in remaining_dps:
                            # approximation since dps will differ by target
                            remaining_dps[friendly_unit.tag] = friendly_unit.calculate_dps_vs_target(enemy_unit)
                        if remaining_dps[friendly_unit.tag] > 0:
                            smaller_amount = min(remaining_health[enemy_unit.tag], remaining_dps[friendly_unit.tag])
                            remaining_health[enemy_unit.tag] -= smaller_amount
                            remaining_dps[friendly_unit.tag] -= smaller_amount
                            logger.debug(f"subtracting {smaller_amount} from enemy health {enemy_unit}:{remaining_health[enemy_unit.tag]} and friendly dps  - {friendly_unit}{remaining_dps[friendly_unit.tag]}")

                    if UnitTypes.can_attack_target(enemy_unit, friendly_unit):
                        if friendly_unit.tag in unattackable_friendly_tags:
                            unattackable_friendly_tags.remove(friendly_unit.tag)
                        # init enemy dps
                        if enemy_unit.tag not in remaining_dps:
                            remaining_dps[enemy_unit.tag] = enemy_unit.calculate_dps_vs_target(friendly_unit)
                        if remaining_dps[enemy_unit.tag] > 0:
                            smaller_amount = min(remaining_health[friendly_unit.tag], remaining_dps[enemy_unit.tag])
                            remaining_health[friendly_unit.tag] -= smaller_amount
                            remaining_dps[enemy_unit.tag] -= smaller_amount
                            logger.debug(f"subtracting {smaller_amount} from friendly health {friendly_unit}:{remaining_health[friendly_unit.tag]} and enemy dps  - {enemy_unit}{remaining_dps[enemy_unit.tag]}")

                    if remaining_health[enemy_unit.tag] == 0:
                        break
                else:
                    logger.debug(f"no matching friendlies for {enemy_unit}")
                    unmatched_enemies.append(enemy_unit)
                if not enemy_can_be_attacked:
                    logger.debug(f"unattackable enemy {enemy_unit}")
                    unattackable_enemies.append(enemy_unit)

            for friendly_unit in remaining_friendlies:
                if friendly_unit.tag not in remaining_health or remaining_health[friendly_unit.tag] > 0:
                    logger.debug(f"no matching enemies for {friendly_unit}")
                    unmatched_friendlies.append(friendly_unit)
            if unattackable_enemies or unattackable_friendly_tags:
                logger.debug(f"unattackables: {unattackable_enemies} {unattackable_friendly_tags}")
                # stalemate of stuff that can't attack (not considering abilities)
                break
        return (unmatched_friendlies, unmatched_enemies)

    @timed
    def update_references(self):
        self.squads_by_unit_tag.clear()
        for squad in self.squads:
            squad.update_references()
            for unit in squad.units:
                self.squads_by_unit_tag[unit.tag] = squad
        for unit in self.bot.units:
            if unit.tag not in self.squads_by_unit_tag and unit.type_id not in (UnitTypeId.SCV, UnitTypeId.MULE):
                self.add_to_main(unit)

    def log_damage(self, unit: Unit):
        self.last_damage_taken_time[unit.tag] = self.bot.time

    def record_death(self, unit_tag):
        if unit_tag in self.squads_by_unit_tag:
            squad = self.squads_by_unit_tag[unit_tag]
            if squad:
                squad.remove_by_tag(unit_tag)
            del self.squads_by_unit_tag[unit_tag]
        for bunker in self.bunkers:
            if bunker.structure and bunker.structure.tag == unit_tag:
                bunker.empty()
                bunker.structure = None
