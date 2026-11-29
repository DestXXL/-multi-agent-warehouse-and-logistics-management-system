import { memo, useMemo } from 'react'
import type { Rack, StorageLocation } from './App'
import { formatDimensions } from './units'
import { cuboidFaces, polygon, project, type Cuboid, type Material } from './warehouse-projection'

const steel = ['#8caa95', '#52715f', '#395a4a', '#3d5649'] as const
const lightSteel = ['#96aa99', '#617c6b', '#425c4b', '#526b59'] as const
const decks = ['#adbaaa', '#60796b', '#43594c', '#637566'] as const
const selectedDeck = ['#b6be9b', '#68875b', '#59734f', '#526d59'] as const
export const cardboard = ['#e4c797', '#c69d6b', '#ab8053', '#956b45'] as const

type Props = {
  rack: Rack; locations: StorageLocation[]; ratio: number; selectedLevel: number
  pickups?: ReadonlyMap<string, string>; unit: number
  selected: boolean; focusedByOrder: boolean; onSelect: (id: string) => void; onHover: (id: string | null) => void
}

export function volumeBox(bounds: Cuboid, material: Material) {
  return cuboidFaces(bounds, material).map(({ path, fill, edge }, index) =>
    <path key={index} d={path} fill={fill} stroke={edge} className="volume-face" />)
}

function beamHeight(type: string, pitch: number, ratio: number) {
  return Math.min((type.startsWith('pallet_') ? 138 : 75) * ratio, pitch / 6)
}

export function shelfElevation(rack: Rack, level: number, ratio: number) {
  const pitch = rack.height_mm * ratio / rack.levels
  return (level - 1) * pitch + beamHeight(rack.rack_type, pitch, ratio)
}

function makeFrame(width: number, depth: number, height: number, levels: number, bays: number, type: string, ratio: number) {
  const pallet = type.startsWith('pallet_')
  const pitch = height / levels
  const post = Math.min((pallet ? 118 : 83) * ratio, width / 8, depth / 7)
  const beam = beamHeight(type, pitch, ratio)
  const finish = pallet ? steel : lightSteel
  const left = -width / 2, back = -depth / 2
  const rail = Math.min(post, depth / 6)
  const postAt = (x: number, y: number, z: number) => volumeBox([x, y, z, post, post, pitch], finish)
  const uprightPair = (y: number, z: number) => <>
    {postAt(left + width - post, y, z)}
    {postAt(left, y, z)}
  </>
  return {
    left, back, bayWidth: width, bayDepth: depth, pitch, post, beam,
    shelves: Array.from({ length: levels }, (_, index) => {
      const z = index * pitch
      const top = z + beam
      const rear = uprightPair(back, z)
      const front = uprightPair(back + depth - post, z)
      const brace = (x: number) => {
        const rearY = back + post / 2, frontY = back + depth - post / 2
        const low = z + beam, high = z + pitch - beam
        const ends = index % 2 ? [high, low] : [low, high]
        const gauge = beam * .46
        return <path fill={finish[2]} d={polygon([[x,rearY,ends[0]], [x,frontY,ends[1]], [x,frontY,ends[1]+gauge], [x,rearY,ends[0]+gauge]])} />
      }
      const endRails = [left, left + width - post].map(x => <g key={x}>
        {pallet && brace(x)}
        {volumeBox([x, back, z + pitch - beam, post, depth, beam], finish)}
      </g>)
      const shelf = (material: Material) => <>
        {volumeBox([left, back, z, width, depth, beam], material)}
        {volumeBox([left, back + depth - rail, z, width, rail, beam], finish)}
      </>
      const dividers = Array.from({ length: bays - 1 }, (_, bay) => {
        const x = left + width * (bay + 1) / bays
        const [x1, y1] = project(x, back + post, top)
        const [x2, y2] = project(x, back + depth - post, top)
        return `M${x1} ${y1}L${x2} ${y2}`
      }).join('')
      return { rear, front, endRails, standard: shelf(decks), selected: shelf(selectedDeck), dividers }
    }),
  }
}

