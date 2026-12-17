import math
import random
from typing import Dict, List, Set, Tuple

from cython_extensions.geometry import (
    cy_distance_to,
    cy_distance_to_squared,
    cy_towards,
)
from cython_extensions.units_utils import cy_closer_than, cy_closest_to
from sc2.bot_ai import BotAI
from sc2.data import Race
from sc2.game_data import Cost
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.position import Point2
from sc2.unit import Unit

from bottato.building.build_starts import BuildStarts
from bottato.building.build_step import BuildStep
from bottato.building.scv_build_step import SCVBuildStep
from bottato.building.special_locations import SpecialLocation, SpecialLocations
from bottato.building.structure_build_step import StructureBuildStep
from bottato.building.upgrade_build_step import UpgradeBuildStep
from bottato.counter_units import CounterUnits
from bottato.economy.production import Production
from bottato.economy.workers import Workers
from bottato.enemy import Enemy
from bottato.enums import (
    BuildOrderChange,
    BuildResponseCode,
    BuildType,
    Tactic,
    WorkerJobType,
)
from bottato.log_helper import LogHelper
from bottato.magic_numbers import MagicNumbers as MN
from bottato.mixins import GeometryMixin, timed, timed_async
from bottato.squad.enemy_intel import EnemyIntel
from bottato.tactics import Tactics
from bottato.unit_reference_helper import UnitReferenceHelper
from bottato.unit_types import UnitTypes
from bottato.upgrades import Upgrades


