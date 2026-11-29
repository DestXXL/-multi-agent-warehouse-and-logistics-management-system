export type FloorPoint = [number, number]
type Point3 = [number, number, number]
export type Cuboid = [x: number, y: number, z: number, width: number, depth: number, height: number]
export type Material = readonly [top: string, front: string, side: string, edge: string]

const tilt = 52 * Math.PI / 180
export const floorPitch = Math.cos(tilt)
const rise = Math.sin(tilt)
// Oblique cabinet view: horizontal beams stay level, uprights stay plumb.
export const floorSkew = .39
export const floorMatrix = `matrix(1 0 ${floorSkew} ${floorPitch} 0 0)`

export function project(x: number, y: number, z = 0): FloorPoint {
  return [x + y * floorSkew, y * floorPitch - z * rise]
}

export function polygon(points: Point3[]) {
  return `M${points.map(point => project(...point).map(value => value.toFixed(2)).join(' ')).join('L')}Z`
}

export type Face = { path: string; fill: string; edge: string; depth: number }

const cameraY = rise / floorPitch
const sideOffset = cameraY * floorSkew

export function turnPoint(x: number, y: number, z: number, cos: number, sin: number): Point3 {
  return [x * cos - y * sin, x * sin + y * cos, z]
}

export function cameraInLocalSpace(cos: number, sin: number) {
  return [-sideOffset * cos + cameraY * sin, sideOffset * sin + cameraY * cos] as const
}

export function surface(points: Point3[], fill: string, edge: string): Face {
  return {
    path: polygon(points), fill, edge,
    depth: points.reduce((sum, [x, y, z]) => sum - sideOffset * x + cameraY * y + z, 0) / points.length,
  }
}

export function cuboidFaces([x, y, z, width, depth, height]: Cuboid, material: Material, cos = 1, sin = 0): Face[] {
  const point = (u: number, v: number, w: number) => turnPoint(u, v, w, cos, sin)
  const b0 = point(x, y, z), b1 = point(x + width, y, z)
  const b2 = point(x + width, y + depth, z), b3 = point(x, y + depth, z)
  const top = ([px, py]: Point3): Point3 => [px, py, z + height]
  const t0 = top(b0), t1 = top(b1), t2 = top(b2), t3 = top(b3)
  const [cameraU, cameraV] = cameraInLocalSpace(cos, sin)
  const face = (points: Point3[], color: string) => surface(points, color, material[3])
  const faces = [face([t0, t1, t2, t3], material[0])]
  if (Math.abs(cameraV) > 0.001) faces.push(face(cameraV > 0 ? [b3, b2, t2, t3] : [b0, b1, t1, t0], material[1]))
  if (Math.abs(cameraU) > 0.001) faces.push(face(cameraU > 0 ? [b1, b2, t2, t1] : [b0, b3, t3, t0], material[2]))
  return faces
}
