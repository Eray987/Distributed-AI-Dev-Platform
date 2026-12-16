// The agents as an office: desks for the workers, a lounge for the idle ones,
// and the same person walking between the two when its status changes.
import { useEffect, useRef, useState } from "react";

import type { Agent } from "../api/types";

import { fg, statusInfo } from "./ui";
import { clock, shortId } from "../lib/format";

// "reachable" is filled by AgentsPage: can the master send tasks to that worker?
export type Reach = Record<string, { ok: boolean; text: string }>;

const W = 960;
const H = 680;

// The office is an illustration, so it keeps its own warm colours in both themes.
const FLOOR = "#f4eddf";
const WALL = "#d8d0c0";
const INK = "#43403a";
const MUTED = "#8a8375";
const PAPER = "#fffdf8";

const SHIRTS = ["#6b8cff", "#e879a8", "#4fbf8b", "#f2b14c", "#ab8cff", "#f37b7b", "#5bc0de", "#c9a227"];

const STATUS_COLOR: Record<string, string> = {
  warn: "#d97706",
  ok: "#17803d",
  mute: "#9aa1ad",
  info: "#2557d6",
  plan: "#6a3fd1",
  bad: "#c22626",
};

type Spot = { x: number; y: number; what: string };

// Where an idle worker stands in the lounge. One spot per activity, so two
// workers at the ping-pong table really face each other.
const LOUNGE_SPOTS: Spot[] = [
  { x: 656, y: 138, what: "pingpong" },
  { x: 800, y: 138, what: "pingpong" },
  { x: 698, y: 306, what: "billiards" },
  { x: 762, y: 306, what: "billiards" },
  { x: 844, y: 372, what: "coffee" },
  { x: 704, y: 404, what: "sofa" },
  { x: 640, y: 250, what: "chat" },
  { x: 828, y: 250, what: "chat" },
  { x: 840, y: 190, what: "chat" },
];

// Where an offline worker sleeps in the dormitory.
const DORM_SPOTS: Spot[] = [
  { x: 677, y: 500, what: "bunk" },
  { x: 677, y: 570, what: "bunk" },
  { x: 807, y: 500, what: "bunk" },
  { x: 807, y: 570, what: "bunk" },
  { x: 735, y: 622, what: "bag" },
  { x: 800, y: 622, what: "bag" },
  { x: 700, y: 640, what: "bag" },
  { x: 860, y: 640, what: "bag" },
  { x: 878, y: 520, what: "bag" },
];

// ---- walking -------------------------------------------------------------
// A worker never jumps from one place to another: it walks on the floor from
// its desk to a lounge spot (or to a bed) through the doors, one step at a time.

type Pt = { x: number; y: number };

// The two doorways of the building, as the points a walk passes through.
const DOOR_ROOM: Pt[] = [
  { x: 575, y: 210 },
  { x: 635, y: 210 },
];
const DOOR_DORM: Pt[] = [
  { x: 780, y: 425 },
  { x: 780, y: 465 },
];
const WORK_MAX_X = 599;
const DORM_MIN_Y = 450;
// Walking speed in drawing units per second (the office is 960 units wide).
const WALK_SPEED = 85;

function region(p: Pt): "work" | "lounge" | "dorm" {
  if (p.x < WORK_MAX_X) return "work";
  if (p.y > DORM_MIN_Y) return "dorm";
  return "lounge";
}

// The corners of one walk: leave the start room, then enter the target room.
function walkRoute(from: Pt, to: Pt): Pt[] {
  const a = region(from);
  const b = region(to);
  const legs: Pt[] = [];
  const room = (forward: boolean) => legs.push(...(forward ? DOOR_ROOM : [...DOOR_ROOM].reverse()));
  const dorm = (forward: boolean) => legs.push(...(forward ? DOOR_DORM : [...DOOR_DORM].reverse()));
  if (a === "work" && b !== "work") room(true);
  if (a === "dorm" && b !== "dorm") dorm(false);
  if (b === "work" && a !== "work") room(false);
  if (b === "dorm" && a !== "dorm") dorm(true);
  return [from, ...legs, to];
}

// Move to `target` through walkRoute: each leg gets a linear transition whose
// length follows its distance, so the figure really walks instead of jumping.
function useWalk(target: Pt): { at: Pt; walking: boolean; duration: number } {
  const [at, setAt] = useState<Pt>(target);
  const [duration, setDuration] = useState(0);
  const [walking, setWalking] = useState(false);
  const atRef = useRef<Pt>(target);

  useEffect(() => {
    const from = atRef.current;
    if (from.x === target.x && from.y === target.y) return;
    const route = walkRoute(from, target);
    let elapsed = 0;
    const timers: number[] = [];
    setWalking(true);
    route.slice(1).forEach((point, index) => {
      const start = index === 0 ? from : route[index];
      const distance = Math.hypot(point.x - start.x, point.y - start.y);
      const ms = Math.min(2600, Math.max(240, Math.round((distance / WALK_SPEED) * 1000)));
      const begin = elapsed;
      elapsed += ms;
      timers.push(
        window.setTimeout(() => {
          atRef.current = point;
          setDuration(ms);
          setAt(point);
        }, begin),
      );
    });
    timers.push(window.setTimeout(() => setWalking(false), elapsed));
    return () => {
      timers.forEach((timer) => window.clearTimeout(timer));
      setWalking(false);
    };
  }, [target.x, target.y]);

  return { at, walking, duration };
}

// ---- small drawing parts -------------------------------------------------

// What an idle worker does at its lounge spot.
type Activity = "pingpong" | "billiards" | "coffee" | "sofa" | "chat";