class BuildOrder():
    # gets processed first, for supply depots and workers
    interrupted_queue: List[BuildStep] = []
    priority_queue: List[BuildStep] = []
    # initial build order and interrupted builds
    static_queue: List[BuildStep] = []
    # dynamic queue for army units and production
    build_queue: List[BuildStep] = []
    started: List[BuildStep] = []
    complete: List[BuildStep] = []
    # next_unfinished_step_index: int
    tech_tree: Dict[UnitTypeId, List[UnitTypeId]] = {}
    rush_defense_enacted: bool = False
    time_to_deviate_from_build_order = 40

    def __init__(self, build_name: str, bot: BotAI, tactics: Tactics, workers: Workers) -> None:
        self.bot = bot
        self.workers = workers
        self.tactics = tactics
        self.production: Production = Production(bot, self.tactics)
        self.map = tactics.map
        self.intel = tactics.intel
        self.enemy = tactics.enemy

        self.upgrades = Upgrades(bot)
        self.special_locations = SpecialLocations(ramp=self.bot.main_base_ramp)
        self.changes_enacted: Set[BuildOrderChange] = set()
        self.only_build_units: bool = False
        self.floating_building_destinations: Dict[int, Point2] = {}
        self.previous_build_queue_positions: Dict[UnitTypeId, Point2] = {}

        if not hasattr(self.bot, "_replay_time_offset") or self.bot._replay_time_offset == 0: # type: ignore
            # skip loading static ord if resuming from a replay
            if self.bot.enemy_race == Race.Protoss:
                build_name += " protoss"
            elif self.bot.enemy_race == Race.Zerg:
                build_name += " zerg"
            for unit_type in BuildStarts.get_build_start(build_name):
                step = self.create_build_step(unit_type, None)
                self.static_queue.append(step)

    @timed_async
    async def update_references(self) -> None:
        await self.production.update_references()
        for build_step in self.all_steps:
            build_step.update_references()
            build_step.draw_debug_box()
        await self.move_interupted_to_pending()

    @property
    def all_steps(self) -> List[BuildStep]:
        return self.started + self.interrupted_queue + self.priority_queue + self.static_queue + self.build_queue

    @timed_async
    async def execute(self, floating_building_destinations: Dict[int, Point2]) -> Cost:
        self.floating_building_destinations = floating_building_destinations
        detected_enemy_builds = self.intel.enemy_builds_detected
        # if self.enemy.get_army().amount >= 5:
        #     # switch to dynamic build order once we see the initial enemy army composition
        #     self.static_queue.clear()
        self.enact_build_changes(detected_enemy_builds)
        if self.bot.time < 360 and (self.bot.enemy_units.filter(lambda u: u.type_id in (
                UnitTypeId.TEMPEST, UnitTypeId.BATTLECRUISER, UnitTypeId.CARRIER,
                UnitTypeId.WIDOWMINE, UnitTypeId.SWARMHOSTMP)) \
                    or self.map.natural_position and len(cy_closer_than(self.bot.enemy_units, 25, self.map.natural_position)) >= 10):
            # trim static build order if we need a specialized response
            self.static_queue = self.static_queue[:10]

        self.only_build_units = False

        self.queue_townhall_work(detected_enemy_builds)
        self.queue_supply()

        self.queue_command_center(self.intel, detected_enemy_builds)
        self.queue_upgrade()
        self.only_build_units = self.bot.supply_left > 6 and 0.0 < self.intel.army_ratio < 0.6
        do_early_third_response = BuildType.EARLY_THIRD_BASE in detected_enemy_builds and self.bot.time < 300
        if do_early_third_response:
            self.only_build_units = True
        self.queue_marines(detected_enemy_builds, self.intel.army_ratio, self.only_build_units)
        if len(self.static_queue) < 10 or self.bot.time > 240:
            self.queue_turret(self.intel)
            await self.queue_bunker(self.intel.main_army_staging_location)

            military_queue, priority_military_queue = self.get_military_queue(self.enemy, self.intel)
            # randomize unit queue so it doesn't get stuck on one unit type
            military_queue.sort(key=lambda step: random.randint(0,255))
            # prioritize building at least one of each requested unit type
            military_queue.sort(key=lambda step: isinstance(step, UnitTypeId) and self.bot.units(step).amount > 0)
            self.queue_prereqs(military_queue)
            self.clear_build_queue()
            self.add_to_build_queue(priority_military_queue, queue=self.build_queue)
            self.add_to_build_queue(military_queue, queue=self.build_queue)
            self.queue_to_spend_bank_on_idle_production(self.only_build_units)

            if self.only_build_units:
                capacity_available: bool = self.production.can_build_any(military_queue)
                if not capacity_available:
                    self.queue_production(only_build_units = True)
            else:
                self.queue_production(only_build_units = False)
            self.queue_medivacs()

            self.queue_refinery()

        if self.tactics.is_active(Tactic.ABORT_ALL_BUILDS):
            LogHelper.add_log("Aborting all builds")
            return Cost(0, 0)

        remaining_resources: Cost = await self.execute_pending_builds(self.only_build_units, detected_enemy_builds)
        if remaining_resources.minerals > 100 and self.only_build_units and not do_early_third_response:
            remaining_resources: Cost = await self.execute_pending_builds(False, detected_enemy_builds, remaining_resources=remaining_resources)

        self.bot.client.debug_text_screen(self.get_build_queue_string(), (0.01, 0.1))
        return remaining_resources
    
    def get_build_queue_string(self):
        build_order_message = f"only_build_units={self.only_build_units}"
        build_order_message += f"\nstarted={'\n'.join([step.friendly_name for step in self.started])}"
        build_order_message += f"\ninterrupted={'\n'.join([step.friendly_name for step in self.interrupted_queue])}"
        build_order_message += f"\npriority={'\n'.join([step.friendly_name for step in self.priority_queue])}"
        build_order_message += f"\nstatic={'\n'.join([step.friendly_name for step in self.static_queue])}"
        build_order_message += f"\nbuild_queue={'\n'.join([step.friendly_name for step in self.build_queue])}"
        return build_order_message

    def clear_build_queue(self):
        for step in self.build_queue:
            if isinstance(step, SCVBuildStep) and step.position is not None:
                self.previous_build_queue_positions[step.unit_type_id] = step.position
        self.build_queue.clear()

    @timed_async
    async def move_interupted_to_pending(self) -> None:
        to_promote: List[int] = []
        for idx, build_step in enumerate(self.started):
            if await build_step.is_interrupted():
                # move back to pending (demote)
                to_promote.append(idx)
        for idx in reversed(to_promote):
            step: BuildStep = self.started.pop(idx)
            step.interrupted_count += 1
            LogHelper.add_log(f"{step} interrupted")
            if isinstance(step, UpgradeBuildStep) and self.bot.already_pending_upgrade(step.upgrade_id) > 0:
                # actually finished
                continue
            if isinstance(step, SCVBuildStep) and step.is_unit_type(UnitTypeId.BUNKER) and (step.no_position_count > 10 or step.cancel_count > 1):
                # give up on blocked bunker
                LogHelper.add_log(f"abandoning bunker build step due to blocked placement")                
                continue
            if step.is_unit() and self.get_queued_count(step.get_unit_type_id()) > 0:
                # discard interrupted units, they will be requested again if needed
                continue
            elif isinstance(step, SCVBuildStep) and step.unit_being_built:
                # put buildings that are already started at the front of the queue since they're already paid for
                self.interrupted_queue.insert(0, step)
            else:
                self.priority_queue.append(step)
        for structure in self.bot.structures_without_construction_SCVs:
            if structure.health_percentage > 0.05:
                first_blank_match: BuildStep | None = None
                for step in self.all_steps:
                    if not isinstance(step, SCVBuildStep):
                        continue
                    if step.is_same_structure(structure):
                        break
                    if step.unit_type_id == structure.type_id and step.position is None:
                        first_blank_match = step
                else:
                    if first_blank_match:
                        first_blank_match.set_position(structure.position)
                        first_blank_match.unit_being_built = structure
                    else:
                        # the build step got lost, re-add it
                        build_step = self.create_build_step(structure.type_id, structure)
                        self.interrupted_queue.insert(0, build_step)

    def enact_build_changes(self, detected_enemy_builds: Dict[BuildType, float]) -> None:
        if BuildType.WORKER_RUSH in detected_enemy_builds:
            self.time_to_deviate_from_build_order = 35
        if self.bot.time < self.time_to_deviate_from_build_order:
            # wait so the very initial build order is not disrupted
            return

        self.make_one_time_build_change(BuildType.WORKER_RUSH, BuildOrderChange.WORKER_RUSH, detected_enemy_builds)
        self.make_one_time_build_change(self.tactics.is_active(Tactic.ABORT_ALL_BUILDS), BuildOrderChange.ABORT_ALL_BUILDS, detected_enemy_builds)
        self.make_one_time_build_change(BuildType.CANNON_RUSH, BuildOrderChange.CANNON_RUSH, detected_enemy_builds)
        self.make_one_time_build_change(BuildType.MULTIPLE_REAPER, BuildOrderChange.REAPER, detected_enemy_builds)
        self.make_one_time_build_change(BuildType.ZERGLING_RUSH, BuildOrderChange.ZERGLING_RUSH, detected_enemy_builds)
        self.make_one_time_build_change(BuildType.ROACH_RUSH, BuildOrderChange.ROACH_RUSH, detected_enemy_builds)
        specific_rush_types = {BuildType.WORKER_RUSH, BuildType.BATTLECRUISER_RUSH, BuildType.CANNON_RUSH,
                               BuildType.MULTIPLE_REAPER, BuildType.ZERGLING_RUSH, BuildType.ROACH_RUSH}
        if specific_rush_types.isdisjoint(detected_enemy_builds.keys()):
            self.make_one_time_build_change(BuildType.RUSH, BuildOrderChange.RUSH, detected_enemy_builds)
        self.make_one_time_build_change(self.bot.enemy_race == Race.Terran, BuildOrderChange.BANSHEE_HARASS, detected_enemy_builds)
        self.make_one_time_build_change(self.tactics.is_active(Tactic.ANTI_AIR), BuildOrderChange.ANTI_AIR, detected_enemy_builds)
        if self.tactics.is_active(Tactic.PROXY_BARRACKS):
            self.make_one_time_build_change(BuildType.EARLY_EXPANSION, BuildOrderChange.PROXY_BARRACKS, detected_enemy_builds)
        no_rush_vs_zerg = (
            self.bot.enemy_race == Race.Zerg
            and self.intel.initial_scout_completed
            and ({BuildType.ZERGLING_RUSH, BuildType.WORKER_RUSH}.isdisjoint(detected_enemy_builds)
            or BuildType.EARLY_EXPANSION in detected_enemy_builds)
        )
        self.make_one_time_build_change(no_rush_vs_zerg, BuildOrderChange.ZERG_NO_RUSH, detected_enemy_builds)

        # make persistent changes to build order
        if BuildOrderChange.ANTI_AIR in self.changes_enacted:
            min_vikings = 3
            if BuildType.FLEET_BEACON in detected_enemy_builds or BuildType.BATTLECRUISER_RUSH in detected_enemy_builds:
                min_vikings = 8
            viking_count = self.bot.units.of_type({UnitTypeId.VIKINGFIGHTER, UnitTypeId.VIKINGASSAULT}).amount + self.get_queued_count(UnitTypeId.VIKINGFIGHTER)
            viking_deficit = min_vikings - viking_count
            if viking_deficit > 0:
                priority_queued_count = self.get_queued_count(UnitTypeId.VIKINGFIGHTER, queue=self.priority_queue)
                if priority_queued_count == 0:
                    self.add_to_build_queue([UnitTypeId.VIKINGFIGHTER], position=0, queue=self.priority_queue)
                    viking_deficit -= 1
                self.add_to_build_queue([UnitTypeId.VIKINGFIGHTER] * viking_deficit, queue=self.static_queue)

    def make_one_time_build_change(self, enemy_build_type: BuildType | bool, change: BuildOrderChange,
                                detected_enemy_builds: Dict[BuildType, float]) -> None:
        # make one-time changes to build order
        if enemy_build_type != True and enemy_build_type not in detected_enemy_builds:
            return
        if change in self.changes_enacted:
            return
        self.changes_enacted.add(change)
        LogHelper.add_log(f"Enacting build order change: {change.name}")
        
        if change == BuildOrderChange.WORKER_RUSH:
            self.tactics.set_active(Tactic.WORKER_RUSH_DEFENCE, True)
            self.remove_step_from_queue(UnitTypeId.COMMANDCENTER, self.static_queue)
            # self.remove_step_from_queue(UnitTypeId.REFINERY, self.static_queue, remove_all=True)
            self.remove_step_from_queue(UnitTypeId.REAPER, self.static_queue)
            self.move_between_queues(UnitTypeId.SUPPLYDEPOT, self.static_queue, self.priority_queue, position=0)
            if self.get_in_progress_count(UnitTypeId.BARRACKS) + self.bot.structures(UnitTypeId.BARRACKS).amount < 2:
                self.move_between_queues(UnitTypeId.BARRACKS, self.static_queue, self.priority_queue, position=0)
            wall_is_built = self.tactics.is_active(Tactic.WALL_IS_BUILT)
            for step in self.started:
                if isinstance(step, SCVBuildStep):
                    if step.is_unit_type(UnitTypeId.REFINERY):
                        step.cancel_construction()
                    elif not wall_is_built and step.is_unit_type(UnitTypeId.BARRACKS):
                        step.set_interrupted()
        elif change == BuildOrderChange.ABORT_ALL_BUILDS:
            for step in self.started + self.interrupted_queue:
                if isinstance(step, SCVBuildStep):
                    step.cancel_construction()
        elif change == BuildOrderChange.CANNON_RUSH:
            # continue with reaper to do counter-damage
            self.move_between_queues(UnitTypeId.REAPER, self.static_queue, self.priority_queue)
            # need a tank to destroy cannon rush
            if self.bot.structures(UnitTypeId.FACTORY).amount == 0 and self.get_in_progress_count(UnitTypeId.FACTORY) == 0:
                self.move_between_queues(UnitTypeId.FACTORY, self.static_queue, self.priority_queue)
            if not self.move_between_queues(UnitTypeId.FACTORYTECHLAB, self.static_queue, self.priority_queue):
                self.add_to_build_queue([UnitTypeId.FACTORYTECHLAB], queue=self.priority_queue)
            if not self.move_between_queues(UnitTypeId.SIEGETANK, self.static_queue, self.priority_queue):
                self.add_to_build_queue([UnitTypeId.SIEGETANK], queue=self.priority_queue)
        elif change == BuildOrderChange.REAPER:
            # queue one hellion in case of reaper rush
            self.add_to_build_queue([UnitTypeId.HELLION] * 2, position=0, queue=self.priority_queue)
            # swap reactor for techlab (faster, allows marauder)
            for step in self.static_queue:
                if step.is_unit_type(UnitTypeId.BARRACKSREACTOR):
                    self.static_queue.remove(step)
                    self.add_to_build_queue([UnitTypeId.BARRACKSTECHLAB, UnitTypeId.MARAUDER], position=0, queue=self.priority_queue)
                    break
        elif change == BuildOrderChange.RUSH and BuildOrderChange.ANTI_AIR not in self.changes_enacted:
            # prioritize bunker and first tank
            self.move_between_queues(UnitTypeId.REAPER, self.static_queue, self.priority_queue)
            # move CC after factory
            if self.remove_step_from_queue(UnitTypeId.COMMANDCENTER, self.static_queue):
                self.substitute_steps_in_queue(UnitTypeId.FACTORY, [UnitTypeId.FACTORY, UnitTypeId.COMMANDCENTER], self.static_queue)
            else:
                # cancel CC if already started
                for step in self.started:
                    if isinstance(step, SCVBuildStep) and step.is_unit_type(UnitTypeId.COMMANDCENTER):
                        step.cancel_construction()
                        self.remove_step_from_queue(UnitTypeId.COMMANDCENTER, self.started)
                        break
            in_progress_depots = self.get_in_progress_count(UnitTypeId.SUPPLYDEPOT)
            if BuildType.PROXY in detected_enemy_builds:
                if self.bot.structures([UnitTypeId.SUPPLYDEPOT, UnitTypeId.SUPPLYDEPOTLOWERED]).amount + in_progress_depots< 2:
                    # make sure to build second depot before bunker
                    self.move_between_queues(UnitTypeId.SUPPLYDEPOT, self.static_queue, self.priority_queue)
                # proxy will hit earlier, really need bunker
                if self.move_between_queues(UnitTypeId.BUNKER, self.static_queue, self.priority_queue):
                    # add a second bunker for low ground
                    self.add_to_build_queue([UnitTypeId.BUNKER], queue=self.static_queue, position=10)
            self.move_between_queues(UnitTypeId.MARINE, self.static_queue, self.priority_queue)
            self.move_between_queues(UnitTypeId.BARRACKSREACTOR, self.static_queue, self.priority_queue)
            self.move_between_queues(UnitTypeId.SUPPLYDEPOT, self.static_queue, self.priority_queue)
            if self.bot.structures(UnitTypeId.FACTORY).amount == 0 and self.get_in_progress_count(UnitTypeId.FACTORY) == 0:
                self.move_between_queues(UnitTypeId.FACTORY, self.static_queue, self.priority_queue)
            self.move_between_queues(UnitTypeId.REFINERY, self.static_queue, self.priority_queue)
            if not self.move_between_queues(UnitTypeId.FACTORYTECHLAB, self.static_queue, self.priority_queue):
                self.add_to_build_queue([UnitTypeId.FACTORYTECHLAB], queue=self.priority_queue)
            if not self.move_between_queues(UnitTypeId.SIEGETANK, self.static_queue, self.priority_queue):
                self.add_to_build_queue([UnitTypeId.SIEGETANK], queue=self.priority_queue)
            # undo banshee harass if enemy rush detected. might still be good vs zerg
            if self.enemy.enemy_race != Race.Zerg:
                self.move_between_queues(UnitTypeId.STARPORT, self.priority_queue, self.static_queue, position=2)
                self.substitute_steps_in_queue(UnitTypeId.STARPORTTECHLAB, [UnitTypeId.STARPORTREACTOR], self.static_queue)
                self.remove_step_from_queue(UnitTypeId.BANSHEE, self.static_queue, remove_all=True)
                self.remove_step_from_queue(UpgradeId.BANSHEECLOAK, self.static_queue, remove_all=True)
            if BuildType.PROXY not in detected_enemy_builds:
                if self.bot.structures([UnitTypeId.SUPPLYDEPOT, UnitTypeId.SUPPLYDEPOTLOWERED]).amount + in_progress_depots < 2:
                    # make sure to build second depot before bunker
                    self.move_between_queues(UnitTypeId.SUPPLYDEPOT, self.static_queue, self.priority_queue)
                if self.move_between_queues(UnitTypeId.BUNKER, self.static_queue, self.priority_queue):
                    # add a second bunker for low ground
                    self.add_to_build_queue([UnitTypeId.BUNKER], queue=self.static_queue, position=6)
        elif change == BuildOrderChange.ZERGLING_RUSH:
            # move cc later but keep before starport
            self.remove_step_from_queue(UnitTypeId.COMMANDCENTER, self.static_queue)
            self.substitute_steps_in_queue(UnitTypeId.STARPORT, [UnitTypeId.COMMANDCENTER, UnitTypeId.STARPORT], self.static_queue)
            # prioritize widowmine, hellion, marine, marine
            self.move_between_queues(UnitTypeId.MARINE, self.static_queue, self.priority_queue, position=0)
            self.move_between_queues(UnitTypeId.MARINE, self.static_queue, self.priority_queue, position=0)
            self.add_to_build_queue([UnitTypeId.WIDOWMINE, UnitTypeId.HELLION], queue=self.priority_queue, position=0)
            self.move_between_queues(UnitTypeId.REAPER, self.static_queue, self.priority_queue, position=0)
            if self.bot.structures(UnitTypeId.BUNKER).amount > 0:
                self.remove_step_from_queue(UnitTypeId.BUNKER, self.static_queue, remove_all=True)
        elif change == BuildOrderChange.ROACH_RUSH:
            self.add_to_build_queue([UnitTypeId.FACTORYTECHLAB, UnitTypeId.SIEGETANK], queue=self.priority_queue)
        elif change == BuildOrderChange.ANTI_AIR:
            if self.bot.structures(UnitTypeId.STARPORT).amount == 0 and self.get_in_progress_count(UnitTypeId.STARPORT) == 0:
                self.move_between_queues(UnitTypeId.STARPORT, self.static_queue, self.priority_queue)
            self.remove_step_from_queue(UnitTypeId.STARPORTTECHLAB, self.static_queue)
            self.add_to_build_queue([UnitTypeId.STARPORTREACTOR], queue=self.priority_queue)
            self.remove_step_from_queue(UnitTypeId.BANSHEE, self.static_queue, remove_all=True)
            self.remove_step_from_queue(UnitTypeId.MEDIVAC, self.static_queue)
            self.add_to_build_queue([UnitTypeId.VIKINGFIGHTER] * 2, queue=self.priority_queue)
            self.substitute_steps_in_queue(UnitTypeId.SIEGETANK, [UnitTypeId.CYCLONE], self.static_queue)
            self.remove_step_from_queue(UnitTypeId.SIEGETANK, self.static_queue, remove_all=True)
            self.remove_step_from_queue(UpgradeId.BANSHEECLOAK, self.static_queue)
            if enemy_build_type == BuildType.BATTLECRUISER_RUSH:
                self.remove_step_from_queue(UnitTypeId.SIEGETANK, self.static_queue, remove_all=True)
                self.add_to_build_queue([UnitTypeId.STARPORT, UnitTypeId.STARPORTREACTOR], queue=self.static_queue, remove_duplicates=False)
                for step in self.started:
                    if step.get_unit_type_id() == UnitTypeId.BANSHEE:
                        step.cancel_construction()
                self.remove_step_from_queue(UnitTypeId.BANSHEE, self.started)
        elif change == BuildOrderChange.BANSHEE_HARASS:
            self.move_between_queues(UnitTypeId.FACTORYTECHLAB, self.static_queue, self.priority_queue)
            self.move_between_queues(UnitTypeId.STARPORT, self.static_queue, self.priority_queue)
            self.substitute_steps_in_queue(UnitTypeId.VIKINGFIGHTER, [
                UnitTypeId.STARPORTTECHLAB,
                UpgradeId.BANSHEECLOAK,
                UnitTypeId.BANSHEE], self.static_queue)
            self.add_to_build_queue([UnitTypeId.VIKINGFIGHTER], queue=self.static_queue)
            self.add_to_build_queue([UnitTypeId.BANSHEE], queue=self.static_queue, remove_duplicates=False)
        elif change == BuildOrderChange.PROXY_BARRACKS:
            self.move_between_queues(UnitTypeId.BARRACKS, self.static_queue, self.priority_queue, position=0)
            if self.bot.structures(UnitTypeId.BARRACKS).amount == 0:
                # move second if first hasn't started yet
                self.move_between_queues(UnitTypeId.BARRACKS, self.static_queue, self.priority_queue, position=0)
            # will have a lot of injured marines
            self.add_to_build_queue([UnitTypeId.MEDIVAC], queue=self.priority_queue)
            self.remove_step_from_queue(UnitTypeId.REAPER, self.static_queue)
            self.remove_step_from_queue(UnitTypeId.REAPER, self.priority_queue)
            self.remove_step_from_queue(UnitTypeId.BUNKER, self.priority_queue, remove_all=True)
        elif change == BuildOrderChange.ZERG_NO_RUSH:
            # no zergling rush incoming, replace widowmine with siege tank
            self.remove_step_from_queue(UnitTypeId.FACTORYTECHLAB, self.static_queue)
            self.remove_step_from_queue(UnitTypeId.WIDOWMINE, self.static_queue)
            self.substitute_steps_in_queue(UnitTypeId.STARPORT, [UnitTypeId.FACTORYTECHLAB, UnitTypeId.STARPORT, UnitTypeId.SIEGETANK], self.static_queue)
    
    def move_between_queues(self, unit_type: UnitTypeId, from_queue: List[BuildStep], to_queue: List[BuildStep], position: int | None = None) -> bool:
        for step in from_queue:
            if step.is_unit_type(unit_type):
                from_queue.remove(step)
                if position is not None:
                    to_queue.insert(position, step)
                else:
                    to_queue.append(step)
                if isinstance(step, SCVBuildStep) and step.unit_type_id == UnitTypeId.BUNKER:
                    # clear position in case low-ground needs to move to high-ground location
                    step.set_position(None)
                return True
        return False
    
    def substitute_steps_in_queue(self, from_unit_type: UnitTypeId | UpgradeId,
                                  to_unit_types: List[UnitTypeId | UpgradeId],
                                  queue: List[BuildStep]) -> bool:
        for idx, step in enumerate(queue):
            if step.is_unit_type(from_unit_type):
                queue.remove(step)
                for to_unit_type in to_unit_types:
                    new_step = self.create_build_step(to_unit_type)
                    queue.insert(idx, new_step)
                    idx += 1
                return True
        return False
    
    def remove_step_from_queue(self, unit_type: UnitTypeId | UpgradeId, queue: List[BuildStep], remove_all: bool = False) -> bool:
        removed = False
        for step in queue[:]:
            if isinstance(unit_type, UnitTypeId):
                if step.is_unit_type(unit_type):
                    queue.remove(step)
                    if not remove_all:
                        return True
                    removed = True
            else:
                if step.is_upgrade_type(unit_type):
                    queue.remove(step)
                    return True
        return removed

    @timed
    def add_to_build_queue(self, new_types: List[UnitTypeId | UpgradeId],
                           position: int | None = None,
                           queue: List[BuildStep] | None = None,
                           remove_duplicates: bool = True) -> List[BuildStep]:
        if queue is None:
            queue = self.build_queue
        all_prereqs: List[UnitTypeId | UpgradeId] = []
        for unit_type in new_types:
            if isinstance(unit_type, UpgradeId):
                continue
            prereqs = self.production.build_order_with_prereqs(unit_type)

            techlabs_needed = set((UnitTypeId.BARRACKSTECHLAB, UnitTypeId.FACTORYTECHLAB, UnitTypeId.STARPORTTECHLAB)).intersection(prereqs)
            additional_production_needed_types: Set[UnitTypeId] = set()
            for techlab_needed in techlabs_needed:
                if techlab_needed == UnitTypeId.BARRACKSTECHLAB:
                    additional_production_needed_types.add(UnitTypeId.BARRACKS)
                elif techlab_needed == UnitTypeId.FACTORYTECHLAB:
                    additional_production_needed_types.add(UnitTypeId.FACTORY)
                elif techlab_needed == UnitTypeId.STARPORTTECHLAB:
                    additional_production_needed_types.add(UnitTypeId.STARPORT)

            for prereq in prereqs:
                if isinstance(prereq, UpgradeId) or \
                        prereq == unit_type or \
                        prereq in all_prereqs or \
                        self.get_queued_count(prereq) > 0 or \
                        self.get_in_progress_count(prereq) > 0 or \
                        self.bot.structures(prereq).amount > 0 and prereq not in additional_production_needed_types:
                    continue
                all_prereqs.append(prereq)
        unit_types = all_prereqs + new_types
        
        if remove_duplicates:
            for build_step in self.started + self.interrupted_queue + queue:
                if isinstance(build_step, StructureBuildStep) or isinstance(build_step, SCVBuildStep):
                    if build_step.unit_type_id in unit_types:
                        unit_types.remove(build_step.unit_type_id)
                        if not unit_types:
                            break
                        
            # check that upgrades are unique among all queues
            for build_step in self.all_steps:
                if isinstance(build_step, UpgradeBuildStep):
                    if build_step.upgrade_id in unit_types:
                        unit_types.remove(build_step.upgrade_id)
                        if not unit_types:
                            break
        steps_to_add: List[BuildStep] = [self.create_build_step(unit_type) for unit_type in unit_types]
        if steps_to_add:
            if len(steps_to_add) < 5:
                sorted_steps = sorted([step.friendly_name for step in steps_to_add])
                LogHelper.add_log(f"Adding to build queue: {', '.join(sorted_steps)}")
            if position is not None:
                steps_to_add = queue[:position] + steps_to_add + queue[position:]
                queue.clear()
            queue.extend(steps_to_add)
        return steps_to_add

    def create_build_step(self, unit_type: UnitTypeId | UpgradeId, existing_structure: Unit | None = None) -> BuildStep:
        if isinstance(unit_type, UpgradeId):
            return UpgradeBuildStep(unit_type, self.bot, self.workers, self.production, self.tactics)
        if UnitTypeId.SCV in self.production.get_builder_type(unit_type):
            build_step = SCVBuildStep(unit_type, self.bot, self.workers, self.production, self.tactics)
            if existing_structure:
                build_step.unit_being_built = existing_structure
            elif build_step.unit_type_id in self.previous_build_queue_positions:
                build_step.set_position(self.previous_build_queue_positions[build_step.unit_type_id])
                del self.previous_build_queue_positions[build_step.unit_type_id]
            return build_step
        return StructureBuildStep(unit_type, self.bot, self.workers, self.production, self.tactics)
    
    def queue_prereqs(self, unit_types: List[UnitTypeId | UpgradeId]) -> None:
        for unit_type in unit_types:
            prereqs = self.production.build_order_with_prereqs(unit_type)
            prereqs.remove(unit_type)
            if prereqs:
                self.add_to_build_queue(prereqs, queue=self.build_queue)

    @timed
    def get_military_queue(self, enemy: Enemy, intel: EnemyIntel) -> Tuple[List[UnitTypeId | UpgradeId], List[UnitTypeId | UpgradeId]]:
        worker_supply_cap = min(MN.MAX_WORKERS_GLOBAL, self.bot.workers.amount * 1.15)
        military_cap = self.bot.supply_cap - worker_supply_cap
        enemy_army = enemy.get_army(include_scouts=True, max_seconds_since_killed=60)
        enemy_counts = UnitTypes.count_units_by_type(enemy_army)
        ideal_composition = CounterUnits.get_counters(enemy_counts)
        # LogHelper.add_log(f"countering {enemy_counts} with {ideal_composition}")
        current_composition = UnitTypes.count_units_by_type(self.bot.units)
        if not ideal_composition:
            # if no enemy units, current army is doing pretty well?
            for unit_type, count in current_composition.items():
                ideal_composition[unit_type] = count
        ideal_supply = 0
        for unit_type, count in ideal_composition.items():
            if unit_type in (UnitTypeId.MULE, UnitTypeId.SCV) or count < 0:
                continue
            supply_cost: int = UnitTypes.get_unit_info(unit_type)["supply"]
            ideal_supply += supply_cost * count
        # scale composition to fit military cap
        
        queue: List[UnitTypeId | UpgradeId] = []
        priority_queue: List[UnitTypeId | UpgradeId] = []
        if self.tactics.intel.enemy_race != Race.Protoss and UnitTypeId.RAVEN not in ideal_composition:
            # have at least one raven for detection
            ideal_composition[UnitTypeId.RAVEN] = 0.01
            if self.intel.enemy_race == Race.Zerg:
                # ravens are extra important vs zerg for clearing creep and burrowed units
                ideal_composition[UnitTypeId.RAVEN] = 1.01
        if UnitTypeId.VIKINGFIGHTER not in ideal_composition:
            # have at least one viking for scouting
            ideal_composition[UnitTypeId.VIKINGFIGHTER] = 0.01

        # buildable_percentage = min(1.0, military_cap / ideal_supply) if ideal_supply > 0 else 0
        buildable_percentage = min(3.0, military_cap / ideal_supply) if ideal_supply > 0 else 0
        # while queued_supply < self.bot.supply_left and len(queue) < 10:
        for unit_type, count in ideal_composition.items():
            if unit_type in (UnitTypeId.MULE, UnitTypeId.SCV):
                continue
            ideal_count = math.ceil(count * buildable_percentage)
            existing_count = current_composition.get(unit_type, 0)
            in_progress_count = self.get_in_progress_count(unit_type)
            queued_count = self.get_queued_count(unit_type, self.priority_queue + self.static_queue)

            needed_count = ideal_count - existing_count - in_progress_count - queued_count
            if needed_count > 0:
                # queued_supply += needed_count * UnitTypes.get_unit_info(unit_type)["supply"]
                if needed_count >= 5 or existing_count + in_progress_count + queued_count == 0:
                    priority_queue.append(unit_type)
                    needed_count -= 1
                queue.extend([unit_type] * needed_count)
        
        # recent_drops = intel.get_recent_drop_locations(within_seconds=120)
        # if len(recent_drops) > 0:
        #     widowmines = self.bot.units(UnitTypeId.WIDOWMINE)
        #     in_progress_and_queued_widowmines = self.get_queued_count(UnitTypeId.WIDOWMINE, queue=self.started + self.priority_queue + self.static_queue)
        #     needed_mine_count = len(recent_drops) - len(widowmines) + in_progress_and_queued_widowmines
        #     if needed_mine_count > 0:
        #         # need more widowmines for drop defense
        #         priority_queue.append(UnitTypeId.WIDOWMINE)
        #         if needed_mine_count > 1:
        #             queue.extend([UnitTypeId.WIDOWMINE] * (needed_mine_count - 1))
        
        return (queue, priority_queue)

    @timed
    def queue_supply(self) -> None:
        if self.bot.supply_cap >= 200:
            return
        if self.bot.townhalls.amount == 1 and self.bot.supply_left > 0:
            return
        depot_build_time: int = 21
        # higher additional time means queuing will be more aggressive
        queue_if_no_supply_before_time: float = self.bot.time + depot_build_time + 20
        # find the point in the build queue where it will get supply blocked
        # estimate when that will happen based on income simulating the build order being executed.
        # simplified by assuming things can be built if they can be afforded, without checking production capacity or prerequisites
        available_resources = Cost(self.bot.minerals, self.bot.vespene)
        available_supply = self.bot.supply_left
        # additional_supply: List[Tuple[float, int]] = []  # (time, supply added)
        simulated_time = self.bot.time
        minerals_per_second = self.bot.state.score.collection_rate_minerals / 60
        vespene_per_second = self.bot.state.score.collection_rate_vespene / 60
        
        # exclude started units and upgrades because they're already paid for
        started = [s for s in self.started if isinstance(s, SCVBuildStep)]
        all_steps = started + self.interrupted_queue + self.priority_queue + self.static_queue + self.build_queue
        additional_depot_count = 0
        for step in all_steps:
            if not (isinstance(step, SCVBuildStep) and step.unit_being_built):
                available_resources -= step.cost
                # calculate when step can be paid for if there is a shortage of minerals or gas
                time_until_affordable = 0
                if available_resources.minerals < 0:
                    if minerals_per_second <= 0:
                        break
                    time_until_affordable = -available_resources.minerals / minerals_per_second
                if available_resources.vespene < 0:
                    if vespene_per_second <= 0:
                        break
                    time_until_affordable = max(time_until_affordable, -available_resources.vespene / vespene_per_second)
                if time_until_affordable > 0:
                    simulated_time += time_until_affordable
                    available_resources.minerals += math.ceil(minerals_per_second * time_until_affordable)
                    available_resources.vespene += math.ceil(vespene_per_second * time_until_affordable)
                    if simulated_time > queue_if_no_supply_before_time:
                        # far enough in the future that we don't need to queue a depot now for this step
                        break

            if isinstance(step, SCVBuildStep):
                if step.unit_being_built:
                    if step.is_unit_type(UnitTypeId.SUPPLYDEPOT):
                        additional_depot_count += 1
                        available_supply += 8 # * step.unit_being_built.build_progress
                    elif step.is_unit_type(UnitTypeId.COMMANDCENTER) and step.unit_being_built.build_progress > 0.7:
                        available_supply += 15
                # additional_supply.append((simulated_time + depot_build_time, supply_amount))
            elif isinstance(step, StructureBuildStep):
                available_supply -= step.supply_cost
        if available_supply < 0:
            additional_depot_count += math.ceil(-available_supply / 8)
            # will run out of supply here, check if we need to build a depot immediately
            # if simulated_time <= queue_if_no_supply_before_time:
            self.add_to_build_queue([UnitTypeId.SUPPLYDEPOT] * additional_depot_count, queue=self.priority_queue, position=0)
            return

    def get_in_progress_count(self, unit_type: UnitTypeId | UpgradeId) -> int:
        count = 0
        for build_step in self.started + self.interrupted_queue:
            if build_step.is_unit_type(unit_type):
                count += 1
        return count

    def get_queued_count(self, unit_types: UnitTypeId | List[UnitTypeId], queue: List[BuildStep] | None = None) -> int:
        count = 0
        if isinstance(unit_types, UnitTypeId):
            unit_types = [unit_types]
        if queue is None:
            queue = self.priority_queue + self.static_queue + self.build_queue
        for build_step in queue:
            for unit_type in unit_types:
                if build_step.is_unit_type(unit_type):
                    count += 1
        return count

    @timed
    def queue_command_center(self, intel: EnemyIntel, detected_enemy_builds) -> None:
        if self.bot.time < 100:
            return
        if self.bot.townhalls.flying.amount > 1:
            return 
        if self.bot.townhalls.amount == 2:
            if self.bot.townhalls.flying:
                # don't queue another expansion if current one is still in air
                # probably unsafe or it would have landed
                return
            if self.bot.enemy_structures.of_type(UnitTypes.TOWNHALL_TYPES).amount < 2 and self.bot.time < 180:
                # enemy has not expanded, hold off on taking a third
                return
            if BuildType.RUSH in detected_enemy_builds and self.bot.supply_used < 60 and self.bot.time < 360:
                # prioritize transition to army out of early rush response
                return
            if (intel.army_ratio < 1.0 or intel.avg_enemy_age > 60) and self.bot.time < 480:
                return
        if BuildType.RUSH in detected_enemy_builds and self.bot.time < 130:
            # don't expand too early during rush
            return
        if len(detected_enemy_builds) == 0 and self.bot.structures(UnitTypeId.STARPORT).amount == 0:
            # wait for starport if not getting rushed
            return

        projected_worker_capacity = self.workers.get_mineral_capacity()
        cc_count = self.get_queued_count(UnitTypeId.COMMANDCENTER, self.all_steps)
        projected_worker_capacity += cc_count * 16

        # adds number of townhalls to account for near-term production
        projected_worker_count = min(MN.MAX_WORKERS_GLOBAL,
                                     len(self.workers.assignments_by_job[WorkerJobType.MINERALS]) + len(self.bot.townhalls) * 4)
        surplus_worker_count = projected_worker_count - projected_worker_capacity
        needed_cc_count = math.ceil(surplus_worker_count / 16)
        if intel.army_ratio < 0.65 and self.bot.townhalls.amount >= 2 and self.bot.minerals <= 500:
            # delay expansion if army low and already have 2 bases, unless sitting on enough minerals
            needed_cc_count -= 1
        
        if needed_cc_count > cc_count:
            # expand if running out of room for workers at current bases
            self.add_to_build_queue([UnitTypeId.COMMANDCENTER] * (needed_cc_count - cc_count), queue=self.priority_queue)
        # elif len(self.bot.townhalls) == 1 and cc_count == 0 and self.bot.time > 160 and intel.army_ratio > 1.0:
        #     self.remove_step_from_queue(UnitTypeId.COMMANDCENTER, self.priority_queue)
        #     self.add_to_build_queue([UnitTypeId.COMMANDCENTER], queue=self.priority_queue, position=0)

    @timed
    def queue_townhall_work(self, detected_enemy_builds: Dict[BuildType, float]) -> None:
        if self.bot.time < 15:
            # pause workers to save for first expansion
            return
        if self.bot.workers.amount >= 15 \
                and self.bot.structures(UnitTypeId.BARRACKS).amount == 0 \
                and not self.tactics.is_active(Tactic.WORKER_RUSH_DEFENCE):
            # hold off on workers until barracks started, unless getting worker rushed
            return

        available_townhalls = self.bot.townhalls.filter(lambda cc: cc.is_ready and (not cc.orders or cc.orders[0].progress > 0.85) and not cc.is_flying)
        available_command_centers = available_townhalls.filter(lambda cc: cc.type_id == UnitTypeId.COMMANDCENTER)
        if available_command_centers and self.bot.time > 90:
            orbital_count = len(self.bot.townhalls.of_type(UnitTypeId.ORBITALCOMMAND))
            in_progress_orbital_count = self.get_in_progress_count(UnitTypeId.ORBITALCOMMAND)
            if orbital_count == 0 and in_progress_orbital_count == 0:
                self.add_to_build_queue([UnitTypeId.ORBITALCOMMAND], queue=self.priority_queue, position=0)
            elif orbital_count < 3 and in_progress_orbital_count == 0 and self.bot.structures(UnitTypeId.STARPORT):
                # wait on starport before second orbital
                self.add_to_build_queue([UnitTypeId.ORBITALCOMMAND], queue=self.priority_queue, position=0)
                return
            elif self.bot.minerals >= 150 and self.bot.vespene >= 150 and self.bot.structures(UnitTypeId.ENGINEERINGBAY).ready:
                self.add_to_build_queue([UnitTypeId.PLANETARYFORTRESS], queue=self.priority_queue, position=0)
                return

        if self.tactics.is_active(Tactic.WORKER_RUSH_DEFENCE):
            self.add_to_build_queue([UnitTypeId.SCV], queue=self.priority_queue, position=0)
        else:
            worker_build_capacity: int = len(available_townhalls)
            cc_queued_upgrade_count = self.get_queued_count([UnitTypeId.COMMANDCENTER, UnitTypeId.ORBITALCOMMAND, UnitTypeId.PLANETARYFORTRESS],
                                                            self.interrupted_queue + self.priority_queue)
            worker_build_capacity -= cc_queued_upgrade_count
            desired_worker_count = min(MN.MAX_WORKERS_GLOBAL, self.bot.townhalls.amount * MN.MAX_WORKERS_PER_BASE)
            number_to_build = desired_worker_count - len(self.workers.assignments_by_worker)
            if (worker_build_capacity > 0 and number_to_build > 0):
                self.add_to_build_queue([UnitTypeId.SCV] * min(number_to_build, worker_build_capacity), queue=self.priority_queue, position=0)

    @timed
    def queue_refinery(self) -> None:
        if self.bot.townhalls.ready:
            for refinery in self.bot.gas_buildings:
                if refinery.is_ready \
                        and refinery.vespene_contents > 0 \
                        and refinery.assigned_harvesters < 2 \
                        and GeometryMixin.member_is_closer_than(refinery, self.bot.townhalls.ready, 10):
                    # don't queue more if existing capacity isn't being used
                    return
            available_geysers = self.bot.vespene_geyser.filter(lambda g:
                g.vespene_contents > 0
                and GeometryMixin.member_is_closer_than(g, self.bot.townhalls.ready, 10)
                and not GeometryMixin.member_is_closer_than(g, self.bot.gas_buildings, 1))
            available_geyser_count = len(available_geysers)
            if available_geyser_count > 0:
                self.add_to_build_queue([UnitTypeId.REFINERY] * available_geyser_count, queue=self.priority_queue)

    @timed
    def queue_production(self, only_build_units: bool):
        if not self.bot.structures(UnitTypeId.STARPORT):
            return

        # don't build more production in first 10 minutes if there are idle facilities of any type
        idle_production = self.production.get_idle_production_counts()
        if self.bot.time < 600:
            total_idle = 0
            for facility_type in [UnitTypeId.BARRACKS, UnitTypeId.FACTORY, UnitTypeId.STARPORT]:
                for addon_type in [UnitTypeId.REACTOR, UnitTypeId.TECHLAB, UnitTypeId.NOTAUNIT]:
                    total_idle += idle_production[facility_type][addon_type]
            if total_idle > 1:
                return

        # add more barracks/factories/starports to handle backlog of pending affordable units
        production_items: List[Tuple[UnitTypeId, Cost]] = []
        remaining_resources: Cost = Cost(self.bot.minerals, self.bot.vespene)

        # find first shortage
        for build_step in self.priority_queue + self.static_queue + self.build_queue:
            if only_build_units and not build_step.is_unit():
                continue

            if build_step.is_unit():
                production_items.append((build_step.get_unit_type_id(), build_step.cost))

            remaining_resources.minerals -= build_step.cost.minerals
            remaining_resources.vespene -= build_step.cost.vespene
            if remaining_resources.minerals < 0 or remaining_resources.vespene < 0:
                break

        extra_production: List[UnitTypeId] = self.production.additional_needed_production(production_items)
        # only add if not already in progress
        extra_production = self.remove_in_progress_from_list(extra_production) # type: ignore
        cc_count = self.bot.townhalls.amount
        if cc_count < 4 and self.bot.time < 600:
            # limit to two facilities per cc
            max_facilities_per_type = cc_count * 2 -1
            culled_list = []
            for facility_type in [UnitTypeId.BARRACKS, UnitTypeId.FACTORY, UnitTypeId.STARPORT]:
                existing_count = self.bot.structures(facility_type).amount
                queued_count = self.get_queued_count(facility_type, self.static_queue)
                remaining_count = max_facilities_per_type - existing_count - queued_count
                for extra_facility in extra_production:
                    if extra_facility == facility_type:
                        if remaining_count <= 0:
                            continue
                        remaining_count -= 1
                    culled_list.append(extra_facility)
                extra_production = culled_list
                culled_list = []

        if extra_production:
            self.add_to_build_queue(extra_production, position=0, queue=self.static_queue) # type: ignore

    @timed
    def queue_marines(self, detected_enemy_builds: Dict[BuildType, float], army_ratio: float, only_build_units: bool) -> None:
        defending_rush = self.tactics.is_active(Tactic.RUSH_DEFENSE)
        if self.tactics.is_active(Tactic.PROXY_BARRACKS):
            # if enemy expands early, prioritize marines to punish
            self.add_to_build_queue([UnitTypeId.MARINE] * 2, queue=self.priority_queue, position=0)
            return
        if defending_rush:
            marine_count = self.bot.units.of_type(UnitTypeId.MARINE).amount + self.get_in_progress_count(UnitTypeId.MARINE)
            if marine_count < 6:
                self.add_to_build_queue([UnitTypeId.MARINE], queue=self.priority_queue, position=0)
        # use excess minerals and idle barracks
        need_early_marines: bool = self.bot.time < 300 and army_ratio < 0.8 and \
            (defending_rush or len(cy_closer_than(self.bot.enemy_units, 20, self.map.natural_position)) > 2)
            
        if need_early_marines and self.bot.minerals >= 50 and self.bot.structures(UnitTypeId.BARRACKSREACTOR):
            idle_capacity = self.production.get_build_capacity(UnitTypeId.BARRACKS)
            priority_queue_count = self.get_queued_count(UnitTypeId.MARINE, self.priority_queue)
            if idle_capacity > 0 and priority_queue_count == 0:
                if not self.move_between_queues(UnitTypeId.MARINE, self.static_queue, self.priority_queue):
                    self.add_to_build_queue([UnitTypeId.MARINE], queue=self.priority_queue)


    default_spend_types: Dict[UnitTypeId, Dict[UnitTypeId, UnitTypeId]] = {
        UnitTypeId.BARRACKS: {
            UnitTypeId.REACTOR: UnitTypeId.MARINE,
            UnitTypeId.TECHLAB: UnitTypeId.MARINE,
            UnitTypeId.NOTAUNIT: UnitTypeId.BARRACKSTECHLAB,
        },
        UnitTypeId.FACTORY: {
            UnitTypeId.REACTOR: UnitTypeId.WIDOWMINE,
            UnitTypeId.TECHLAB: UnitTypeId.SIEGETANK,
            UnitTypeId.NOTAUNIT: UnitTypeId.FACTORYTECHLAB,
        },
        UnitTypeId.STARPORT: {
            UnitTypeId.REACTOR: UnitTypeId.MEDIVAC,
            UnitTypeId.TECHLAB: UnitTypeId.BANSHEE,
            UnitTypeId.NOTAUNIT: UnitTypeId.STARPORTTECHLAB,
        },
    }
    @timed
    def queue_to_spend_bank_on_idle_production(self, only_build_units: bool) -> None:
        idle_production = self.production.get_idle_production_counts()
        to_add: List[UnitTypeId | UpgradeId] = []
        max_minerals = 200 if only_build_units else 500
        max_vespene = 160
        if self.bot.minerals >= max_minerals and self.bot.supply_used < 185 and self.bot.supply_left > 5:
            for facility_type in [UnitTypeId.BARRACKS, UnitTypeId.FACTORY, UnitTypeId.STARPORT]:
                for addon_type in [UnitTypeId.REACTOR, UnitTypeId.TECHLAB, UnitTypeId.NOTAUNIT]:
                    idle_addons = idle_production[facility_type][addon_type]
                    if idle_addons > 0:
                        type_to_add = self.default_spend_types[facility_type][addon_type]
                        if type_to_add == UnitTypeId.MARINE or self.bot.vespene >= max_vespene:
                            to_add.extend([type_to_add] * idle_addons)
            # queue a barracks if no idle production
            if len(to_add) > 0:
                self.add_to_build_queue(to_add, queue=self.build_queue, remove_duplicates=False)
            else:
                self.add_to_build_queue([UnitTypeId.BARRACKS], queue=self.build_queue)

    @timed
    def queue_medivacs(self) -> None:
        marine_count = self.bot.units.of_type(UnitTypeId.MARINE).amount
        marauder_count = self.bot.units.of_type(UnitTypeId.MARAUDER).amount
        for bunker in self.bot.structures.of_type(UnitTypeId.BUNKER):
            marine_count += sum(p.type_id == UnitTypeId.MARINE for p in bunker.passengers)
            marauder_count += sum(p.type_id == UnitTypeId.MARAUDER for p in bunker.passengers)
        medivac_count = self.bot.units.of_type(UnitTypeId.MEDIVAC).amount + self.get_in_progress_count(UnitTypeId.MEDIVAC)
        desired_medivac_count = min(8, math.floor(marine_count / 8 + marauder_count / 4 + 0.5))
        queue_count = desired_medivac_count - medivac_count
        # use excess minerals and idle starports
        if queue_count > 0:
            self.add_to_build_queue([UnitTypeId.MEDIVAC] * queue_count, queue=self.static_queue)

    def remove_in_progress_from_list(self, build_list: List[UnitTypeId | UpgradeId]) -> List[UnitTypeId | UpgradeId]:
        in_progress_counts: Dict[UnitTypeId | UpgradeId, int] = {}
        result: List[UnitTypeId | UpgradeId] = []
        for unit_type in build_list:
            if unit_type not in in_progress_counts:
                in_progress_counts[unit_type] = self.get_in_progress_count(unit_type)
                # count addons being built as the base structure still being in progress, so don't queue another one
                if unit_type == UnitTypeId.BARRACKS:
                    in_progress_counts[unit_type] += self.get_in_progress_count(UnitTypeId.BARRACKSTECHLAB) + \
                        self.get_in_progress_count(UnitTypeId.BARRACKSREACTOR)
                elif unit_type == UnitTypeId.FACTORY:
                    in_progress_counts[unit_type] += self.get_in_progress_count(UnitTypeId.FACTORYTECHLAB) + \
                        self.get_in_progress_count(UnitTypeId.FACTORYREACTOR)
                elif unit_type == UnitTypeId.STARPORT:
                    in_progress_counts[unit_type] += self.get_in_progress_count(UnitTypeId.STARPORTTECHLAB) + \
                        self.get_in_progress_count(UnitTypeId.STARPORTREACTOR)
            if in_progress_counts[unit_type] > 0:
                in_progress_counts[unit_type] -= 1
            else:
                result.append(unit_type)
        return result

    upgrade_building_types = {
        UnitTypeId.ARMORY,
        UnitTypeId.FUSIONCORE,
        UnitTypeId.ENGINEERINGBAY,
        UnitTypeId.BARRACKSTECHLAB,
        UnitTypeId.FACTORYTECHLAB,
        UnitTypeId.STARPORTTECHLAB,
        # UnitTypeId.GHOSTACADEMY,
    }
    max_facilities: Dict[UnitTypeId, int] = {
        UnitTypeId.ARMORY: 3,
        UnitTypeId.ENGINEERINGBAY: 2,
        UnitTypeId.BARRACKSTECHLAB: 2,
        UnitTypeId.FACTORYTECHLAB: 2,
        UnitTypeId.STARPORTTECHLAB: 2,
        # UnitTypeId.GHOSTACADEMY: 1,
        UnitTypeId.FUSIONCORE: 1,
    }

    @timed
    def queue_upgrade(self) -> None:
        for facility_type in self.upgrade_building_types:
            next_upgrade = self.upgrades.next_upgrade(facility_type, self.changes_enacted)
            if next_upgrade is None or self.upgrade_is_in_progress(next_upgrade):
                continue
            if facility_type == UnitTypeId.FUSIONCORE and not (
                self.upgrades.already_pending_upgrade(UnitTypeId.ENGINEERINGBAY, UpgradeId.TERRANINFANTRYWEAPONSLEVEL1)
                and self.upgrades.already_pending_upgrade(UnitTypeId.ENGINEERINGBAY, UpgradeId.TERRANINFANTRYARMORSLEVEL1)
                and self.upgrades.already_pending_upgrade(UnitTypeId.BARRACKSTECHLAB, UpgradeId.STIMPACK)):
                # delay caduceus reactor until basic upgrades are started
                continue
            start_upgrade_time = 300 if self.bot.townhalls.amount > 2 else 360
            if self.bot.structures(facility_type).ready.idle:
                self.add_to_build_queue([next_upgrade], queue=self.static_queue)
            elif self.bot.time > start_upgrade_time and self.get_in_progress_count(facility_type) == 0 and self.intel.army_ratio >= 0.8:
                facilities = self.bot.structures(facility_type)
                if not facilities or self.bot.minerals > 500 and self.bot.vespene > 250 \
                        and len(facilities) < self.max_facilities.get(facility_type, 1):
                    new_build_steps = []
                    if facility_type in self.production.add_on_types:
                        # add facility with no addon if needed
                        builder_type = self.production.get_cheapest_builder_type(facility_type)
                        no_addon_count = len(self.production.facilities[builder_type][UnitTypeId.NOTAUNIT])
                        in_progress_builder_count = self.get_in_progress_count(builder_type)
                        if in_progress_builder_count == 0 and no_addon_count == 0:
                            new_build_steps = self.production.build_order_with_prereqs(builder_type)
                        new_build_steps.append(facility_type)
                    else:
                        queued_count = self.get_queued_count(facility_type)
                        if queued_count == 0:
                            # build if none or if we have excess resources
                            new_build_steps = self.production.build_order_with_prereqs(facility_type)
                            new_build_steps = self.remove_in_progress_from_list(new_build_steps)
                    self.add_to_build_queue(new_build_steps, queue=self.static_queue, position=0)

    def upgrade_is_in_progress(self, upgrade_type: UpgradeId) -> bool:
        for build_step in self.started:
            if build_step.is_upgrade_type(upgrade_type):
                return True
        return False

    @timed
    def queue_planetary(self) -> None:
        planetary_count = len(self.bot.structures.of_type(UnitTypeId.PLANETARYFORTRESS)) + self.get_in_progress_count(UnitTypeId.PLANETARYFORTRESS)
        cc_count = len(self.bot.structures.of_type(UnitTypeId.COMMANDCENTER))
        if self.bot.time > 500 and planetary_count < cc_count:
            self.add_to_build_queue([UnitTypeId.PLANETARYFORTRESS])

    @timed
    def queue_turret(self, intel: EnemyIntel) -> None:
        if intel.enemy_race == Race.Protoss and UnitTypeId.STARGATE not in intel.first_building_time:
            # protoss without stargate likely adepts or zealots, don't build turrets
            return
        if self.bot.structures(UnitTypeId.ENGINEERINGBAY).ready.amount == 0:
            return
        
        recent_drops = intel.get_recent_drop_locations(within_seconds=120)
        existing_turrets = self.bot.structures.of_type(UnitTypeId.MISSILETURRET)
        for drop_location in recent_drops:
            for turret in existing_turrets:
                if cy_distance_to_squared(turret.position, drop_location) < 16:
                    break
            else:
                self.add_to_build_queue_with_build_position(UnitTypeId.MISSILETURRET, build_position=drop_location)
                return

        turret_count = len(existing_turrets.ready)
        construction_started_count = len(existing_turrets) - turret_count
        in_progress_count = self.get_in_progress_count(UnitTypeId.MISSILETURRET)
        construction_pending_count = in_progress_count - construction_started_count
        if construction_pending_count > 0:
            # don't queue another until this starts to avoid building two at same base
            return
        base_count = len(self.bot.structures.of_type({UnitTypeId.COMMANDCENTER, UnitTypeId.ORBITALCOMMAND, UnitTypeId.PLANETARYFORTRESS}))
        if turret_count + in_progress_count < base_count:
            self.add_to_build_queue([UnitTypeId.MISSILETURRET])
        elif in_progress_count == 0:
            # add turrets to bases without one in case multiple were built at a different base
            for townhall in self.bot.townhalls:
                for turret in existing_turrets:
                    if turret.distance_to_squared(townhall) < 100:
                        break
                else:
                    self.add_to_build_queue([UnitTypeId.MISSILETURRET])

    def add_to_build_queue_with_build_position(self, unit_type: UnitTypeId | UpgradeId, build_position: Point2, build_queue: List[BuildStep] | None = None) -> None:
        new_steps = self.add_to_build_queue([unit_type], queue=build_queue)
        if new_steps:
            LogHelper.add_log(f"Queuing {unit_type.name} at {build_position}")
            for step in new_steps:
                if isinstance(step, SCVBuildStep) and step.unit_type_id == unit_type:
                    step.set_position(build_position)
    
    @timed_async
    async def queue_bunker(self, main_army_staging_location: Point2) -> None:
        in_progress_bunkers = self.get_in_progress_count(UnitTypeId.BUNKER)
        if in_progress_bunkers > 0:
            return
        queued_bunkers = self.get_queued_count(UnitTypeId.BUNKER)
        if queued_bunkers > 0:
            return
        if main_army_staging_location._distance_squared(self.bot.start_location) < 225:
            return
        bunkers = self.bot.structures.of_type(UnitTypeId.BUNKER)
        closest_bunker = cy_closest_to(main_army_staging_location, bunkers) if bunkers else None
        if closest_bunker and cy_distance_to(closest_bunker.position, main_army_staging_location) < 10:
            # already have a bunker near main army
            return
        path_to_enemy = self.map.get_path(main_army_staging_location, self.bot.enemy_start_locations[0])
        path_to_enemy.draw(self.bot)
        placement_position = main_army_staging_location
        position_is_valid = await self.bot.can_place_single(UnitTypeId.BUNKER, placement_position)
        while not position_is_valid and len(path_to_enemy.zones) > 1:
            next_waypoint = path_to_enemy.zones[1].midpoint
            towards_distance = min(1, cy_distance_to(placement_position, next_waypoint))
            placement_position = Point2(cy_towards(placement_position, next_waypoint, towards_distance))
            if placement_position.manhattan_distance(next_waypoint) < 0.1:
                path_to_enemy.zones.pop(0)
            if closest_bunker and cy_distance_to(closest_bunker.position, placement_position) < 10:
                break
            position_is_valid = await self.bot.can_place_single(UnitTypeId.BUNKER, placement_position)
            
        if position_is_valid:
            self.add_to_build_queue_with_build_position(UnitTypeId.BUNKER, build_position=placement_position, build_queue=self.static_queue)

    def update_completed_unit(self, completed_unit: Unit) -> None:
        for idx, in_progress_step in enumerate(self.started):
            if in_progress_step.is_unit_type(completed_unit.type_id):
                if completed_unit.is_structure:
                    if in_progress_step.manhattan_distance(completed_unit.position) > 2:
                        # not the same building
                        continue
                if in_progress_step.unit_in_charge:
                    if in_progress_step.unit_in_charge.type_id == UnitTypeId.SCV:
                        self.workers.set_as_idle(in_progress_step.unit_in_charge)
                else:
                    # not sure if/how we get here
                    continue
                in_progress_step.completed_time = self.bot.time
                self.move_to_complete(self.started.pop(idx))
                break

    def move_to_complete(self, build_step: BuildStep) -> None:
        self.complete.append(build_step)

    def update_started_structure(self, started_structure: Unit) -> None:
        queue_order = [self.started, self.interrupted_queue, self.priority_queue, self.static_queue, self.build_queue]
        for queue in queue_order:
            if self.update_started_in_queue(started_structure, queue):
                break

        # see if this is a ramp blocker
        ramp_blocker: SpecialLocation
        for ramp_blocker in self.special_locations.ramp_blockers:
            if ramp_blocker == started_structure:
                ramp_blocker.unit_tag = started_structure.tag
                ramp_blocker.is_started = True

    def update_started_in_queue(self, started_structure: Unit, queue: List[BuildStep]) -> bool:
        for in_progress_step in queue:
            # skip upgrades and steps that already have a structure assigned
            if isinstance(in_progress_step, UpgradeId) or in_progress_step.get_structure_being_built():
                continue
            if in_progress_step.is_unit_type(started_structure.type_id):
                if in_progress_step.unit_in_charge and in_progress_step.unit_in_charge.type_id == UnitTypeId.SCV:
                    try:
                        in_progress_step.unit_in_charge = UnitReferenceHelper.get_updated_unit(in_progress_step.unit_in_charge)
                    except UnitReferenceHelper.UnitNotFound:
                        continue
                    if not in_progress_step.unit_in_charge.is_constructing_scv:
                        # wrong worker
                        continue
                    self.workers.update_assignment(in_progress_step.unit_in_charge, WorkerJobType.BUILD, started_structure)
                in_progress_step.set_unit_being_built(started_structure)
                return True
        return False

    def update_completed_structure(self, completed_structure: Unit) -> None:
        if completed_structure.type_id == UnitTypeId.AUTOTURRET:
            return

        for idx, in_progress_step in enumerate(self.started):
            if in_progress_step.is_same_structure(completed_structure):
                builder = in_progress_step.unit_in_charge
                in_progress_step.completed_time = self.bot.time
                if builder and builder.type_id == UnitTypeId.SCV:
                    try:
                        builder = UnitReferenceHelper.get_updated_unit(builder)
                        if in_progress_step.is_unit_type(UnitTypeId.REFINERY):
                            self.workers.update_assignment(builder, WorkerJobType.VESPENE, completed_structure)
                        else:
                            self.workers.set_construction_complete(builder)
                    except UnitReferenceHelper.UnitNotFound:
                        pass
                self.move_to_complete(self.started.pop(idx))
                break
        ramp_blocker: SpecialLocation
        for ramp_blocker in self.special_locations.ramp_blockers:
            if ramp_blocker == completed_structure:
                ramp_blocker.unit_tag = completed_structure.tag
                ramp_blocker.is_complete = True

    def update_completed_upgrade(self, upgrade: UpgradeId):
        for idx, in_progress_step in enumerate(self.started):
            if in_progress_step.is_upgrade_type(upgrade):
                self.move_to_complete(self.started.pop(idx))
                break

    def cancel_damaged_structure(self, unit: Unit, total_damage_amount: float):
        if self.tactics.is_active(Tactic.WORKER_RUSH_DEFENCE) and \
                cy_distance_to_squared(unit.position, self.bot.main_base_ramp.top_center) <= 16:
            # don't cancel wall structures during worker rush defense
            return

        do_cancel = unit.health_percentage <= 0.05 or total_damage_amount >= unit.health / 2
        if do_cancel:
            for idx, build_step in enumerate(self.all_steps):
                if build_step.is_same_structure(unit):
                    build_step.cancel_construction()
                    if build_step.is_unit_type(UnitTypeId.COMMANDCENTER) \
                            and len(self.bot.townhalls.ready) == 1:
                        self.intel.add_detected_build(BuildType.RUSH)
                    break

    async def execute_pending_builds(self, only_build_units: bool, detected_enemy_builds: Dict[BuildType, float], remaining_resources: Cost | None = None) -> Cost:
        allow_skip = self.bot.time > self.time_to_deviate_from_build_order
        remaining_resources = await self.build_from_queue(self.interrupted_queue, only_build_units, detected_enemy_builds, allow_skip, remaining_resources)
        if remaining_resources.minerals > 0:
            remaining_resources = await self.build_from_queue(self.priority_queue, only_build_units, detected_enemy_builds, allow_skip, remaining_resources)
        if remaining_resources.minerals > 0:
            remaining_resources = await self.build_from_queue(self.static_queue, only_build_units, detected_enemy_builds, allow_skip, remaining_resources)
        if remaining_resources.minerals > 0:
            remaining_resources = await self.build_from_queue(self.build_queue, only_build_units, detected_enemy_builds, allow_skip, remaining_resources)
        return remaining_resources

    @timed_async
    async def build_from_queue(self, build_queue: List[BuildStep], only_build_units: bool, detected_enemy_builds: Dict[BuildType, float],
                               allow_skip: bool = True, remaining_resources: Cost | None = None) -> Cost:
        execution_index = -1
        failed_types: List[UnitTypeId] = []
        if remaining_resources is None:
            remaining_resources = Cost(self.bot.minerals, self.bot.vespene)
            for pending in self.started:
                if isinstance(pending, SCVBuildStep) \
                        and pending.unit_being_built is None \
                        and pending.unit_in_charge and not pending.unit_in_charge.is_constructing_scv:
                    # if we have pending builds that haven't started yet, subtract their cost from available resources
                    remaining_resources = remaining_resources - pending.cost
        
        worker_rush_active = self.tactics.is_active(Tactic.WORKER_RUSH_DEFENCE) and self.bot.enemy_units.amount > 0
        building_was_skipped = False

        while execution_index < len(build_queue):
            execution_index += 1
            # if execution_index > 10:
            #     break
            try:
                build_step = build_queue[execution_index]
            except IndexError:
                break
            is_scv_build = isinstance(build_step, SCVBuildStep)
            is_facility_build = isinstance(build_step, StructureBuildStep)
            is_upgrade_build = isinstance(build_step, UpgradeBuildStep)
            # skip steps for various reasons
            if is_scv_build and build_step.unit_being_built and build_step.unit_being_built.build_progress == 1.0:
                # already built
                build_queue.pop(execution_index)
                execution_index -= 1
                LogHelper.add_log(f"Removed completed build step {build_step} from queue")
                continue
            if not is_upgrade_build and build_step.get_type() in failed_types:
                LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.FAILED_TYPE)
            if worker_rush_active:
                enemy_threats = self.bot.enemy_units.filter(lambda e: e.type_id in UnitTypes.WORKER_TYPES or e.type_id not in UnitTypes.NON_THREATS)
                wall_is_built = self.tactics.is_active(Tactic.WALL_IS_BUILT)
                if is_facility_build \
                        and build_step.unit_type_id in (UnitTypeId.SCV, UnitTypeId.ORBITALCOMMAND) \
                        and enemy_threats \
                        and self.bot.townhalls \
                        and not wall_is_built:
                    # save money for wall
                    if self.bot.time < 60:
                        LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.NEED_WALL)
                        continue
                    # during worker rush, don't build if enemies nearby unless repositioned to natural
                    closest_enemy = cy_closest_to(self.bot.townhalls.first.position, enemy_threats)
                    closest_enemy_distance = cy_distance_to(self.bot.townhalls.first.position, closest_enemy.position)
                    if closest_enemy_distance < 25 and cy_distance_to(self.bot.townhalls.first.position, self.map.natural_position) > 1:
                        LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.WORKER_RUSH)
                        continue
                if is_scv_build and not wall_is_built:
                    # during rush only build one barracks when ramp is secured and enemy is far enough away
                    build_started = build_step.unit_being_built is not None
                    if not build_started:
                        have_barracks = self.bot.structures((UnitTypeId.BARRACKS, UnitTypeId.BARRACKSFLYING)).amount > 0
                        have_depots = self.bot.structures((UnitTypeId.SUPPLYDEPOT, UnitTypeId.SUPPLYDEPOTLOWERED)).amount >= 2
                        allow_build = not have_barracks and build_step.is_unit_type(UnitTypeId.BARRACKS) \
                            or not have_depots and build_step.is_unit_type(UnitTypeId.SUPPLYDEPOT)
                        if not allow_build:
                            LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.NEED_DEPOT_OR_BARRACKS)
                            continue
                    else:
                        # don't resume builds until full wall is started to avoid reassigning the worker back to the barracks
                        continue
                else:
                    if self.bot.units.exclude_type(UnitTypeId.SCV).amount < 3 and self.bot.minerals < 100 and not build_step.is_unit_type(UnitTypeId.MARINE) and not (is_scv_build and build_step.unit_being_built is not None):
                        LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.NEED_MARINES)
                        continue
            if self.bot.supply_left < build_step.supply_cost and build_step.supply_cost > 0:
                LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.NO_SUPPLY)
                if not allow_skip:
                    remaining_resources.minerals = 0
                    break
                continue
            if only_build_units and not worker_rush_active and not build_step.is_unit() \
                    and not (is_scv_build and build_step.unit_being_built is not None):
                allow_non_production = self.bot.time > 300 or BuildType.EARLY_THIRD_BASE not in detected_enemy_builds
                if building_was_skipped or not (
                        build_step.is_unit_type(UnitTypeId.COMMANDCENTER) and allow_non_production
                        or build_step.is_unit_type(UnitTypeId.SUPPLYDEPOT)
                        or build_step.is_unit_type(UnitTypeId.BUNKER) and allow_non_production
                        or build_step.is_unit_production_facility()):
                    LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.ONLY_BUILD_UNITS)
                    continue
            time_since_last_cancel = self.bot.time - build_step.last_cancel_time
            if time_since_last_cancel < 10:
                LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.RECENT_CANCEL)
                continue
            
            production_readiness = build_step.get_readiness_to_build()
            if production_readiness < 0.8:
                if is_facility_build or is_upgrade_build:
                    # don't reserve resources if production not close to ready
                    LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.NO_FACILITY)
                    if not allow_skip:
                        remaining_resources.minerals = 0
                        break
                    continue
                else:
                    # scv build step
                    LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.NO_TECH)
                    if not allow_skip:
                        remaining_resources.minerals = 0
                        break
                    # skip if missing tech
                    failed_types.append(build_step.get_unit_type_id())
                    continue

            seconds_till_affordable = 0.0
            added_cost: Cost = Cost(0, 0)
            if not is_scv_build or build_step.unit_being_built is None:
                seconds_till_affordable = self.seconds_till_affordable(remaining_resources, build_step.cost)
                added_cost = build_step.cost
                remaining_resources = remaining_resources - added_cost
            if seconds_till_affordable > 0 or production_readiness < 1.0:
                if only_build_units:
                    # builder_type = build_step.builder_type
                    # if build_step.get_unit_type_id() in self.production.needs_tech_lab:
                    #     builder_type = self.production.add_on_type_lookup[build_step.builder_type][UnitTypeId.TECHLAB]
                    # skip ahead more aggressively to try to use any production capacity
                    if is_scv_build:
                        building_was_skipped = True
                    remaining_resources = remaining_resources + added_cost
                    LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.NO_RESOURCES)
                    continue
                if remaining_resources.vespene < 0 and build_step.cost.vespene > 0:
                    # don't reserve minerals for steps that are short on gas
                    remaining_resources.minerals += build_step.cost.minerals
                is_worker_rush_wall = worker_rush_active and build_step.is_unit_type(UnitTypeId.SUPPLYDEPOT) and self.bot.time < 60
                if is_scv_build:
                    is_proxy_barracks = (build_step.is_unit_type(UnitTypeId.BARRACKS)
                            and self.tactics.is_active(Tactic.PROXY_BARRACKS)
                            and self.bot.time < 200)
                    if is_proxy_barracks or is_worker_rush_wall or (seconds_till_affordable < 4 and production_readiness == 1.0):
                        await build_step.position_worker(self.special_locations, detected_enemy_builds, self.floating_building_destinations)
                        # # add to started since the worker controller should start it once there are enough resources
                        # self.started.append(build_queue.pop(execution_index))
                LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.NO_RESOURCES)
                if remaining_resources.minerals < 50 and not is_worker_rush_wall:
                    break
                continue

            if production_readiness != 1.0:
                # reserve resources if production is almost ready
                failed_types.append(build_step.get_unit_type_id())
                LogHelper.log_build(build_step.get_type(), build_skipped=BuildResponseCode.NO_FACILITY)
                unit_type = build_step.get_unit_type_id()
                if unit_type in UnitTypes.ADDONS:
                    facility_type = UnitTypes.ADDON_STRUCTURE_TYPE[unit_type]
                    if self.get_in_progress_count(facility_type) == 0 and self.get_queued_count(facility_type) == 0:
                        # queuing additional facility to go with addon
                        self.substitute_steps_in_queue(unit_type, [facility_type, unit_type], build_queue)
                continue

            # XXX slightly slow
            build_response = await build_step.execute(self.special_locations, detected_enemy_builds, self.floating_building_destinations)
            LogHelper.log_build(build_step.get_type(), build_attempted=build_response)
            if build_response == BuildResponseCode.SUCCESS:
                self.started.append(build_queue.pop(execution_index))
                execution_index -= 1
                if build_step.interrupted_count > 5:
                    # can't trust that this actually got built
                    continue
                # remaining_resources.minerals = 0
                # break
            else:
                # if build_response != BuildResponseCode.NO_FACILITY:
                if not allow_skip:
                    remaining_resources.minerals = 0
                    break
                if self.bot.time > 60:
                    remaining_resources = remaining_resources + added_cost
                if build_response == BuildResponseCode.NO_LOCATION:
                    if build_step.get_unit_type_id() == UnitTypeId.BUNKER:
                        # duplicate bunker, remove from queue
                        build_queue.pop(execution_index)
                    continue
                unit_type = build_step.get_unit_type_id()
                if unit_type:
                    failed_types.append(unit_type)
                if build_response == BuildResponseCode.NO_FACILITY:
                    if unit_type in self.production.add_on_types:
                        # unqueue addons that don't have a parent factory/barracks/starport
                        builder_type = self.production.get_cheapest_builder_type(unit_type)
                        no_addon_count = len(self.production.facilities[builder_type][UnitTypeId.NOTAUNIT])
                        in_progress_builder_count = self.get_in_progress_count(builder_type)
                        earlier_in_queue = max([step.get_unit_type_id() == builder_type for step in build_queue[:execution_index]], default=False)
                        if in_progress_builder_count == 0 and no_addon_count == 0 and not earlier_in_queue:
                            build_queue.pop(execution_index)
                            execution_index -= 1
                            # remaining_resources.minerals = 0
                            # return remaining_resources
        return remaining_resources

    def can_afford(self, remaining_resources: Cost, requested_cost: Cost) -> bool:
        return (
            requested_cost.minerals <= remaining_resources.minerals
            and requested_cost.vespene <= remaining_resources.vespene
        )
    
    def get_blueprints(self) -> List[BuildStep]:
        return [step for step in self.started if step.has_position_reserved()]
    
    
    def seconds_till_affordable(self, remaining_resources: Cost, requested_cost: Cost) -> float:
        # mineral_percent = 1.0
        # vespene_percent = 1.0
        # if requested_cost.minerals > 0:
        #     mineral_percent = remaining_resources.minerals / requested_cost.minerals
        # if requested_cost.vespene > 0:
        #     vespene_percent = remaining_resources.vespene / requested_cost.vespene

        minerals_per_second = max(0.1, self.bot.state.score.collection_rate_minerals / 60)
        vespene_per_second = max(0.1, self.bot.state.score.collection_rate_vespene / 60)
        mineral_deficit = max(0, requested_cost.minerals - remaining_resources.minerals)
        vespene_deficit = max(0, requested_cost.vespene - remaining_resources.vespene)
        mineral_seconds = mineral_deficit / minerals_per_second
        vespene_seconds = vespene_deficit / vespene_per_second

        # return min(mineral_percent, vespene_percent)
        return max(mineral_seconds, vespene_seconds)
    
    def mark_position_invalid_by_worker_tag(self, worker_tag: int) -> None:
        for idx, build_step in enumerate(self.started):
            if isinstance(build_step, SCVBuildStep) and build_step.unit_in_charge is not None:
                if build_step.unit_in_charge.tag == worker_tag:
                    build_step.set_interrupted()
                    self.started.pop(idx)
                    self.interrupted_queue.insert(0, build_step)
                    break
