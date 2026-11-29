import type { Order } from './App'
import { cardboard } from './RackVolume'
import { cameraInLocalSpace, cuboidFaces, polygon, surface, turnPoint, type Cuboid, type Face, type Material } from './warehouse-projection'

const body = ['#60b9ac', '#278d82', '#17645f', '#184f49'] as const
const guard = ['#6cb2a5', '#407c74', '#285951', '#294c46'] as const
const cabin = ['#536962', '#344b44', '#2a3e39', '#25352e'] as const
const mast = ['#748580', '#4c6058', '#3d5049', '#35483f'] as const
const pallet = ['#cfb181', '#95744b', '#795a38', '#664b30'] as const
const wheelSegments = 10

export function forkliftShape(width: number, length: number, lift: number, angle: number, cargo: Order | undefined, carrying: boolean, ratio: number) {
  const rad = angle * Math.PI / 180
  const cos = Math.cos(rad), sin = Math.sin(rad)
  const w = width, l = length, wheelRadius = Math.min(w * .18, l * .135)
  const forkTop = w * .16 + lift
  const mastHeight = Math.max(w * 1.25, forkTop + w * .3)
  const faces: Face[] = []
  const box = (bounds: Cuboid, material: Material) => faces.push(...cuboidFaces(bounds, material, cos, sin))
  const point = (x: number, y: number, z: number) => turnPoint(x, y, z, cos, sin)
  const [cameraX, cameraY] = cameraInLocalSpace(cos, sin)

  for (const x of [-w * .51, w * .35]) {
    for (const y of [-l * .10, l * .34]) {
      const wheelWidth = w * .16
      const rimAt = (axle: number, index: number, radius: number) => {
        const a = index * Math.PI * 2 / wheelSegments
        return point(axle, y + radius * Math.cos(a), wheelRadius + radius * Math.sin(a))
      }
      for (let index = 0; index < wheelSegments; index++) {
        const mid = (index + .5) * Math.PI * 2 / wheelSegments
        if (cameraY * Math.cos(mid) + Math.sin(mid) <= 0) continue
        const tread = [rimAt(x, index, wheelRadius), rimAt(x, index + 1, wheelRadius), rimAt(x + wheelWidth, index + 1, wheelRadius), rimAt(x + wheelWidth, index, wheelRadius)]
        faces.push(surface(tread, Math.sin(mid) > .3 ? '#4e5953' : '#343e39', '#303a34'))
      }
      if (Math.abs(cameraX) > .001) {
        const axle = cameraX > 0 ? x + wheelWidth : x
        const ring = (radius: number, fill: string) => surface(Array.from({ length: wheelSegments }, (_, i) => rimAt(axle, i, radius)), fill, '#303a34')
        const tire = ring(wheelRadius, '#303a35')
        const hub = ring(wheelRadius * .48, '#8c9a90')
        hub.depth = tire.depth + .01
        faces.push(tire, hub)
      }
    }
  }
  box([-w * .42, -l * .17, wheelRadius * .72, w * .84, l * .64, w * .37], body)
  box([-w * .42, l * .24, wheelRadius * .72 + w * .37, w * .84, l * .23, w * .15], body)
  box([-w * .26, l * .09, w * .49, w * .52, l * .22, w * .16], cabin)
  box([-w * .27, l * .27, w * .61, w * .54, l * .055, w * .23], cabin)
  box([-w * .29, -l * .075, w * .47, w * .58, l * .085, w * .22], guard)
  for (const x of [-w * .38, w * .31]) {
    for (const y of [-l * .053, l * .319]) box([x, y, w * .5, w * .07, l * .04, w * .79], guard)
  }
  // Slotted overhead guard exposes the driver's seat at overview scale.
  for (const x of [-w * .42, w * .33]) box([x, -l * .09, w * 1.28, w * .09, l * .47, w * .09], guard)
  for (const y of [-l * .09, l * .05, l * .19, l * .32]) {
    box([-w * .33, y, w * 1.28, w * .66, l * .06, w * .085], guard)
  }
  for (const x of [-w * .42, w * .30]) {
    box([x, -l * .24, w * .09, w * .12, l * .083, mastHeight - w * .09], mast)
  }
  for (const x of [-w * .325, w * .215]) box([x, -l * .53, forkTop - w * .06, w * .11, l * .28, w * .06], mast)
  box([-w * .43, -l * .26, forkTop - w * .065, w * .86, l * .03, w * .16], mast)
  box([-w * .42, -l * .24, mastHeight - w * .055, w * .84, l * .085, w * .055], mast)
  if (carrying) {
    const width = Math.max(w * .60, Math.min(w * 1.05, (cargo?.length_mm ?? 720) * ratio))
    const depth = Math.min(l * .25, Math.max(l * .10, (cargo?.width_mm ?? 480) * ratio))
    const height = Math.max(w * .12, (cargo?.height_mm ?? 390) * ratio)
    box([-width / 2, -l * .51, forkTop, width, l * .23, w * .045], pallet)
    box([-width * .46, -l * .395 - depth / 2, forkTop + w * .045, width * .92, depth, height], cardboard)
  }
  const ground = polygon([point(-w * .52, -l * .42, 0), point(w * .54, -l * .42, 0), point(w * .54, l * .53, 0), point(-w * .52, l * .53, 0)])
  return { ground, faces: faces.sort((a, b) => a.depth - b.depth) }
}

// Four wheels with at most six tread faces and two hub faces, plus the body parts.
export const maxForkliftFaces = 32 + 24 * 3
