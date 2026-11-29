import { floorMarkings } from './service-aisles'
import TrafficMarkings, { type Lane } from './TrafficMarkings'
import { useEffect, useId, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react'
import type { Order, Rack, Robot, StorageLocation } from './App'
import { findAisleLabels } from './scene-geometry'
import { formatDimensions, formatPercent, occupancyPercent, NODE_SPACING_M } from './units'
import { RackVolume, cardboard, rackLabelAnchor, shelfElevation, volumeBox } from './RackVolume'
import SceneForklift, { forkliftPosition } from './SceneForklift'
import { floorPitch, floorMatrix, floorSkew, project } from './warehouse-projection'

type Point = [number, number]
type Props = {
  running: boolean; simulationSpeed: number
  tick: number; events: { order_id?: string; robot_id?: string; tick?: number }[]
  warehouse: { node_spacing_m?: number; roads?: { edges: [Point, Point][]; stops: Point[] }; lanes?: Lane[]; width: number; height: number; orders: Order[]; racks: Rack[]; robots: Robot[]; storage_locations: StorageLocation[]; obstacles: Point[]; closed_cells: Point[]; receiving_points?: Point[]; pickup_points: Point[]; shipping_points: Point[] }
  scale: { cellStepM: number; forkliftLengthM: number; forkliftWidthM: number }
  selectedRack: string | null; selectedRobot: string | null; target?: Point | null
  onRack: (id: string) => void; onRobot: (id: string) => void
}

function RackMapHint({ rack, locations }: { rack: Rack; locations: StorageLocation[] }) {
  const byLevel = new Map<number, Map<string, { name: string; quantity: number }>>()
  for (const location of locations) {
    const items = byLevel.get(location.level) ?? new Map<string, { name: string; quantity: number }>()
    for (const item of location.items ?? (location.item ? [location.item] : [])) {
      items.set(item.id, { name: item.name, quantity: item.quantity + (items.get(item.id)?.quantity ?? 0) })
    }
    byLevel.set(location.level, items)
  }
  return <div className="volume-rack-hint" role="tooltip">
    <strong>{rack.id} <span>{rack.rack_type_title}</span></strong>
    <span>{formatDimensions(rack.width_mm, rack.depth_mm, rack.height_mm)} · Ярусов {rack.levels}</span>
    <span>Мест занято {rack.occupied_locations} из {rack.location_count} · Грузовых мест {rack.package_count}</span>
    <dl>{rack.levels_occupancy.map(({ level, occupied, total, packages }) => {
      const products = [...(byLevel.get(level)?.values() ?? [])]
      return <div key={level}>
        <dt>Ярус {level} <span>{occupied}/{total}</span></dt>
        <dd>{packages ? products.map(item => `${item.name} ×${item.quantity}`).join(', ') : 'Пусто'}</dd>
      </div>
    })}</dl>
  </div>
}

const unit = 64
const emptyLocations: StorageLocation[] = []

/** One floor plan and one set of controls for both projections. */
export default function WarehouseScene({ warehouse: w, scale, selectedRack, selectedRobot, target, onRack, onRobot, running, simulationSpeed, tick, events }: Props) {
  const id = useId().replace(/:/g, '')
  const [volume, setVolume] = useState(true)
  const [zoom, setZoom] = useState(1)
  const [pan, setPan] = useState({ x: 0, y: 0 })
  const [hovered, setHovered] = useState<string | null>(null)
  const [level, setLevel] = useState(1)
  const [showLanes, setShowLanes] = useState(true)
  const [showAccess, setShowAccess] = useState(false)
  const access = useMemo(() => floorMarkings(w), [w])
  const [showRoutes, setShowRoutes] = useState(true)
  const spacing = w.node_spacing_m ?? NODE_SPACING_M
  const [showDimensions, setShowDimensions] = useState(false)
  const [forkliftLabels, setForkliftLabels] = useState<SVGGElement | null>(null)
  const [viewportSize, setViewportSize] = useState<{ width: number; height: number } | null>(null)
  const viewportRef = useRef<HTMLDivElement>(null)
  const resizeDrag = useRef<{ x: number; y: number; width: number; height: number } | null>(null)
  const aisles = useMemo(() => showDimensions ? findAisleLabels(w, scale.cellStepM, scale.forkliftWidthM) : [], [showDimensions, w.racks, w.obstacles, scale.cellStepM, scale.forkliftWidthM])
  const drag = useRef<{ x: number; y: number; px: number; py: number } | null>(null)
  const svg = useRef<SVGSVGElement>(null)
  const ratio = unit / (scale.cellStepM * 1000)
  const vehicleWidth = scale.forkliftWidthM * 1000 * ratio, vehicleLength = scale.forkliftLengthM * 1000 * ratio
  const floorWidth = w.width * unit, floorHeight = w.height * unit
  const [labelSize, setLabelSize] = useState(16)
  const plates = useMemo(() => {
    const placed: { rack: Rack; x: number; y: number; anchor: number; size: number; plateWidth: number }[] = []
    if (!volume) return placed
    const columns = new Map<number, typeof placed>()
    const anchors = w.racks.map(rack => ({ rack, point: rackLabelAnchor(rack, ratio, unit) }))
    anchors.sort((a, b) => b.point[1] - a.point[1] || a.point[0] - b.point[0])
    for (const { rack, point: [x, anchor] } of anchors) {
      const size = Math.min(labelSize, 48 / (rack.id.length * .63))
      const plateWidth = rack.id.length * size * .63 + 6
      let y = anchor - 2
      const column = Math.floor(x / unit)
      const nearby = [column - 1, column, column + 1].flatMap(key => columns.get(key) ?? [])
      for (const other of nearby.sort((a, b) => b.y - a.y)) {
        if (Math.abs(x - other.x) < (plateWidth + other.plateWidth) / 2 + 1 &&
            y + 3 > other.y - other.size && y - size < other.y + 3) y = other.y - other.size - 4
      }
      const plate = { rack, x, y, anchor, size, plateWidth }
      placed.push(plate)
      const bucket = columns.get(column)
      if (bucket) bucket.push(plate)
      else columns.set(column, [plate])
    }
    return placed.sort((a, b) => a.y - b.y)
  }, [w.racks, volume, ratio, labelSize])
  const bounds = useMemo(() => {
    let left = 0, top = 0, right = floorWidth, bottom = floorHeight
    if (volume) {
      right = project(floorWidth, floorHeight)[0]
      bottom = floorHeight * floorPitch + 7
      for (const rack of w.racks) {
        const x = (rack.position[0] + .5) * unit, y = (rack.position[1] + .5) * unit
        const halfWidth = rack.width_mm * ratio / 2, halfDepth = rack.depth_mm * ratio / 2
        const [rightEdge] = project(x + halfWidth, y + halfDepth)
        const [leftEdge, topEdge] = project(x - halfWidth, y - halfDepth, rack.height_mm * ratio)
        left = Math.min(left, leftEdge)
        top = Math.min(top, topEdge)
        right = Math.max(right, rightEdge)
        bottom = Math.max(bottom, (y + halfDepth) * floorPitch + 18)
      }
      for (const plate of plates) {
        top = Math.min(top, plate.y - plate.size)
        left = Math.min(left, plate.x - plate.plateWidth / 2)
        right = Math.max(right, plate.x + plate.plateWidth / 2)
      }
    }
    const padding = volume ? (showDimensions ? 30 : 10) : 32
    return { x: left - padding, y: top - padding, width: right - left + padding * 2, height: bottom - top + padding * 2 }
  }, [floorWidth, floorHeight, ratio, vehicleWidth, vehicleLength, volume, showDimensions, w.racks, plates])
  const { width, height } = bounds
  useEffect(() => {
    const node = svg.current
    if (!node) return
    const observer = new ResizeObserver(() => {
      const box = node.getBoundingClientRect()
      const ratio = Math.min(box.width / width, box.height / height)
      setLabelSize(Math.min(23, Math.max(volume ? 10 : 14, 11 / Math.max(.1, ratio))))
    })
    observer.observe(node)
    return () => observer.disconnect()
  }, [width, height, volume])
  const locations = useMemo(() => {
    const byRack = new Map<string, StorageLocation[]>()
    const byId = new Map<string, StorageLocation>()
    for (const location of w.storage_locations) {
      byId.set(location.id, location)
      const rack = byRack.get(location.rack_id)
      if (rack) rack.push(location)
      else byRack.set(location.rack_id, [location])
    }
    return { byRack, byId }
  }, [w.storage_locations])
  const pickups = new Map<string, string>()
  for (const robot of w.robots) {
    if (robot.driver_phase === 'confirm_pickup' && robot.pickup_location_id && robot.pickup_product_id) pickups.set(robot.pickup_location_id, robot.pickup_product_id)
  }
  const racksById = new Map(w.racks.map(rack => [rack.id, rack]))
  const ordersById = new Map(w.orders.map(order => [order.id, order]))
  const stagedOrders = new Map<string, Order>()
  const shippedOrders = new Map<string, Order>()
  if (volume) {
    for (const order of w.orders) {
      if (order.inbound_places?.length && ['pending', 'assigned', 'picking'].includes(order.status)) stagedOrders.set(order.pickup.join(','), order)
    }
    for (const event of events) {
      if (!event.robot_id || !event.order_id || event.tick === undefined || tick - event.tick > 8) continue
      const order = ordersById.get(event.order_id)
      if (order?.status === 'completed' && !order.inbound_places?.length && !shippedOrders.has(order.dropoff.join(','))) shippedOrders.set(order.dropoff.join(','), order)
    }
  }
  const maxLevel = Math.max(1, ...w.racks.map(r => r.levels))
  const visibleLevel = Math.min(level, maxLevel)
  const tip = hovered ? racksById.get(hovered) : undefined
  const route = w.robots.find(r => r.id === selectedRobot)
  const job = w.orders.find(o => o.id === route?.order_id)
  const picking = route && ['offered', 'to_pickup', 'confirm_pickup'].includes(route.driver_phase)
  const focusRack = picking ? job?.storage_location_id?.split('-L')[0] : undefined
  const gateIndex = job ? w.shipping_points.findIndex(p => p[0] === job.dropoff[0] && p[1] === job.dropoff[1]) : -1
  const nextStop = focusRack ? `Стеллаж ${focusRack}` : job && gateIndex >= 0 ? `Ворота ${gateIndex + 1}` : route?.driver_phase === 'returning' ? 'Стоянка' : ''
  const center = (p: Point) => `${p[0] * unit + 32},${p[1] * unit + 32}`
  const cargoAt = (points: Point[], orders: Map<string, Order>, kind: string) => points.flatMap(dock => {
    const order = orders.get(dock.join(','))
    return order ? [{ key: `${kind}-${dock}`, depth: (dock[1] + .35) * unit, dock, order }] : []
  })
  const worldObjects = [
    ...cargoAt(w.receiving_points ?? [], stagedOrders, 'receiving'),
    ...cargoAt(w.shipping_points, shippedOrders, 'shipping'),
    ...w.racks.map(rack => ({ key: `rack-${rack.id}`, depth: (rack.position[1] + .5) * unit + rack.depth_mm * ratio / 2, rack } as const)),
    ...w.robots.map(robot => ({ key: `robot-${robot.id}`, depth: forkliftPosition(robot, unit, spacing)[1] + Math.min(vehicleWidth, vehicleLength) / 2, robot } as const)),
  ]
  if (volume) worldObjects.sort((a, b) => a.depth - b.depth)

  const mapCenterX = bounds.x + width / 2, mapCenterY = bounds.y + height / 2
  function reset() { setZoom(1); setPan({ x: 0, y: 0 }) }
  function zoomBy(amount: number) { setZoom(current => Math.max(1, Math.min(3, current + amount))) }
  function scenePointer(event: ReactPointerEvent<SVGSVGElement>) {
    const matrix = event.currentTarget.getScreenCTM()
    return matrix ? new DOMPoint(event.clientX, event.clientY).matrixTransform(matrix.inverse()) : null
  }
  const beginViewportResize = (event: ReactPointerEvent<HTMLButtonElement>) => {
    event.preventDefault()
    event.stopPropagation()
    const bounds = viewportRef.current?.getBoundingClientRect()
    if (!bounds) return
    resizeDrag.current = { x: event.clientX, y: event.clientY, width: bounds.width, height: bounds.height }
    event.currentTarget.setPointerCapture(event.pointerId)
  }
  const moveViewportResize = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (!resizeDrag.current) return
    const maxWidth = Math.max(280, viewportRef.current?.parentElement?.clientWidth ?? window.innerWidth)
    const maxHeight = Math.max(320, Math.min(window.innerHeight - 150, 1200))
    setViewportSize({
      width: Math.max(280, Math.min(maxWidth, resizeDrag.current.width + event.clientX - resizeDrag.current.x)),
      height: Math.max(320, Math.min(maxHeight, resizeDrag.current.height + event.clientY - resizeDrag.current.y)),
    })
  }
  const endViewportResize = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId)
    resizeDrag.current = null
  }
  return <div className="scene-container">
    <div className="scene-toolbar">
      <span className="floor-map-key" title={nextStop ? `${route?.id} → ${nextStop}` : undefined}>{nextStop ? <><i />{route?.id} → {nextStop}</> : 'План склада'}</span>
      <details className="floor-layers"><summary>Слои карты</summary><div>
        <label>{volume ? 'Выделить ярус' : 'Ярус'} <select value={visibleLevel} onChange={e => setLevel(Number(e.target.value))}>{Array.from({ length: maxLevel }, (_, i) => <option key={i} value={i + 1}>{i + 1}</option>)}</select></label>
        <label><input type="checkbox" checked={showRoutes} onChange={e => setShowRoutes(e.target.checked)} />Маршруты</label>
        {!!w.lanes?.length && <label><input type="checkbox" checked={showLanes} onChange={e => setShowLanes(e.target.checked)} />Направления проездов</label>}
        <label><input type="checkbox" checked={showAccess} onChange={e => setShowAccess(e.target.checked)} />Места отбора</label>
        <label><input type="checkbox" checked={showDimensions} onChange={e => setShowDimensions(e.target.checked)} />Размеры и координаты</label>
      </div></details>
      <div className="scene-projection" role="group" aria-label="Вид карты">
        <button type="button" aria-pressed={!volume} onClick={() => { setVolume(false); setHovered(null) }}>2D</button>
        <button type="button" aria-pressed={volume} onClick={() => { setVolume(true); setHovered(null) }}>2.5D</button>
      </div>
      <div className="scene-camera" role="group" aria-label="Масштаб карты">
        <button type="button" aria-label="Уменьшить карту" disabled={zoom <= 1} onClick={() => zoomBy(-0.25)}>–</button>
        <output>{Math.round(zoom * 100)}%</output>
        <button type="button" aria-label="Увеличить карту" disabled={zoom >= 3} onClick={() => zoomBy(0.25)}>+</button>
        <button type="button" aria-label="Показать весь склад" title="Показать весь склад" onClick={reset}>↺</button>
      </div>
    </div>
    <div ref={viewportRef} className="scene-viewport" style={viewportSize ? { width: `${viewportSize.width}px`, height: `${viewportSize.height}px` } : undefined}>
      <svg ref={svg} className={`warehouse-scene floor-plan${volume ? ' volume-plan' : ''}`} viewBox={`${bounds.x} ${bounds.y} ${width} ${height}`} role="group" aria-label="Интерактивная карта склада. Стеллажи и погрузчики доступны клавишей Tab." tabIndex={0}
        onKeyDown={event => {
          if (event.target !== event.currentTarget) return
          if (event.key === '+' || event.key === '=') zoomBy(0.25)
          else if (event.key === '-') zoomBy(-0.25)
          else if (event.key === '0' || event.key === 'Escape') reset()
          else if (event.key.startsWith('Arrow')) { event.preventDefault(); setPan(p => ({ x: p.x + (event.key === 'ArrowLeft' ? 32 : event.key === 'ArrowRight' ? -32 : 0), y: p.y + (event.key === 'ArrowUp' ? 32 : event.key === 'ArrowDown' ? -32 : 0) })) }
        }}
        onPointerDown={event => {
          if ((event.target as Element).closest('[role="button"],[data-rack-label]')) return
          const point = scenePointer(event)
          if (!point) return
          drag.current = { x: point.x, y: point.y, px: pan.x, py: pan.y }
          event.currentTarget.setPointerCapture(event.pointerId)
        }}
        onPointerMove={event => { if (!drag.current) return; const point = scenePointer(event); if (point) setPan({ x: drag.current.px + point.x - drag.current.x, y: drag.current.py + point.y - drag.current.y }) }}
        onPointerUp={() => { drag.current = null }} onLostPointerCapture={() => { drag.current = null }}>
        <defs>
          <pattern id={`${id}-slab`} width={unit * 2} height={unit * 2} patternUnits="userSpaceOnUse">
            <rect width={unit * 2} height={unit * 2} fill="var(--map-floor)" />
            <path d={`M0 ${unit * 2}V0H${unit * 2}`} fill="none" stroke="var(--map-border)" strokeOpacity=".28" strokeWidth="1.4" />
          </pattern>
          <pattern id={`${id}-closed`} width="12" height="12" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="6" height="12" fill="#e66d75" fillOpacity=".22" /></pattern>
          <marker id={`${id}-arrow`} viewBox="0 0 10 10" refX="5" refY="5" markerWidth="5" markerHeight="5" orient="auto"><path d="M 0 0 L 10 5 L 0 10 z" fill="var(--route)" /></marker>
        </defs>
        <g transform={`translate(${pan.x + mapCenterX * (1 - zoom)} ${pan.y + mapCenterY * (1 - zoom)}) scale(${zoom})`}>
          {volume && <g className="volume-plinth">{volumeBox([0, 0, -8, floorWidth, floorHeight, 8], ['#e5e3d9', '#b5b8aa', '#a1a99c', '#909b8e'])}</g>}
          <g className="scene-ground" transform={volume ? floorMatrix : undefined}>
            <rect width={floorWidth} height={floorHeight} rx="3" fill={`url(#${id}-slab)`} stroke="var(--map-border)" />
            {showDimensions && Array.from({ length: Math.ceil(w.width * scale.cellStepM / 5) }, (_, i) => <text key={i} className="scene-axis" x={i * 5 * unit / scale.cellStepM} y="-12" textAnchor="middle">{i * 5} м</text>)}
            {showDimensions && Array.from({ length: Math.ceil(w.height * scale.cellStepM / 5) }, (_, i) => <text key={i} className="scene-axis" x="-14" y={i * 5 * unit / scale.cellStepM + 4} textAnchor="middle">{i * 5}</text>)}
            <g transform={`scale(${unit})`} pointerEvents="none" aria-label="Промышленная разметка пола">
              <path d={access.storage} fill="var(--map-rack)" opacity=".3" />
              <path d={access.perimeter} fill="none" stroke="var(--accent)" strokeWidth=".022" opacity=".52" />
              {access.road && <path d={access.road} fill="none" stroke="var(--muted)" strokeWidth={volume ? .78 : .62} opacity={volume ? .25 : .12} strokeLinecap="round" />}
              {showAccess && access.stops.map(([x,y]) => <path key={x+','+y} d={`M${x+.37} ${y+.5}h.26`} stroke="var(--muted)" strokeWidth=".045" />)}
              {w.robots.map(robot => <rect key={robot.id} x={robot.home[0]+.1} y={robot.home[1]+.1} width=".8" height=".8" rx=".04" fill="none" stroke="var(--vehicle)" strokeWidth=".028" strokeDasharray=".18 .09"><title>Стоянка {robot.id}</title></rect>)}
            </g>
            {showLanes && w.lanes && <TrafficMarkings lanes={w.lanes} unit={unit} />}
            {w.obstacles.filter(p => !w.racks.some(r => r.position[0] === p[0] && r.position[1] === p[1])).map(p => <rect key={`wall-${p}`} x={p[0] * unit + 3} y={p[1] * unit + 3} width="58" height="58" fill="var(--map-wall)" />)}
            {w.receiving_points?.map(([x,y]) => <g key={`receiving-${x},${y}`} className="dock-mark" transform={`translate(${(x+.5)*unit} ${(y+.5)*unit})`}>
              <rect x="-28" y="-26" width="56" height="52" rx="5" />
              <path d="M0 -20v12 m-5 -5 5 5 5 -5 M-12 -9v6h24v-6" strokeLinecap="round" strokeLinejoin="round" />
              <text transform={volume ? `translate(0 14) matrix(1 0 ${-floorSkew / floorPitch} ${1 / floorPitch} 0 0)` : undefined} y={volume ? 0 : 14} textAnchor="middle">Приёмка</text>
              <title>Поступление товара на склад</title>
            </g>)}
            {w.shipping_points.map(([x,y], index) => <g key={`shipping-${x},${y}`} className={`dock-mark ${job && !picking && gateIndex === index ? 'is-target' : ''}`} transform={`translate(${(x+.5)*unit} ${(y+.5)*unit})`}>
              <rect x="-28" y="-26" width="56" height="52" rx="5" />
              <path d="M-12 -3v-12h24v12 M-8 -11H8 M-8 -7H8" />
              <text transform={volume ? `translate(0 14) matrix(1 0 ${-floorSkew / floorPitch} ${1 / floorPitch} 0 0)` : undefined} y={volume ? 0 : 14} textAnchor="middle">{'Вывоз '+(index+1)}</text>
              <title>{'Ворота отгрузки '+(index+1)}</title>
            </g>)}
            {target && <g className="scene-target"><rect x={target[0] * unit + 5} y={target[1] * unit + 5} width="54" height="54" rx="4" /><text x={target[0] * unit + 32} y={target[1] * unit + 16} textAnchor="middle">Цель</text></g>}
            {showRoutes && w.robots.filter(r => r.route.length && (!route || r.id === route.id)).map(r => {
              const start = forkliftPosition(r, unit, spacing).join(',')
              return <polyline key={r.id} className="scene-route" opacity={route ? 1 : .7} points={[start, ...r.route.map(center)].join(' ')} markerEnd={`url(#${id}-arrow)`}><title>Маршрут {r.id}</title></polyline>
            })}
            {[...aisles].map(([point, aisle]) => {
              const [x, y] = point.split(',').map(Number)
              return <g key={`aisle-${point}`} className={`scene-aisle ${aisle.fitsForklift ? '' : 'too-narrow'}`}><rect x={x * unit + 8} y={y * unit + 22} width="48" height="20" rx="3" /><text x={x * unit + 32} y={y * unit + 36} textAnchor="middle">{aisle.widthM.toLocaleString('ru', { maximumFractionDigits: 1 })} м</text><title>{`Расчётный проезд: ${aisle.widthM.toFixed(1)} м. ${aisle.fitsForklift ? 'Шире корпуса погрузчика' : 'Уже корпуса погрузчика'}. Демо-масштаб, не проверка проходимости.`}</title></g>
            })}
            {w.closed_cells.map(p => <g key={`closed-${p}`} className="scene-closure"><rect x={p[0] * unit + 2} y={p[1] * unit + 2} width="60" height="60" fill={`url(#${id}-closed)`} stroke="#e66d75" /><text x={p[0] * unit + 32} y={p[1] * unit + 39} textAnchor="middle" fill="#e66d75" fontSize="24">!</text><title>Проезд перекрыт</title></g>)}
          </g>
          {worldObjects.map(object => {
            if ('dock' in object) return <DockCargo key={object.key} point={object.dock} order={object.order} ratio={ratio} />
            if ('rack' in object) {
              const rack = object.rack
              if (volume) return <RackVolume key={object.key} rack={rack}
                locations={locations.byRack.get(rack.id) ?? emptyLocations} ratio={ratio} unit={unit}
                selectedLevel={visibleLevel} pickups={pickups}
                selected={rack.id === selectedRack} focusedByOrder={rack.id === focusRack} onSelect={onRack} onHover={setHovered} />

              const rw = rack.width_mm * ratio, rd = rack.depth_mm * ratio
              const x = rack.position[0] * unit + 32 - rw / 2, y = rack.position[1] * unit + 32 - rd / 2
              return <g key={object.key} role="button" tabIndex={0} aria-label={`Стеллаж ${rack.id}, ${formatDimensions(rack.width_mm, rack.depth_mm, rack.height_mm)}, ${rack.levels} ярусов`} aria-pressed={rack.id === selectedRack} className={`scene-rack ${rack.id === focusRack ? 'work-rack' : ''} ${rack.id === selectedRack ? 'selected' : ''} ${visibleLevel > rack.levels ? 'no-level' : ''}`}
                onMouseEnter={() => setHovered(rack.id)} onMouseLeave={() => setHovered(null)} onFocus={() => setHovered(rack.id)} onBlur={() => setHovered(null)} onClick={() => onRack(rack.id)} onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onRack(rack.id) } }}>
                <rect className="rack-hit-area" x={rack.position[0] * unit + 2} y={rack.position[1] * unit + 2} width={60} height={60} rx="3" />
                {rack.id === focusRack && <rect className="target-bay" x={rack.position[0]*unit+2} y={rack.position[1]*unit+2} width={unit-4} height={unit-4} rx="5" />}
                <rect className="rack-deck" x={x} y={y} width={rw} height={rd} />
                {(locations.byRack.get(rack.id) ?? emptyLocations).filter(l => l.level === visibleLevel).flatMap(l => l.items.flatMap(item => item.unit_placements.map((box, index) => <rect key={`${l.id}-${item.id}-${index}`} className={`scene-package ${pickups.get(l.id) === item.id ? 'package-picking' : ''}`} x={x + (l.x_mm + box.x_mm) * ratio} y={y + (l.y_mm + box.y_mm) * ratio} width={box.length_mm * ratio} height={box.width_mm * ratio}><title>{`${item.name} · ${formatDimensions(box.length_mm, box.width_mm, box.height_mm)}`}</title></rect>)))}
                <path className="rack-frame" d={`M ${x} ${y} H ${x + rw} V ${y + rd} H ${x} Z M ${x + rw / 2} ${y} V ${y + rd}`} />
                <path className="rack-end-panels" d={`M ${x} ${y} V ${y + rd} M ${x + rw} ${y} V ${y + rd}`} />
                <path className="rack-beams" d={`M${x} ${y+1}h${rw} M${x} ${y+rd-1}h${rw}`} />
                <text className="scene-rack-label" style={{ fontSize: labelSize }} x={x + rw / 2} y={y + rd + labelSize} textAnchor="middle">{rack.id}</text>
              </g>
            }
            const robot = object.robot
            const order = robot.order_id ? ordersById.get(robot.order_id) : undefined
            const workAddress = robot.driver_phase === 'confirm_pickup' ? robot.pickup_location_id
              : robot.driver_phase === 'confirm_delivery' && order?.inbound_places?.length ? order.storage_location_id : null
            const workLocation = workAddress ? locations.byId.get(workAddress) : undefined
            const workRack = workLocation ? racksById.get(workLocation.rack_id) : undefined
            const lift = workRack && workLocation ? Math.max(0, shelfElevation(workRack, workLocation.level, ratio) - vehicleWidth * .16) : 0
            return <SceneForklift key={object.key} volume={volume} robot={robot} order={order} unit={unit} spacing={spacing}
              speed={simulationSpeed} tick={tick} running={running} width={vehicleWidth} length={vehicleLength} ratio={ratio} lift={lift}
              labels={forkliftLabels} plates={plates} labelSize={labelSize} selected={robot.id === selectedRobot} onSelect={() => onRobot(robot.id)} />
          })}
          {volume && <g className="volume-rack-labels" aria-hidden="true">
            {plates.map(({rack, x, y, anchor, size, plateWidth}) => {
              return <g key={rack.id} transform={`translate(${x} ${y})`} data-rack-label={rack.id}
                className={`rack-plate${rack.id === selectedRack ? ' selected' : ''}${rack.id === focusRack ? ' work-rack' : ''}`}
                onMouseEnter={() => setHovered(rack.id)} onMouseLeave={() => setHovered(null)} onClick={() => onRack(rack.id)}>
                {anchor - y > 3 && <path d={`M0 2V${anchor - y}`} stroke="#708476" pointerEvents="none" />}
                <rect x={-plateWidth / 2} y={-size} width={plateWidth} height={size + 2} rx="2" />
                <text textAnchor="middle" y={-1} fontSize={size}>{rack.id}</text>
              </g>
            })}
          </g>}
          <g ref={setForkliftLabels} className="volume-robot-labels" />
        </g>
      </svg>
      {volume && tip && <RackMapHint rack={tip} locations={locations.byRack.get(tip.id) ?? emptyLocations} />}
      <button type="button" className="scene-resize-handle" aria-label="Изменить размер карты" title="Потяните, чтобы изменить размер карты" onPointerDown={beginViewportResize} onPointerMove={moveViewportResize} onPointerUp={endViewportResize} onPointerCancel={endViewportResize}><span aria-hidden="true">◢</span></button>

    </div>
    <div className="scene-speedometer" aria-label="Скорость выбранного погрузчика">
      {tip && !volume ? <span className="floor-object-hint"><strong>{tip.id}</strong> · {tip.rack_type_title} · {formatPercent(occupancyPercent(tip.occupied_locations, tip.location_count))}% мест занято</span> : <>
      <small>{route ? `Погрузчик ${route.id}` : 'Скорость погрузчика'}</small>
      <strong>{route ? (running && route.motion === 'moving' && !route.stopped_by_operator ? '5,4' : '0') : '–'} <span>км/ч</span></strong>
      <small>{!route ? 'Выберите погрузчик на карте' : !running ? 'На паузе' : route.stopped_by_operator ? 'Остановлен оператором' : route.motion === 'moving' ? 'Движение · 1,5 м/с' : route.motion === 'turning' ? 'Поворот на месте' : 'Стоит'} · ×{simulationSpeed}</small>
      </>}
    </div>
    {showDimensions && <div className="scene-caption"><span>{showLanes && w.lanes?.length ? 'Стрелка – направление потока · сплошная – граница встречных полос' : 'Перетащите карту · + / – для масштаба'}</span><span>{showAccess && 'Штрих у полки – место отбора · '}Контур – зона хранения · {volume ? `Выделен ярус ${visibleLevel}` : `Грузы на ярусе ${visibleLevel}`} · координаты от верхнего левого угла, м</span></div>}
  </div>
}

function DockCargo({ point, order, ratio }: { point: Point; order?: Order; ratio: number }) {
  if (!order) return null
  const [x, y] = project((point[0] + .77) * unit, (point[1] + .35) * unit)
  const width = Math.max(8, Math.min(18, (order.length_mm ?? 400) * ratio))
  const depth = Math.max(6, Math.min(14, (order.width_mm ?? 300) * ratio))
  const height = Math.max(5, Math.min(14, (order.height_mm ?? 250) * ratio))
  return <g transform={`translate(${x} ${y})`} data-dock-cargo={order.status === 'completed' ? 'shipped' : 'staged'}>
    <title>{order.status === 'completed' ? `Отгружено · ${order.item} · ${order.quantity} шт.` : `На приёмке · ${order.item} · ${order.quantity} шт.`}</title>
    {volumeBox([-width / 2, -depth / 2, 0, width, depth, height], cardboard)}
  </g>
}
