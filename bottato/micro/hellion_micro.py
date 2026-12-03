from __future__ import annotations

from cython_extensions.units_utils import cy_closer_than
from sc2.ids.ability_id import AbilityId
from sc2.ids.buff_id import BuffId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

from bottato.enums import UnitMicroType
from bottato.micro.base_unit_micro import BaseUnitMicro
from bottato.mixins import GeometryMixin, timed, timed_async
from bottato.unit_types import UnitTypes


class HellionMicro(BaseUnitMicro, GeometryMixin):
    attack_health: float = 0.4
    armory_built: bool = False

    @timed_async
    async def _use_ability(self, unit: Unit, target: Point2, force_move: bool = False) -> UnitMicroType:
        if not self.armory_built:
            self.armory_built = self.bot.structures(UnitTypeId.ARMORY).ready.exists
        if self.armory_built and unit.type_id == UnitTypeId.HELLION:
            enemies = self.tactics.enemy.get_army().filter(lambda u: u.age == 0 and not u.is_flying)
            if GeometryMixin.member_is_closer_than(unit, enemies, 15):
                unit(AbilityId.MORPH_HELLBAT)
                return UnitMicroType.USE_ABILITY
        return UnitMicroType.NONE

    @timed_async
    async def _attack_something(self, unit: Unit, health_threshold: float, move_position: Point2, force_move: bool = False) -> UnitMicroType:
        if unit.tag in self.bot.unit_tags_received_action:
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
        nearby_enemies = Units(cy_closer_than(self.valid_targets, 20, unit.position), bot_object=self.bot).sorted(lambda u: u.health + u.shield)
        if not nearby_enemies:
            return UnitMicroType.NONE
        
        can_attack = unit.weapon_cooldown <= self.time_in_frames_to_attack
        if can_attack:
            # attack enemy in range
            micro_taken = await self._kite(unit, nearby_enemies, force_move=force_move)
            if micro_taken != UnitMicroType.NONE:
                return micro_taken
        
        # below attack_health: if threats and no target in range, do nothing
        if unit.health_percentage < health_threshold:
            if self.tactics.enemy.threats_to_friendly_unit(unit, attack_range_buffer=6, first_only=True):
                return UnitMicroType.NONE
            
        # no enemy in range, stay near tanks
        if self._retreat_to_better_unit(unit, can_attack):
            return UnitMicroType.RETREAT
            
        if can_attack:
            # venture out to attack further enemy but don't chase too far
            if move_position is not None and move_position.manhattan_distance(unit.position) < 20:
                micro_taken = await self._kite(unit, nearby_enemies)
                if micro_taken != UnitMicroType.NONE:
                    return micro_taken
        elif self.valid_targets:
            return await self._kite(unit, self.valid_targets)

        return UnitMicroType.NONE