// The arm and the thing in the hand that match the spot.
function Hand({ activity }: { activity: Activity }) {
  if (activity === "pingpong") {
    return (
      <g>
        <path d="M6 -5 Q10 -3 14 0" stroke="#f2c9a0" strokeWidth={2.6} fill="none" strokeLinecap="round" />
      </g>
    );
  }
  if (activity === "billiards") {
    return (
      <g>
        <path d="M6 -5 Q9 -3 11 1" stroke="#f2c9a0" strokeWidth={2.6} fill="none" strokeLinecap="round" />
        <g transform="translate(11 1)">
          <g>
            <animateTransform
              attributeName="transform"
              type="translate"
              values="0 0;-3 0;0 0;0 0"
              keyTimes="0;0.08;0.16;1"
              dur="2.6s"
              repeatCount="indefinite"
            />
            <path d="M0 0 L20 -7" stroke="#c9a227" strokeWidth={1.7} strokeLinecap="round" />
            <path d="M17 -6 L20 -7" stroke="#4a4f57" strokeWidth={1.7} strokeLinecap="round" />
          </g>
        </g>
      </g>
    );
  }
  if (activity === "sofa") {
    return (
      <g>
        <path d="M5 -5 Q8 -2 9 1" stroke="#f2c9a0" strokeWidth={2.6} fill="none" strokeLinecap="round" />
        <g transform="translate(9 1)">
          <path d="M0 0 q4 -2 8 0 v7 q-4 -2 -8 0 z" fill="#f7f4ee" stroke="#c9c2b6" strokeWidth={0.7} />
          <path d="M4 0 v7" stroke="#c9c2b6" strokeWidth={0.5} />
          <path d="M1 2 h2 M5 2 h2 M1 4 h2 M5 4 h2" stroke="#b8b2a6" strokeWidth={0.4} />
        </g>
      </g>
    );
  }
  // coffee and chat: a mug with steam, lifted to the face now and then
  return (
    <g>
      <path d="M6 -5 Q9 -4 11 -1" stroke="#f2c9a0" strokeWidth={2.6} fill="none" strokeLinecap="round" />
      <g transform="translate(11 -1)">
        <g>
          <animateTransform
            attributeName="transform"
            type="translate"
            values="0 0;0 0;0 -7;0 -7;0 0"
            keyTimes="0;0.6;0.68;0.8;0.88"
            dur="6s"
            repeatCount="indefinite"
          />
          <rect x={-2.4} y={-3} width={5} height={5.4} rx={1} fill="#fff" stroke="#c9c2b6" strokeWidth={0.7} />
          <path d="M2.6 -2 q2.2 0 2.2 1.6 q0 1.6 -2.2 1.6" fill="none" stroke="#c9c2b6" strokeWidth={0.7} />
          <path d="M-1 -4 q-1 -2 0 -3 M1 -4 q1 -2 0 -3" stroke="#c9c2b6" strokeWidth={0.6} fill="none">
            <animate attributeName="opacity" values="0.15;0.8;0.15" dur="2.6s" repeatCount="indefinite" />
          </path>
        </g>
      </g>
    </g>
  );
}

function Figure({
  shirt,
  seated,
  selected,
  dim,
  walking,
  activity,
  facing = 1,
}: {
  shirt: string;
  seated: boolean;
  selected: boolean;
  dim: boolean;
  walking?: boolean;
  activity?: Activity;
  facing?: number;
}) {
  return (
    <g opacity={dim ? 0.45 : 1}>
      <g transform="scale(1.2)" className={walking ? "office-walking" : undefined}>
        <ellipse cx={0} cy={seated ? 8 : 13} rx={11} ry={4} fill="#000" opacity={0.08} />
        {!seated && (
          <g className={walking ? "office-legs" : undefined}>
            <rect x={-5} y={3} width={4} height={10} rx={2} fill="#3b4252" />
            <rect x={1} y={3} width={4} height={10} rx={2} fill="#3b4252" />
          </g>
        )}
        <rect x={-8} y={-8} width={16} height={17} rx={7} fill={shirt} stroke="#00000022" />
        <circle cx={0} cy={-13} r={7} fill="#f2c9a0" stroke="#00000022" />
        <path d="M-7 -14 a7 7 0 0 1 14 0 z" fill="#3b2f2a" />
        {activity && !walking && (
          <g transform={`scale(${facing} 1)`}>
            <Hand activity={activity} />
          </g>
        )}
        {selected && (
          <circle cx={0} cy={-1} r={19} fill="none" stroke="#2557d6" strokeWidth={2} strokeDasharray="4 3" />
        )}
      </g>
    </g>
  );
}

function Label({ name, sub, tone }: { name: string; sub?: string; tone: string }) {
  const width = Math.max(48, 20 + Math.max(name.length, sub?.length ?? 0) * 4.7);
  const height = sub ? 24 : 15;
  return (
    <g transform="translate(0 20)">
      <rect x={-width / 2} y={0} width={width} height={height} rx={7} fill={PAPER} stroke="#d8d0c0" />
      <circle cx={-width / 2 + 8} cy={7.5} r={2.6} fill={tone} />
      <text x={-width / 2 + 14} y={10.6} fontSize={8.5} fontWeight={600} fill={INK}>
        {name}
      </text>
      {sub && (
        <text x={-width / 2 + 14} y={20} fontSize={7.5} fill={MUTED}>
          {sub}
        </text>
      )}
    </g>
  );
}

// One worker on the floor: it walks to its place, then sits at a desk or
// stands in the lounge.
function Person({
  name,
  shirt,
  target,
  seated,
  selected,
  dim,
  sub,
  tone,
  label,
  activity,
  facing,
  onClick,
}: {
  name: string;
  shirt: string;
  target: Pt;
  seated: boolean;
  selected: boolean;
  dim: boolean;
  sub: string;
  tone: string;
  label: string;
  activity?: Activity;
  facing?: number;
  onClick: () => void;
}) {
  const { at, walking, duration } = useWalk(target);
  return (
    <g
      role="button"
      tabIndex={0}
      aria-label={label}
      aria-pressed={selected}
      onClick={onClick}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onClick();
        }
      }}
      style={{
        transform: `translate(${at.x}px, ${at.y}px)`,
        transition: duration ? `transform ${duration}ms linear` : undefined,
        cursor: "pointer",
        outline: "none",
      }}
    >
      <Figure
        shirt={shirt}
        seated={seated && !walking}
        selected={selected}
        dim={dim}
        walking={walking}
        activity={activity}
        facing={facing}
      />
      <Label name={name} sub={sub} tone={tone} />
    </g>
  );
}

