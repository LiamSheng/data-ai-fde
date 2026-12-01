/**
 * Draws plan_trip's routes on the map panel [2026-11-30]: each route in its own colour, walking dashed,
 * with a numbered label that matches the number in the chat answer (agent-service assigns both). The
 * chat announces routes with a `transit:routes` DOM event; this module does not know the chat exists.
 * Route geometry comes from Google's Routes API and is shown on a Google map, as its terms require.
 */

export interface RouteStep { mode: 'TRANSIT' | 'WALK'; line?: string | null; polyline: string }
export interface MapRoute { number: number; steps: RouteStep[] }
export interface LatLng { lat: number; lng: number }

export const ROUTES_EVENT = 'transit:routes';

/** Google's encoded polyline format (precision 5): pairs of zig-zag varints, each a delta. */
export function decodePolyline(encoded: string): LatLng[] {
  const points: LatLng[] = [];
  let index = 0;
  let lat = 0;
  let lng = 0;
  const next = (): number | null => {
    let result = 0;
    let shift = 0;
    for (;;) {
      if (index >= encoded.length) return null;
      const byte = encoded.charCodeAt(index++) - 63;
      result |= (byte & 0x1f) << shift;
      shift += 5;
      if (byte < 0x20) break;
    }
    return result & 1 ? ~(result >> 1) : result >> 1;
  };
  for (;;) {
    const dLat = next();
    if (dLat === null) break;
    const dLng = next();
    // A truncated string ends the path at the last whole point rather than inventing one.
    if (dLng === null) break;
    lat += dLat;
    lng += dLng;
    points.push({ lat: lat / 1e5, lng: lng / 1e5 });
  }
  return points;
}

/**
 * Where a route's number label sits: a point part-way along its path, staggered by route number, since
 * routes between the same two places often share their first and last stretches.
 */
export function labelPoint(path: LatLng[], number: number): LatLng | null {
  if (path.length === 0) return null;
  const fraction = [0.3, 0.5, 0.7][(number - 1) % 3];
  return path[Math.min(path.length - 1, Math.floor((path.length - 1) * fraction))];
}

/** Draws the routes and returns a function that removes them. */
export function drawRoutes(
  maps: typeof google.maps, map: google.maps.Map, routes: MapRoute[], colors: string[],
): () => void {
  const overlays: { setMap(map: google.maps.Map | null): void }[] = [];
  const bounds = new maps.LatLngBounds();
  // Later numbers first, so route 1 is drawn on top where routes overlap.
  for (const route of [...routes].sort((a, b) => b.number - a.number)) {
    const color = colors[(route.number - 1) % colors.length];
    const path: LatLng[] = [];
    for (const step of route.steps) {
      const points = decodePolyline(step.polyline);
      if (points.length < 2) continue;
      path.push(...points);
      points.forEach((p) => bounds.extend(p));
      const walking = step.mode === 'WALK';
      overlays.push(new maps.Polyline({
        map,
        path: points,
        strokeColor: color,
        strokeOpacity: walking ? 0 : 0.9,
        strokeWeight: route.number === 1 ? 6 : 4,
        zIndex: 10 - route.number,
        // Walking as dots: an icon repeated along an invisible line.
        icons: walking
          ? [{ icon: { path: 'M 0,-1 0,1', strokeOpacity: 0.9, scale: 3 }, offset: '0', repeat: '10px' }]
          : undefined,
      }));
    }
    const at = labelPoint(path, route.number);
    if (at) {
      // google.maps.Marker is deprecated; its successor, AdvancedMarkerElement, needs a mapId, and a mapId
      // switches off the inline MAP_STYLE this map uses (styling moves to the Cloud console). Kept until
      // the map moves to cloud styling; Marker still works.
      overlays.push(new maps.Marker({
        map,
        position: at,
        zIndex: 100 - route.number,
        label: { text: String(route.number), color: '#ffffff', fontWeight: '600', fontSize: '13px' },
        icon: { path: maps.SymbolPath.CIRCLE, scale: 11, fillColor: color, fillOpacity: 1, strokeColor: '#ffffff', strokeWeight: 2 },
        title: `Route ${route.number}`,
      }));
    }
  }
  if (!bounds.isEmpty()) map.fitBounds(bounds, 48);
  return () => overlays.forEach((o) => o.setMap(null));
}
