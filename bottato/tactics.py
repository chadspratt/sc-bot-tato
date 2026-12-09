
from typing import Dict, Set

from sc2.bot_ai import BotAI
from sc2.data import Race
from sc2.ids.unit_typeid import UnitTypeId
from sc2.unit import Unit
from sc2.units import Units

from bottato.enemy import Enemy
from bottato.enums import ArmyMode, BuildType, Tactic
from bottato.log_helper import LogHelper
from bottato.map.map import Map
from bottato.map_specifics import MapSpecifics
from bottato.squad.enemy_intel import EnemyIntel
from bottato.unit_reference_helper import UnitReferenceHelper


class Tactics:
    def __init__(self, bot: BotAI):
        self.bot = bot
        
        self.map = Map(bot)
        self.enemy: Enemy = Enemy(bot, self.map)
        self.intel = EnemyIntel(bot, self.map, self.enemy)

        self.army_mode = ArmyMode.STAGING

        self.last_values: Dict[Tactic, bool] = {tactic: False for tactic in Tactic}
        self.last_updates: Dict[Tactic, int] = {}
        for tactic in self.last_values.keys():
            self.last_updates[tactic] = 0

        self.proxy_barracks: Unit | None = None
        self.countered_enemies: Units = Units([], bot_object=bot)
        self.unit_targets: Dict[int, Units] = {}
        self.uncountered_enemy_tags: Set[int] = set()

    def update_references(self):
        if self.proxy_barracks:
            try:
                self.proxy_barracks = UnitReferenceHelper.get_updated_unit(self.proxy_barracks)
            except UnitReferenceHelper.UnitNotFound:
                self.proxy_barracks = None
        elif self.is_active(Tactic.PROXY_BARRACKS):
            # find the proxy barracks if we don't have a reference to it yet
            distant_barracks = self.bot.structures((UnitTypeId.BARRACKS, UnitTypeId.BARRACKSFLYING)).further_than(40, self.bot.start_location)
            if distant_barracks:
                self.proxy_barracks = distant_barracks[0]

        self.countered_enemies.clear()
        self.unit_targets.clear()
        self.uncountered_enemy_tags.clear()

    def set_uncountered_enemy_tags(self):
        countered_tags = self.countered_enemies.tags
        self.uncountered_enemy_tags = self.bot.all_enemy_units.tags - countered_tags

    def set_active(self, tactic: Tactic, value: bool):
        if value and not self.last_values[tactic]:
            LogHelper.add_log(f"starting tactic {tactic}")
        self.last_values[tactic] = value

    def is_active(self, tactic: Tactic) -> bool:
        new_value = False
        previous_value = self.last_values.get(tactic, False)

        if self.last_updates[tactic] == self.bot.state.game_loop:
            # this can cause a delay in the tactic state updating
            # e.g. proxy_barracks is checked at the start of the step and then enemy_builds_detected is updated
            new_value = previous_value
        elif tactic == Tactic.ANTI_AIR:
            anti_air_builds = {BuildType.BATTLECRUISER, BuildType.BATTLECRUISER_RUSH, BuildType.STARGATE, BuildType.SPIRE, BuildType.EARLY_STARGATE, BuildType.MULTIPLE_STARPORTS, BuildType.FLEET_BEACON}
            new_value = not anti_air_builds.isdisjoint(self.intel.enemy_builds_detected.keys())
        elif tactic == Tactic.BANSHEE_HARASS:
            new_value = self.bot.time > 120 and self.bot.structures(UnitTypeId.STARPORT).ready.exists 
        elif tactic == Tactic.PROXY_BARRACKS:
            if MapSpecifics.bad_for_proxy(self.bot) \
                or self.intel.enemy_race == Race.Zerg \
                or BuildType.EARLY_EXPANSION not in self.intel.enemy_builds_detected:
                new_value = False
            elif self.intel.number_seen(UnitTypeId.BARRACKS) < 4 and not self._enemy_has_marine_counters():
                if self.bot.time < 85 or previous_value and self.bot.time < 180:
                    # start the proxy
                    new_value = True
                elif previous_value and self.proxy_barracks:
                    # keep it going if it's working
                    required_ratio = 1.1 if self.bot.time < 240 else 3
                    new_value = self.intel.army_ratio >= required_ratio
        elif tactic == Tactic.RUSH_DEFENSE:
            new_value = (
                self.bot.time < 240
                and BuildType.RUSH in self.intel.enemy_builds_detected
                and BuildType.CANNON_RUSH not in self.intel.enemy_builds_detected
            )
        elif tactic == Tactic.ABORT_ALL_BUILDS:
            new_value = previous_value and self.bot.time < 150
        elif tactic == Tactic.WORKER_RUSH_DEFENCE:
            new_value = (
                BuildType.WORKER_RUSH in self.intel.enemy_builds_detected
                and (self.bot.time < 150 or self.bot.units.exclude_type(UnitTypeId.SCV).amount < 3 or self.bot.units(UnitTypeId.SCV).amount == 0)
            )
        elif tactic == Tactic.WORKER_RUSH_COUNTER_ATTACK:
            new_value = (
                BuildType.WORKER_RUSH in self.intel.enemy_builds_detected
                and not self.is_active(Tactic.WORKER_RUSH_DEFENCE)
                and self.bot.time > 100
                and self.intel.number_seen([UnitTypeId.STALKER, UnitTypeId.ROACH, UnitTypeId.SIEGETANK, UnitTypeId.SIEGETANKSIEGED, UnitTypeId.CYCLONE]) == 0
                and self.enemy.get_total_count_of_type_seen([UnitTypeId.SCV, UnitTypeId.PROBE, UnitTypeId.DRONE]) >= 10
            )
        elif tactic == Tactic.WALL_IS_BUILT:
            new_value = (
                self.bot.structures(
                    (UnitTypeId.SUPPLYDEPOT, UnitTypeId.SUPPLYDEPOTLOWERED, UnitTypeId.BARRACKS)
                ).closer_than(
                    4, self.bot.main_base_ramp.top_center
                ).amount >= 3
            ) or self.bot.time > 240
        elif tactic == Tactic.HIDDEN_ENEMIES:
            new_value = previous_value or self.bot.enemy_units.filter(lambda unit: unit.is_cloaked or unit.is_burrowed).amount > 0
        else:
            new_value = previous_value

        if not new_value and previous_value:
            LogHelper.add_log(f"ending tactic {tactic}")

        self.last_values[tactic] = new_value
        self.last_updates[tactic] = self.bot.state.game_loop

        return new_value

    # units that hard-counter early marines in small numbers
    MARINE_COUNTER_TYPES = {
        UnitTypeId.STALKER,
        UnitTypeId.MARAUDER, UnitTypeId.SIEGETANK, UnitTypeId.CYCLONE, UnitTypeId.HELLION,
        UnitTypeId.ROACH, UnitTypeId.HYDRALISK,
    }

    def _enemy_has_marine_counters(self) -> bool:
        """Check if the enemy has units that hard-counter early marines."""
        enemy_army = self.enemy.get_army()
        return enemy_army.of_type(self.MARINE_COUNTER_TYPES).exists