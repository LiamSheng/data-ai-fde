/**
 * Draws plan_trip's routes on the map panel [2026-11-30]: each route in its own colour, walking dashed,
 * with a numbered label that matches the number on the route card (agent-service assigns both). The
 * chat announces routes with a `transit:routes` DOM event and points at one with `transit:route-focus`;
 * this module does not know the chat exists.
 * Route geometry comes from Google's Routes API and is shown on a Google map, as its terms require.
 */

export interface RouteStep { mode: 'TRANSIT' | 'WALK'; line?: string | null; polyline: string }
export interface MapRoute { number: number; steps: RouteStep[] }
export interface LatLng { lat: number; lng: number }

export const ROUTES_EVENT = 'transit:routes';

/**
 * [2026-12-02] Card and map point at each other: a click on a route card highlights that route on the map,
 * a click on a route on the map flashes its card. Both sides send this event on the document with the
 * answer the routes belong to (the request id), so a card from an older answer never lights up the
 * routes of a newer one.
 */
export const FOCUS_EVENT = 'transit:route-focus';
export interface RouteFocus { answer: string; number: number; from: 'card' | 'map' }

/**
 * When the highlighted route is shown thick and when thin: three blinks, then it stays thick for a moment
 * and returns to normal. With reduced motion it is thick, without blinking, for the same time. Each entry
 * is [ms after the click, state]. A pure function, so the timing is tested without a map.
 */
export function highlightSchedule(reducedMotion: boolean): [number, 'bold' | 'dim' | 'normal'][] {
  if (reducedMotion) return [[0, 'bold'], [1800, 'normal']];
  return [[0, 'bold'], [200, 'dim'], [400, 'bold'], [600, 'dim'], [800, 'bold'], [1800, 'normal']];
}

export interface DrawnRoutes {
  clear(): void;
  /** Highlights one route; the others fade while it lasts. Unknown numbers are ignored. */
  highlight(number: number, reducedMotion: boolean): void;
}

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

/** Draws the routes; a click on a route's line or label calls onSelect with its number. */
export function drawRoutes(
  maps: typeof google.maps, map: google.maps.Map, routes: MapRoute[], colors: string[],
  onSelect: (number: number) => void = () => {},
): DrawnRoutes {
  const overlays: { setMap(map: google.maps.Map | null): void }[] = [];
  // Each transit line with its normal look, by route number, for the highlight to change and restore.
  const lines = new Map<number, { line: google.maps.Polyline; weight: number; opacity: number; zIndex: number }[]>();
  let timers: ReturnType<typeof setTimeout>[] = [];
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
      const weight = route.number === 1 ? 6 : 4;
      const opacity = walking ? 0 : 0.9;
      const line = new maps.Polyline({
        map,
        path: points,
        strokeColor: color,
        strokeOpacity: opacity,
        strokeWeight: weight,
        zIndex: 10 - route.number,
        // Walking as dots: an icon repeated along an invisible line.
        icons: walking
          ? [{ icon: { path: 'M 0,-1 0,1', strokeOpacity: 0.9, scale: 3 }, offset: '0', repeat: '10px' }]
          : undefined,
      });
      line.addListener('click', () => onSelect(route.number));
      overlays.push(line);
      if (!walking) {
        const drawn = lines.get(route.number) ?? [];
        drawn.push({ line, weight, opacity, zIndex: 10 - route.number });
        lines.set(route.number, drawn);
      }
    }
    const at = labelPoint(path, route.number);
    if (at) {
      // google.maps.Marker is deprecated; its successor, AdvancedMarkerElement, needs a mapId, and a mapId
      // switches off the inline MAP_STYLE this map uses (styling moves to the Cloud console). Kept until
      // the map moves to cloud styling; Marker still works.
      const marker = new maps.Marker({
        map,
        position: at,
        zIndex: 100 - route.number,
        label: { text: String(route.number), color: '#ffffff', fontWeight: '600', fontSize: '13px' },
        icon: { path: maps.SymbolPath.CIRCLE, scale: 11, fillColor: color, fillOpacity: 1, strokeColor: '#ffffff', strokeWeight: 2 },
        title: `Route ${route.number}`,
      });
      marker.addListener('click', () => onSelect(route.number));
      overlays.push(marker);
    }
  }
  if (!bounds.isEmpty()) map.fitBounds(bounds, 48);

  function look(number: number, state: 'bold' | 'dim' | 'normal') {
    for (const [n, drawn] of lines) {
      for (const { line, weight, opacity, zIndex } of drawn) {
        if (state === 'normal') line.setOptions({ strokeWeight: weight, strokeOpacity: opacity, zIndex });
        else if (n === number) {
          line.setOptions({ strokeWeight: state === 'bold' ? weight + 5 : weight, strokeOpacity: opacity, zIndex: 50 });
        } else line.setOptions({ strokeOpacity: 0.25 });
      }
    }
  }

  return {
    clear() {
      timers.forEach(clearTimeout);
      overlays.forEach((o) => o.setMap(null));
    },
    highlight(number, reducedMotion) {
      if (!lines.has(number)) return;
      // A second click restarts the highlight rather than interleaving two.
      timers.forEach(clearTimeout);
      timers = highlightSchedule(reducedMotion).map(([at, state]) => setTimeout(() => look(number, state), at));
    },
  };
}
