"""HTTP and WebSocket API for the virtual warehouse operator interface."""

import asyncio
from pathlib import Path
from random import choice
from copy import deepcopy
from dotenv import dotenv_values, load_dotenv
from backend.scenario import PRODUCTS, generate_shift
from typing import Literal

import httpx
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, model_validator

from backend import dispatch
from backend.llm import consult
from backend.harness import AgentHarness, Settings, harness_for
from backend.planning import compare_shift, plan_zone, planning_pass
from backend.route_advisor import plan_routes
from backend.simulation import WarehouseSimulation
from backend.layout import Layout, from_warehouse
from backend.rack_types import RACK_TYPES, generated_cargo_dimensions, pack_packages


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
load_dotenv(ENV_FILE)
simulation = WarehouseSimulation()


def prepare_random_shift() -> None:
    layout, warehouse = generate_shift()
    warehouse.starts_with_receipts = True
    simulation.custom_layout = layout
    simulation.shift_template = (layout, warehouse)
    simulation.reset()


prepare_random_shift()
harness = harness_for(simulation)
simulation.model_available = bool(harness.key)
simulation.dispatch_mode = "model" if harness.key else "rules"
connections: set[WebSocket] = set()
comparison_lock = asyncio.Lock()


def model_client() -> httpx.AsyncClient:
    return harness.client()


class CreateOrderRequest(BaseModel):
    item: str = Field(min_length=1, max_length=80)
    pickup: tuple[int, int] = (0, 0)  # Legacy input; storage determines pickup.
    dropoff: tuple[int, int]
    product_id: str | None = Field(default=None, min_length=1, max_length=80)
    quantity: int = Field(default=1, ge=1, le=1_000_000)
    length_mm: int | None = Field(default=None, ge=1, le=20_000)
    width_mm: int | None = Field(default=None, ge=1, le=10_000)
    height_mm: int | None = Field(default=None, ge=1, le=15_000)

    priority: int = Field(default=1, ge=1, le=10)
    due_in_ticks: int | None = Field(default=None, ge=1, le=100_000)

    @model_validator(mode="after")
    def dimensions_are_complete(self) -> "CreateOrderRequest":
        supplied = (self.length_mm, self.width_mm, self.height_mm)
        if any(value is not None for value in supplied) and any(value is None for value in supplied):
            raise ValueError("Укажите длину, ширину и высоту вместе, в миллиметрах")
        return self


class DriverActionRequest(BaseModel):
    order_id: str
    action: str


class ResizeProductRequest(BaseModel):
    length_mm: int = Field(ge=1, le=20_000, strict=True)
    width_mm: int = Field(ge=1, le=10_000, strict=True)
    height_mm: int = Field(ge=1, le=15_000, strict=True)


class DispatchModeRequest(BaseModel):
    mode: Literal["rules", "model", "demo"]


class DispatchQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    target: str | None = Field(default=None, max_length=80)
    closure: tuple[int, int] | None = None


async def simulation_loop() -> None:
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        if simulation.running:
            state = simulation.tick(assign_orders=simulation.dispatch_mode == "rules")
            if simulation.dispatch_mode == "rules" and await plan_zone(simulation, None):
                state = simulation.state()
            await broadcast(state)
        # Include calculation and broadcast time in the tick interval.
        elapsed = loop.time() - started
        await asyncio.sleep(max(0.0, simulation.TICK_SECONDS / simulation.speed - elapsed))


async def assignment_loop() -> None:
    async with model_client() as client:
        while True:
            if simulation.dispatch_mode in ("model", "demo") and await planning_pass(simulation, client, plan_motion=False):
                await publish_state()
            await asyncio.sleep(0.2)


async def motion_planning_loop() -> None:
    async with model_client() as client:
        while True:
            if simulation.running and simulation.dispatch_mode in ("model", "demo"):
                changed = await plan_zone(simulation, client)
                if simulation.dispatch_mode == "model":
                    changed = await plan_routes(simulation, client) or changed
                if changed:
                    await publish_state()
            await asyncio.sleep(simulation.TICK_SECONDS / simulation.speed)


