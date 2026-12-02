from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

import mesa

from ..algorithms.astar import manhattan_distance

if TYPE_CHECKING:
    from ..model import WarehouseModel

BATTERY_CRITICAL_THRESHOLD = 20.0


class ChargingAgent(mesa.Agent):
    """Assigns charging docks, routes robots to them, and manages the queue."""

    def __init__(
        self,
        model: WarehouseModel,
        dock_locations: List[Tuple[int, int]],
    ) -> None:
        super().__init__(model)
        self.dock_locations = list(dock_locations)
        self.dock_occupancy: Dict[Tuple[int, int], Optional[int]] = {
            loc: None for loc in self.dock_locations
        }
        self.charge_queue: List[int] = []
        # Tracks robots travelling to a reserved dock as well as charging.
        self.robots_charging: Dict[int, Tuple[int, int]] = {}

    def request_charge(
        self, robot_id: int, robot_pos: Tuple[int, int]
    ) -> Optional[Tuple[int, int]]:
        """Reserve the nearest free dock, or queue the robot if none is free."""
        if robot_id in self.robots_charging:
            return self.robots_charging[robot_id]
        if robot_id in self.charge_queue:
            return None

        free_docks = [
            loc for loc, occupant in self.dock_occupancy.items()
            if occupant is None
        ]

        if not free_docks:
            self.charge_queue.append(robot_id)
            robot = self.model.get_robot_by_id(robot_id)
            if robot:
                robot.status = "WAITING_FOR_CHARGER"
                robot.current_path = []
                robot.path_index = 0
            self.model.log_message(
                from_agent="ChargingAgent",
                to_agent=f"Robot-{robot_id}",
                payload={
                    "action": "queued_for_charge",
                    "queue_position": len(self.charge_queue),
                },
            )
            return None

        dock = min(
            free_docks,
            key=lambda loc: manhattan_distance(robot_pos, loc),
        )
        return self._assign_dock(robot_id, dock, robot_pos)

    def _assign_dock(
        self,
        robot_id: int,
        dock: Tuple[int, int],
        robot_pos: Tuple[int, int],
    ) -> Optional[Tuple[int, int]]:
        """Reserve a dock and set the robot's route and travel state."""
        robot = self.model.get_robot_by_id(robot_id)
        if robot is None:
            return None

        path = self.model.traffic_controller.request_route(
            robot_id, robot_pos, dock
        )
        if not path:
            if robot_id not in self.charge_queue:
                self.charge_queue.append(robot_id)
            robot.status = "WAITING_FOR_CHARGER"
            robot.current_path = []
            robot.path_index = 0
            self.model.log_message(
                from_agent="ChargingAgent",
                to_agent=f"Robot-{robot_id}",
                payload={
                    "action": "route_to_dock_unavailable",
                    "dock_location": dock,
                },
            )
            return None

        self.dock_occupancy[dock] = robot_id
        self.robots_charging[robot_id] = dock
        robot._charging_dock = dock
        robot.update_path(path)

        if robot_pos == dock:
            robot.status = "CHARGING"
            robot.current_path = []
            robot.path_index = 0
        else:
            robot.status = "EN_ROUTE_TO_CHARGER"

        self.model.log_message(
            from_agent="ChargingAgent",
            to_agent=f"Robot-{robot_id}",
            payload={
                "action": "dock_assigned",
                "dock_location": dock,
                "route": path,
            },
        )
        return dock

    def release_robot(self, robot_id: int) -> None:
        """Release a dock and give it to the next waiting robot."""
        dock = self.robots_charging.pop(robot_id, None)
        if dock is None:
            if robot_id in self.charge_queue:
                self.charge_queue.remove(robot_id)
            return

        self.dock_occupancy[dock] = None
        robot = self.model.get_robot_by_id(robot_id)
        if robot:
            robot._charging_dock = None

        self.model.log_message(
            from_agent="ChargingAgent",
            to_agent="System",
            payload={
                "action": "dock_released",
                "dock_location": dock,
                "freed_by": robot_id,
            },
        )

        while self.charge_queue:
            next_id = self.charge_queue.pop(0)
            next_robot = self.model.get_robot_by_id(next_id)
            if next_robot is None or next_robot.status == "FAILED":
                continue
            if self._assign_dock(next_id, dock, next_robot.pos_tuple):
                break
            # Route unavailable: leave this robot queued and retry next release.
            break

    def sense(self) -> None:
        """Identify robots whose batteries have fallen below the threshold."""
        self._critical_robots = []
        for rid, info in self.model.fleet_manager.robot_registry.items():
            if (
                info["battery"] < BATTERY_CRITICAL_THRESHOLD
                and info["status"] not in (
                    "CHARGING",
                    "EN_ROUTE_TO_CHARGER",
                    "WAITING_FOR_CHARGER",
                    "FAILED",
                )
                and rid not in self.robots_charging
                and rid not in self.charge_queue
            ):
                self._critical_robots.append(rid)

    def decide(self) -> None:
        """Robots initiate their own charging requests."""
        pass

    def act(self) -> None:
        """Redirect critical-battery robots into the charging workflow."""
        for rid in self._critical_robots:
            robot = self.model.get_robot_by_id(rid)
            if robot and robot.status not in (
                "CHARGING",
                "EN_ROUTE_TO_CHARGER",
                "WAITING_FOR_CHARGER",
                "NEEDS_CHARGE",
                "FAILED",
            ):
                robot._pre_charge_status = robot.status
                robot._pre_charge_task = robot.current_task
                robot.status = "NEEDS_CHARGE"

    def get_charging_count(self) -> int:
        """Count only robots physically charging at their docks."""
        return sum(
            1
            for rid in self.robots_charging
            if (robot := self.model.get_robot_by_id(rid)) is not None
            and robot.status == "CHARGING"
        )

    def get_queue_length(self) -> int:
        return len(self.charge_queue)