function Desk({
  x,
  y,
  scale,
  working,
  offline,
  selected,
  plug,
  title,
  onClick,
}: {
  x: number;
  y: number;
  scale: number;
  working: boolean;
  offline: boolean;
  selected: boolean;
  plug: string;
  title: string;
  onClick: () => void;
}) {
  return (
    <g
      onClick={onClick}
      style={{
        cursor: "pointer",
        transform: `translate(${x}px, ${y}px) scale(${scale})`,
        transition: "transform 700ms ease",
      }}
    >
      <title>{title}</title>
      {/* table */}
      <rect
        x={-56}
        y={-38}
        width={112}
        height={44}
        rx={7}
        fill="#e6d3b3"
        stroke={selected ? "#2557d6" : "#c4ab83"}
        strokeWidth={selected ? 3 : 1.5}
      />
      {/* monitor */}
      <rect x={-22} y={-58} width={44} height={26} rx={3} fill="#e9edf1" stroke="#aeb8c0" />
      <rect x={-18} y={-54} width={36} height={18} rx={2} fill={working ? "#2c3550" : offline ? "#3a4250" : "#9aa6b0"} />
      {working && (
        <g stroke="#7ee0b0" strokeWidth={1.2} strokeLinecap="round">
          <path d="M-14 -49 h12 M-14 -45 h20 M-14 -41 h9" />
          <rect x={-3} y={-43} width={2} height={5} fill="#7ee0b0" stroke="none">
            <animate attributeName="opacity" values="1;0;1" dur="1.2s" repeatCount="indefinite" />
          </rect>
        </g>
      )}
      {offline && (
        <text x={0} y={-41} textAnchor="middle" fontSize={7} fill="#9aa6b0">
          z z
        </text>
      )}
      <rect x={-7} y={-32} width={14} height={5} fill="#aeb8c0" />
      {/* keyboard and chair */}
      <rect x={-15} y={-24} width={30} height={9} rx={2} fill="#f7f4ee" stroke="#c9c2b6" />
      {/* mug, papers, sticky note and a small desk lamp */}
      <circle cx={34} cy={-28} r={4} fill="#fff" stroke="#c9c2b6" />
      <path d="M38 -28 q4 0 4 3" stroke="#c9c2b6" fill="none" />
      {working && (
        <path d="M32 -33 q-1.5 -2.5 0 -5 M36 -33 q1.5 -2.5 0 -5" stroke="#b8b2a6" strokeWidth={0.8} fill="none" strokeLinecap="round">
          <animate attributeName="opacity" values="0.15;0.7;0.15" dur="3s" repeatCount="indefinite" />
        </path>
      )}
      <rect x={-44} y={-30} width={13} height={10} rx={1} fill="#f2d04c" transform="rotate(-7 -37 -25)" />
      <rect x={-28} y={-31} width={14} height={9} rx={1} fill="#fffdf8" stroke="#d8d0c0" />
      <circle cx={-38} cy={-42} r={3} fill={working ? "#f2c94c" : "#c9c2b6"} />
      {working && <circle cx={-38} cy={-42} r={9} fill="#f2c94c" opacity={0.16} />}
      <circle cx={0} cy={24} r={11} fill="#b7c0ca" stroke="#98a2ad" />
      {/* master -> worker cable */}
      <path d="M46 -18 h10" stroke={plug} strokeWidth={2} strokeLinecap="round" />
      <circle cx={58} cy={-18} r={3.5} fill={plug} />
    </g>
  );
}

// The rally: one looping path, so the ball really crosses the net, bounces on
// each half and comes back from the other paddle.
const RALLY =
  "M 682 132 Q 694 150 706 148 Q 716 146 722 128 Q 726 122 728 122 " +
  "Q 733 122 738 130 Q 744 146 752 148 Q 762 148 774 132 " +
  "Q 762 148 752 142 Q 744 140 738 128 Q 733 122 728 122 " +
  "Q 722 122 716 132 Q 710 146 700 148 Q 694 148 682 132 Z";

// A friendly score that keeps ticking with the clock (no state of its own).
function pingPongScore(now: number): [number, number] {
  const tick = Math.floor(now / 4000);
  return [7 + (tick % 5), 6 + ((tick * 3) % 5)];
}

function Paddle({ x, y, side, active }: { x: number; y: number; side: number; active: boolean }) {
  // Each paddle swings when the ball reaches it: the left one at the start of
  // the rally, the right one at its middle.
  const swing =
    side === 1
      ? { keyTimes: "0;0.04;0.14;1", values: "0;-20;0;0" }
      : { keyTimes: "0;0.46;0.54;0.64;1", values: "0;0;20;0;0" };
  return (
    <g transform={`translate(${x} ${y})`}>
      <g>
        {active && (
          <animateTransform
            attributeName="transform"
            type="rotate"
            values={swing.values}
            keyTimes={swing.keyTimes}
            dur="2.4s"
            repeatCount="indefinite"
          />
        )}
        <ellipse cx={0} cy={-8} rx={7} ry={5.4} fill="#c22626" stroke="#8f1c1c" strokeWidth={1} />
        <path d="M0 -3 v9" stroke="#8a5a3b" strokeWidth={2.4} strokeLinecap="round" />
      </g>
    </g>
  );
}

function PingPong({ players, now }: { players: number; now: number }) {
  const rally = players >= 2;
  const [left, right] = pingPongScore(now);
  return (
    <g>
      <rect x={676} y={114} width={104} height={48} rx={4} fill="#3f7d5a" stroke="#2c5a40" />
      <rect x={676} y={114} width={104} height={48} rx={4} fill="none" stroke="#f4f1e8" strokeWidth={1.5} />
      <path d="M728 112 v52" stroke="#f4f1e8" strokeWidth={2} />
      <circle cx={728} cy={112} r={2} fill="#f4f1e8" />
      <circle cx={728} cy={164} r={2} fill="#f4f1e8" />
      <Paddle x={672} y={136} side={1} active={rally} />
      <Paddle x={784} y={136} side={-1} active={rally} />
      {rally && (
        <>
          {/* the ball, with a soft shadow on the table */}
          <g>
            <animateMotion dur="2.4s" repeatCount="indefinite" path={RALLY} />
            <ellipse cx={0} cy={4} rx={2.4} ry={1} fill="#000" opacity={0.12} />
          </g>
          <g>
            <animateMotion dur="2.4s" repeatCount="indefinite" path={RALLY} />
            <circle r={2.5} fill="#fff" stroke="#b8b2a6" strokeWidth={0.6} />
          </g>
          {/* the bounce marks on each half */}
          {[[706, 148], [752, 148]].map(([x, y]) => (
            <circle key={`bounce-${x}`} cx={x} cy={y} r={5} fill="none" stroke="#fff" strokeWidth={1}>
              <animate
                attributeName="opacity"
                values="0;0.6;0;0;0.6;0"
                keyTimes="0;0.13;0.22;0.66;0.79;0.88"
                dur="2.4s"
                repeatCount="indefinite"
              />
            </circle>
          ))}
        </>
      )}
      {/* the scoreboard on the wall */}
      <g transform="translate(760 56)">
        <rect width={72} height={26} rx={4} fill="#2c3550" stroke="#1d2438" />
        <text x={16} y={17} fontSize={11} fontWeight={700} textAnchor="middle" fill="#7ee0b0" fontFamily="ui-monospace, monospace">
          {left}
        </text>
        <text x={36} y={17} fontSize={11} textAnchor="middle" fill="#8d97a3">
          :
        </text>
        <text x={56} y={17} fontSize={11} fontWeight={700} textAnchor="middle" fill="#f2b14c" fontFamily="ui-monospace, monospace">
          {right}
        </text>
        <circle cx={8} cy={21} r={1.8} fill="#c22626">
          {rally && <animate attributeName="opacity" values="1;0.2;1" dur="1s" repeatCount="indefinite" />}
        </circle>
      </g>
    </g>
  );
}