async def broadcast(state: dict) -> None:
    async def send(websocket: WebSocket) -> None:
        try:
            async with asyncio.timeout(2):
                await websocket.send_json(state)
        except Exception:
            connections.discard(websocket)

    await asyncio.gather(*(send(websocket) for websocket in tuple(connections)))


async def publish_state() -> dict:
    state = simulation.state()
    await broadcast(state)
    return state


@asynccontextmanager
async def lifespan(_: FastAPI):
    tasks = [asyncio.create_task(simulation_loop())]
    tasks.append(asyncio.create_task(assignment_loop()))
    tasks.append(asyncio.create_task(motion_planning_loop()))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="Warehouse Control API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:5174", "http://127.0.0.1:5174"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/state")
async def get_state() -> dict:
    return simulation.state()


@app.get("/api/dispatch/settings")
async def get_ai_settings() -> dict:
    return harness.public()


@app.put("/api/dispatch/settings")
async def update_ai_settings(request: Settings) -> dict:
    try:
        harness.configure(request)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return await publish_state()


@app.get("/api/dispatch/history/{trace_id}")
async def get_ai_trace(trace_id: str) -> dict:
    row = next((row for row in harness.history if row["id"] == trace_id), None)
    if row is None:
        raise HTTPException(status_code=404, detail="Обращение уже удалено из ограниченной истории")
    return harness.safe(row)


@app.post("/api/dispatch/test")
async def test_ai_connection() -> dict:
    if not harness.key:
        raise HTTPException(status_code=409, detail="Задайте LLM_API_KEY или KODIKROUTER_API_KEY на сервере и перезапустите его.")
    async with model_client() as client:
        result = await harness.consult(client, simulation, "operator", {
            "question": "Подтверди получение запроса одной короткой фразой", "facts": [],
        }, probe=True)
    harness.resolve(result, "Проверка подключения; склад не изменён")
    await publish_state()
    return {"ok": result is not None, "state": harness.public()}


@app.post("/api/dispatch/mode")
async def change_mode(request: DispatchModeRequest) -> dict:
    if request.mode == "model" and not simulation.model_available:
        raise HTTPException(status_code=409, detail="Укажите LLM_API_KEY или KODIKROUTER_API_KEY на сервере.")
    if request.mode != simulation.dispatch_mode:
        harness.version += 1
        harness.seen.clear()
        simulation.dispatch_mode = request.mode
        simulation.model_routes.clear()
        simulation.coordination = None
        for robot in simulation.warehouse.robots:
            simulation._refresh_route(robot)
        simulation._event("Режим планирования: " + {"model": "модель.", "rules": "правила.", "demo": "демонстрация без LLM."}[request.mode], "operator")
    return await publish_state()


class StockPosting(BaseModel):
    item_id: str
    operation: Literal["receipt", "expense", "count"]
    amount: int = Field(ge=0, le=10000, strict=True)
    expected: int = Field(ge=0, strict=True)
    note: str = Field(min_length=1, max_length=160)


@app.post("/api/inventory/generate-supply")
async def generate_supply() -> dict:
    try:
        task = simulation.generate_supply(choice(PRODUCTS))
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return {**await publish_state(), "generated_supply_id": task.id}


@app.post("/api/inventory/post")
async def post_stock(body: StockPosting):
    if not body.note.strip() or (body.amount == 0 and body.operation != "count"):
        raise HTTPException(422, "Укажите основание и количество.")
    try:
        simulation.post_stock(body.item_id, body.operation, body.amount, body.expected, body.note.strip())
    except (ValueError, KeyError) as error:
        raise HTTPException(409, str(error)) from error
    return await publish_state()


