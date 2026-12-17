from __future__ import annotations

# import math
from loguru import logger
from typing import Dict, List, Set, Tuple

from cython_extensions.general_utils import cy_in_pathing_grid_burny
from cython_extensions.geometry import (
    cy_distance_to,
    cy_distance_to_squared,
    cy_towards,
)
from cython_extensions.units_utils import cy_center, cy_closer_than, cy_closest_to
from sc2.bot_ai import BotAI
from sc2.data import Race
from sc2.ids.ability_id import AbilityId
from sc2.ids.buff_id import BuffId
from sc2.ids.effect_id import EffectId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

from bottato.enums import (
    CustomEffectTargetArea,
    CustomEffectType,
    Tactic,
    UnitMicroType,
)
from bottato.log_helper import LogHelper
from bottato.magic_numbers import MagicNumbers as MN
from bottato.map_specifics import MapSpecifics
from bottato.micro.custom_effect import CustomEffect
from bottato.mixins import GeometryMixin, timed, timed_async
from bottato.tactics import Tactics
from bottato.unit_reference_helper import UnitReferenceHelper
from bottato.unit_types import UnitTypes


class BaseUnitMicro(GeometryMixin):
    # move towards enemies if over attack_health and retreat if under retreat_health
    attack_health: float = 0.7
    # same as above but applied when harassing which prioritizes staying alive
    harass_attack_health: float = 0.8
    harass_retreat_health: float = 0.6
    time_in_frames_to_attack: float = 0.25 * 22.4

    # static data sets for sharing between micros. reference with BaseUnitMicro.some_set instead of self.some_set
    scout_tags: set[int] = set()
    harass_tags: set[int] = set()
    healing_unit_tags: set[int] = set()
    tanks_being_retreated_to: Dict[int, float] = {}
    tanks_being_retreated_to_prev_frame: Dict[int, float] = {}
    harass_location_reached_tags: set[int] = set()
    repairer_tags: set[int] = set()
    repairer_tags_prev_frame: set[int] = set()
    repairers_by_target: Dict[int, List[int]] = {}  # target unit tag -> list of assigned repairer tags
    repairers_by_target_prev_frame: Dict[int, List[int]] = {}
    depots_raised_for_tank_passage: set[int] = set()  # depot tags raised to let tanks pass
    custom_effects_to_avoid: List[CustomEffect] = []  # position, time, radius, duration
    healing_shrines: Units | None = None
    flyer_healing_shrines: Units | None = None

    damaging_effects = [
        EffectId.PSISTORMPERSISTENT,
        # EffectId.GUARDIANSHIELDPERSISTENT,
        # EffectId.TEMPORALFIELDGROWINGBUBBLECREATEPERSISTENT,
        # EffectId.TEMPORALFIELDAFTERBUBBLECREATEPERSISTENT,
        EffectId.THERMALLANCESFORWARD,
        # EffectId.SCANNERSWEEP,
        EffectId.NUKEPERSISTENT,
        EffectId.LIBERATORTARGETMORPHDELAYPERSISTENT,
        EffectId.LIBERATORTARGETMORPHPERSISTENT,
        EffectId.BLINDINGCLOUDCP,
        EffectId.RAVAGERCORROSIVEBILECP,
        EffectId.LURKERMP,
        'KD8CHARGE',
    ]
    def __init__(self, tactics: Tactics):
        self.tactics: Tactics = tactics
        self.bot: BotAI = tactics.bot

    @property
    def retreat_health(self) -> float:
        return 0.5

    @staticmethod
    def reset_tag_sets():
        BaseUnitMicro.tanks_being_retreated_to_prev_frame = BaseUnitMicro.tanks_being_retreated_to
        BaseUnitMicro.tanks_being_retreated_to = {}
        BaseUnitMicro.repairer_tags_prev_frame = BaseUnitMicro.repairer_tags
        BaseUnitMicro.repairer_tags = set()
        BaseUnitMicro.repairers_by_target_prev_frame = BaseUnitMicro.repairers_by_target
        BaseUnitMicro.repairers_by_target = {}

    ###########################################################################
    # meta actions - used by non-micro classes to order units
    ###########################################################################        

    @timed_async
    async def move(self, unit: Unit, target: Point2, force_move: bool = False, previous_position: Point2 | None = None) -> UnitMicroType:
        if unit.age > 0:
            LogHelper.log_to_db("stale unit micro", f"{unit}")
            return UnitMicroType.NONE
        if unit.tag in BaseUnitMicro.scout_tags:
            BaseUnitMicro.scout_tags.remove(unit.tag)
        elif unit.tag in BaseUnitMicro.harass_tags:
            BaseUnitMicro.harass_tags.remove(unit.tag)
        attack_health = self.attack_health
            
        if unit.tag in self.bot.unit_tags_received_action:
            return UnitMicroType.NONE
        
        force_move = self._override_force_move(unit, force_move)

        target = await self._get_override_target_for_repair(unit, target)
        action_taken: UnitMicroType = self._avoid_effects(unit, force_move)
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._use_ability(unit, target, force_move=force_move)
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._move_to_repairer(unit)
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._attack_something(unit, health_threshold=attack_health, move_position=target, force_move=force_move)
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._retreat(unit, health_threshold=self.retreat_health)
        if action_taken == UnitMicroType.NONE:
            action_taken = self._move_unit(unit, target, previous_position)
        return action_taken

    @timed_async
    async def harass(self, unit: Unit, target: Point2, force_move: bool = False, previous_position: Point2 | None = None) -> UnitMicroType:
        BaseUnitMicro.harass_tags.add(unit.tag)
        if unit.tag not in BaseUnitMicro.harass_location_reached_tags:
            if unit.position.manhattan_distance(target) < 10:
                BaseUnitMicro.harass_location_reached_tags.add(unit.tag)
        attack_health = self.attack_health
            
        if unit.tag in self.bot.unit_tags_received_action:
            return UnitMicroType.NONE

        target = await self._get_override_target_for_repair(unit, target)
        action_taken: UnitMicroType = self._avoid_effects(unit, force_move)
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._use_ability(unit, target, force_move=force_move)
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._move_to_repairer(unit)
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._harass_attack_something(unit, health_threshold=attack_health, harass_location=target, force_move=force_move)
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._harass_retreat(unit, health_threshold=self.harass_retreat_health, harass_location=target)
        if action_taken == UnitMicroType.NONE:
            action_taken = self._harass_move_unit(unit, target, previous_position)
        return action_taken

    @timed_async
    async def scout(self, unit: Unit, scouting_location: Point2) -> UnitMicroType:
        BaseUnitMicro.scout_tags.add(unit.tag)
        if unit.tag in self.bot.unit_tags_received_action:
            return UnitMicroType.NONE
        logger.debug(f"scout {unit} health {unit.health}/{unit.health_max} ({unit.health_percentage}) health")

        scouting_location = await self._get_override_target_for_repair(unit, scouting_location)
        action_taken: UnitMicroType = self._avoid_effects(unit, False)
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._retreat(unit, health_threshold=0.95)
        if action_taken == UnitMicroType.NONE:
            if unit.type_id == UnitTypeId.VIKINGFIGHTER:
                action_taken = await self._attack_something(unit, health_threshold=1.0, move_position=scouting_location)
        if action_taken == UnitMicroType.NONE:
            logger.debug(f"scout {unit} moving to updated assignment {scouting_location}")
            position = scouting_location
            if not unit.is_structure:
                position = self.tactics.map.get_pathable_position(scouting_location, unit)
            unit.move(position)
            action_taken = UnitMicroType.MOVE
        return action_taken

    @timed_async
    async def repair(self, unit: Unit, target: Unit) -> UnitMicroType:
        BaseUnitMicro.repairer_tags.add(unit.tag)
        if unit.tag in self.bot.unit_tags_received_action:
            return UnitMicroType.NONE
        distance_sq = unit.distance_to_squared(target)
        self.add_repairer_for_unit(target, unit)
        action_taken: UnitMicroType = self._avoid_effects(unit, force_move=False)
        if action_taken == UnitMicroType.NONE:
            if target.type_id in (UnitTypeId.BUNKER, UnitTypeId.PLANETARYFORTRESS, UnitTypeId.MISSILETURRET, UnitTypeId.SIEGETANKSIEGED) \
                    and (distance_sq < 25 or distance_sq < self.closest_distance_squared(unit, self.bot.enemy_units)):
                # repair defensive structures regardless of risk
                unit.repair(target)
                action_taken = UnitMicroType.REPAIR
        if action_taken == UnitMicroType.NONE:
            if target.type_id in (UnitTypeId.SUPPLYDEPOT, UnitTypeId.SUPPLYDEPOTLOWERED, UnitTypeId.BUNKER, UnitTypeId.BARRACKS) \
                    and self.bot.time < 360 and cy_distance_to_squared(target.position, self.bot.main_base_ramp.top_center) < 25:
                # keep ramp wall repaired early game
                unit.repair(target)
                action_taken = UnitMicroType.REPAIR
        if action_taken == UnitMicroType.NONE:
            if self._retreat_to_better_unit(unit, can_attack=True):
                action_taken = UnitMicroType.RETREAT
        if action_taken == UnitMicroType.NONE:
            action_taken = await self._retreat(unit, health_threshold=0.5)
        if action_taken == UnitMicroType.NONE and not target.is_structure:
            # Don't approach a repair target if enemies are nearby — repairers
            # were taking heavy losses by walking into dangerous positions.
            # Use a generous 8-unit buffer around the target position.
            threats_at_target = Units(
                cy_closer_than(self.bot.enemy_units, 8, target.position), bot_object=self.bot
            )
            if threats_at_target:
                _, retreat_position = await self._get_retreat_destination(unit, threats_at_target)
                unit.move(retreat_position)
                action_taken = UnitMicroType.RETREAT
        if action_taken == UnitMicroType.NONE:
            if not target.is_structure and cy_distance_to(unit.position, target.position) > unit.radius + target.radius + 0.5:
                # sometimes they get in a weird state where they run from the target
                unit.move(target.position)
                action_taken = UnitMicroType.MOVE
            else:
                unit.repair(target)
                action_taken = UnitMicroType.REPAIR
        return action_taken

    ###########################################################################
    # main actions - iterated through by meta actions
    ###########################################################################
    fixed_radius: Dict[EffectId | str, float] = {
        EffectId.PSISTORMPERSISTENT: 2,
        EffectId.GUARDIANSHIELDPERSISTENT: 4.5,
        EffectId.SCANNERSWEEP: 13,
        EffectId.NUKEPERSISTENT: 13,
    }
    @staticmethod
    def add_custom_effect(type: CustomEffectType,
                          target_area: CustomEffectTargetArea,
                          position: Unit | Point2, radius: float,
                          start_time: float, duration: float):
        for effect in BaseUnitMicro.custom_effects_to_avoid:
            if effect.position.position == position.position and effect.radius == radius:
                effect.start_time = start_time
                # don't add duplicates
                return
        BaseUnitMicro.custom_effects_to_avoid.append(
            CustomEffect(type, target_area, position, radius, start_time, duration))

    @timed
    def _avoid_effects(self, unit: Unit, force_move: bool) -> UnitMicroType:
        # avoid damaging effects
        effects_to_avoid = []
        # built-in-effects
        furthest_effect_to_avoid_distance = 0.0
        for effect in self.bot.state.effects:
            if effect.id not in self.damaging_effects:
                continue
            if effect.id == EffectId.RAVAGERCORROSIVEBILECP:
                for position in effect.positions:
                    # bile lands a second after effect disappears so replace with custom effect
                    self.add_custom_effect(CustomEffectType.ENEMY_EFFECT,
                                           CustomEffectTargetArea.BOTH,
                                           position=position,
                                           radius=effect.radius,
                                           start_time=self.bot.time,
                                           duration=1.0)
            if effect.id in (EffectId.LIBERATORTARGETMORPHDELAYPERSISTENT, EffectId.LIBERATORTARGETMORPHPERSISTENT):
                if effect.is_mine or unit.is_flying:
                    continue
            effect_radius = self.fixed_radius.get(effect.id, effect.radius)
            safe_distance = (effect_radius + unit.radius + MN.AVOID_EFFECT_BUFFER) ** 2
            for position in effect.positions:
                effect_distance = unit.position._distance_squared(position)
                if effect_distance < safe_distance:
                    effects_to_avoid.append(position)
                    if effect_distance > furthest_effect_to_avoid_distance:
                        furthest_effect_to_avoid_distance = effect_distance
        # custom effects
        i = len(BaseUnitMicro.custom_effects_to_avoid) - 1
        while i >= 0:
            effect = BaseUnitMicro.custom_effects_to_avoid[i]
            if self.bot.time - effect.start_time > effect.duration:
                BaseUnitMicro.custom_effects_to_avoid.pop(i)
            else:
                if (effect.target_area == CustomEffectTargetArea.AIR and not unit.is_flying
                    or effect.target_area == CustomEffectTargetArea.GROUND and unit.is_flying):
                    i -= 1
                    continue
                if effect.type == CustomEffectType.ENEMY_EFFECT and effect.position == unit:
                    # enemy effect is attached to this unit so can't avoid it
                    i -= 1
                    continue
                effect_position = effect.position.position
                safe_distance = (effect.radius + unit.radius + MN.AVOID_EFFECT_BUFFER) ** 2
                unit_distance = unit.position._distance_squared(effect_position)
                if unit_distance < safe_distance:
                    effects_to_avoid.append(effect_position)
            i -= 1
        # avoid all nearby
        if effects_to_avoid:
            move_away_from_position = effects_to_avoid[0]
            if furthest_effect_to_avoid_distance < 1:
                # near center of effect so can run in any direction, so run away from closest threat if any
                threats = self.tactics.enemy.threats_to_friendly_unit(unit, attack_range_buffer=3)
                if threats:
                    closest_threat = cy_closest_to(unit.position, self.tactics.enemy.threats_to_friendly_unit(unit, attack_range_buffer=3))
                    move_away_from_position = closest_threat.position
            else:
                number_of_effects = len(effects_to_avoid)
                if number_of_effects > 1:
                    average_x = sum(p.x for p in effects_to_avoid) / number_of_effects
                    average_y = sum(p.y for p in effects_to_avoid) / number_of_effects
                    average_position = Point2((average_x, average_y))
                    if unit.position != average_position:
                        move_away_from_position = average_position
            new_position = Point2(cy_towards(unit.position, move_away_from_position, -2))
            unit.move(new_position)
            return UnitMicroType.AVOID_EFFECTS
        return UnitMicroType.NONE

    last_targets_update_time: float = 0.0
    valid_targets: Units | None = None
    @timed_async
    async def _use_ability(self, unit: Unit, target: Point2, force_move: bool = False) -> UnitMicroType:
        return UnitMicroType.NONE
    
    @timed_async
    async def _move_to_repairer(self, unit: Unit) -> UnitMicroType:
        if unit.health_percentage < 1.0 and (unit.weapon_cooldown == 0.0 or unit.weapon_cooldown > self.time_in_frames_to_attack):
            healing_shrines = await self.get_healing_shrines(unit)
            if healing_shrines:
                closest_shrine = cy_closest_to(unit.position, healing_shrines)
                if closest_shrine and cy_distance_to_squared(unit.position, closest_shrine.position) < 25:  # 5^2
                    # stay in shrine until fully healed
                    unit.move(closest_shrine.position)
                    return UnitMicroType.MOVE
        if unit.tag in BaseUnitMicro.repairers_by_target_prev_frame and unit.health_percentage < 1.0 and self.bot.minerals > 15:
            # healthy units check for targets nearby and don't waste time getting repaired if there are
            if unit.health_percentage > 0.8:
                target = self._get_attack_target(unit, self.bot.enemy_units, bonus_distance=7, require_in_range_target=True)
                if target:
                    return UnitMicroType.NONE
            # infantry prioritize diving enemy siege tanks over getting repaired
            if unit.type_id in (UnitTypeId.MARINE, UnitTypeId.MARAUDER):
                enemy_siege_tanks = self.bot.enemy_units(UnitTypeId.SIEGETANKSIEGED)
                if enemy_siege_tanks and cy_closer_than(enemy_siege_tanks, 6, unit.position):
                    return UnitMicroType.NONE
            repairer_tags = BaseUnitMicro.repairers_by_target_prev_frame[unit.tag]
            repairers = self.bot.workers.filter(lambda w: w.tag in repairer_tags) + await self.get_healing_shrines(unit)
            threats = self.tactics.enemy.threats_to_friendly_unit(unit, attack_range_buffer=3, first_only=True)
            if threats:
                repairers = repairers.further_than(5, unit)
            closest_repairer = cy_closest_to(unit.position, repairers) if repairers else None
            if closest_repairer and 1 < closest_repairer.distance_to_squared(unit) < 16:
                unit.move(closest_repairer)
                return UnitMicroType.MOVE
        return UnitMicroType.NONE

    @timed_async
    async def _attack_something(self, unit: Unit, health_threshold: float, move_position: Point2, force_move: bool = False) -> UnitMicroType:
        # attack best target in range or move towards best target if none in range
        if unit.tag in self.bot.unit_tags_received_action:
            return UnitMicroType.ATTACK
        
        if not UnitTypes.can_attack(unit):
            return UnitMicroType.NONE

        # below retreat_health: do nothing
        if unit.health_percentage < self.retreat_health:
            return UnitMicroType.NONE

        if self.last_targets_update_time != self.bot.time:
            self.last_targets_update_time = self.bot.time
            self.valid_targets = self.tactics.enemy.fresh_units.filter(
                lambda u: self.tactics.enemy.can_be_attacked(u, self.tactics.enemy.get_recent_enemies()) and u.armor < 10 and u.buffs.isdisjoint({BuffId.NEURALPARASITE, BuffId.TAKENDAMAGE})
                ) + self.bot.enemy_structures

        if not self.valid_targets:
            return UnitMicroType.NONE
        nearby_enemies = Units(sorted(cy_closer_than(self.valid_targets, 20, unit.position), key=lambda u: u.health + u.shield), bot_object=self.bot)
        if not nearby_enemies:
            return UnitMicroType.NONE
        
        # attack enemy in range
        can_attack = unit.weapon_cooldown <= self.time_in_frames_to_attack
        if can_attack:
            # prioritize attacking enemies that are in range of sieged tanks
            # should help with buffering for tanks
            if unit.type_id in (UnitTypeId.MARINE, UnitTypeId.MARAUDER):
                nearby_sieged_tanks = self.bot.units(UnitTypeId.SIEGETANKSIEGED)
                nearby_tanks = self.units_closer_than(unit.position, nearby_sieged_tanks, 6, self.bot) if nearby_sieged_tanks else []
                if nearby_tanks:
                    priority_targets = self.members_closer_than(nearby_sieged_tanks, nearby_enemies, 13, self.bot)
                    if priority_targets:
                        target = self._get_attack_target(unit, priority_targets)
                        if target:
                            unit.attack(target)
                            return UnitMicroType.ATTACK
            micro_taken = await self._kite(unit, nearby_enemies, force_move=force_move)
            if micro_taken != UnitMicroType.NONE:
                return micro_taken
        
        # retreat towards better counter for threats
        if self._retreat_to_better_unit(unit, can_attack):
            return UnitMicroType.RETREAT

        if force_move:
            return UnitMicroType.NONE

        # infantry prioritize attacking nearby enemy siege tanks
        # better to die attacking than retreating
        if unit.type_id in (UnitTypeId.MARINE, UnitTypeId.MARAUDER):
            enemy_siege_tanks = nearby_enemies(UnitTypeId.SIEGETANKSIEGED)
            nearby_tanks = cy_closer_than(enemy_siege_tanks, 6, unit.position) if enemy_siege_tanks else []
            if nearby_tanks:
                nearby_tanks.sort(key=lambda t: t.health + t.shield)
                nearby_tanks = Units(nearby_tanks, bot_object=self.bot)
                return await self._kite(unit, nearby_tanks, force_move=force_move)

        # below attack_health: if threats and no target in range, do nothing (retreat)
        if unit.health_percentage < health_threshold:
            if self.tactics.enemy.threats_to_friendly_unit(unit, attack_range_buffer=6, first_only=True):
                return UnitMicroType.NONE

        # venture out a bit further to attack
        if can_attack:
            if move_position is not None and move_position.manhattan_distance(unit.position) < 20:
                micro_taken = await self._kite(unit, nearby_enemies)
                if micro_taken != UnitMicroType.NONE:
                    return micro_taken
        elif self.valid_targets:
            return await self._kite(unit, self.valid_targets)

        return UnitMicroType.NONE
    @timed_async
    async def _harass_attack_something(self, unit: Unit, health_threshold: float, harass_location: Point2, force_move: bool = False) -> UnitMicroType:
        return await self._attack_something(unit, health_threshold, harass_location, force_move)

    @timed_async
    async def _retreat(self, unit: Unit, health_threshold: float) -> UnitMicroType:
        # below retreat_health: always retreat
        # below attack_health: retreat if threats
        # above attack_health: do nothing
        if unit.tag in self.bot.unit_tags_received_action:
            return UnitMicroType.NONE
        
        if unit.type_id == UnitTypeId.SCV and self.tactics.is_active(Tactic.WORKER_RUSH_DEFENCE):
            # workers will be hurt but they need to mine instead of retreating
            return UnitMicroType.NONE
        
        threats = self.tactics.enemy.threats_to_friendly_unit(unit, attack_range_buffer=4)
        # normally the retreat threshold is lower than the attack, but a custom retreat threshold could be passed that is higher
        is_below_attack_health = unit.health_percentage < self.attack_health
        is_below_retreat_health = unit.health_percentage < health_threshold
        if unit.type_id == UnitTypeId.SCV and threats(UnitTypes.OFFENSIVE_STRUCTURE_TYPES):
            is_below_attack_health = True
        if not is_below_attack_health and threats:
            if not unit.health_max:
                # rare weirdness
                return UnitMicroType.NONE
            attack_threshold = unit.health_max * self.attack_health
            retreat_threshold = unit.health_max * health_threshold
            lower_threshold = min(attack_threshold, retreat_threshold)
            current_health = unit.health
            for threat in threats:
                current_health -= threat.calculate_damage_vs_target(unit)[0]
                if current_health < attack_threshold:
                    is_below_attack_health = True
                if current_health < retreat_threshold:
                    is_below_retreat_health = True
                if current_health < lower_threshold:
                    break

        # healthy: do nothing
        if not is_below_attack_health and not is_below_retreat_health:
            return UnitMicroType.NONE

        # below attack_health: retreat if threats
        # below retreat_health: always retreat
        if threats or is_below_retreat_health:
            ultimate_destination, retreat_position = await self._get_retreat_destination(unit, threats)
            if unit.is_constructing_scv:
                unit(AbilityId.HALT)
            elif isinstance(ultimate_destination, Unit) and ultimate_destination.type_id == UnitTypeId.SCV and unit.type_id == UnitTypeId.SCV and ultimate_destination.health_percentage < 1.0:
                unit.repair(ultimate_destination)
            else:
                unit.move(retreat_position)
            return UnitMicroType.RETREAT

        return UnitMicroType.NONE
    
    @timed_async
    async def _harass_retreat(self, unit: Unit, health_threshold: float, harass_location: Point2) -> UnitMicroType:
        return await self._retreat(unit, health_threshold)

    def _move_unit(self, unit: Unit, target: Point2, previous_position: Point2 | None = None) -> UnitMicroType:
        position_to_compare = target if unit.is_moving else unit.position
        if previous_position is None or position_to_compare.manhattan_distance(previous_position) > 1.5:
            if not unit.is_structure:
                # don't break structure placement with pathing grid adjustments
                target = self.tactics.map.get_pathable_position(target, unit)
            unit.move(target)
            return UnitMicroType.MOVE
        return UnitMicroType.MOVE
    
    def _harass_move_unit(self, unit: Unit, target: Point2, previous_position: Point2 | None = None) -> UnitMicroType:
        return self._move_unit(unit, target, previous_position)

    ###########################################################################
    # utility behaviors - used by main actions
    ###########################################################################
    async def _get_override_target_for_repair(self, unit: Unit, target: Point2) -> Point2:
        if unit.health_percentage < 1.0 and not unit.is_structure:
            healing_shrines = await self.get_healing_shrines(unit)
            for shrine in healing_shrines:
                if cy_distance_to_squared(unit.position, shrine.position) < 100:
                    return shrine.position
        if unit.tag in BaseUnitMicro.repairers_by_target_prev_frame:
            if unit.health_percentage > self.retreat_health and self.member_is_closer_than(unit, self.bot.enemy_units, 15):
                # don't move to repairer if in combat and healthy
                return target
            repairers = self.bot.units.filter(lambda u: u.tag in BaseUnitMicro.repairers_by_target_prev_frame[unit.tag])
            if repairers:
                repairer = cy_closest_to(unit.position, repairers)
                return repairer.position
        
        return target
    
    async def get_healing_shrines(self, unit: Unit) -> Units:
        # cached version of get_pathable_healing_shrines
        if not unit.is_flying:
            if BaseUnitMicro.healing_shrines is None:
                BaseUnitMicro.healing_shrines = await self.get_pathable_healing_shrines(unit)
                return BaseUnitMicro.healing_shrines
            else:
                num_shrines = len(BaseUnitMicro.healing_shrines)
                if num_shrines > 0 and BaseUnitMicro.healing_shrines[0].age > 0:
                    BaseUnitMicro.healing_shrines = UnitReferenceHelper.get_updated_units(BaseUnitMicro.healing_shrines)
                    if len(BaseUnitMicro.healing_shrines) != num_shrines:
                        # visibility change causes a tag to change so re-query
                        BaseUnitMicro.healing_shrines = await self.get_pathable_healing_shrines(unit)
                return BaseUnitMicro.healing_shrines
        else:
            if BaseUnitMicro.flyer_healing_shrines is None:
                BaseUnitMicro.flyer_healing_shrines = await self.get_pathable_healing_shrines(unit)
                return BaseUnitMicro.flyer_healing_shrines
            else:
                num_shrines = len(BaseUnitMicro.flyer_healing_shrines)
                if num_shrines > 0 and BaseUnitMicro.flyer_healing_shrines[0].age > 0:
                    BaseUnitMicro.flyer_healing_shrines = UnitReferenceHelper.get_updated_units(BaseUnitMicro.flyer_healing_shrines)
                    if len(BaseUnitMicro.flyer_healing_shrines) != num_shrines:
                        # visibility change causes a tag to change so re-query
                        BaseUnitMicro.flyer_healing_shrines = await self.get_pathable_healing_shrines(unit)
                return BaseUnitMicro.flyer_healing_shrines
        
    async def get_pathable_healing_shrines(self, unit: Unit) -> Units:
        if unit.is_flying:
            if MapSpecifics.has_air_healing_shrines(self.bot):
                return self.bot.destructables(UnitTypeId.XELNAGAHEALINGSHRINE)
        elif MapSpecifics.has_ground_healing_shrines(self.bot):
            return self.bot.destructables(UnitTypeId.XELNAGAHEALINGSHRINE)
        return Units([], bot_object=self.bot)
    
    def add_repairer_for_unit(self, unit: Unit, repairer: Unit):
        BaseUnitMicro.repairers_by_target.setdefault(unit.tag, []).append(repairer.tag)

    def _override_force_move(self, unit: Unit, force_move: bool) -> bool:
        if not force_move:
            return force_move
        if unit.type_id in (UnitTypeId.MARINE, UnitTypeId.MARAUDER, UnitTypeId.MEDIVAC):
            if cy_closer_than(self.bot.units.of_type(UnitTypeId.SIEGETANKSIEGED), 15, unit.position):
                # don't force move if there are sieged tanks to defend
                return False
        return force_move

    previous_targets: Dict[int, int] = {}
    buffs_to_ignore: set[BuffId] = {BuffId.NEURALPARASITE, BuffId.TAKENDAMAGE}
    @timed
    def _get_attack_target(self, unit: Unit, nearby_enemies: Units, bonus_distance: float = 0, require_in_range_target: bool = False) -> Unit | None:
        if unit.tag in self.tactics.unit_targets:
            nearby_enemies = self.tactics.unit_targets[unit.tag]
        elif len(self.tactics.uncountered_enemy_tags) > 0:
            nearby_enemies = nearby_enemies.filter(lambda u: u.tag in self.tactics.uncountered_enemy_tags)
        valid_targets = nearby_enemies.filter(lambda u: UnitTypes.can_attack_target(unit, u) and u.type_id not in UnitTypes.NON_TARGETS and u.buffs.isdisjoint(self.buffs_to_ignore))
        if require_in_range_target:
            bonus_distance = 0
            if not unit.is_flying:
                unit_height = self.bot.get_terrain_height(unit.position)
                valid_targets = valid_targets.filter(
                    lambda u: self.bot.get_terrain_height(u.position) <= unit_height or self.bot.is_visible(u)
                )
        # don't chase stalkers with marines without stimpack
        if unit.type_id == UnitTypeId.MARINE and self.tactics.intel.enemy_race == Race.Protoss and UpgradeId.STIMPACK not in self.bot.state.upgrades:
            valid_targets = valid_targets.filter(lambda u: u.type_id != UnitTypeId.STALKER or self.member_is_closer_than(u, self.bot.structures, 10))
        if not valid_targets:
            return None

        # ignore gas buildings unless they're the only thing left
        non_gas_buildings = valid_targets.exclude_type(UnitTypes.GAS_STRUCTURE_TYPES)
        if len(non_gas_buildings) > 0:
            valid_targets = non_gas_buildings

        previous_target = None
        try:
            previous_target = UnitReferenceHelper.get_updated_unit_by_tag(self.previous_targets[unit.tag]) if unit.tag in self.previous_targets else None
        except UnitReferenceHelper.UnitNotFound:
            pass
        previous_still_in_range = previous_target and previous_target in valid_targets and self.tactics.enemy.in_attack_range(unit, Units([previous_target], bot_object=self.bot), bonus_distance)

        closest_target = cy_closest_to(unit.position, valid_targets)
        closest_distance = max(cy_distance_to(unit.position, closest_target.position), UnitTypes.range(unit))
        # look beyond closest enemy for priority targets
        extra_distance = 10 if closest_target.is_structure else 3
        almost_closest_enemies = Units(cy_closer_than(valid_targets, closest_distance + extra_distance, unit.position), bot_object=self.bot)

        priority_targets = almost_closest_enemies.filter(lambda u: u.type_id in UnitTypes.get_priority_target_types(unit))
        if priority_targets:
            if previous_target in priority_targets and previous_still_in_range:
                return previous_target
            in_range = self.tactics.enemy.in_attack_range(unit, priority_targets, bonus_distance, first_only=True)
            if in_range:
                self.previous_targets[unit.tag] = in_range.first.tag
                return in_range.first

        # for non-priority targets, only look 1 distance beyond closest enemy
        almost_closest_enemies = Units(cy_closer_than(almost_closest_enemies, closest_distance + 1, unit.position), bot_object=self.bot)
        offensive_targets = almost_closest_enemies.filter(lambda u: UnitTypes.can_attack(u))
        if offensive_targets:
            if previous_target in offensive_targets and previous_still_in_range:
                return previous_target
            threat_in_range = self.tactics.enemy.threat_in_attack_range(unit, offensive_targets, bonus_distance, first_only=True)
            if threat_in_range:
                self.previous_targets[unit.tag] = threat_in_range.first.tag
                return threat_in_range.first
            in_range = self.tactics.enemy.in_attack_range(unit, offensive_targets, bonus_distance, first_only=True)
            if in_range:
                self.previous_targets[unit.tag] = in_range.first.tag
                return in_range.first

        # targets that can't attack you
        passive_targets = almost_closest_enemies.filter(lambda u: not UnitTypes.can_attack(u))
        if passive_targets:
            if previous_target in passive_targets and previous_still_in_range:
                return previous_target
            in_range = self.tactics.enemy.in_attack_range(unit, passive_targets, bonus_distance, first_only=True)
            if in_range:
                self.previous_targets[unit.tag] = in_range.first.tag
                return in_range.first

        # nothing in range, attack closest
        return None if require_in_range_target else closest_target

    async def _kite(self, unit: Unit, targets: Units | Unit, force_move: bool = False) -> UnitMicroType:
        if isinstance(targets, Unit):
            targets = Units([targets], bot_object=self.bot)
        threats_to_avoid = Units([], bot_object=self.bot)
        workers_to_avoid = Units([], bot_object=self.bot)
        can_attack = unit.weapon_cooldown < self.time_in_frames_to_attack

        if unit.movement_speed > 0:
            # keep distance from zerg structures that spawn broodlings on death
            if self.tactics.intel.enemy_race == Race.Zerg and not unit.is_flying:
                for target in targets:
                    if not target.is_structure:
                        continue
                    threat_distance = cy_distance_to(unit.position, target.position)
                    desired_distance = self._get_desired_attack_range(unit, target)
                    if threat_distance < desired_distance:
                        threats_to_avoid.append(target)

            threats = self.tactics.enemy.threats_to_friendly_unit(unit, attack_range_buffer=3)
            for threat in threats:
                attack_range = UnitTypes.range_vs_target(unit, threat)
                threat_range = UnitTypes.range_vs_target(threat, unit)
                threat_distance = self.distance(unit, threat)

                # secure kills on units that are one-hit from death
                if can_attack and threat_distance <= attack_range and threat.health + threat.shield <= unit.calculate_damage_vs_target(threat)[0]:
                    unit.attack(threat)
                    return UnitMicroType.ATTACK

                if threat_range > 0:
                    desired_distance = self._get_desired_attack_range(unit, threat)
                    if threat_distance < desired_distance:
                        if threat.type_id in UnitTypes.WORKER_TYPES:
                            workers_to_avoid.append(threat)
                        else:
                            threats_to_avoid.append(threat)

        # if the only threats are detectors, then they aren't threats
        if threats_to_avoid.exclude_type(UnitTypes.NON_THREAT_DETECTORS).amount == 0:
            threats_to_avoid.clear()

        targets.sort(key=lambda t: t.health + t.shield)
        bonus_distance = 0.0 if can_attack else 3.0
        target: Unit | None = self._get_attack_target(unit, targets, bonus_distance, require_in_range_target=can_attack)
        should_retreat = threats_to_avoid.amount > 0 or workers_to_avoid.amount > 0
        if target is None and can_attack and not should_retreat and not force_move:
            target = self._get_attack_target(unit, targets, 7.0)

        if can_attack and target:
            if cy_distance_to_squared(unit.position, target.position) <= self.tactics.enemy.get_attack_range_with_buffer_squared(unit, target, 0.0):
                self._attack(unit, target)
            else:
                # out of range of desired target, a-move in case there is something in between that can be attacked now
                unit.attack(target.position)
            return UnitMicroType.ATTACK

        if threats_to_avoid:
            _, retreat_position = await self._get_retreat_destination(unit, threats_to_avoid)
            unit.move(retreat_position)
            return UnitMicroType.RETREAT
        if workers_to_avoid:
            # stay at minimum distance from workers instead of max attack range
            worker_center = Point2(cy_center(workers_to_avoid))
            desired_distance = self._get_desired_attack_range(unit, workers_to_avoid[0])
            target_position = Point2(cy_towards(worker_center, unit.position, desired_distance))
            if self._move_to_pathable_position(unit, target_position) == UnitMicroType.NONE:
                _, retreat_position = await self._get_retreat_destination(unit, workers_to_avoid)
                unit.move(retreat_position)
            return UnitMicroType.RETREAT

        # attack on cooldown, no threats
        if target:
            desired_distance = self._get_desired_attack_range(unit, target)
            unit.move(Point2(cy_towards(target.position, unit.position, desired_distance)))
            return UnitMicroType.MOVE
        return UnitMicroType.NONE
    
    def _get_desired_attack_range(self, unit: Unit, target: Unit) -> float:
        # units don't get close enough to 5x5 structures if using actual radius of 2.5, so override with 1.5
        desired_distance: float = min(1.5, target.radius) + unit.radius

        unit_range = UnitTypes.range_vs_target(unit, target)
        target_range = UnitTypes.range_vs_target(target, unit)
 
        if self.is_structure_to_avoid(unit, target):
            desired_distance += 3.0
        elif target_range == 0:
            desired_distance = 0
        elif unit_range == 0 or target.type_id in UnitTypes.get_priority_avoidance_types(unit):
            desired_distance += target_range + 0.5
        elif target.type_id in UnitTypes.WORKER_TYPES:
            desired_distance += 3.0
        elif target.type_id in (UnitTypeId.SIEGETANK, UnitTypeId.SIEGETANKSIEGED):
            # dive on tanks
            pass
        else:
            desired_distance += min(unit_range - 0.1, max(unit_range - 1.0, target_range + 0.5))

        if target.movement_speed > unit.movement_speed:
            # if target is faster, don't get too close
            desired_distance += 1.0

        return desired_distance
    
    def is_structure_to_avoid(self, unit: Unit, target: Unit) -> bool:
        # avoid low health zerg structures that spawn broodlings
        return (not unit.is_flying
                and target.is_structure
                and target.is_visible
                and target.race == Race.Zerg
                and target.type_id not in UnitTypes.ZERG_STRUCTURES_THAT_DONT_SPAWN_BROODLINGS
                and target.health < 800)
    
    def _attack(self, unit: Unit, target: Unit) -> bool:
        if target.type_id == UnitTypeId.INTERCEPTOR:
            # interceptors can't be targeted directly
            unit.attack(target.position)
        elif target.age > 0:
            unit.move(self.tactics.map.get_pathable_position(self.tactics.enemy.predicted_positions[target.tag], unit))
        else:
            unit.attack(target)
        return True

    def _move_to_pathable_position(self, unit: Unit, position: Point2, queue: bool = False) -> UnitMicroType:
        if unit.is_flying and self.bot.in_map_bounds(position) or cy_in_pathing_grid_burny(self.bot.game_info.pathing_grid.data_numpy, position):
            unit.move(self.tactics.map.get_pathable_position(position, unit), queue=queue)
            return UnitMicroType.MOVE
        return UnitMicroType.NONE

    @timed_async
    async def _get_retreat_destination(self, unit: Unit, threats: Units | None = None) -> Tuple[Point2 | Unit, Point2]:
        ultimate_destination: Point2 | Unit | None = None

        if threats is None:
            threats = self.tactics.enemy.threats_to_friendly_unit(unit, attack_range_buffer=2)
        else:
            threats = self.tactics.enemy.threats_to(unit, threats, attack_range_buffer=2)

        healing_shrines = await self.get_healing_shrines(unit)
        if healing_shrines and unit.health_percentage < 1.0 and not unit.is_structure:
            # if near a shrine, always prefer it
            closest_shrine = cy_closest_to(unit.position, healing_shrines)
            if cy_distance_to_squared(unit.position, closest_shrine.position) < 1600 \
                    or unit.tag in BaseUnitMicro.harass_tags \
                    or unit.tag in BaseUnitMicro.scout_tags:
                ultimate_destination = closest_shrine
        
        if ultimate_destination is None and unit.health_percentage < 1.0:
            if unit.is_mechanical:
                # prefer repairers that are already assigned to this unit, unless threats are too close, then prefer repairers that aren't nearby
                # will also prefer a shrine if it's closer
                if unit.tag in BaseUnitMicro.repairers_by_target_prev_frame:
                    try:
                        repairers: Units = self.bot.units.filter(lambda w: w.tag in BaseUnitMicro.repairers_by_target_prev_frame[unit.tag])
                        if threats:
                            repairers = repairers.further_than(5, unit)
                        if repairers:
                            ultimate_destination = cy_closest_to(unit.position, repairers + healing_shrines)
                    except KeyError:
                        pass
                # no assigned repairers, expand search to all workers except scouts
                if ultimate_destination is None:
                    repairers: Units = self.bot.workers.filter(lambda w: w.tag in BaseUnitMicro.repairer_tags.union(BaseUnitMicro.repairer_tags_prev_frame))
                    if not repairers:
                        repairers = self.bot.workers.filter(lambda w: w.tag not in BaseUnitMicro.scout_tags)
                    if repairers and unit.type_id == UnitTypeId.SCV:
                        repairers = repairers.filter(lambda worker: worker.tag != unit.tag)
                    if threats:
                        repairers = repairers.further_than(5, unit)
                    if repairers:
                        ultimate_destination = cy_closest_to(unit.position, repairers + healing_shrines)
                        if ultimate_destination.position.manhattan_distance(unit.position) < 1:
                            ultimate_destination = self.tactics.map.get_pathable_position(ultimate_destination.position, unit)
            else:
                healers = self.bot.units.of_type(UnitTypeId.MEDIVAC).filter(lambda m: m.energy > 25) + healing_shrines
                if healers:
                    ultimate_destination = cy_closest_to(unit.position, healers)

        if ultimate_destination is None:
            bunkers = self.bot.structures.of_type(UnitTypeId.BUNKER)
            if bunkers:
                closest_bunker = cy_closest_to(unit.position, bunkers)
                unit_can_enter = closest_bunker.cargo_left > 0 and unit.type_id in (UnitTypeId.MARINE, UnitTypeId.MARAUDER, UnitTypeId.GHOST)
                if unit_can_enter:
                    ultimate_destination = closest_bunker
                else:
                    away_from_position = Point2(cy_center(threats)) if threats else self.bot.game_info.map_center
                    ultimate_destination = Point2(cy_towards(closest_bunker.position, away_from_position, -4))
        
        if ultimate_destination is None:
            ultimate_destination = self.bot.game_info.player_start_location

        waypoint = ultimate_destination.position
        if self.is_surrounded(unit, threats):
            waypoint = self.tactics.map.get_influence_path_waypoint(unit, ultimate_destination.position)
        elif threats:
            # run directly away from nearest if not surrounded
            closest_threat = cy_closest_to(unit.position, threats)
            waypoint = Point2(cy_towards(unit.position, closest_threat.position, -3))
            if not self._position_is_pathable(unit, waypoint):
                waypoint = self.tactics.map.get_influence_path_waypoint(unit, ultimate_destination.position)
            # waypoint = self.tactics.map.get_pathable_position(away_from_closest, unit)
        return (ultimate_destination, waypoint)
    
    def _position_is_pathable(self, unit: Unit, position: Point2) -> bool:
        if unit.is_flying and self.bot.in_map_bounds(position) or cy_in_pathing_grid_burny(self.bot.game_info.pathing_grid.data_numpy, position):
            return True
        return False

    @timed_async
    async def _retreat_to_medivac(self, unit: Unit) -> UnitMicroType:
        medivacs = self.bot.units.filter(lambda unit: unit.type_id == UnitTypeId.MEDIVAC and unit.energy > 5 and unit.cargo_used == 0)
        if medivacs:
            nearest_medivac = cy_closest_to(unit.position, medivacs)
            if unit.distance_to_squared(nearest_medivac) > 16:
                unit.move(nearest_medivac)
            else:
                _, retreat_position = await self._get_retreat_destination(unit, Units([nearest_medivac], bot_object=self.bot))
                unit.move(retreat_position)
            logger.debug(f"{unit} marine retreating to heal at {nearest_medivac} hp {unit.health_percentage}")
            BaseUnitMicro.healing_unit_tags.add(unit.tag)
        else:
            return UnitMicroType.NONE
        return UnitMicroType.RETREAT

    flying_counters: Set[UnitTypeId] = set([UnitTypeId.VIKINGFIGHTER, UnitTypeId.BUNKER, UnitTypeId.WIDOWMINEBURROWED, UnitTypeId.MISSILETURRET])
    ground_counters: Set[UnitTypeId] = set([UnitTypeId.SIEGETANKSIEGED, UnitTypeId.BUNKER, UnitTypeId.WIDOWMINEBURROWED, UnitTypeId.PLANETARYFORTRESS])
    @timed
    def _retreat_to_better_unit(self, unit: Unit, can_attack: bool) -> bool:
        if unit.movement_speed == 0:
            return False
        # retreat toward a unit that is better able to deal with whatever is threatening this unit.
        if not self.tactics.enemy.can_be_attacked(unit, self.tactics.enemy.get_recent_enemies()):
            return False

        # poke out at full health to lure enemy. only go if no nearby units are injured to promote grouping up
        if unit.health_percentage >= 0.9:
            injured_friendlies = self.bot.units.filter(lambda u: u.health_percentage < 0.9 and u.type_id in (UnitTypeId.MARINE, UnitTypeId.MARAUDER))
            if not self.member_is_closer_than(unit, injured_friendlies, 5):
                return False

        threats = self.tactics.enemy.threats_to_friendly_unit(unit, 2)
        if not threats:
            return False
        
        closest_threat = sorted(threats, key=lambda t: self.distance_squared(t, unit) - self.tactics.enemy.get_attack_range_with_buffer_squared(t, unit, 0))[0]
        closest_threat_distance_sq = self.distance_squared(closest_threat, unit)
        if closest_threat_distance_sq > 225:
            return False
        if closest_threat.type_id == UnitTypeId.SIEGETANKSIEGED and closest_threat_distance_sq < 49:
            # if enemy tank is close, dive on it instead of retreating
            return False

        types_to_retreat_to: Set[UnitTypeId] = set()
        for t in threats:
            if t.is_flying:
                types_to_retreat_to = types_to_retreat_to.union(BaseUnitMicro.flying_counters)
                break
        for t in threats:
            if not t.is_flying:
                types_to_retreat_to = types_to_retreat_to.union(BaseUnitMicro.ground_counters)
                break
        units_to_retreat_to = self.bot.units.of_type(types_to_retreat_to)
        if not units_to_retreat_to and types_to_retreat_to == {UnitTypeId.SIEGETANKSIEGED}:
            # prefer sieged
            units_to_retreat_to = self.bot.units.of_type(UnitTypeId.SIEGETANK)
        if not units_to_retreat_to:
            return False

        nearest_unit_to_retreat_to = cy_closest_to(unit.position, units_to_retreat_to)
        ally_to_enemy_distance_sq = self.distance_squared(nearest_unit_to_retreat_to, closest_threat)

        if ally_to_enemy_distance_sq < 900 and ally_to_enemy_distance_sq > self.tactics.enemy.get_attack_range_with_buffer_squared(nearest_unit_to_retreat_to, closest_threat, 0):
            optimal_distance = UnitTypes.range_vs_target(nearest_unit_to_retreat_to, closest_threat) - UnitTypes.range_vs_target(closest_threat, unit) - nearest_unit_to_retreat_to.radius + unit.radius - 1.0
            unit.move(Point2(cy_towards(nearest_unit_to_retreat_to.position, unit.position, optimal_distance)))
            if nearest_unit_to_retreat_to.type_id in (UnitTypeId.SIEGETANK, UnitTypeId.SIEGETANKSIEGED) \
                and (nearest_unit_to_retreat_to.tag not in BaseUnitMicro.tanks_being_retreated_to \
                     or ally_to_enemy_distance_sq < BaseUnitMicro.tanks_being_retreated_to[nearest_unit_to_retreat_to.tag]):
                BaseUnitMicro.tanks_being_retreated_to[nearest_unit_to_retreat_to.tag] = ally_to_enemy_distance_sq
            return True
        elif not can_attack and ally_to_enemy_distance_sq < self.distance_squared(unit, closest_threat) * 0.3:
            # defend tank if it's closer to enemy than unit
            unit.move(Point2(cy_towards(nearest_unit_to_retreat_to.position, closest_threat.position, 3)))
            if nearest_unit_to_retreat_to.tag not in BaseUnitMicro.tanks_being_retreated_to or ally_to_enemy_distance_sq < BaseUnitMicro.tanks_being_retreated_to[nearest_unit_to_retreat_to.tag]:
                BaseUnitMicro.tanks_being_retreated_to[nearest_unit_to_retreat_to.tag] = ally_to_enemy_distance_sq
            return True

        return False
    
    @timed
    def get_circle_around_position(self, unit: Unit, threat_position: Point2, destination: Point2) -> Point2:
        return self.tactics.map.get_influence_path_waypoint(unit, destination)
        # if destination == unit.position:
        #     return destination
        # if not unit.is_flying and cy_distance_to_squared(unit.position, destination) > 225:
        #     path_to_destination = self.tactics.map.get_path_points(unit.position, destination)
        #     if len(path_to_destination) > 1:
        #         for path_position in path_to_destination:
        #             distance_squared = cy_distance_to_squared(unit.position, path_position)
        #             if distance_squared > cy_distance_to_squared(threat_position, path_position):
        #                 break
        #             if distance_squared > 400 or path_position == path_to_destination[-1]:
        #                 # if no enemies along path, go to first node
        #                 return path_to_destination[1]
        # if unit.position == threat_position:
        #     return destination
        # threat_to_unit_vector = (unit.position - threat_position).normalized
        # unit_to_destination_vector = (destination - unit.position).normalized
        # if GeometryMixin.vectors_go_same_direction(threat_to_unit_vector, unit_to_destination_vector):
        #     # on same side, go directly to destination
        #     return destination
        # tangent_vector1 = Point2((-threat_to_unit_vector.y, threat_to_unit_vector.x)) * unit.movement_speed
        # tangent_vector2 = Point2((-tangent_vector1.x, -tangent_vector1.y))
        # circle_around_positions = [Point2(unit.position + tangent_vector1),
        #                             Point2(unit.position + tangent_vector2)]
        # if unit.is_flying:
        #     away_from_edge_positions = [pos for pos in circle_around_positions if self.tactics.map.get_distance_from_edge(pos, unit) > 3]
        #     if away_from_edge_positions:
        #         circle_around_positions = away_from_edge_positions
        # circle_around_positions.sort(key=lambda pos: cy_distance_to_squared(pos, destination))
        # circle_around_position = Point2(cy_towards(circle_around_positions[0], threat_position, -1))
        # return self.tactics.map.get_pathable_position(circle_around_position, unit)