function Billiards({ players }: { players: number }) {
  const pockets: [number, number][] = [
    [682, 238],
    [730, 236],
    [778, 238],
    [682, 286],
    [730, 288],
    [778, 286],
  ];
  return (
    <g>
      <rect x={678} y={234} width={104} height={56} rx={5} fill="#8a5a3b" />
      <rect x={684} y={240} width={92} height={44} rx={3} fill="#2f6b4f" />
      {pockets.map(([x, y]) => (
        <circle key={`${x}-${y}`} cx={x} cy={y} r={3.5} fill="#1d3a2b" />
      ))}
      <circle cx={712} cy={262} r={4} fill="#f2d04c" />
      <circle cx={724} cy={256} r={4} fill="#c22626" />
      <circle cx={722} cy={270} r={4} fill="#2557d6" />
      {players > 0 ? (
        <circle r={4} fill="#f7f4ee" stroke="#c9c2b6" strokeWidth={0.6}>
          <animateMotion
            dur="4s"
            repeatCount="indefinite"
            path="M 706 268 Q 718 274 730 266 Q 738 260 730 252 Q 718 246 706 254 Q 700 260 706 268 Z"
          />
        </circle>
      ) : (
        <circle cx={746} cy={260} r={4} fill="#f7f4ee" />
      )}
      <path d="M748 274 l12 10" stroke="#c9a227" strokeWidth={2} strokeLinecap="round" />
    </g>
  );
}

function CoffeeCorner({ brewing }: { brewing: boolean }) {
  return (
    <g>
      <rect x={852} y={330} width={48} height={84} rx={5} fill="#d9cbb4" stroke="#b8a98f" />
      {/* the machine */}
      <rect x={857} y={335} width={38} height={45} rx={4} fill="#4a4f57" stroke="#2c3138" />
      <rect x={863} y={341} width={26} height={12} rx={2} fill="#8d97a3" />
      <circle cx={869} cy={347} r={1.8} fill="#c22626">
        <animate attributeName="opacity" values="1;0.2;1" dur="1.4s" repeatCount="indefinite" />
      </circle>
      <rect x={869} y={357} width={14} height={5} rx={1.5} fill="#2c3138" />
      <path d="M865 365 h22" stroke="#2c3138" strokeWidth={2} />
      {/* the drip, while it brews */}
      <circle cx={876} cy={370} r={1.3} fill="#6b4226">
        {brewing && <animate attributeName="cy" values="366;380" dur="1.2s" repeatCount="indefinite" />}
        {brewing && <animate attributeName="opacity" values="0;1;1;0" dur="1.2s" repeatCount="indefinite" />}
      </circle>
      {/* the cup, and its steam */}
      <rect x={870} y={382} width={12} height={8} rx={2} fill="#fff" stroke="#b8a98f" />
      <path d="M882 384 q4 0 4 2.5 q0 2.5 -4 2.5" fill="none" stroke="#b8a98f" />
      <path d="M873 379 q-2 -4 0 -7 M879 379 q2 -4 0 -7" stroke="#b8a98f" fill="none" strokeLinecap="round">
        <animate attributeName="opacity" values="0.15;0.8;0.15" dur="3s" repeatCount="indefinite" />
      </path>
      {/* the shelf of cups */}
      <path d="M856 397 h40" stroke="#b8a98f" strokeWidth={2} />
      {[862, 872, 882].map((x) => (
        <g key={x}>
          <rect x={x} y={390} width={7} height={6} rx={1.5} fill="#fff" stroke="#b8a98f" strokeWidth={0.7} />
          <path d={`M${x + 7} 391 q2 0 2 1.5 q0 1.5 -2 1.5`} fill="none" stroke="#b8a98f" strokeWidth={0.6} />
        </g>
      ))}
      {/* a jar of coffee beans */}
      <rect x={862} y={404} width={12} height={9} rx={2} fill="#8a5a3b" stroke="#6d4a30" />
      <circle cx={866} cy={408} r={1.2} fill="#4a2e1a" />
      <circle cx={870} cy={407} r={1.2} fill="#4a2e1a" />
      <rect x={884} y={404} width={9} height={9} rx={2} fill="#e9dfd0" stroke="#b8a98f" />
    </g>
  );
}

function Sofa() {
  return (
    <g>
      <rect x={652} y={392} width={104} height={34} rx={9} fill="#7a8caa" />
      <rect x={652} y={386} width={104} height={12} rx={6} fill="#8fa1bf" />
      <rect x={660} y={400} width={42} height={20} rx={5} fill="#98aac8" />
      <rect x={706} y={400} width={42} height={20} rx={5} fill="#98aac8" />
      <rect x={646} y={396} width={8} height={30} rx={4} fill="#6d7f9c" />
      <rect x={754} y={396} width={8} height={30} rx={4} fill="#6d7f9c" />
    </g>
  );
}

function Plant({ x, y }: { x: number; y: number }) {
  return (
    <g transform={`translate(${x} ${y})`}>
      <g>
        <animateTransform
          attributeName="transform"
          type="rotate"
          values="0 0 4; 2 0 4; 0 0 4; -2 0 4; 0 0 4"
          dur="7s"
          begin={`${(x + y) % 4}s`}
          repeatCount="indefinite"
        />
        <rect x={-10} y={4} width={20} height={14} rx={3} fill="#b5654a" />
        <path d="M0 4 C-14 -6 -10 -18 0 -20 C10 -18 14 -6 0 4" fill="#4f8b5a" />
        <path d="M0 4 C-6 -4 -4 -14 0 -16 C4 -14 6 -4 0 4" fill="#67a86f" />
      </g>
    </g>
  );
}

// The office cat by the sofa: it breathes, and its tail never stops moving.
function Cat({ x, y }: { x: number; y: number }) {
  return (
    <g transform={`translate(${x} ${y})`}>
      <ellipse cx={0} cy={0} rx={11} ry={6} fill="#d99a5b">
        <animate attributeName="ry" values="6;6.8;6" dur="2.6s" repeatCount="indefinite" />
      </ellipse>
      <circle cx={-9} cy={-3} r={4.5} fill="#d99a5b" />
      <path d="M-12 -6 l-1 -4 l3 2 M-7 -6 l1 -4 l-2 2" fill="#d99a5b" />
      <path d="M-11 -2 q1.5 1 3 0" stroke="#8a5a3b" strokeWidth={0.7} fill="none" />
      <g>
        <animateTransform
          attributeName="transform"
          type="rotate"
          values="0 8 -1; -14 8 -1; 0 8 -1"
          dur="3.4s"
          repeatCount="indefinite"
        />
        <path d="M8 -1 q6 -4 4 -8" stroke="#d99a5b" strokeWidth={2} fill="none" strokeLinecap="round" />
      </g>
    </g>
  );
}

