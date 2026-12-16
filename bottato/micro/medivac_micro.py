from __future__ import annotations

from cython_extensions.geometry import cy_distance_to, cy_distance_to_squared
from cython_extensions.units_utils import cy_closest_to
from sc2.ids.ability_id import AbilityId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

from bottato.enums import UnitMicroType
from bottato.micro.base_unit_micro import BaseUnitMicro
from bottato.mixins import GeometryMixin, timed, timed_async
from bottato.unit_types import UnitTypes


class MedivacMicro(BaseUnitMicro, GeometryMixin):
    heal_cost = 1
    heal_start_cost = 5
    heal_range = 4
    heal_range_sq = 16
    ability_health = 0.5
    pick_up_range = 2
    health_threshold_for_healing = 0.75

    stopped_for_healing: set[int] = set()
    unloading: set[int] = set()
    injured_bio: Units
    injured_bio_last_update: int = -1
    last_afterburner_time: dict[int, float] = {}
    units_to_pick_up: Units
    units_to_pick_up_last_update: int = -1
    units_to_pick_up_potential_damage: dict[int, float] = {}
    threat_damage: dict[UnitTypeId, float] = {}
    harassing_medivacs: dict[int, float] = {}

    # @timed_async
    # async def _use_ability(self, unit: Unit, target: Point2, health_threshold: float, force_move: bool = False) -> UnitMicroType:
        
    async def _use_ability(self, unit: Unit, target: Point2, force_move: bool = False) -> UnitMicroType:
        is_harassing = unit.tag in BaseUnitMicro.harass_tags
        if unit.cargo_used == 0 and unit.tag in self.unloading:
            self.unloading.remove(unit.tag)
        if not is_harassing and unit.cargo_used > 0 and unit.distance_to_squared(target) < 225 and self.closest_distance_squared(unit, self.bot.enemy_units) > 25:
            unit(AbilityId.UNLOADALLAT, unit)
            self.unloading.add(unit.tag)
            return UnitMicroType.USE_ABILITY

        threats = self.tactics.enemy.threats_to_friendly_unit(unit, 4)
        closest_threat = self.tactics.enemy.closest_unit_to_unit(unit, threats) if threats else None
        if closest_threat and unit.health_percentage < 0.8:
            safe_distance = UnitTypes.air_range(closest_threat) + closest_threat.radius + unit.radius + 1
            if cy_distance_to(unit.position, closest_threat.position) < safe_distance:
                return UnitMicroType.NONE

        if unit.health_percentage < self.health_threshold_for_healing:
            if threats:
                if not self.use_booster(unit) and unit.cargo_used > 0 and unit.health_percentage < 0.3:
                    unit(AbilityId.UNLOADALLAT, unit)
                    self.unloading.add(unit.tag)
                return UnitMicroType.NONE
            elif force_move:
                return UnitMicroType.NONE

        enemy_distance_to_target = self.closest_distance_squared(target, self.bot.enemy_units) if self.bot.enemy_units else 999999
        # only ferry units on retreat
        if force_move and self.bot.time > 300 and unit.cargo_left > 0 and enemy_distance_to_target > 400:
            if self.units_to_pick_up_last_update != self.bot._total_steps_iterations:
                self.units_to_pick_up_last_update = self.bot._total_steps_iterations
                self.units_to_pick_up = Units([], self.bot)
                for u in self.bot.units:
                    if u.type_id == UnitTypeId.SIEGETANKSIEGED or u.is_flying or u.movement_speed >= unit.movement_speed:
                        continue
                    u_distance_to_start = cy_distance_to_squared(u.position, self.bot.start_location)
                    u_distance_to_target = cy_distance_to_squared(u.position, target)
                    target_distance_to_start = cy_distance_to_squared(target, self.bot.start_location)
                    if 225 < u_distance_to_target < u_distance_to_start and target_distance_to_start < u_distance_to_start:
                        self.units_to_pick_up.append(u)
                self.units_to_pick_up_potential_damage.clear()
                # calculate potential damage to a medivac if it tried to pick up each unit
                if self.units_to_pick_up and self.bot.enemy_units:
                    threats = self.bot.enemy_units.filter(lambda e: UnitTypes.air_range(e) > 0)
                    for passenger in self.units_to_pick_up:
                        potential_damage = 0
                        for threat in threats:
                            if threat.type_id not in self.threat_damage:
                                self.threat_damage[threat.type_id] = threat.calculate_damage_vs_target(unit)[0]
                            if self.threat_damage[threat.type_id] <= 0:
                                continue
                            if cy_distance_to(threat.position, passenger.position) + self.pick_up_range <= UnitTypes.air_range(threat):
                                potential_damage += self.threat_damage[threat.type_id]
                        self.units_to_pick_up_potential_damage[passenger.tag] = potential_damage
                # prioritize slower units, tiebreak with further from home
                self.units_to_pick_up.sort(key=lambda u: u.movement_speed * 10000 - cy_distance_to_squared(u.position, self.bot.start_location))
            for passenger in self.units_to_pick_up:
                if cy_distance_to_squared(passenger.position, target) < cy_distance_to_squared(unit.position, target):
                    # skip units that are already closer to the move_position
                    continue
                if passenger.cargo_size <= unit.cargo_left and self.units_to_pick_up_potential_damage.get(passenger.tag, 0) < unit.health:
                    unit(AbilityId.LOAD, passenger)
                    passenger.move(unit.position) # possible passenger already received an order, but shouldn't hurt
                    self.units_to_pick_up.remove(passenger)
                    return UnitMicroType.USE_ABILITY

        if not self.heal_available(unit):
            return UnitMicroType.NONE
        if force_move and threats:
            return UnitMicroType.NONE
        
        # refresh list of injured bio once per iteration
        if self.injured_bio_last_update != self.bot._total_steps_iterations:
            self.injured_bio_last_update = self.bot._total_steps_iterations
            self.injured_bio = self.bot.units.filter(lambda u: u.is_biological and u.health_percentage < 1.0)

        if self.injured_bio:
            nearest_injured = cy_closest_to(unit.position, self.injured_bio)
            nearest_injured_distance = nearest_injured.distance_to_squared(unit)
            if nearest_injured_distance <= self.heal_range_sq:
                # prioritize closest otherwise it defaults to lowest which delays units rejoining battle
                if unit.cargo_used > 0 and unit.tag not in self.unloading:
                    # don't keep units loaded if healing instead of moving to destination
                    unit(AbilityId.UNLOADALLAT, unit)
                    self.unloading.add(unit.tag)
                else:
                    unit(AbilityId.MEDIVACHEAL_HEAL, nearest_injured)
                # unit.stop()
                self.stopped_for_healing.add(unit.tag)
            elif nearest_injured_distance < 400:
                self.add_repairer_for_unit(nearest_injured, unit)
                unit.move(self.tactics.map.get_pathable_position(nearest_injured.position, unit))
                if unit.tag in self.stopped_for_healing:
                    self.stopped_for_healing.remove(unit.tag)

        return UnitMicroType.USE_ABILITY if unit.tag in self.bot.unit_tags_received_action else UnitMicroType.NONE

    async def _harass_attack_something(self, unit: Unit, health_threshold: float, harass_location: Point2, force_move: bool = False) -> UnitMicroType:
        self.harassing_medivacs[unit.tag] = self.bot.time
        return await super()._harass_attack_something(unit, health_threshold, harass_location, force_move)
    # @timed
    # def _attack_something(self, unit: Unit, health_threshold: float, force_move: bool = False, move_position: Point2 | None = None) -> UnitMicroType:
    #     # doesn't have an attack
    #     if unit.health_percentage > self.health_threshold_for_healing:
    #         if self._retreat_to_better_unit(unit, can_attack=False):
    #             return UnitMicroType.RETREAT
    #     return UnitMicroType.NONE

    def heal_available(self, unit: Unit) -> bool:
        if unit.tag in self.stopped_for_healing:
            if unit.energy >= self.heal_cost:
                return True
            else:
                self.stopped_for_healing.remove(unit.tag)
                return False
        else:
            return unit.energy >= self.heal_start_cost
    
    def _harass_move_unit(self, unit: Unit, target: Point2, previous_position: Point2 | None = None) -> UnitMicroType:
        # move while boosting
        if self.use_booster(unit):
            return UnitMicroType.USE_ABILITY
        return self._move_unit(unit, target, previous_position)
        
    def use_booster(self, unit: Unit) -> bool:
        if unit.tag in self.last_afterburner_time and self.bot.time - self.last_afterburner_time[unit.tag] < 14.3:
            return False
        unit(AbilityId.EFFECT_MEDIVACIGNITEAFTERBURNERS)
        self.last_afterburner_time[unit.tag] = self.bot.time
        return True
