"""Warehouse simulation coordinated by deterministic software agents."""

from copy import deepcopy

from collections import deque
from dataclasses import replace
from datetime import UTC, datetime

from backend.traffic import permits, road_network
from backend.agents import ManagerAgent, RobotAgent, ZoneAgent
from backend.dispatch import Proposal, coordination_step, destination, record
from backend.models import Order, Point, Robot, StockItem, Warehouse, StorageLocation, StockAllocation, rack_pickup_faces
from backend.rack_types import (
    CARGO_PROFILES,
    RACK_TYPES,
    demo_racks,
    generated_cargo_dimensions,
    pack_packages,
    storage_address,
)


class WarehouseSimulation:
    TICK_SECONDS = 1.0
    NODE_SPACING_M = 3.0
    TRAVEL_SPEED_M_S = 1.5

    def __init__(self) -> None:
        self.manager_agent = ManagerAgent()
        self.robot_agent = RobotAgent()
        self.zone_agent = ZoneAgent()
        self.custom_layout = None
        self.shift_template = None
        self.automatic_handling = False
        self.dispatch_mode = "rules"
        self.model_available = False
        self.speed = 1
        self.revision = 0
        self.reset()

    def reset(self) -> None:
        self.model_routes = {}
        prior_inventory = self.warehouse.inventory if hasattr(self, "warehouse") else []
        obstacles = [(x, y) for x in range(4, 8) for y in (1, 2, 4, 5)]
        racks = demo_racks(obstacles)
        obstacle_set = set(obstacles)
        for rack in racks:
            rack.service_point = next((p for p in rack_pickup_faces(rack.position) if 0 <= p[0] < 12 and 0 <= p[1] < 8 and p not in obstacle_set), None)
        rack_by_id = {rack.id: rack for rack in racks}
        storage_locations = [
            StorageLocation(
                id=f"{rack.id}-L{level:02d}-P{position:02d}",
                rack_id=rack.id,
                level=level,
                position=position,
                address=storage_address(rack.id, level, position),
                width_mm=rack.width_mm // rack.positions_per_level,
                depth_mm=rack.depth_mm,
                max_height_mm=rack.height_mm // rack.levels,
                x_mm=(position - 1) * (rack.width_mm // rack.positions_per_level),
            )
            for rack in racks
            for level in range(1, rack.levels + 1)
            for position in range(1, rack.positions_per_level + 1)
        ]
        self.warehouse = Warehouse(
            width=12,
            height=8,
            obstacles=obstacles,
            racks=racks,
            storage_locations=storage_locations,
            pickup_points=[], receiving_points=[(0, 3)],
            shipping_points=[(11, 1), (11, 6)],
            robots=[Robot(id="R-01", position=(0, 1), home=(0, 1)), Robot(id="R-02", position=(0, 6), home=(0, 6))],
            orders=[
                Order(id="ORD-001", item="Коробка A-14", pickup=rack_by_id["A-01"].position, dropoff=(11, 1), item_id="SKU-001", product_id="SKU-001", quantity=3, priority=3),
                Order(id="ORD-002", item="Коробка B-07", pickup=rack_by_id["A-05"].position, dropoff=(11, 6), item_id="SKU-002", product_id="SKU-002", priority=2),
                Order(id="ORD-003", item="Коробка C-22", pickup=rack_by_id["A-03"].position, dropoff=(11, 6), product_id="SKU-003", quantity=5, priority=1),
            ],
            inventory=[
                StockItem(id="SKU-001", name="Коробка A-14", position=rack_by_id["A-01"].position, size="small", product_id="SKU-001", location_id="A-01-L01-P01", quantity=12, length_mm=200, width_mm=150, height_mm=100),
                StockItem(id="SKU-002", name="Коробка B-07", position=rack_by_id["A-05"].position, size="medium", product_id="SKU-002", location_id="A-05-L01-P01", quantity=8, length_mm=400, width_mm=300, height_mm=250),
                StockItem(id="SKU-003-A03", name="Коробка C-22", position=rack_by_id["A-03"].position, size="large", product_id="SKU-003", location_id="A-03-L01-P01", quantity=3, length_mm=400, width_mm=200, height_mm=200),
                StockItem(id="SKU-003-A04", name="Коробка C-22", position=rack_by_id["A-04"].position, size="large", product_id="SKU-003", location_id="A-04-L01-P01", quantity=2, length_mm=400, width_mm=200, height_mm=200),
            ],
        )
        if self.shift_template is not None and self.custom_layout is self.shift_template[0]:
            self.warehouse = deepcopy(self.shift_template[1])
        elif self.custom_layout is not None:
            replacement = self.custom_layout.warehouse()
            location_ids = {location.id for location in replacement.storage_locations}
            replacement.inventory = [item for item in prior_inventory if item.location_id in location_ids]
            for item in replacement.inventory:
                location = next(location for location in replacement.storage_locations if location.id == item.location_id)
                rack = next(rack for rack in replacement.racks if rack.id == location.rack_id)
                item.position = rack.position
            self.warehouse = replacement
        self._initialize_stock_placements()
        self.running = False
        self.zone_agent.clear()
        self.last_delivery = None
        self.tick_count = 0
        self.transit: dict[str, tuple[Point, float]] = {}
        self.motion_wait: dict[str, int] = {}
        self.coordination = None
        self.closure_review = False
        self.metrics = dict(distance=0, waiting=0, queue_wait=0, requests=0, tokens=0, fallbacks=0)
        self.decisions: deque[dict] = deque(maxlen=8)
        numbers = [identifier.split("-")[1] for identifier in
                   [*(o.id for o in self.warehouse.orders), *(i.product_id or i.id for i in self.warehouse.inventory)]
                   if identifier.startswith(("ORD-", "SKU-")) and identifier.split("-")[1].isdigit()]
        self.next_order_number = max(map(int, numbers), default=0) + 1
        self.after_receiving = {}
        self.scheduled_orders = deque(sorted(
            (order for order in self.warehouse.orders if order.created_tick > 0),
            key=lambda order: order.created_tick,
        ))
        self.warehouse.orders = [order for order in self.warehouse.orders if order.created_tick == 0]
        self.stock_movements: deque[dict] = deque(maxlen=50)
        self.events: deque[dict] = deque(maxlen=100)
        if self.warehouse.starts_with_receipts:
            self.stage_shift_deliveries()
        self._event("Склад подготовлен. Ожидается запуск симуляции.", "system")

    def stage_shift_deliveries(self):
        orders = list(self.warehouse.orders) + list(self.scheduled_orders)
        # Every third batch arrives this shift. The others are opening stock.
        deliveries = orders[2::3]
        inbound_ids = {order.id for order in deliveries}
        self.warehouse.orders = [o for o in self.warehouse.orders if o.id not in inbound_ids]
        self.scheduled_orders = deque(o for o in self.scheduled_orders if o.id not in inbound_ids)
        for order in deliveries:
            stock = self._get_stock_item(order.item_id)
            face = self._receiving_face(stock)
            places, stock.unit_placements = stock.unit_placements, []
            stock.quantity = 0
            self.after_receiving[order.product_id] = order
            self._putaway(stock, places, face, f"IN-{order.id}")

    def storage_inventory(self):
        stocks = list(self.warehouse.inventory)
        for order in self.warehouse.orders:
            if order.inbound_places and order.status not in ("completed", "cancelled"):
                stock = self._get_stock_item(order.item_id)
                stocks.append(replace(stock, quantity=order.quantity, unit_placements=order.inbound_places))
        return stocks

    def _putaway(self, stock, placements, face, identifier):
        dock = self.warehouse.receiving_points[0]
        task = Order(identifier, f"Приёмка → {self._location_address(stock.location_id)} · {stock.name}",
                     dock, face, item_id=stock.id, product_id=stock.product_id, quantity=len(placements),
                     storage_location_id=stock.location_id, inbound_places=placements, created_tick=self.tick_count)
        self.warehouse.orders.append(task)
        self._event(f"Приёмка: {stock.name}, {task.quantity} шт. Ожидает размещения.", "operator", order_id=identifier)
        return task

    def _receiving_face(self, stock):
        if self.warehouse.receiving_points:
            dock = self.warehouse.receiving_points[0]
            for face in self._stock_access_points(stock):
                if self._plan_route(dock, face, set()) is not None:
                    return face
        raise ValueError("Нет проезда от ворот приёмки к адресу хранения.")

    def _assign_putaway(self):
        busy_docks = {order.pickup for order in self.warehouse.orders
                      if order.inbound_places and order.robot_id
                      and order.status not in ("completed", "cancelled")}
        for order in self.warehouse.orders:
            if not order.inbound_places or order.status != "pending" or order.pickup in busy_docks:
                continue
            stock = self._get_stock_item(order.item_id)
            candidates = []
            for robot in self.warehouse.robots:
                if robot.order_id or robot.driver_phase != "idle" or robot.stopped_by_operator or robot.basket_capacity < self.manager_agent.ITEM_LOAD[stock.size]:
                    continue
                path = self._plan_route(robot.position, order.pickup, set())
                if path is not None:
                    candidates.append((len(path), robot.id, robot))
            if candidates:
                robot = min(candidates)[2]
                robot.order_id, robot.driver_phase, robot.status = order.id, "offered", "waiting"
                order.robot_id, order.status = robot.id, "assigned"
                busy_docks.add(order.pickup)
                self._refresh_route(robot)

    def _occupied_rectangles(self, location_id: str) -> list[dict]:
        return [
            rectangle
            for stock in self.storage_inventory()
            if stock.location_id == location_id and stock.quantity > 0
            for rectangle in stock.unit_placements
        ]

    def _initialize_stock_placements(self) -> None:
        for stock in self.warehouse.inventory:
            if stock.quantity <= 0 or stock.unit_placements:
                continue
            location = next((item for item in self.warehouse.storage_locations if item.id == stock.location_id), None)
            if location is None:
                raise ValueError(f"Для товара {stock.id} не найден адрес хранения {stock.location_id}")
            placements = pack_packages(
                (stock.length_mm, stock.width_mm, stock.height_mm),
                stock.quantity,
                location,
                self._occupied_rectangles(location.id),
            )
            if len(placements) != stock.quantity:
                raise ValueError(f"Товар {stock.name} не помещается на место {location.address}")
            stock.unit_placements = placements
            stock.placement_x_mm = placements[0]["x_mm"]
            stock.placement_y_mm = placements[0]["y_mm"]
            stock.rotated = placements[0]["rotated"]

    def roads(self):
        if getattr(self, "_road_layout", None) is not self.warehouse:
            self._road_layout = self.warehouse
            edges, stops = road_network(self.warehouse)
            self._edges = edges if self.warehouse.lanes else None
            self._stops = stops
            self._road_map = {"edges": sorted((a, b) for a, b in edges if a < b), "stops": sorted(stops)}
        return self._edges

    def state(self) -> dict:
        warehouse = self.warehouse.to_dict()
        if self.roads() is not None:
            warehouse["roads"] = self._road_map
        stocks_by_location: dict[str, list[StockItem]] = {}
        for item in self.warehouse.inventory:
            if item.location_id:
                stocks_by_location.setdefault(item.location_id, []).append(item)
        occupied = 0
        for location in warehouse["storage_locations"]:
            stocks = [item for item in stocks_by_location.get(location["id"], []) if item.quantity > 0]
            stock = stocks[0] if stocks else None
            location["item"] = None if stock is None else {
                "id": stock.product_id or stock.id,
                "name": stock.name,
                "quantity": stock.quantity,
                "reserved_quantity": sum(stock.reservations.values()),
                "available_quantity": stock.quantity - sum(stock.reservations.values()),
                "length_mm": stock.length_mm,
                "width_mm": stock.width_mm,
                "height_mm": stock.height_mm,
                "rotated": stock.rotated,
                "placement_x_mm": stock.placement_x_mm,
                "placement_y_mm": stock.placement_y_mm,
                "unit_placements": stock.unit_placements,
            }
            location["items"] = [
                {
                    "id": item.product_id or item.id,
                    "name": item.name,
                    "quantity": item.quantity,
                    "length_mm": item.length_mm,
                    "width_mm": item.width_mm,
                    "height_mm": item.height_mm,
                    "unit_placements": item.unit_placements,
                }
                for item in stocks
            ]
            location["package_count"] = sum(item.quantity for item in stocks)
            location["used_surface_mm2"] = sum(
                rectangle["length_mm"] * rectangle["width_mm"]
                for stock in stocks
                for rectangle in stock.unit_placements
            )
            location["free_surface_mm2"] = max(0, location["width_mm"] * location["depth_mm"] - location["used_surface_mm2"])
            location["occupied"] = stock is not None
            if stock is not None:
                occupied += 1
        for rack in warehouse["racks"]:
            rack_locations = [location for location in warehouse["storage_locations"] if location["rack_id"] == rack["id"]]
            rack_type = RACK_TYPES[rack["rack_type"]]
            rack["rack_type_title"] = rack_type.title
            rack["purpose"] = rack_type.purpose
            rack["occupied_locations"] = sum(location["occupied"] for location in rack_locations)
            rack["free_locations"] = sum(location["enabled"] and not location["occupied"] for location in rack_locations)
            rack["location_count"] = len(rack_locations)
            rack["capacity_percent"] = round(100 * rack["occupied_locations"] / len(rack_locations)) if rack_locations else 0
            rack["package_count"] = sum(location["package_count"] for location in rack_locations)
            rack["free_surface_mm2"] = sum(location["free_surface_mm2"] for location in rack_locations)
            rack["levels_occupancy"] = [
                {
                    "level": level,
                    "occupied": sum(location["occupied"] for location in rack_locations if location["level"] == level),
                    "total": sum(location["enabled"] for location in rack_locations if location["level"] == level),
                    "packages": sum(location["package_count"] for location in rack_locations if location["level"] == level),
                    "free_surface_mm2": sum(location["free_surface_mm2"] for location in rack_locations if location["level"] == level),
                }
                for level in range(1, rack["levels"] + 1)
            ]
        stock_by_product = {}
        for stock in self.warehouse.inventory:
            stock_by_product.setdefault(stock.product_id or stock.id, stock)
        for order_data, order in zip(warehouse["orders"], self.warehouse.orders):
            stock = stock_by_product.get(order.product_id or "")
            order_data["length_mm"] = order.length_mm if order.length_mm is not None else (stock.length_mm if stock else None)
            order_data["width_mm"] = order.width_mm if order.width_mm is not None else (stock.width_mm if stock else None)
            order_data["height_mm"] = order.height_mm if order.height_mm is not None else (stock.height_mm if stock else None)
        for data, robot in zip(warehouse["robots"], self.warehouse.robots):
            order = self._get_order(robot.order_id) if robot.order_id else None
            target, travelled = self.transit.get(robot.id, (robot.position, 0.0))
            data["position_m"] = [(a + 0.5) * self.NODE_SPACING_M + (b - a) * travelled
                                  for a, b in zip(robot.position, target)]
            data["route_remaining_m"] = max(0, len(robot.route) * self.NODE_SPACING_M - travelled)
            data["pickup_location_id"] = order.storage_location_id if order and not order.inbound_places and robot.driver_phase in ("to_pickup", "confirm_pickup") else None
            data["pickup_product_id"] = order.product_id if order and data["pickup_location_id"] else None
            data["can_report_obstacle"] = self._report_point(robot) is not None
        warehouse["node_spacing_m"] = self.NODE_SPACING_M
        warehouse["closed_cells"] = [list(point) for point in sorted(self.zone_agent.blocked_cells)]
        return {
            "running": self.running,
            "speed": self.speed,
            "tick": self.tick_count,
            "can_create_congestion": self._congestion_candidate() is not None,
            "warehouse": warehouse,
            "storage_summary": {"locations": len(warehouse["storage_locations"]), "occupied": occupied, "free": len(warehouse["storage_locations"]) - occupied},
            "events": list(self.events),
            "stock_movements": list(reversed(self.stock_movements)),
            "dispatch": {
                "mode": self.dispatch_mode, "model_available": self.model_available,
                "metrics": self.shift_metrics(), "decisions": list(self.decisions),
                "ai": self.harness.public() if hasattr(self, "harness") else None,
                "agents": [{"id": r.id, "task": r.order_id, "status": r.driver_phase, "llm": False} for r in self.warehouse.robots],
            },
        }

    def start(self, *, assign_orders: bool = True, automatic_handling: bool = False) -> dict:
        if not self.running:
            self.automatic_handling = automatic_handling
            self.running = True
            self._assign_putaway()
            self._event("Смена запущена. Примите назначенные заказы.", "system")
            if assign_orders:
                self.assign_orders()
        return self.state()

    def pause(self) -> dict:
        if self.running:
            self.running = False
            self._event("Симуляция приостановлена оператором.", "operator")
        return self.state()

    def add_order(
        self,
        item: str,
        pickup: Point,
        dropoff: Point,
        product_id: str | None = None,
        quantity: int = 1,
        dimensions: tuple[int, int, int] | None = None,
        *,
        priority: int = 1,
        due_in_ticks: int | None = None,
        storage_plan=None,
    ) -> dict:
        if dropoff not in self.warehouse.shipping_points:
            raise ValueError("Выберите ворота отгрузки для доставки заказа.")
        new_supply = product_id is None
        order_id = f"ORD-{self.next_order_number:03d}"
        if quantity < 1:
            raise ValueError("Количество товара должно быть положительным")
        if product_id is None:
            dimensions = dimensions or generated_cargo_dimensions(self.next_order_number)
            if any(not isinstance(value, int) or value <= 0 for value in dimensions):
                raise ValueError("Габариты груза должны быть положительными целыми числами в миллиметрах")
            tasks = self._stage_supply(item, quantity, dimensions, f"IN-{order_id}", storage_plan)
            item_id = tasks[0].item_id
            product_id = tasks[0].product_id
            pickup = self._get_stock_item(item_id).position
        else:
            item_id = None
            matching = [stock for stock in self.warehouse.inventory if (stock.product_id or stock.id) == product_id]
            available = sum(stock.quantity - sum(stock.reservations.values()) for stock in matching)
            if available < quantity:
                raise ValueError(f"Недостаточно товара {product_id}: доступно {available}, требуется {quantity}")
            if dimensions is not None and any((stock.length_mm, stock.width_mm, stock.height_mm) != dimensions for stock in matching):
                raise ValueError("Габариты существующего товара нельзя переопределить в заказе")
            if matching:
                dimensions = (matching[0].length_mm, matching[0].width_mm, matching[0].height_mm)
        order = Order(
            id=order_id,
            item=item,
            pickup=pickup,
            dropoff=dropoff,
            item_id=item_id,
            product_id=product_id,
            quantity=quantity,
            priority=priority,
            created_tick=self.tick_count,
            due_tick=None if due_in_ticks is None else self.tick_count + due_in_ticks,
            length_mm=dimensions[0] if dimensions else None,
            width_mm=dimensions[1] if dimensions else None,
            height_mm=dimensions[2] if dimensions else None,
        )
        self.next_order_number += 1
        if new_supply:
            self.after_receiving[product_id] = order
            return self.state()
        self.warehouse.orders.append(order)
        self._event(f"Создан заказ {order.id}: {item}.", "operator", order_id=order.id)
        return self.state()

    def generate_supply(self, item: str) -> Order:
        if not self.warehouse.receiving_points:
            raise ValueError("Добавьте ворота приёмки в конструкторе склада.")
        identifier = f"IN-{self.next_order_number:03d}"
        task, = self._stage_supply(item, 1, CARGO_PROFILES[0], identifier)
        self.next_order_number += 1
        return task

    def _stage_supply(self, item, quantity, dimensions, task_prefix, storage_plan=None) -> list[Order]:
        planned = storage_plan if storage_plan is not None else self.manager_agent.choose_storage_positions(
            dimensions,
            quantity,
            self.warehouse.storage_locations,
            self.storage_inventory(),
        )
        if not planned:
            raise ValueError(f"Нет свободной ячейки хранения, подходящей для груза {dimensions[0]} × {dimensions[1]} × {dimensions[2]} мм")

        product_id = f"SKU-{self.next_order_number:03d}"
        size = "small" if max(dimensions) <= 250 else "medium" if max(dimensions) <= 500 else "large"
        staged = []
        for index, (location, placements) in enumerate(planned):
            rack = next(rack for rack in self.warehouse.racks if rack.id == location.rack_id)
            stock_id = product_id if index == 0 else f"{product_id}@{location.id}"
            stock = StockItem(
                id=stock_id, name=item, position=rack.position, size=size,
                product_id=product_id, location_id=location.id, quantity=0,
                length_mm=dimensions[0], width_mm=dimensions[1], height_mm=dimensions[2],
                placement_x_mm=placements[0]["x_mm"], placement_y_mm=placements[0]["y_mm"],
                rotated=placements[0]["rotated"],
            )
            staged.append((stock, placements, self._receiving_face(stock)))

        tasks = []
        for index, (stock, placements, face) in enumerate(staged, 1):
            self.warehouse.inventory.append(stock)
            tasks.append(self._putaway(stock, placements, face, f"{task_prefix}-{index}"))
        return tasks

    def _stock_entry(self, stock, before, operation, note):
        self.stock_movements.append(dict(time=datetime.now(UTC).isoformat(), sku=stock.product_id or stock.id,
                                         address=self._location_address(stock.location_id), operation=operation,
                                         before=before, after=stock.quantity, note=note))

    def post_stock(self, item_id, operation, amount, expected, note):
        stock = self._get_stock_item(item_id)
        before = stock.quantity
        if expected != before:
            raise ValueError("Остаток изменился. Сверьте количество и повторите операцию.")
        delta = amount - before if operation == "count" else amount if operation == "receipt" else -amount
        if delta > 0:
            location = next((loc for loc in self.warehouse.storage_locations if loc.id == stock.location_id and loc.enabled), None)
            if location is None:
                raise ValueError("Адрес хранения недоступен.")
            occupied = self._occupied_rectangles(location.id)
            for order in self.warehouse.orders:
                if order.status not in ("completed", "cancelled"):
                    for allocation in order.allocations:
                        if allocation.picked and allocation.storage_location_id == location.id:
                            occupied.extend(allocation.placement_snapshot)
            placements = pack_packages((stock.length_mm, stock.width_mm, stock.height_mm), delta, location, occupied)
            if len(placements) != delta:
                raise ValueError("На этом адресе недостаточно места.")
            if operation == "receipt":
                face = self._receiving_face(stock)
                self._putaway(stock, placements, face, f"IN-{self.next_order_number:03d}")
                self.next_order_number += 1
                return
            stock.unit_placements.extend(placements)
        elif delta < 0:
            free = self._free_placements(stock)
            if -delta > len(free):
                raise ValueError("Списание превышает свободный остаток с учётом резервов.")
            removed = free[delta:]
            stock.unit_placements = [pos for pos in stock.unit_placements if pos not in removed]
        stock.quantity += delta
        if stock.unit_placements:
            first = stock.unit_placements[0]
            stock.placement_x_mm, stock.placement_y_mm, stock.rotated = first["x_mm"], first["y_mm"], first["rotated"]
        self._sync_stock_status(stock)
        label = {"receipt": "Приход", "expense": "Списание", "count": "Пересчёт"}[operation]
        self._stock_entry(stock, before, label, note)
        self._event(f"{label} · {stock.id}: {before} → {stock.quantity} шт.", "operator")

    def resize_product(self, item_id: str, dimensions: tuple[int, int, int]) -> dict:
        selected = next((item for item in self.warehouse.inventory if item.id == item_id), None)
        if selected is None:
            raise KeyError(f"Складская позиция {item_id} не найдена")
        if any(not isinstance(value, int) or value <= 0 for value in dimensions):
            raise ValueError("Габариты груза должны быть положительными целыми числами в миллиметрах")
        product_id = selected.product_id or selected.id
        product_items = [item for item in self.warehouse.inventory if (item.product_id or item.id) == product_id]
        if any(o.inbound_places and o.status not in ("completed","cancelled") for o in self.warehouse.orders):
            raise ValueError("Дождитесь размещения поступившего груза перед изменением габаритов.")
        if any(item.reservations for item in product_items):
            raise ValueError("Нельзя менять размеры товара, зарезервированного для активного задания")
        planned: dict[str, list[dict]] = {}
        by_location: dict[str, list[StockItem]] = {}
        for item in self.warehouse.inventory:
            if item.quantity > 0 and item.location_id:
                by_location.setdefault(item.location_id, []).append(item)
        locations = {location.id: location for location in self.warehouse.storage_locations}
        for location_id, stocks in by_location.items():
            location = locations[location_id]
            occupied = []
            for stock in stocks:
                size = dimensions if (stock.product_id or stock.id) == product_id else (stock.length_mm, stock.width_mm, stock.height_mm)
                placements = pack_packages(size, stock.quantity, location, occupied)
                if len(placements) != stock.quantity:
                    raise ValueError(f"Новые размеры {dimensions[0]} × {dimensions[1]} × {dimensions[2]} мм не помещаются в {location.address}")
                planned[stock.id] = placements
                occupied.extend(placements)
        for stock in product_items:
            stock.length_mm, stock.width_mm, stock.height_mm = dimensions
            if stock.id in planned:
                stock.unit_placements = planned[stock.id]
                first = stock.unit_placements[0]
                stock.placement_x_mm, stock.placement_y_mm, stock.rotated = first["x_mm"], first["y_mm"], first["rotated"]
        for order in self.warehouse.orders:
            if order.product_id == product_id and order.status not in ("completed", "cancelled"):
                order.length_mm, order.width_mm, order.height_mm = dimensions
        self._event(f"Размеры товара {product_id} изменены на {dimensions[0]} × {dimensions[1]} × {dimensions[2]} мм.", "operator")
        return self.state()

    def cancel_order(self, order_id: str) -> dict:
        order = self._get_order(order_id)
        if order.status in ("completed", "cancelled"):
            raise ValueError("Завершённый или отменённый заказ нельзя отменить повторно")
        for allocation in order.allocations:
            stock = self._get_stock_item(allocation.stock_item_id)
            reserved = stock.reservations.pop(order.id, 0)
            stock.reserved_placements.pop(order.id, None)
            if reserved:
                stock.reserved_by = next(iter(stock.reservations), None)
            if allocation.picked:
                stock.quantity += allocation.quantity
                self._stock_entry(stock, stock.quantity - allocation.quantity, "Возврат", order.id)
                stock.unit_placements.extend(allocation.placement_snapshot)
                stock.unit_placements.sort(key=lambda rectangle: (rectangle["y_mm"], rectangle["x_mm"]))
                allocation.picked = False
            self._sync_stock_status(stock)
        robot = next((resource for resource in self.warehouse.robots if resource.order_id == order.id), None)
        if robot:
            robot.carrying_item = False
            robot.basket_load = 0
            robot.order_id = None
            robot.driver_phase = "returning"
            self._refresh_route(robot)
        order.status = "cancelled"
        self._event(f"Заказ {order.id} отменён. Резервы сняты, остатки восстановлены по адресам хранения.", "operator", order_id=order.id)
        return self.state()

    def stop_robot(self, robot_id: str) -> dict:
        robot = self._get_robot(robot_id)
        robot.stopped_by_operator = True
        robot.status = "stopped"
        self._event(f"Оператор остановил погрузчик {robot_id}.", "operator", robot_id=robot_id)
        return self.state()

    def resume_robot(self, robot_id: str) -> dict:
        robot = self._get_robot(robot_id)
        robot.stopped_by_operator = False
        self._refresh_route(robot)
        self._event(f"Оператор продолжил работу погрузчик {robot_id}.", "operator", robot_id=robot_id)
        return self.state()

    def _report_point(self, robot: Robot) -> Point | None:
        if not robot.order_id or not robot.route:
            return None
        occupied = {item.position for item in self.warehouse.robots}
        # A report closes the next aisle cell, never a vehicle or a handling location.
        point = robot.route[0]
        handling = set(self.warehouse.shipping_points) | set(self.warehouse.receiving_points)
        handling.update(robot.home for robot in self.warehouse.robots)
        handling.update(point for order in self.warehouse.orders for point in (order.pickup, order.dropoff))
        if point in occupied or point in handling or any(point == end for end, _ in self.transit.values()):
            return None
        return point

    def create_congestion(self, robot_id: str | None = None) -> dict:
        if robot_id:
            robot = self._get_robot(robot_id)
            point = self._report_point(robot)
            if point is None:
                raise ValueError("Впереди нет прохода, который можно перекрыть")
        else:
            selected = self._congestion_candidate()
            if selected is None:
                raise ValueError("Нет подходящего прохода для демонстрации затора")
            robot, point, _ = selected
        self.coordination = None
        self.closure_review = True
        self.zone_agent.close_aisle(point, set(self.warehouse.obstacles), self.warehouse.width, self.warehouse.height)
        self._event(f"Проход {point} закрыт по сообщению водителя {robot.id}.", "zone", robot_id=robot.id)
        for resource in self.warehouse.robots:
            if point in resource.route or resource.id == robot.id:
                self._refresh_route(resource)
                resource.route_version += 1
                result = f"обход: {len(resource.route) * self.NODE_SPACING_M:g} м" if resource.route else "ожидание свободного пути"
                self._event(f"{resource.id}: {result}.", "manager", robot_id=resource.id)
        return self.state()

    def reopen_aisles(self) -> dict:
        self.coordination = None
        self.closure_review = False
        self.zone_agent.clear()
        for robot in self.warehouse.robots:
            self._refresh_route(robot)
            robot.route_version += 1
        self._event("Диспетчер открыл перекрытые проходы. Маршруты обновлены.", "operator")
        return self.state()

    def _refresh_route(self, robot: Robot) -> None:
        if self.dispatch_mode == "model":
            if robot.driver_phase in ("offered", "to_pickup") and robot.order_id:
                self._pickup_route(robot, self._get_order(robot.order_id), set())
            robot.route = self.approved_route(robot) or []
            return
        if robot.id in self.transit:
            end, _ = self.transit[robot.id]
            goal = destination(self, robot)
            others = {r.position for r in self.warehouse.robots if r.id != robot.id}
            robot.route = [end] + ((self._plan_route(end, goal, others) or []) if goal else [])
            return
        if robot.driver_phase == "returning":
            occupied = {other.position for other in self.warehouse.robots if other.id != robot.id}
            robot.route = self._plan_route(robot.position, robot.home, occupied, heading=robot.heading) or []
            robot.status = "stopped" if robot.stopped_by_operator else "moving" if robot.route else "waiting"
            return
        if not robot.order_id:
            robot.route = []
            robot.status = "stopped" if robot.stopped_by_operator else "idle"
            return
        order = self._get_order(robot.order_id)
        occupied = {other.position for other in self.warehouse.robots if other.id != robot.id}
        if robot.driver_phase in ("offered", "to_pickup", "confirm_pickup"):
            robot.route = self._pickup_route(robot, order, occupied) or []
        else:
            robot.route = self._plan_route(robot.position, order.dropoff, occupied, heading=robot.heading) or []
        if robot.stopped_by_operator:
            robot.status = "stopped"
        elif robot.driver_phase in ("offered", "confirm_pickup", "confirm_delivery"):
            robot.status = "waiting"
        else:
            robot.status = "moving" if robot.route else "waiting"

    def driver_action(self, robot_id: str, order_id: str, action: str) -> dict:
        self._apply_driver_action(robot_id, order_id, action)
        return self.state()

    def _apply_driver_action(self, robot_id: str, order_id: str, action: str) -> None:
        robot = self._get_robot(robot_id)
        if robot.order_id != order_id:
            raise ValueError("Задание изменилось. Обновите экран перед подтверждением")
        order = self._get_order(order_id)
        if robot.stopped_by_operator:
            raise ValueError("Сначала возобновите работу погрузчика")
        if action == "accept" and robot.driver_phase == "offered":
            robot.driver_phase = "to_pickup"
            message = "принял задание"
        elif action == "pickup" and order.inbound_places and robot.driver_phase == "confirm_pickup" and self._at_pickup(robot, order):
            stock = self._get_stock_item(order.item_id)
            robot.carrying_item, robot.basket_load = True, self.manager_agent.ITEM_LOAD[stock.size]
            order.picked_quantity, order.status = order.quantity, "delivering"
            robot.driver_phase = "to_dropoff"
            message = "забрал груз на приёмке"
        elif action == "pickup" and robot.driver_phase == "confirm_pickup" and self._at_pickup(robot, order):
            allocation = self._current_allocation(order)
            if allocation is None:
                raise ValueError("В задании не осталось мест отбора")
            stock = self._get_stock_item(allocation.stock_item_id)
            reserved = stock.reservations.get(order.id, 0)
            if reserved < allocation.quantity or stock.quantity < allocation.quantity:
                raise ValueError("Резерв или остаток товара не соответствует заданию")
            reserved_placements = stock.reserved_placements.get(order.id, [])
            if len(reserved_placements) < allocation.quantity:
                raise ValueError("Физические места груза не соответствуют резерву")
            before = stock.quantity
            stock.quantity -= allocation.quantity
            self._stock_entry(stock, before, "Отбор", order.id)
            stock.reservations.pop(order.id, None)
            stock.reserved_placements.pop(order.id, None)
            allocation.placement_snapshot = list(reserved_placements[:allocation.quantity])
            stock.unit_placements = [rectangle for rectangle in stock.unit_placements if not any(rectangle == reserved for reserved in allocation.placement_snapshot)]
            if stock.unit_placements:
                stock.placement_x_mm = stock.unit_placements[0]["x_mm"]
                stock.placement_y_mm = stock.unit_placements[0]["y_mm"]
                stock.rotated = stock.unit_placements[0]["rotated"]
            stock.reserved_by = next(iter(stock.reservations), None)
            allocation.picked = True
            self._sync_stock_status(stock)
            order.picked_quantity += allocation.quantity
            robot.carrying_item = True
            robot.basket_load = self.manager_agent.ITEM_LOAD[stock.size]
            order.allocation_index += 1
            if order.allocation_index < len(order.allocations):
                next_allocation = self._current_allocation(order)
                next_stock = self._get_stock_item(next_allocation.stock_item_id)
                order.storage_location_id = next_allocation.storage_location_id
                order.pickup = next_stock.position
                robot.driver_phase = "to_pickup"
                message = f"подтвердил отбор {allocation.quantity} шт. по адресу {self._location_address(allocation.storage_location_id)}; следующий адрес {self._location_address(next_allocation.storage_location_id)}"
            else:
                robot.driver_phase = "to_dropoff"
                order.status = "delivering"
                message = f"подтвердил отбор {allocation.quantity} шт. по адресу {self._location_address(allocation.storage_location_id)}; остаток {before} → {stock.quantity}"
        elif action == "deliver" and robot.driver_phase == "confirm_delivery" and robot.position == order.dropoff:
            if order.inbound_places:
                stock = self._get_stock_item(order.item_id)
                before = stock.quantity
                stock.quantity += order.quantity
                stock.unit_placements.extend(order.inbound_places)
                self._sync_stock_status(stock)
                self._stock_entry(stock, before, "Размещение с приёмки", order.id)
            for allocation in order.allocations:
                stock = self._get_stock_item(allocation.stock_item_id)
                if allocation.picked and stock.quantity == 0:
                    stock.status = "delivered"
            robot.carrying_item = False
            robot.basket_load = 0
            robot.order_id = None
            robot.driver_phase = "returning"
            order.status = "completed"
            if order.inbound_places:
                demand = self.after_receiving.get(order.product_id)
                if demand and all(o.status == "completed" for o in self.warehouse.orders
                                  if o.inbound_places and o.product_id == order.product_id):
                    self.after_receiving.pop(order.product_id)
                    demand.created_tick = self.tick_count
                    self.warehouse.orders.append(demand)
                    self._event(f"После размещения сформирован заказ {demand.id}: {demand.item}.", "manager", order_id=demand.id)
            else:
                self.last_delivery = (order.id, self.tick_count)
            message = "подтвердил доставку товара"
        else:
            raise ValueError("Действие недоступно на текущем этапе задания")
        self._refresh_route(robot)
        automatic = self.automatic_handling and action in ("pickup", "deliver")
        actor = "Погрузчик" if automatic else "Водитель"
        self._event(f"{actor} {robot.id} {message}: {order.id}.", "system" if automatic else "driver", robot_id=robot.id, order_id=order.id)

    def _current_allocation(self, order: Order) -> StockAllocation | None:
        if 0 <= order.allocation_index < len(order.allocations):
            return order.allocations[order.allocation_index]
        return None

    def _current_pickup_point(self, order: Order) -> Point:
        return order.pickup

    def _location_address(self, location_id: str) -> str:
        location = next((item for item in self.warehouse.storage_locations if item.id == location_id), None)
        return location.address if location else location_id

    @staticmethod
    def _sync_stock_status(stock: StockItem) -> None:
        if stock.quantity <= 0:
            stock.status = "picked"
        elif stock.reservations:
            stock.status = "reserved"
        else:
            stock.status = "available"

    def _congestion_candidate(self) -> tuple[Robot, Point, list[Point]] | None:
        candidates = [robot for robot in self.warehouse.robots if len(robot.route) >= 3 and not robot.stopped_by_operator]
        selected: tuple[Robot, Point, list[Point]] | None = None
        for robot in candidates:
            if not robot.order_id:
                continue
            order = self._get_order(robot.order_id)
            goal = self._current_pickup_point(order) if robot.driver_phase == "to_pickup" else order.dropoff
            occupied = {item.position for item in self.warehouse.robots if item.id != robot.id}
            existing_route = self._plan_route(robot.position, goal, occupied)
            if not existing_route:
                continue
            protected = set(self.warehouse.shipping_points) | set(self.warehouse.receiving_points)
            protected.update(resource.home for resource in self.warehouse.robots)
            protected.update(cell for order in self.warehouse.orders for cell in (order.pickup, order.dropoff))
            for point in existing_route[1:-1]:
                if point in protected or any(point == end for end, _ in self.transit.values()):
                    continue
                alternative = self._plan_route(robot.position, goal, occupied, {point})
                if alternative and len(alternative) > len(existing_route):
                    selected = (robot, point, alternative)
                    break
            if selected:
                break
        return selected

    def route_key(self, robot):
        phase = "to_pickup" if robot.driver_phase == "offered" else robot.driver_phase
        goal = self._get_order(robot.order_id).pickup if robot.driver_phase == "offered" else destination(self, robot)
        return robot.order_id, phase, goal

    def approved_route(self, robot):
        saved = self.model_routes.get(robot.id)
        if saved and saved[0] == self.route_key(robot) and robot.position in saved[1]:
            path = saved[1]
            return path[path.index(robot.position) + 1:]
        return None

    def _shorten_route(self, robot, route, goal, occupied):
        x, y = robot.position
        if len(route) <= abs(x - goal[0]) + abs(y - goal[1]):
            return route
        candidate = self._plan_route(robot.position, goal, occupied, heading=robot.heading)
        if not candidate or len(candidate) >= len(route):
            return route

        def quarter_turns(path):
            total = 0
            position, heading = robot.position, robot.heading
            for cell in path:
                desired = self._heading(position, cell)
                delta = abs(desired - heading)
                total += min(delta, 360 - delta) // 90
                position, heading = cell, desired
            return total

        if quarter_turns(candidate) > quarter_turns(route):
            return route
        self.model_routes[robot.id] = self.route_key(robot), [robot.position, *candidate]
        robot.route_version += 1
        return candidate

    def tick(self, *, assign_orders: bool = True) -> dict:
        if not self.running:
            return self.state()

        self.tick_count += 1
        self._release_scheduled_orders()
        self._assign_putaway()
        self.metrics["queue_wait"] += sum(order.status == "pending" for order in self.warehouse.orders)
        if assign_orders:
            self.assign_orders()
        # Keep cells vacated this tick reserved until animations have finished.
        occupied = {robot.position for robot in self.warehouse.robots}
        step = coordination_step(self)
        reserved_corridor = set()
        queued_robots = set()
        if step and self.coordination[0][3]:
            for robot_id, _, cells, _ in self.coordination:
                reserved_corridor.update(cells)
                queued_robots.add(robot_id)
        for robot in sorted(self.warehouse.robots, key=lambda item: item.id):
            robot.motion = "idle"
            goal = destination(self, robot)
            if robot.stopped_by_operator or goal is None:
                continue
            if robot.id in queued_robots and robot.id != step[0] and robot.id not in self.transit:
                robot.status = "waiting"
                self.metrics["waiting"] += 1
                continue
            others = (occupied - {robot.position}) | {end for rid, (end, _) in self.transit.items() if rid != robot.id}
            if robot.id not in queued_robots:
                others.update(reserved_corridor)
            order = self._get_order(robot.order_id) if robot.order_id else None
            if robot.id in self.transit:
                end, _ = self.transit[robot.id]
                route = robot.route if robot.route and robot.route[0] == end else [end]
            elif step and step[0] == robot.id:
                route = step[1]
            elif self.dispatch_mode == "model":
                route = self.approved_route(robot)
                if route and not self.coordination:
                    route = self._shorten_route(robot, route, goal, others)
                if route and (route[0] in others or self.zone_agent.blocked_cells.intersection(route)):
                    self.model_routes.pop(robot.id, None)
                    route = None
            elif robot.driver_phase == "to_pickup":
                route = self._pickup_route(robot, order, others)
            else:
                route = self._plan_route(robot.position, goal, others, heading=robot.heading)
            moved = self._advance(robot, route, others)
            occupied.add(robot.position)
            if moved and step and step[0] == robot.id and step[1] and step[1][0] == robot.position:
                key, target, cells, locked = self.coordination[0]
                if len(cells) > 1:
                    self.coordination[0] = (key, target, cells[1:], locked)
                else:
                    self.coordination.pop(0)
            if robot.id in self.transit:
                continue
            if robot.driver_phase == "returning":
                if robot.position == robot.home:
                    robot.driver_phase = "idle"
                    robot.status = "idle"
                continue
            if robot.driver_phase == "to_pickup":
                rack = self._pickup_rack(order)
                if rack and robot.position == order.pickup and robot.motion != "moving":
                    desired = self._heading(robot.position, rack.position)
                    if robot.heading != desired:
                        self._turn(robot, desired)
                        continue
                arrived = self._at_pickup(robot, order) and robot.motion == "idle"
            else:
                arrived = robot.position == order.dropoff
            if arrived:
                picking = robot.driver_phase == "to_pickup"
                robot.driver_phase = "confirm_pickup" if picking else "confirm_delivery"
                robot.status = "waiting"
                robot.route = []
                if picking:
                    order.status = "picking"
                if self.automatic_handling:
                    self._apply_driver_action(robot.id, order.id, "pickup" if picking else "deliver")
                    continue
                address = ("Приёмка" if picking else self._location_address(order.storage_location_id)) if order.inbound_places else (self._location_address(order.storage_location_id) if picking else "Вывоз")
                self._event(f"{robot.id} прибыл: {address}. Требуется подтверждение водителя.", "system", robot_id=robot.id, order_id=order.id)

        if assign_orders:
            self.assign_orders()
        return self.state()

    def _release_scheduled_orders(self) -> None:
        while self.scheduled_orders and self.scheduled_orders[0].created_tick <= self.tick_count:
            order = self.scheduled_orders.popleft()
            available = sum(
                stock.quantity - sum(stock.reservations.values())
                for stock in self.warehouse.inventory
                if (stock.product_id or stock.id) == order.product_id
            )
            committed = sum(
                pending.quantity for pending in self._pending_orders()
                if pending.product_id == order.product_id
            )
            order.quantity = min(order.quantity, available - committed)
            if order.quantity > 0:
                self.warehouse.orders.append(order)
                self._event(f"Поступил заказ {order.id}: {order.item}, {order.quantity} шт.", "system", order_id=order.id)

    def _pending_orders(self) -> list[Order]:
        return sorted(
            (order for order in self.warehouse.orders if order.status == "pending" and not order.inbound_places),
            key=lambda order: (-order.priority, order.id),
        )

    def _free_placements(self, item: StockItem) -> list[dict]:
        reserved = [rectangle for rows in item.reserved_placements.values() for rectangle in rows]
        return [rectangle for rectangle in item.unit_placements if rectangle not in reserved]

    def _assignment_options(self, order: Order, first_stock_id: str | None = None) -> list[tuple[Robot, int, list[StockAllocation]]]:
        if not order.product_id:
            item = self._get_stock_item(order.item_id)
            order = replace(order, product_id=item.product_id or item.id)
        candidates = self.manager_agent.storage_assignments(
            order, self.warehouse.inventory, self.warehouse.robots, self._route_cost, first_stock_id,
            lambda stock: self._stock_access_points(stock)
        )
        return [
            option for option in candidates
            if all(
                len(self._free_placements(self._get_stock_item(allocation.stock_item_id))) >= allocation.quantity
                for allocation in option[2]
            )
        ]

    def shift_metrics(self) -> dict:
        return {
            **self.metrics,
            "distance_m": self.metrics["distance"] * self.NODE_SPACING_M + sum(progress for _, progress in self.transit.values()),
            "ticks": self.tick_count,
            "completed": sum(order.status == "completed" for order in self.warehouse.orders),
        }

    def assign_orders(self) -> bool:
        revision = self.revision
        selected, facts = [], {}
        for order in self._pending_orders():
            options = self._assignment_options(order)
            if options:
                for index, (robot, _, rows) in enumerate(options[:8]):
                    key = f"{order.id}/{index + 1}"
                    facts[key] = {
                        "robot": robot.id,
                        "pickups": {row.storage_location_id: row.quantity for row in rows},
                    }
                    if index == 0:
                        selected.append(key)
                self.apply_assignment(order, options[0])
        if selected:
            record(self, Proposal("manager", revision, {}, facts), selected, "rules",
                   f"Правила назначили заказы: {', '.join(selected)}.")
        return bool(selected)

    def apply_assignment(self, order: Order, option, reason: str | None = None) -> None:
        robot, score, allocations = option
        first_stock = self._get_stock_item(allocations[0].stock_item_id)
        order.product_id = first_stock.product_id or first_stock.id
        order.length_mm = first_stock.length_mm
        order.width_mm = first_stock.width_mm
        order.height_mm = first_stock.height_mm
        order.allocations = allocations
        order.allocation_index = 0
        order.storage_location_id = allocations[0].storage_location_id
        order.item_id = allocations[0].stock_item_id
        order.pickup = self._get_stock_item(order.item_id).position
        for allocation in allocations:
            stock_item = self._get_stock_item(allocation.stock_item_id)
            stock_item.reservations[order.id] = allocation.quantity
            stock_item.reserved_by = order.id
            selected_placements = self._free_placements(stock_item)[:allocation.quantity]
            stock_item.reserved_placements[order.id] = selected_placements
            allocation.placement_snapshot = list(selected_placements)
            self._sync_stock_status(stock_item)
        robot.order_id = order.id
        robot.driver_phase = "offered"
        robot.status = "waiting"
        order.robot_id = robot.id
        order.status = "assigned"
        self._refresh_route(robot)
        explanation = f" Пояснение агента: {reason}" if reason else ""
        address_list = ", ".join(f"{self._location_address(allocation.storage_location_id)} ({allocation.quantity} шт.)" for allocation in allocations)
        self._event(
            f"Для {order.item} найдено {order.quantity} шт. по адресам {address_list}. Менеджер назначил {robot.id} и зарезервировал остаток (оценка {score}).{explanation}",
            "manager",
            robot_id=robot.id,
            order_id=order.id,
        )

    def _pickup_rack(self, order: Order):
        if order.inbound_places:
            return None
        allocation = self._current_allocation(order)
        location_id = allocation.storage_location_id if allocation else order.storage_location_id
        location = next((loc for loc in self.warehouse.storage_locations if loc.id == location_id), None)
        return next((rack for rack in self.warehouse.racks if location and rack.id == location.rack_id), None)

    def _stock_access_points(self, stock: StockItem) -> list[Point]:
        location = next((loc for loc in self.warehouse.storage_locations if loc.id == stock.location_id), None)
        rack = next((rack for rack in self.warehouse.racks if location and rack.id == location.rack_id), None)
        return self._access_points(rack) if rack else []

    def _access_points(self, rack) -> list[Point]:
        blocked = set(self.warehouse.obstacles) | {r.position for r in self.warehouse.racks} | self.zone_agent.blocked_cells
        return [point for point in rack_pickup_faces(rack.position)
                if 0 <= point[0] < self.warehouse.width and 0 <= point[1] < self.warehouse.height
                and point not in blocked and (self.roads() is None or point in self._stops)]

    @staticmethod
    def _heading(start: Point, end: Point) -> int:
        return {(1, 0): 0, (0, 1): 90, (-1, 0): 180, (0, -1): 270}[(end[0] - start[0], end[1] - start[1])]

    def _pickup_route(self, robot: Robot, order: Order, occupied: set[Point]):
        if order.inbound_places:
            return self._plan_route(robot.position, order.pickup, occupied, heading=robot.heading)
        rack = self._pickup_rack(order)
        if rack is None:
            return None
        candidates = []
        for point in self._access_points(rack):
            if point in occupied:
                continue
            route = self._plan_route(robot.position, point, occupied, heading=robot.heading)
            if route is None:
                continue
            heading, turns, current = robot.heading, 0, robot.position
            for cell in [*route, rack.position]:
                desired = self._heading(current, cell)
                delta = (desired - heading) % 360
                turns += min(delta, 360 - delta) // 90
                heading, current = desired, cell
            candidates.append((2 * len(route) + turns, point != order.pickup, point, route))
        if not candidates:
            return None
        _, _, order.pickup, route = min(candidates)
        return route

    def _at_pickup(self, robot: Robot, order: Order) -> bool:
        rack = self._pickup_rack(order)
        if order.inbound_places:
            return robot.position == order.pickup and robot.motion == "idle"
        return bool(rack and robot.position == order.pickup and robot.position in self._access_points(rack)
                    and robot.heading == self._heading(robot.position, rack.position) and robot.motion == "idle")

    def _turn(self, robot: Robot, desired: int) -> None:
        delta = (desired - robot.heading) % 360
        robot.heading = (robot.heading + (90 if delta <= 180 else -90)) % 360
        robot.motion = "turning"
        robot.status = "moving"
        self.motion_wait[robot.id] = 0

    def _advance(self, robot: Robot, route, occupied: set[Point]) -> bool:
        robot.route = route or []
        if route:
            cell = route[0]
            blocked = set(self.warehouse.obstacles) | {r.position for r in self.warehouse.racks} | self.zone_agent.blocked_cells | occupied
            if cell not in blocked and (self.roads() is None or (robot.position, cell) in self.roads()) and permits(self.warehouse.lanes, robot.position, cell) and sum(abs(a-b) for a, b in zip(robot.position, cell)) == 1:
                desired = self._heading(robot.position, cell)
                if robot.heading != desired:
                    self._turn(robot, desired)
                    return False
                _, travelled = self.transit.get(robot.id, (cell, 0.0))
                travelled += self.TRAVEL_SPEED_M_S * self.TICK_SECONDS
                if travelled < self.NODE_SPACING_M:
                    self.transit[robot.id] = cell, travelled
                    robot.motion = robot.status = "moving"
                    self.motion_wait[robot.id] = 0
                    return False
                self.transit.pop(robot.id, None)
                robot.position = cell
                robot.route = route[1:]
                robot.motion = "moving"
                robot.status = "moving"
                self.metrics["distance"] += 1
                self.motion_wait[robot.id] = 0
                return True
        robot.status = "waiting"
        if route is None:
            self.metrics["waiting"] += 1
            self.motion_wait[robot.id] = self.motion_wait.get(robot.id, 0) + 1
        return False

    def _route_cost(self, start: Point, goal: Point, occupied: set[Point]) -> int | None:
        # Assignment evaluates every rack side using the same BFS as movement.
        racks = {rack.position: rack for rack in self.warehouse.racks}
        starts = self._access_points(racks[start]) if start in racks else [start]
        goals = self._access_points(racks[goal]) if goal in racks else [goal]
        costs = [len(route) for a in starts for b in goals if a not in occupied and b not in occupied
                 if (route := self._plan_route(a, b, occupied)) is not None]
        return min(costs) if costs else None

    def _plan_route(
        self,
        start: Point,
        goal: Point,
        occupied: set[Point],
        extra_blocked: set[Point] | None = None,
        heading: int | None = None,
    ) -> list[Point] | None:
        planner = self.robot_agent.plan_route if heading is None else self.robot_agent.driving_route
        arguments = dict(
            **({} if heading is None else {"heading": heading}),
            start=start,
            goal=goal,
            width=self.warehouse.width,
            height=self.warehouse.height,
            blocked=set(self.warehouse.obstacles) | {rack.position for rack in self.warehouse.racks} | self.zone_agent.blocked_cells | (extra_blocked or set()),
            occupied=occupied,
            lanes=self.warehouse.lanes,
            roads=self.roads(),
        )
        return planner(**arguments)

    def _get_robot(self, robot_id: str) -> Robot:
        for robot in self.warehouse.robots:
            if robot.id == robot_id:
                return robot
        raise KeyError(f"Робот {robot_id} не найден")

    def _get_order(self, order_id: str) -> Order:
        for order in self.warehouse.orders:
            if order.id == order_id:
                return order
        raise KeyError(f"Заказ {order_id} не найден")

    def _get_stock_item(self, item_id: str | None) -> StockItem:
        if item_id:
            for item in self.warehouse.inventory:
                if item.id == item_id:
                    return item
        raise KeyError(f"Складская позиция {item_id or '(не задана)'} не найдена")

    def _event(self, message: str, source: str, **details: str) -> None:
        self.revision += 1
        self.events.appendleft(
            {
                "id": f"evt-{self.revision}",
                "tick": self.tick_count,
                "time": datetime.now(UTC).isoformat(),
                "source": source,
                "message": message,
                **details,
            }
        )