@app.post("/api/dispatch/ask")
async def ask_dispatch(request: DispatchQuestion) -> dict:
    facts = dispatch.operator_facts(simulation, request.target, request.closure)
    revision = simulation.revision
    tick = simulation.tick_count
    answer = None
    answer_mode = simulation.dispatch_mode
    if simulation.dispatch_mode in ("model", "demo"):
        role = "robot" if any(robot.id == request.target for robot in simulation.warehouse.robots) else "operator"
        async with model_client() as client:
            result = await consult(client, simulation, role, {
                "question": request.question, "facts": facts[:24],
                "tick": tick, "closed_cells": sorted(simulation.zone_agent.blocked_cells)[:20],
                "recent_events": [event["message"] for event in simulation.events if not request.target
                                  or request.target in (event.get("robot_id"), event.get("order_id"))][:5],
            })
        if result and not result[0]:
            answer = result[1]
            harness.resolve(result, "Ответ показан пользователю; склад не изменялся")
    await publish_state()
    return {"answer": answer, "facts": facts, "tick": tick, "revision": revision,
            "source": answer_mode, "error": harness.last_error if answer is None and answer_mode != "rules" else None}


@app.post("/api/dispatch/compare")
async def compare_dispatch() -> dict:
    if not simulation.model_available and simulation.dispatch_mode != "demo":
        raise HTTPException(status_code=409, detail="Выберите деморежим или подключите модель.")
    if comparison_lock.locked():
        raise HTTPException(status_code=409, detail="Сравнение уже запущено.")
    template = simulation.shift_template
    if template is not None and not any(order.status == "pending" for order in template[1].orders):
        template = None
    comparison_harness = AgentHarness()
    comparison_harness.key = harness.key
    comparison_harness.settings = harness.settings.model_copy()
    mode = "demo" if simulation.dispatch_mode == "demo" else "model"
    async with comparison_lock, comparison_harness.client() as client:
        rules, batch, model = await asyncio.gather(
            compare_shift(None, "rules", template=template, speed=simulation.speed),
            compare_shift(None, "batch", template=template, speed=simulation.speed),
            compare_shift(client, mode, comparison_harness, template=template, speed=simulation.speed),
        )
    return {"rules": rules, "batch": batch, "model": model, "scenario": "shift_template" if template else "demo"}


@app.get("/api/rack-types")
async def get_rack_types() -> dict:
    return {key: {"key": key, **config.__dict__} for key, config in RACK_TYPES.items()}


@app.post("/api/simulation/start")
async def start_simulation() -> dict:
    if not harness.key:
        key = (dotenv_values(ENV_FILE).get("LLM_API_KEY") or "").strip()
        if key:
            harness.key = key
            harness.connection = "unverified"
            simulation.model_available = True
            simulation.dispatch_mode = "model"
    simulation.start(automatic_handling=True, assign_orders=simulation.dispatch_mode == "rules")
    return await publish_state()


@app.post("/api/simulation/pause")
async def pause_simulation() -> dict:
    simulation.pause()
    return await publish_state()


class SimulationSpeedRequest(BaseModel):
    speed: Literal[1, 2, 5, 10]


@app.post("/api/simulation/speed")
async def change_simulation_speed(request: SimulationSpeedRequest) -> dict:
    simulation.speed = request.speed
    return await publish_state()


@app.post("/api/simulation/reset")
async def reset_simulation() -> dict:
    simulation.reset()
    return await publish_state()


@app.post("/api/simulation/randomize")
async def randomize_simulation() -> dict:
    prepare_random_shift()
    return await publish_state()


@app.post("/api/simulation/congestion")
async def create_congestion() -> dict:
    try:
        state = simulation.create_congestion()
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    await broadcast(state)
    return state


@app.post("/api/robots/{robot_id}/driver-action")
async def driver_action(robot_id: str, request: DriverActionRequest) -> dict:
    try:
        state = simulation.driver_action(robot_id, request.order_id, request.action)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    await broadcast(state)
    return state