// A little radio on the side table, with two notes floating out of it.
function Radio() {
  return (
    <g transform="translate(770 398)">
      <rect width={24} height={20} rx={3} fill="#c9b795" stroke="#b8a98f" />
      <rect x={5} y={5} width={14} height={9} rx={1} fill="#4a4f57" />
      <circle cx={9} cy={9.5} r={1.4} fill="#7ee0b0">
        <animate attributeName="opacity" values="1;0.2;1" dur="0.7s" repeatCount="indefinite" />
      </circle>
      <circle cx={14} cy={9.5} r={1.4} fill="#f2b14c">
        <animate attributeName="opacity" values="0.2;1;0.2" dur="0.9s" repeatCount="indefinite" />
      </circle>
      <text x={7} y={-3} fontSize={7} fill="#8a8375">
        ♪
        <animateTransform attributeName="transform" type="translate" values="0 0;0 -9" dur="3s" repeatCount="indefinite" />
        <animate attributeName="opacity" values="0;0.9;0" dur="3s" repeatCount="indefinite" />
      </text>
      <text x={14} y={-8} fontSize={8} fill="#8a8375">
        ♪
        <animateTransform attributeName="transform" type="translate" values="0 0;0 -10" dur="3.8s" begin="1.2s" repeatCount="indefinite" />
        <animate attributeName="opacity" values="0;0.9;0" dur="3.8s" begin="1.2s" repeatCount="indefinite" />
      </text>
    </g>
  );
}

// A bunk bed: two mattresses, a ladder and a frame.
function BunkBed({ x }: { x: number }) {
  return (
    <g transform={`translate(${x} 0)`}>
      <rect x={0} y={470} width={6} height={122} rx={2} fill="#8a5a3b" />
      <rect x={88} y={470} width={6} height={122} rx={2} fill="#8a5a3b" />
      <rect x={0} y={588} width={6} height={8} fill="#6d4a30" />
      <rect x={88} y={588} width={6} height={8} fill="#6d4a30" />
      {/* top bunk */}
      <rect x={2} y={482} width={90} height={26} rx={4} fill="#f7f4ee" stroke="#c9c2b6" />
      <rect x={6} y={486} width={20} height={16} rx={4} fill="#fdf3e3" />
      <rect x={28} y={486} width={60} height={18} rx={4} fill="#a8c3e8" />
      {/* bottom bunk */}
      <rect x={2} y={552} width={90} height={26} rx={4} fill="#f7f4ee" stroke="#c9c2b6" />
      <rect x={6} y={556} width={20} height={16} rx={4} fill="#fdf3e3" />
      <rect x={28} y={556} width={60} height={18} rx={4} fill="#e8b0a8" />
      {/* ladder at the foot end */}
      <path d="M78 508 v44 M86 508 v44 M78 520 h8 M78 532 h8 M78 544 h8" stroke="#8a5a3b" strokeWidth={2} />
    </g>
  );
}

// A worker that is offline sleeps in the dormitory instead of sitting at its desk.
function Sleeper({
  x,
  y,
  bag,
  name,
  shirt,
  tone,
  selected,
  onClick,
}: {
  x: number;
  y: number;
  bag: boolean;
  name: string;
  shirt: string;
  tone: string;
  selected: boolean;
  onClick: () => void;
}) {
  return (
    <g
      transform={`translate(${x} ${y})`}
      role="button"
      tabIndex={0}
      aria-label={`${name}, sleeping`}
      aria-pressed={selected}
      onClick={onClick}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onClick();
        }
      }}
      style={{ cursor: "pointer", outline: "none" }}
    >
      <title>{`${name} · asleep (offline)`}</title>
      {bag && <rect x={-42} y={-11} width={84} height={22} rx={11} fill="#c9b8d8" stroke="#a894bd" />}
      <g>
        <animateTransform
          attributeName="transform"
          type="scale"
          values="1 1;1.02 1.05;1 1"
          dur="3.4s"
          repeatCount="indefinite"
        />
        <circle cx={-30} cy={0} r={6.5} fill="#f2c9a0" stroke="#00000022" />
        <path d="M-36 -2 a6.5 6.5 0 0 1 13 0 z" fill="#3b2f2a" />
        <rect x={-22} y={-8} width={48} height={16} rx={7} fill={shirt} stroke="#00000018" />
        <path d="M-18 -8 v16 M-8 -8 v16" stroke="#ffffff44" />
      </g>
      <text x={-30} y={13} textAnchor="middle" fontSize={6.5} fill={MUTED}>
        {name}
      </text>
      <g fill={tone} fontWeight={700}>
        <text x={20} y={-10} fontSize={7}>z</text>
        <text x={27} y={-16} fontSize={8.5}>z</text>
        <text x={36} y={-23} fontSize={10}>Z</text>
        <animate attributeName="opacity" values="0.35;1;0.35" dur="3s" repeatCount="indefinite" />
      </g>
      {selected && (
        <rect x={-44} y={-17} width={78} height={34} rx={8} fill="none" stroke="#2557d6" strokeWidth={2} strokeDasharray="4 3" />
      )}
    </g>
  );
}

function WallClock({ now }: { now: number }) {
  const date = new Date(now);
  const hourAngle = ((date.getHours() % 12) + date.getMinutes() / 60) * 30;
  const minuteAngle = date.getMinutes() * 6;
  const hand = (angle: number, length: number) => {
    const rad = ((angle - 90) * Math.PI) / 180;
    return { x: Math.cos(rad) * length, y: Math.sin(rad) * length };
  };
  const h = hand(hourAngle, 7);
  const m = hand(minuteAngle, 11);
  return (
    <g transform="translate(560 44)">
      <circle r={14} fill={PAPER} stroke={WALL} strokeWidth={2} />
      <circle r={1.6} fill={INK} />
      <path d={`M0 0 L${h.x} ${h.y}`} stroke={INK} strokeWidth={2} strokeLinecap="round" />
      <path d={`M0 0 L${m.x} ${m.y}`} stroke={INK} strokeWidth={1.3} strokeLinecap="round" />
    </g>
  );
}

function Sky({ now }: { now: number }) {
  const hour = new Date(now).getHours();
  const night = hour < 6 || hour >= 19;
  return (
    <span
      className="inline-flex items-center gap-2 rounded-lg border border-line px-2.5 py-1 text-xs font-medium text-muted"
      style={{ background: night ? "var(--plan-soft)" : "var(--warn-soft)" }}
    >
      <span className="h-2 w-2 rounded-full" style={{ background: fg(night ? "plan" : "warn") }} />
      {night ? "Night shift" : "Day shift"} · <span className="font-mono">{clock(now)}</span>
    </span>
  );
}