type Frame = ReturnType<typeof makeFrame>
type ContentProps = { frame: Frame; location: StorageLocation; ratio: number; pickup?: string }
const BayContents = memo(function BayContents({ frame, location, ratio, pickup }: ContentProps) {
  const { left, back, post, beam, pitch, bayWidth, bayDepth } = frame
  const inset = post + Math.min(0.25, bayWidth / 20, bayDepth / 20)
  const across = (bayWidth - inset * 2) / bayWidth
  const along = (bayDepth - inset * 2) / bayDepth
  const z = (location.level - 1) * pitch + beam
  const products = (location.items ?? (location.item ? [location.item] : [])).flatMap(item => item.unit_placements.map(placement => ({ item, placement })))
  // Locations share one shelf; each placement is relative to its own address.
  products.sort((a, b) => a.placement.y_mm - b.placement.y_mm || b.placement.x_mm - a.placement.x_mm)
  const x0 = left + inset + location.x_mm * ratio * across
  const y0 = back + inset + location.y_mm * ratio * along
  return <g data-storage-bay={location.id}>{products.map(({ item, placement: p }, index) => {
    const x = x0 + p.x_mm * ratio * across, y = y0 + p.y_mm * ratio * along
    const width = p.length_mm * ratio * across, depth = p.width_mm * ratio * along
    const usableHeight = pitch - beam
    const h = Math.min(usableHeight, p.height_mm * ratio * usableHeight / pitch)
    const tapeX = x + width * .43, tapeRight = x + width * .57
    const top = z + h
    return <g key={`${item.id}-${index}`} className={`volume-package${pickup === item.id ? ' is-picking' : ''}`}>
      <title>{`${item.name} · ${formatDimensions(p.length_mm, p.width_mm, p.height_mm)}`}</title>
      {volumeBox([x, y, z, width, depth, h], cardboard)}
      {width > 2 && depth > 1.8 && <path fill="#f4dbb6" fillOpacity=".75" d={polygon([[tapeX, y, top], [tapeRight, y, top], [tapeRight, y + depth, top], [tapeX, y + depth, top]])} />}
    </g>
  })}</g>
}, (previous, next) => {
  if (previous.frame !== next.frame || previous.ratio !== next.ratio || previous.pickup !== next.pickup) return false
  const a = previous.location, b = next.location
  if (a === b) return true
  if (a.id !== b.id || a.level !== b.level || a.x_mm !== b.x_mm || a.y_mm !== b.y_mm || a.package_count !== b.package_count) return false
  const before = a.items ?? (a.item ? [a.item] : []), after = b.items ?? (b.item ? [b.item] : [])
  return before.length === after.length && before.every((item, index) => {
    const other = after[index]
    return item.id === other.id && item.name === other.name && item.unit_placements.length === other.unit_placements.length && item.unit_placements.every((p, i) => {
      const q = other.unit_placements[i]
      return p.x_mm === q.x_mm && p.y_mm === q.y_mm && p.length_mm === q.length_mm && p.width_mm === q.width_mm && p.height_mm === q.height_mm
    })
  })
})

export function rackLabelAnchor(rack: Rack, ratio: number, unit: number) {
  return project((rack.position[0] + .5) * unit, (rack.position[1] + .5) * unit - rack.depth_mm * ratio / 2, rack.height_mm * ratio)
}

export function RackVolume({ rack, locations, ratio, selectedLevel, pickups, unit, selected, focusedByOrder, onSelect, onHover }: Props) {
  const width = rack.width_mm * ratio, depth = rack.depth_mm * ratio, height = rack.height_mm * ratio
  const frame = useMemo(() => makeFrame(width, depth, height, rack.levels, rack.positions_per_level, rack.rack_type, ratio), [width, depth, height, rack.levels, rack.positions_per_level, rack.rack_type, ratio])
  const [x, y] = project((rack.position[0] + .5) * unit, (rack.position[1] + .5) * unit)
  const byLevel = new Map<number, StorageLocation[]>()
  for (const location of locations) {
    const level = byLevel.get(location.level)
    if (level) level.push(location)
    else byLevel.set(location.level, [location])
  }
  return <g className={`scene-rack volume-rack${selected ? ' selected' : ''}${focusedByOrder ? ' work-rack' : ''}`}
    role="button" tabIndex={0} aria-pressed={selected}
    aria-label={`Стеллаж ${rack.id}, ${formatDimensions(rack.width_mm, rack.depth_mm, rack.height_mm)}, ${rack.levels} ярусов`}
    data-rack={rack.id} data-rack-type={rack.rack_type} transform={`translate(${x} ${y})`}
    onMouseEnter={() => onHover(rack.id)} onMouseLeave={() => onHover(null)} onFocus={() => onHover(rack.id)} onBlur={() => onHover(null)}
    onClick={() => onSelect(rack.id)} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); onSelect(rack.id) } }}>
    <path fill="transparent" d={polygon([
      [-width / 2, -depth / 2, height], [width / 2, -depth / 2, height],
      [width / 2, depth / 2, height], [width / 2, depth / 2, 0],
      [-width / 2, depth / 2, 0], [-width / 2, -depth / 2, 0],
    ])} />
    <g className="volume-footprint">
      <path className="volume-shadow" d={polygon([[-width/2, -depth/2, 0], [width/2+2, -depth/2, 0], [width/2+2, depth/2+2, 0], [-width/2, depth/2+2, 0]])} />
      <path className="volume-rack-outline" d={polygon([[-width/2-2,-depth/2-2,0],[width/2+2,-depth/2-2,0],[width/2+2,depth/2+2,0],[-width/2-2,depth/2+2,0]])} />
    </g>
    {frame.shelves.map((shelf, index) => {
      const level = index + 1
      const contents = byLevel.get(level) ?? []
      const occupied = contents.filter(location => location.package_count > 0).sort((a, b) => b.x_mm - a.x_mm)
      const beamMark = (location: StorageLocation) => {
        const x = frame.left + location.x_mm * ratio
        const w = location.width_mm * ratio
        const [x1, y] = project(x + w * .22, depth / 2, index * frame.pitch + frame.beam / 2)
        const [x2] = project(x + w * .78, depth / 2, index * frame.pitch + frame.beam / 2)
        return <path key={location.id} className="volume-occupied-mark" strokeWidth={Math.min(1.4, frame.beam * .45)} d={`M${x1} ${y}H${x2}`} />
      }
      return <g key={level} data-rack-level={level} data-packages={rack.levels_occupancy.find(info => info.level === level)?.packages ?? 0}>
        {shelf.rear}
        {level === selectedLevel ? shelf.selected : shelf.standard}
        <path className="volume-shelf-divider" d={shelf.dividers} />
        {occupied.map(location => <BayContents key={location.id} frame={frame} location={location} ratio={ratio} pickup={pickups?.get(location.id)} />)}
        {occupied.map(beamMark)}
        {shelf.endRails}
        {shelf.front}
      </g>
    })}
  </g>
}
