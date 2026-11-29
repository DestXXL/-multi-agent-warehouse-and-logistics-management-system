import { useLayoutEffect, useRef } from 'react'
import { createPortal } from 'react-dom'
import type { Order, Robot } from './App'
import { forkliftShape, maxForkliftFaces } from './forklift-geometry'
import { floorPitch, project } from './warehouse-projection'

export function forkliftPosition(robot: Robot, unit: number, spacing: number) {
  const [x, y] = robot.position_m ?? [(robot.position[0] + .5) * spacing, (robot.position[1] + .5) * spacing]
  return [x * unit / spacing, y * unit / spacing] as const
}

type Props = {
  robot: Robot; order?: Order; volume: boolean; running: boolean; speed: number; tick: number; unit: number; spacing: number
  plates: readonly { x: number; y: number; size: number; plateWidth: number }[]
  labels: SVGGElement | null
  width: number; length: number; ratio: number; lift: number; labelSize: number; selected: boolean; onSelect: () => void
}

type Pose = { x: number; y: number; angle: number; lift: number }
type PoseSample = { pose: Pose; tick: number; time: number }

function samePose(a: Pose, b: Pose) {
  return a.x === b.x && a.y === b.y && a.angle === b.angle && a.lift === b.lift
}

function interpolatePose(from: Pose, to: Pose, fraction: number): Pose {
  const turn = ((to.angle - from.angle) % 360 + 540) % 360 - 180
  return {
    x: from.x + (to.x - from.x) * fraction,
    y: from.y + (to.y - from.y) * fraction,
    angle: from.angle + turn * fraction,
    lift: from.lift + (to.lift - from.lift) * fraction,
  }
}

const statusNames = { idle: 'Свободен', moving: 'В работе', waiting: 'Ожидает', stopped: 'Остановлен' }
const faceSlots = Array.from({ length: maxForkliftFaces }, (_, i) => <path key={i} className="volume-face" />)