export default function OfficeView({
  agents,
  reach,
  now,
  selectedId,
  onSelect,
}: {
  agents: Agent[];
  reach: Reach;
  now: number;
  selectedId: string | null;
  onSelect: (agentId: string) => void;
}) {
  // Sorted, so a desk stays with the same worker between polls.
  const sorted = [...agents].sort((a, b) => a.name.localeCompare(b.name));
  const shown = sorted.slice(0, 9);
  const extra = sorted.length - shown.length;
  const idle = shown.filter((a) => a.status === "idle");
  const sleepers = shown.filter((a) => a.status === "offline");
  // Which idle worker is at which lounge spot (the same order the people use).
  const spotOf = new Map(idle.map((a, index) => [a.agent_id, LOUNGE_SPOTS[index % LOUNGE_SPOTS.length]]));
  const at = (what: string) => [...spotOf.values()].filter((spot) => spot.what === what).length;

  const cols = 3;
  const rows = Math.max(1, Math.ceil(shown.length / cols));
  const cellW = 510 / cols;
  const cellH = 390 / rows;
  const scale = Math.min(1, (cellH - 8) / 127);

  const hour = new Date(now).getHours();
  const night = hour < 6 || hour >= 19;
  const sky = night ? "#2b3a67" : hour >= 17 ? "#ffd9b0" : "#cfe8ff";

  return (
    <div>
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <Sky now={now} />
        <p className="text-xs text-muted">
          Click a worker to open its card. Idle workers walk to the lounge; offline models sleep in the dormitory.
        </p>
      </div>

      <div className="overflow-hidden rounded-xl border border-line">
        <svg viewBox={`0 0 ${W} ${H}`} className="block w-full" role="img" aria-label="The agents as an office">
          <defs>
            <radialGradient id="lampGlow">
              <stop offset="0%" stopColor="#ffd97a" stopOpacity={0.35} />
              <stop offset="100%" stopColor="#ffd97a" stopOpacity={0} />
            </radialGradient>
          </defs>
          {/* a short bob and swinging legs while a worker walks */}
          <style>{`
            @keyframes office-step {
              0%, 100% { transform: scale(1.2) translateY(0); }
              50% { transform: scale(1.2) translateY(-1.8px); }
            }
            .office-walking { animation: office-step 0.5s ease-in-out infinite; }
            @keyframes office-leg-swing {
              0%, 100% { transform: translateX(-1.2px); }
              50% { transform: translateX(1.2px); }
            }
            .office-legs { animation: office-leg-swing 0.5s ease-in-out infinite; }
          `}</style>
          {/* floor */}
          <rect x={20} y={20} width={920} height={640} rx={16} fill={FLOOR} />
          <g stroke="#e8dfcd" strokeWidth={1}>
            {Array.from({ length: 21 }, (_, i) => (
              <path key={i} d={`M30 ${56 + i * 30} H930`} />
            ))}
          </g>

          {/* walls */}
          <rect x={20} y={20} width={920} height={10} fill={WALL} />
          <rect x={20} y={660} width={920} height={10} fill={WALL} />
          <rect x={20} y={20} width={10} height={640} fill={WALL} />
          <rect x={930} y={20} width={10} height={640} fill={WALL} />
          <rect x={599} y={30} width={10} height={140} fill={WALL} />
          <rect x={599} y={250} width={10} height={410} fill={WALL} />
          {/* wall between the lounge and the dormitory */}
          <rect x={609} y={440} width={141} height={10} fill={WALL} />
          <rect x={810} y={440} width={120} height={10} fill={WALL} />

          {/* windows on the top wall */}
          {[120, 300, 700].map((x) => (
            <g key={x}>
              <rect x={x} y={20} width={110} height={10} fill={sky} />
              <path d={`M${x + 55} 20 v10`} stroke={WALL} strokeWidth={2} />
              <path d={`M${x} 20 h110`} stroke="#b8a98f" strokeWidth={1.5} />
              {night &&
                [[x + 20, 25], [x + 66, 24], [x + 92, 26]].map(([sx, sy], n) => (
                  <circle key={`star-${n}`} cx={sx} cy={sy} r={0.9} fill="#f4f1e8">
                    <animate attributeName="opacity" values="0.1;1;0.1" dur={`${2 + n}s`} repeatCount="indefinite" />
                  </circle>
                ))}
            </g>
          ))}
          {night && <circle cx={755} cy={25} r={3.5} fill="#f4f1e8" />}
          {!night && <circle cx={175} cy={25} r={3.5} fill="#f2c94c" />}
          {!night && <circle cx={755} cy={25} r={3.5} fill="#f2c94c" />}

          {/* workroom wall decorations */}
          <g>
            <rect x={70} y={48} width={132} height={56} rx={4} fill="#fffdf8" stroke="#b8a98f" />
            <path d="M82 62 h60 M82 72 h96 M82 82 h72" stroke="#9aa6b0" strokeWidth={2} strokeLinecap="round" />
          </g>
          <g>
            <rect x={236} y={54} width={104} height={44} rx={3} fill="#d9cbb4" stroke="#b8a98f" />
            <path d="M236 72 h104 M236 88 h104" stroke="#b8a98f" />
            <rect x={244} y={60} width={8} height={12} fill="#8a5a3b" />
            <rect x={256} y={60} width={8} height={12} fill="#6b8cff" />
            <rect x={268} y={60} width={8} height={12} fill="#4fbf8b" />
          </g>
          {/* meeting corner in the workroom */}
          <rect x={176} y={528} width={250} height={110} rx={14} fill="#e9dfd0" />
          <rect x={184} y={536} width={234} height={94} rx={10} fill="none" stroke="#d8cbb8" strokeDasharray="5 4" />
          <ellipse cx={300} cy={585} rx={82} ry={30} fill="#e6d3b3" stroke="#c4ab83" />
          <ellipse cx={300} cy={580} rx={82} ry={28} fill="#efdfc3" />
          <rect x={262} y={566} width={26} height={16} rx={1} fill="#fffdf8" stroke="#d8d0c0" transform="rotate(-8 275 574)" />
          <rect x={316} y={572} width={22} height={14} rx={1} fill="#fffdf8" stroke="#d8d0c0" transform="rotate(6 327 579)" />
          <circle cx={290} cy={596} r={4} fill="#fff" stroke="#c9c2b6" />
          <circle cx={330} cy={590} r={4} fill="#f2b14c" stroke="#c9a227" />
          {[[226, 558], [374, 558], [226, 612], [374, 612]].map(([x, y], i) => (
            <g key={`chair-${i}`}>
              <circle cx={x} cy={y} r={10} fill="#b7c0ca" stroke="#98a2ad" />
              <circle cx={x} cy={y} r={5} fill="#cfd6de" />
            </g>
          ))}
          {/* printer, filing cabinet, server rack and water cooler */}
          <g transform="translate(58 552)">
            <rect width={54} height={34} rx={4} fill="#e9edf1" stroke="#aeb8c0" />
            <rect x={6} y={-6} width={42} height={10} rx={2} fill="#fffdf8" stroke="#d8d0c0" />
            <rect x={10} y={10} width={34} height={8} rx={1} fill="#c9d2da" />
            <rect x={13} y={14} width={28} height={2} rx={1} fill="#fffdf8">
              <animate attributeName="y" values="14;26;26" keyTimes="0;0.5;1" dur="7s" repeatCount="indefinite" />
              <animate attributeName="opacity" values="0;1;1;0" keyTimes="0;0.12;0.5;0.6" dur="7s" repeatCount="indefinite" />
            </rect>
            <circle cx={44} cy={28} r={2} fill="#17803d">
              <animate attributeName="opacity" values="1;0.2;1" dur="2s" repeatCount="indefinite" />
            </circle>
          </g>
          <g transform="translate(58 602)">
            <rect width={54} height={42} rx={3} fill="#9aa6b0" stroke="#7d8994" />
            <path d="M4 12 h46 M4 25 h46" stroke="#7d8994" />
            <rect x={18} y={5} width={18} height={4} rx={2} fill="#d8d0c0" />
            <rect x={18} y={18} width={18} height={4} rx={2} fill="#d8d0c0" />
            <rect x={18} y={31} width={18} height={4} rx={2} fill="#d8d0c0" />
          </g>
          <g transform="translate(500 548)">
            <rect width={46} height={92} rx={4} fill="#3d4450" stroke="#2b313b" />
            {Array.from({ length: 5 }, (_, i) => (
              <g key={`unit-${i}`}>
                <rect x={5} y={7 + i * 16} width={36} height={11} rx={2} fill="#4a5260" />
                <circle cx={13} cy={12.5 + i * 16} r={1.8} fill={i % 2 ? "#7ee0b0" : "#f2b14c"}>
                  <animate attributeName="opacity" values="1;0.15;1" dur={`${1.2 + (i % 3) * 0.5}s`} repeatCount="indefinite" />
                </circle>
                <circle cx={20} cy={12.5 + i * 16} r={1.8} fill="#5bc0de">
                  <animate attributeName="opacity" values="0.2;1;0.2" dur={`${0.9 + (i % 4) * 0.4}s`} repeatCount="indefinite" />
                </circle>
              </g>
            ))}
          </g>
          <g transform="translate(552 608)">
            <rect x={0} y={0} width={22} height={34} rx={4} fill="#dfe7ee" stroke="#aeb8c0" />
            <rect x={4} y={6} width={14} height={14} rx={3} fill="#7aa7ff" />
            {[0, 1, 2].map((n) => (
              <circle key={n} cx={7 + n * 4} cy={18} r={1.1} fill="#fff">
                <animate attributeName="cy" values="18;8" dur={`${2.2 + n * 0.6}s`} begin={`${n * 0.8}s`} repeatCount="indefinite" />
                <animate attributeName="opacity" values="0;0.8;0" dur={`${2.2 + n * 0.6}s`} begin={`${n * 0.8}s`} repeatCount="indefinite" />
              </circle>
            ))}
            <circle cx={11} cy={26} r={3} fill="#9aa6b0" />
          </g>
          <Plant x={452} y={624} />
          <g transform="translate(154 600)">
            <path d="M0 0 h14 l-2 18 h-10 z" fill="#9aa6b0" stroke="#7d8994" />
            <rect x={-1} y={-2} width={16} height={3} rx={1.5} fill="#7d8994" />
          </g>

          {/* main entrance, the workroom door and the dormitory door */}
          <rect x={260} y={660} width={80} height={10} fill={FLOOR} />
          <rect x={268} y={646} width={64} height={12} rx={3} fill="#c9b795" />
          <path d="M599 170 q-60 0 -60 80" fill="none" stroke={WALL} strokeWidth={3} strokeDasharray="6 5" />
          <path d="M810 450 q0 55 -60 55" fill="none" stroke={WALL} strokeWidth={3} strokeDasharray="6 5" />

          <WallClock now={now} />

          {/* lounge furniture: the pieces come alive with the people using them */}
          <rect x={632} y={356} width={150} height={96} rx={10} fill="#efe0da" />
          <rect x={660} y={218} width={140} height={90} rx={10} fill="#efe0da" />
          <PingPong players={at("pingpong")} now={now} />
          <Billiards players={at("billiards")} />
          <CoffeeCorner brewing={at("coffee") > 0} />
          <Sofa />
          <Radio />
          {/* wall TV and dartboard */}
          <g transform="translate(632 48)">
            <rect width={74} height={44} rx={3} fill="#2c3550" stroke="#1d2438" />
            <rect x={4} y={4} width={66} height={36} rx={2} fill="#3a4668" />
            <path d="M10 30 l14 -14 l10 8 l14 -16" stroke="#7ee0b0" strokeWidth={1.5} fill="none" />
            <circle cx={20} cy={20} r={2.6} fill="#f2b14c">
              <animate attributeName="cx" values="12;58;12" dur="6s" repeatCount="indefinite" />
              <animate attributeName="cy" values="20;16;24;18;20" dur="3s" repeatCount="indefinite" />
            </circle>
            <circle cx={66} cy={40} r={1.6} fill="#c22626">
              <animate attributeName="opacity" values="1;0.25;1" dur="2.2s" repeatCount="indefinite" />
            </circle>
            <rect x={30} y={44} width={14} height={5} fill="#1d2438" />
          </g>
          <g transform="translate(872 72)">
            <circle r={18} fill="#2c3550" stroke="#1d2438" strokeWidth={3} />
            <circle r={12} fill="#c22626" />
            <circle r={7} fill="#f4f1e8" />
            <circle r={3} fill="#17803d" />
            <path d="M0 -18 v-6" stroke="#9aa1ad" strokeWidth={2} />
          </g>
          <Plant x={916} y={168} />
          <Plant x={916} y={318} />
          {/* the office cat, asleep by the sofa */}
          <Cat x={812} y={414} />

          {/* dormitory: offline models sleep here */}
          <text x={620} y={462} fontSize={7} fill={MUTED} letterSpacing={1}>
            DORMITORY
          </text>
          <rect x={690} y={596} width={190} height={48} rx={12} fill="#e7d9e8" />
          <BunkBed x={630} />
          <BunkBed x={760} />
          {/* nightstand with a lamp between the bunks */}
          <g transform="translate(729 548)">
            <rect width={26} height={34} rx={3} fill="#c9b795" stroke="#b8a98f" />
            <path d="M0 14 h26" stroke="#b8a98f" />
            <circle cx={13} cy={7} r={2} fill="#8a8375" />
            <path d="M13 0 v-8" stroke="#8a8375" />
            <path d="M6 -8 h14 l-3 -7 h-8 z" fill="#f2b14c" stroke="#c9a227" />
            <ellipse cx={13} cy={-15} rx={4} ry={1.6} fill="#fff3c4" />
          </g>
          {/* bean bag and a floor lamp */}
          <ellipse cx={892} cy={560} rx={22} ry={16} fill="#b8a6d9" stroke="#9c88c2" />
          <ellipse cx={892} cy={555} rx={16} ry={10} fill="#cbbceb" />
          <g transform="translate(906 618)">
            <path d="M0 0 v-34" stroke="#8a8375" strokeWidth={2} />
            <path d="M-8 -34 h16 l-3 -10 h-10 z" fill="#f2b14c" stroke="#c9a227" />
            <ellipse cx={0} cy={-45} rx={5} ry={2} fill="#fff3c4" />
          </g>
          {/* round window with the sky */}
          <g transform="translate(908 476)">
            <circle r={17} fill={night ? "#2b3a67" : "#cfe8ff"} stroke="#b8a98f" strokeWidth={3} />
            <circle r={13} fill="none" stroke="#e8dfcd" strokeWidth={1} />
            {night ? (
              <>
                <circle cx={-4} cy={-4} r={4} fill="#f4f1e8" />
                <circle cx={-6} cy={-5} r={4} fill="#2b3a67" />
                <circle cx={5} cy={2} r={1} fill="#f4f1e8">
                  <animate attributeName="opacity" values="0.2;1;0.2" dur="2.6s" repeatCount="indefinite" />
                </circle>
                <circle cx={3} cy={-7} r={0.8} fill="#f4f1e8">
                  <animate attributeName="opacity" values="1;0.2;1" dur="3.4s" repeatCount="indefinite" />
                </circle>
                <path d="M-9 -6 l5 2" stroke="#f4f1e8" strokeWidth={0.8} strokeLinecap="round">
                  <animate attributeName="opacity" values="0;0;1;0;0" keyTimes="0;0.9;0.93;0.97;1" dur="9s" repeatCount="indefinite" />
                </path>
              </>
            ) : (
              <circle cx={3} cy={-3} r={5} fill="#f2c94c" />
            )}
          </g>

          {/* night falls over the office */}
          {night && (
            <>
              <rect x={20} y={20} width={920} height={640} fill="#1b2340" opacity={0.14} pointerEvents="none" />
              <circle cx={742} cy={520} r={70} fill="url(#lampGlow)" pointerEvents="none" />
              <circle cx={876} cy={372} r={50} fill="url(#lampGlow)" pointerEvents="none" />
            </>
          )}

          {/* desks */}
          {shown.map((agent, i) => {
            const x = 60 + cellW * ((i % cols) + 0.5);
            const y = 90 + cellH * (Math.floor(i / cols) + 0.5);
            const state = reach[agent.agent_id];
            const offline = agent.status === "offline";
            const plug = !agent.a2a_url || offline ? "#9aa1ad" : !state ? "#9aa1ad" : state.ok ? "#17803d" : "#c22626";
            return (
              <Desk
                key={`desk-${agent.agent_id}`}
                x={x}
                y={y}
                scale={scale}
                working={agent.status === "busy"}
                offline={agent.status === "offline"}
                selected={selectedId === agent.agent_id}
                plug={plug}
                title={`Desk of ${agent.name}${agent.current_task_id ? ` · task #${shortId(agent.current_task_id)}` : ""}${state ? ` · ${state.text}` : ""}`}
                onClick={() => onSelect(agent.agent_id)}
              />
            );
          })}

          {/* people: at a desk when busy, in the lounge when idle */}
          {shown.map((agent, i) => {
            if (agent.status === "offline") return null;
            const isIdle = agent.status === "idle";
            const spot = spotOf.get(agent.agent_id) ?? LOUNGE_SPOTS[0];
            const deskX = 60 + cellW * ((i % cols) + 0.5);
            const deskY = 90 + cellH * (Math.floor(i / cols) + 0.5);
            const target = isIdle ? { x: spot.x, y: spot.y } : { x: deskX, y: deskY + 34 * scale };
            const info = statusInfo(agent.status);
            const tone = STATUS_COLOR[info.tone] ?? STATUS_COLOR.info;
            const selected = selectedId === agent.agent_id;
            const activity = isIdle ? (spot.what as Activity) : undefined;
            // The two ping-pong and billiard players look at each other.
            const facing = isIdle && (spot.what === "pingpong" || spot.what === "billiards") && spot.x > 728 ? -1 : 1;
            const sub =
              agent.status === "busy" && agent.current_task_id
                ? `#${shortId(agent.current_task_id)}`
                : agent.role_hint ?? "ready";
            return (
              <Person
                key={agent.agent_id}
                name={agent.name}
                shirt={SHIRTS[i % SHIRTS.length]}
                target={target}
                seated={!isIdle || spot.what === "sofa"}
                selected={selected}
                dim={false}
                sub={sub}
                tone={tone}
                activity={activity}
                facing={facing}
                label={`${agent.name}, ${info.label}`}
                onClick={() => onSelect(agent.agent_id)}
              />
            );
          })}

          {/* offline workers sleep in the dormitory */}
          {sleepers.map((agent, i) => {
            const spot = DORM_SPOTS[i % DORM_SPOTS.length];
            const info = statusInfo(agent.status);
            const tone = STATUS_COLOR[info.tone] ?? STATUS_COLOR.info;
            return (
              <Sleeper
                key={`sleeper-${agent.agent_id}`}
                x={spot.x}
                y={spot.y}
                bag={spot.what === "bag"}
                name={agent.name}
                shirt={SHIRTS[i % SHIRTS.length]}
                tone={tone}
                selected={selectedId === agent.agent_id}
                onClick={() => onSelect(agent.agent_id)}
              />
            );
          })}

          {shown.length === 0 && (
            <text x={W / 2} y={H / 2} textAnchor="middle" fontSize={15} fill={MUTED}>
              No desks yet. A worker appears here after it registers with the master.
            </text>
          )}
          {extra > 0 && (
            <text x={60} y={500} fontSize={11} fill={MUTED}>
              +{extra} more worker{extra === 1 ? "" : "s"} (the office shows 9)
            </text>
          )}
        </svg>
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted">
        <span className="flex items-center gap-1.5"><span className="h-2 w-2 rounded-full" style={{ background: fg("warn") }} /> Working at a desk</span>
        <span className="flex items-center gap-1.5"><span className="h-2 w-2 rounded-full" style={{ background: fg("ok") }} /> Ready (in the lounge)</span>
        <span className="flex items-center gap-1.5"><span className="h-2 w-2 rounded-full" style={{ background: fg("mute") }} /> Offline (asleep in the dormitory)</span>
        <span className="flex items-center gap-1.5"><span className="h-2 w-2 rounded-full" style={{ background: fg("ok") }} /> Green cable: the master can reach the worker</span>
      </div>
    </div>
  );
}