@app.post("/api/robots/{robot_id}/obstacle")
async def report_obstacle(robot_id: str) -> dict:
    try:
        state = simulation.create_congestion(robot_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    await broadcast(state)
    return state


@app.post("/api/aisles/reopen")
async def reopen_aisles() -> dict:
    state = simulation.reopen_aisles()
    await broadcast(state)
    return state


@app.post("/api/orders")
async def create_order(request: CreateOrderRequest) -> dict:
    result = None
    for point in (request.dropoff,):
        x, y = point
        if not (0 <= x < simulation.warehouse.width and 0 <= y < simulation.warehouse.height):
            raise HTTPException(status_code=422, detail=f"Точка {point} находится вне карты склада")
        if point in simulation.warehouse.obstacles:
            raise HTTPException(status_code=422, detail=f"Точка {point} занята стеллажом")
    try:
        dimensions = None if request.length_mm is None else (request.length_mm, request.width_mm, request.height_mm)
        storage_plan = None
        storage_decision = None
        if request.product_id is None and simulation.dispatch_mode in ("model", "demo"):
            storage_mode, storage_warehouse = simulation.dispatch_mode, simulation.warehouse
            actual_dimensions = dimensions or generated_cargo_dimensions(simulation.next_order_number)
            proposal = dispatch.storage_options(simulation, actual_dimensions, request.quantity, request.dropoff)
            if len(proposal.options) == 1:
                key, storage_plan = next(iter(proposal.options.items()))
                storage_decision = ([key], "rules", "Сервер нашёл один допустимый вариант размещения.")
            elif len(proposal.options) > 1:
                async with model_client() as client:
                    # Only ranking facts are sent, not order names or customer data.
                    shortlist = {key: rows[:12] for key, rows in proposal.facts.items()}
                    result = await consult(client, simulation, "storage", {
                        "revision": proposal.revision, "options": shortlist,
                        "quantity": request.quantity, "dimensions_mm": actual_dimensions,
                    })
                if proposal.revision != simulation.revision or simulation.dispatch_mode != storage_mode or simulation.warehouse is not storage_warehouse:
                    harness.resolve(result, "Отклонено: состояние склада или режим изменились")
                    raise HTTPException(status_code=409, detail="Состояние склада изменилось. Повторите создание заказа.")
                if result and len(result[0]) == 1:
                    storage_plan = proposal.options.get(result[0][0])
                if storage_plan is None:
                    simulation.metrics["fallbacks"] += 1
                    storage_decision = ([], "fallback", "Модель не выбрала допустимое размещение. Применены правила.")
                else:
                    harness.resolve(result, "План размещения проверен; ожидается создание заказа")
                    storage_decision = (result[0], "demo" if simulation.dispatch_mode == "demo" else "model", f"Выбран {result[0][0]}. Данные о расстоянии, запасе и прошлых отборах рассчитаны сервером.")
        state = simulation.add_order(
            request.item, request.pickup, request.dropoff, request.product_id, request.quantity, dimensions,
            priority=request.priority, due_in_ticks=request.due_in_ticks, storage_plan=storage_plan,
        )
        if storage_decision:
            if storage_plan is not None and len(proposal.options) > 1:
                harness.resolve(result, "Принято: заказ создан и план размещения применён")
            dispatch.record(simulation, proposal, *storage_decision)
            state = simulation.state()
    except ValueError as error:
        harness.resolve(result, "Отклонено: создание заказа не прошло проверку склада")
        raise HTTPException(status_code=409, detail=str(error)) from error
    await broadcast(state)
    return state


@app.post("/api/orders/{order_id}/cancel")
async def cancel_order(order_id: str) -> dict:
    try:
        state = simulation.cancel_order(order_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    await broadcast(state)
    return state


@app.put("/api/inventory/{item_id}/dimensions")
async def resize_inventory_item(item_id: str, request: ResizeProductRequest) -> dict:
    try:
        state = simulation.resize_product(item_id, (request.length_mm, request.width_mm, request.height_mm))
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    await broadcast(state)
    return state


@app.post("/api/robots/{robot_id}/stop")
async def stop_robot(robot_id: str) -> dict:
    try:
        state = simulation.stop_robot(robot_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    await broadcast(state)
    return state


@app.post("/api/robots/{robot_id}/resume")
async def resume_robot(robot_id: str) -> dict:
    try:
        state = simulation.resume_robot(robot_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    await broadcast(state)
    return state


@app.websocket("/ws/state")
async def state_socket(websocket: WebSocket) -> None:
    await websocket.accept()
    connections.add(websocket)
    await websocket.send_json(simulation.state())
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        connections.discard(websocket)


# Layout edits are atomic and only allowed before any simulation tasks execute.
@app.get("/api/layout")
async def get_layout() -> dict:
    return (simulation.custom_layout or from_warehouse(simulation.warehouse)).model_dump(exclude_none=True)

@app.post("/api/layout/validate")
async def validate_layout(layout: Layout) -> dict:
    errors = layout.errors()
    return {"valid": not errors, "errors": errors}

@app.put("/api/layout")
async def apply_layout(layout: Layout) -> dict:
    errors = layout.errors()
    if errors:
        raise HTTPException(status_code=422, detail="; ".join(errors))
    if simulation.running or simulation.tick_count or any(o.status != "pending" for o in simulation.warehouse.orders):
        raise HTTPException(status_code=409, detail="Сначала завершите работу и сбросьте симуляцию. Пауза не разрешает изменение макета.")
    replacement = layout.warehouse()
    replacement_locations = {location.id for location in replacement.storage_locations}
    occupied_items = [item for item in simulation.warehouse.inventory if item.quantity > 0 or item.reservations]
    missing_locations = sorted({item.location_id or "(без адреса)" for item in occupied_items if item.location_id not in replacement_locations})
    if missing_locations:
        raise HTTPException(status_code=409, detail=f"Нельзя удалить занятые места хранения: {', '.join(missing_locations)}")
    proposed_placements = {}
    items_by_location: dict[str, list] = {}
    for item in occupied_items:
        items_by_location.setdefault(item.location_id, []).append(item)
    replacement_by_id = {location.id: location for location in replacement.storage_locations}
    for location_id, items in items_by_location.items():
        location = replacement_by_id[location_id]
        occupied_rectangles = []
        for item in items:
            placements = pack_packages(
                (item.length_mm, item.width_mm, item.height_mm),
                item.quantity,
                location,
                occupied_rectangles,
            )
            if len(placements) != item.quantity:
                raise HTTPException(status_code=409, detail=f"Груз {item.name} размером {item.length_mm} × {item.width_mm} × {item.height_mm} мм не помещается полностью в {location.address}")
            proposed_placements[item.id] = placements
            occupied_rectangles.extend(placements)
    for item in simulation.warehouse.inventory:
        if item.location_id in replacement_locations:
            location = replacement_by_id[item.location_id]
            rack = next(rack for rack in replacement.racks if rack.id == location.rack_id)
            item.position = rack.position
            item.placement_x_mm = location.x_mm
            item.placement_y_mm = location.y_mm
            if item.id in proposed_placements:
                item.unit_placements = proposed_placements[item.id]
                item.placement_x_mm = item.unit_placements[0]["x_mm"]
                item.placement_y_mm = item.unit_placements[0]["y_mm"]
                item.rotated = item.unit_placements[0]["rotated"]
    simulation.custom_layout = layout.model_copy(deep=True)
    simulation.reset()
    simulation.shift_template = (simulation.custom_layout, deepcopy(simulation.warehouse))
    simulation._event("Применён макет конструктора. Добавьте заказы для точек забора и отгрузки.", "operator")
    return await publish_state()