export default function SceneForklift({ robot, order, volume, running, speed, tick, unit, spacing, width, length, ratio, lift, labelSize, selected, labels, plates, onSelect }: Props) {
  const body = useRef<SVGGElement>(null)
  const flat = useRef<SVGGElement>(null)
  const faces = useRef<SVGGElement>(null)
  const label = useRef<SVGGElement>(null)
  const ground = useRef<SVGPathElement>(null)
  const [x, y] = forkliftPosition(robot, unit, spacing)
  const angle = robot.heading + 90
  const pose = useRef({ x, y, angle, lift })
  const samples = useRef<PoseSample[]>([])
  const playbackSpeed = useRef(speed)
  const cargo = robot.carrying_item ? order : undefined
  const forkliftPose = useRef<{ angle: number; lift: number; width: number; length: number; ratio: number; cargoSize: string; group: SVGGElement } | null>(null)
  const labelY = (Math.max(length, width) / 2) * floorPitch + labelSize * .8 + 3
  const plateLayout = useRef(plates)
  plateLayout.current = plates
  useLayoutEffect(() => {
    const group = faces.current
    const paths = group?.children
    const cargoSize = robot.carrying_item ? `${cargo?.length_mm},${cargo?.width_mm},${cargo?.height_mm}` : ''
    const drawPose = (current: Pose) => {
      pose.current = current
      const [px, py] = volume ? project(current.x, current.y) : [current.x, current.y]
      const offset = `translate(${px} ${py})`
      body.current?.setAttribute('transform', offset)
      if (label.current) {
        // Keep moving vehicle badges clear of fixed rack identifiers.
        const halfWidth = (robot.id.length + 2) * labelSize * .33
        let baseline = py + labelY
        for (const plate of plateLayout.current) {
          if (Math.abs(plate.x - px) < halfWidth + plate.plateWidth / 2 &&
              baseline + 2 > plate.y - plate.size && baseline - labelSize < plate.y + 3) {
            baseline = plate.y + labelSize + 4
          }
        }
        label.current.setAttribute('transform', `translate(${px} ${baseline - labelY})`)
      }
      flat.current?.setAttribute('transform', `rotate(${current.angle})`)
      if (!group || !paths) return
      const previous = forkliftPose.current
      if (previous?.group === group && previous.angle === current.angle && previous.lift === current.lift && previous.width === width && previous.length === length && previous.ratio === ratio && previous.cargoSize === cargoSize) return
      forkliftPose.current = { group, angle: current.angle, lift: current.lift, width, length, ratio, cargoSize }
      const model = forkliftShape(width, length, current.lift, current.angle, cargo, robot.carrying_item, ratio)
      ground.current?.setAttribute('d', model.ground)
      for (let index = 0; index < paths.length; index++) {
        const element = paths[index], face = model.faces[index]
        if (!face) { element.removeAttribute('d'); continue }
        element.setAttribute('d', face.path)
        element.setAttribute('fill', face.fill)
        element.setAttribute('stroke', face.edge)
      }
    }
    const now = performance.now()
    const duration = 1000 / speed
    const target = { x, y, angle, lift }
    const queue = samples.current
    while (queue.length > 1 && queue[1].time <= now) queue.shift()
    const previous = queue[queue.length - 1]
    if (!running || robot.stopped_by_operator || !previous || tick < previous.tick ||
        Math.hypot(x - previous.pose.x, y - previous.pose.y) > unit * 1.1 ||
        window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      queue.splice(0, queue.length, { pose: target, tick, time: now })
      playbackSpeed.current = speed
      drawPose(target)
      return
    }

    if (playbackSpeed.current !== speed) {
      for (const sample of queue) sample.time = now + (sample.time - now) * playbackSpeed.current / speed
      playbackSpeed.current = speed
    }
    if (tick > previous.tick) {
      // Allow a tick of arrival jitter at high speed without delaying slow playback by a second.
      const playoutDelay = duration + Math.min(duration, 200)
      const rebased = previous.time <= now || previous.time > now + playoutDelay + duration || tick > previous.tick + 1
      if (rebased) {
        queue.splice(0, queue.length, { pose: pose.current, tick: previous.tick, time: now })
      }
      const deadline = now + playoutDelay
      const expected = rebased ? deadline : previous.time + duration
      const drift = deadline - expected
      const correction = Math.max(-duration / 10, Math.min(duration / 10, drift / 10))
      queue.push({ pose: target, tick, time: expected + correction })
    } else if (!samePose(target, previous.pose)) {
      queue.splice(0, queue.length, { pose: pose.current, tick, time: now }, { pose: target, tick, time: now + duration })
    }

    drawPose(pose.current)
    if (queue.every(sample => samePose(sample.pose, pose.current))) return

    let frame: number
    function draw(time: number) {
      while (queue.length > 1 && queue[1].time <= time) queue.shift()
      const [from, to] = queue
      const current = to && time > from.time && !samePose(from.pose, to.pose)
        ? interpolatePose(from.pose, to.pose, (time - from.time) / (to.time - from.time))
        : from.pose
      if (!samePose(pose.current, current)) drawPose(current)
      if (to) frame = requestAnimationFrame(draw)
    }
    frame = requestAnimationFrame(draw)
    return () => cancelAnimationFrame(frame)
  }, [x, y, angle, lift, unit, speed, tick, running, robot.stopped_by_operator, robot.carrying_item, width, length, volume, cargo?.length_mm, cargo?.width_mm, cargo?.height_mm, ratio, labels, labelSize, robot.id, plates])

  const status = robot.motion === 'turning' && robot.status === 'moving' ? 'Поворачивает' : statusNames[robot.status]
  return <g role="button" tabIndex={0} aria-label={`Погрузчик ${robot.id}, выбрать`} aria-pressed={selected} aria-description={status}
    data-robot={robot.id} data-heading={robot.heading} data-motion={robot.motion} data-carrying={robot.carrying_item} data-lift={lift}
    className={`scene-robot ${robot.status}${volume ? ' volume-robot' : ''}${selected ? ' selected' : ''}${robot.driver_phase === 'confirm_pickup' ? ' picking' : ''}`}
    ref={body} onClick={onSelect} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); onSelect() } }}>
    {volume ? <>
      <title>{`${robot.id} · ${status}${robot.carrying_item ? ` · ${order?.item ?? 'С грузом'}` : ''}`}</title>
      <path ref={ground} className="volume-robot-outline" />
      <g ref={faces}>{faceSlots}</g>
      {labels && createPortal(<g ref={label} className={`volume-robot-label ${robot.status}${selected ? ' selected' : ''}`} aria-hidden="true">
        <circle className="volume-status" cx={-((robot.id.length + 1) * labelSize * .30) - 3} cy={labelY - labelSize * .3} r={labelSize * .24} />
        <text className="volume-label" x="2" y={labelY} textAnchor="middle" fontSize={labelSize}>{robot.id}</text>
      </g>, labels)}
    </> : <>
      <circle className="robot-hit-area" r={Math.max(22, length / 2 + 5)} />
      <g className="robot-orientation" ref={flat}>
        <rect className="robot-body" x={-width / 2} y={-length * .12} width={width} height={length * .62} rx="3" />
        <rect className="robot-cabin" x={-width * .32} y={length * .08} width={width * .64} height={length * .25} rx="2" />
        <g className="robot-loader"><path className="robot-forks" d={`M ${-width * .48} ${-length * .12} H ${width * .48} M ${-width * .32} ${-length * .12} V ${-length * .5} M ${width * .32} ${-length * .12} V ${-length * .5}`} />
          {robot.carrying_item && <rect className="scene-package robot-cargo" x={-width * .42} y={-length * .46} width={width * .84} height={length * .3} />}
        </g>
      </g>
      <text className="scene-robot-label" y={length / 2 + 18} textAnchor="middle">{robot.id}</text>
    </>}
  </g>
}
