// One way to read any trip. A direct bus comes from the API as four plain legs;
// a trip with transfers or a coffee stop comes with times and places on every
// leg. steps() gives both the same shape, so the runway, the map and trip mode
// don't care which kind they show.

import { fmtDuration } from "./format.js";

const MIN = 60000;

/** Where you first board. */
export const boardName = (opt, plan) => opt.legs.find((l) => l.kind === "ride")?.from_place?.name || plan.board_stop.name;

/** [{kind, start, end (ms), route, headsign, from, to}], from/to = {name, lat, lon}. */
export function steps(opt, plan) {
  if (opt.legs[0].start_at) {
    return opt.legs.map((l) => ({
      kind: l.kind, route: l.route, headsign: l.headsign, nextAt: l.next_at,
      start: Date.parse(l.start_at), end: Date.parse(l.end_at), from: l.from_place, to: l.to_place,
    }));
  }
  const place = (p, fallback) => ({ name: p.label || p.name || fallback, lat: p.lat, lon: p.lon });
  const [home, board, alight, dest] = [place(plan.origin, "Start"), place(plan.board_stop), place(plan.alight_stop), place(plan.destination, "your destination")];
  const depart = Date.parse(opt.depart_at), [, wait, ride] = opt.legs;
  const off = depart + ride.minutes * MIN;
  return [
    { kind: "walk", start: Date.parse(opt.leave_at), end: depart - wait.minutes * MIN, from: home, to: board },
    { kind: "wait", start: depart - wait.minutes * MIN, end: depart, from: board, to: board },
    { kind: "ride", start: depart, end: off, from: board, to: alight, route: opt.route, headsign: opt.headsign },
    { kind: "walk", start: off, end: Date.parse(opt.arrive_at), from: alight, to: dest },
  ];
}

/** Blocks for the runway bar: walking to a stop and waiting there read as one thing. */
export function segments(opt) {
  const out = [];
  const add = (cls, min, label) => out.push({ cls, min, label, strong: fmtDuration(min) });
  let onFoot = 0, rides = 0;
  const flush = (label) => {
    if (onFoot >= 0.5) add("seg-walk", onFoot, label);
    onFoot = 0;
  };
  for (const l of opt.legs) {
    if (l.kind === "ride") {
      flush(rides ? "to change" : "walk");
      add("seg-ride", l.minutes, `on the ${l.route || opt.route}${opt.ride_estimated ? " (est.)" : ""}`);
      rides++;
    } else if (l.kind === "errand") {
      flush("walk");
      add("seg-errand", l.minutes, "for coffee");
      rides = 0;
    } else onFoot += l.minutes;
  }
  flush("walk");
  return out;
}
