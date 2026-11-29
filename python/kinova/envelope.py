"""Bounded-routine approval: a human approves ONE envelope, then every command of a scripted
routine is checked against it in code instead of being approved one by one.

The envelope can only tighten the limits in `safety.py` and the speed caps in `.env`; it never
loosens them. Any failed check, abort, timeout or surprise stops the arm and ends the routine:
nothing is retried, and continuing needs a fresh human approval.
"""
import json
import math
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from . import safety


class RoutineStopped(safety.SafetyError):
    """The routine has ended (rejected command, failed motion, expiry). A human must approve a new one."""


@dataclass(frozen=True)
class Envelope:
    name: str
    box_min: List[float]                  # tool-frame position bounds in the base frame, metres
    box_max: List[float]
    max_lin_speed: float                  # m/s
    max_ang_speed: float                  # deg/s, also the cap for joint rotations
    max_tilt_deg: float = 5.0             # tool axis must stay within this of straight down
    low_zone_z_m: Optional[float] = None  # if set: at or below this height the tool may tilt only low_zone_max_tilt_deg,
    low_zone_max_tilt_deg: float = 5.0    # and a move touching that zone must be that upright at BOTH ends
    rotate_joint: int = 6                 # the only joint the routine may spin (1-based)
    max_rotation_deg: float = 720.0       # per rotate command
    max_joint_torque_nm: Optional[float] = None   # if set, the spinning joint is stopped above this torque (backstop)
    max_step_m: float = 0.25              # per Cartesian command
    max_commands: int = 2000
    max_duration_s: float = 1800.0
    notes: str = ""

    def check_caps(self, cap_lin: float, cap_ang: float) -> None:
        errs = []
        if self.max_lin_speed > cap_lin:
            errs.append("linear speed %.3f m/s > cap %.3f" % (self.max_lin_speed, cap_lin))
        if self.max_ang_speed > cap_ang:
            errs.append("angular speed %.1f deg/s > cap %.1f" % (self.max_ang_speed, cap_ang))
        if any(lo >= hi for lo, hi in zip(self.box_min, self.box_max)) or len(self.box_min) != 3 or len(self.box_max) != 3:
            errs.append("box_min must be below box_max on all three axes")
        if self.low_zone_z_m is not None:
            if not self.box_min[2] <= self.low_zone_z_m <= self.box_max[2]:
                errs.append("low_zone_z_m %.3f outside the box height" % self.low_zone_z_m)
            if self.low_zone_max_tilt_deg > self.max_tilt_deg:
                errs.append("low_zone_max_tilt_deg %.1f > max_tilt_deg %.1f" % (self.low_zone_max_tilt_deg, self.max_tilt_deg))
        if self.rotate_joint - 1 not in [i for i, lim in enumerate(safety.JOINT_LIMITS_DEG) if lim is None]:
            errs.append("joint %d is not a continuous joint" % self.rotate_joint)
        if errs:
            raise safety.SafetyError("Envelope %r rejected: %s" % (self.name, "; ".join(errs)))

    def in_low_zone(self, z: float) -> bool:
        return self.low_zone_z_m is not None and z <= self.low_zone_z_m

    def tilt_limit(self, z: float) -> float:
        return self.low_zone_max_tilt_deg if self.in_low_zone(z) else self.max_tilt_deg

    def upright_limit(self) -> float:
        """The tilt allowed everywhere: required for joint rotations and for moves into or out of the low zone."""
        return self.low_zone_max_tilt_deg if self.low_zone_z_m is not None else self.max_tilt_deg

    def check_pose(self, x, y, z, theta_x, theta_y, theta_z=0.0, current=None) -> None:
        """current: the tool pose now, either (x, y, z) or a full Kortex pose (x, y, z, theta_x, theta_y, theta_z).
        With a full pose and a low zone, the move is also checked as a path (see check_path)."""
        errs = []
        for axis, v, lo, hi in zip("xyz", (x, y, z), self.box_min, self.box_max):
            if not lo <= v <= hi:
                errs.append("%s=%.3f outside [%.3f, %.3f]" % (axis, v, lo, hi))
        tilt = tilt_from_down_deg(theta_x, theta_y)
        if tilt > self.tilt_limit(z):
            zone = " at z=%.3f (at or below %.3f)" % (z, self.low_zone_z_m) if self.in_low_zone(z) else ""
            errs.append("tool tilted %.1f deg from straight down > %.1f%s" % (tilt, self.tilt_limit(z), zone))
        if current is not None:
            d = math.sqrt(sum((a - b) ** 2 for a, b in zip((x, y, z), current[:3])))
            if d > self.max_step_m:
                errs.append("step %.3f m > %.3f" % (d, self.max_step_m))
            if len(current) >= 5 and self.low_zone_z_m is not None:
                errs += self.check_path(tuple(current[:6]) if len(current) >= 6 else tuple(current) + (0.0,),
                                        (x, y, z, theta_x, theta_y, theta_z))
        if errs:
            raise safety.SafetyError("Outside envelope %r: %s" % (self.name, "; ".join(errs)))

    def check_path(self, start, end, samples: int = 20) -> List[str]:
        """Errors for a move from start to end (Kortex poses) that could bring a tilted tool into the low zone.

        Rule: if either end is in the low zone, BOTH ends must be within low_zone_max_tilt_deg. Then, assuming the arm
        moves the tool in a straight line with the orientation interpolated (slerp), every sampled pose in the low zone
        must also be within it. Moves that stay above the zone are not limited here (the box and max_tilt_deg apply)."""
        if self.low_zone_z_m is None:
            return []
        errs = []
        lim = self.low_zone_max_tilt_deg
        if self.in_low_zone(start[2]) or self.in_low_zone(end[2]):
            for name, p in (("start", start), ("target", end)):
                t = tilt_from_down_deg(p[3], p[4])
                if t > lim:
                    errs.append("move touches the low zone (z <= %.3f) but its %s is tilted %.1f deg > %.1f"
                                % (self.low_zone_z_m, name, t, lim))
        if errs or min(start[2], end[2]) > self.low_zone_z_m:
            return errs
        q0, q1 = _quat_xyz(*start[3:6]), _quat_xyz(*end[3:6])
        for i in range(1, samples):
            s = i / samples
            z = start[2] + s * (end[2] - start[2])
            if self.in_low_zone(z):
                t = _tilt_of_quat(_slerp(q0, q1, s))
                if t > lim + 1e-6:
                    errs.append("path enters the low zone at z=%.3f tilted %.1f deg > %.1f" % (z, t, lim))
                    break
        return errs

    def check_rotation(self, delta_deg: float) -> None:
        if abs(delta_deg) > self.max_rotation_deg:
            raise safety.SafetyError("Outside envelope %r: rotation %.0f deg > %.0f per command"
                                     % (self.name, delta_deg, self.max_rotation_deg))

    def summary(self) -> str:
        zone = ("" if self.low_zone_z_m is None else
                " (at or below z=%.3f m only %.0f deg, and moves into or out of that zone start and end within %.0f deg)"
                % (self.low_zone_z_m, self.low_zone_max_tilt_deg, self.low_zone_max_tilt_deg))
        return ("ROUTINE %r: tool stays inside x[%.3f, %.3f] y[%.3f, %.3f] z[%.3f, %.3f] m, pointing down within "
                "%.0f deg%s; <= %.3f m/s and <= %.0f deg/s; joint %d may spin up to %.0f deg per command%s; gripper "
                "open/close; at most %d commands or %.0f min. No further prompts until it ends. %s"
                % (self.name, self.box_min[0], self.box_max[0], self.box_min[1], self.box_max[1], self.box_min[2],
                   self.box_max[2], self.max_tilt_deg, zone, self.max_lin_speed, self.max_ang_speed, self.rotate_joint,
                   self.max_rotation_deg,
                   " (stopped above %.2f Nm)" % self.max_joint_torque_nm if self.max_joint_torque_nm else "",
                   self.max_commands, self.max_duration_s / 60.0, self.notes))


def tilt_from_down_deg(theta_x: float, theta_y: float) -> float:
    """Angle between the tool axis and straight down, from Kortex Euler angles (deg).

    The tool z axis has base-frame z component cos(theta_x) * cos(theta_y); straight down is -1.
    """
    c = math.cos(math.radians(theta_x)) * math.cos(math.radians(theta_y))
    return math.degrees(math.acos(max(-1.0, min(1.0, -c))))


def _quat_xyz(tx: float, ty: float, tz: float) -> tuple:
    """Quaternion (w, x, y, z) of Kortex Euler angles: fixed-axis X then Y then Z, R = Rz Ry Rx (deg)."""
    def axis(i, a):
        h = math.radians(a) / 2
        q = [math.cos(h), 0.0, 0.0, 0.0]
        q[1 + i] = math.sin(h)
        return q
    return _qmul(axis(2, tz), _qmul(axis(1, ty), axis(0, tx)))


def _qmul(a, b) -> list:
    w1, x1, y1, z1 = a
    w2, x2, y2, z2 = b
    return [w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2, w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2, w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2]


def _slerp(q0, q1, s: float) -> list:
    d = sum(a * b for a, b in zip(q0, q1))
    if d < 0:                                              # shortest way round
        q1, d = [-v for v in q1], -d
    if d > 0.9995:
        q = [a + s * (b - a) for a, b in zip(q0, q1)]
    else:
        th = math.acos(d)
        q = [(math.sin((1 - s) * th) * a + math.sin(s * th) * b) / math.sin(th) for a, b in zip(q0, q1)]
    n = math.sqrt(sum(v * v for v in q))
    return [v / n for v in q]


def _tilt_of_quat(q) -> float:
    """Angle between the tool z axis and straight down."""
    w, x, y, _ = q
    zz = 1 - 2 * (x * x + y * y)                           # base-frame z component of the tool z axis
    return math.degrees(math.acos(max(-1.0, min(1.0, -zz))))


def load_envelope(path: str) -> Envelope:
    with open(path) as f:
        return Envelope(**json.load(f))


class Routine:
    """Approved once, then validates and runs commands through an arm adapter (see `arms.py`).

    `arm` provides tool_pose(), joints(), arm_state(), move_to_pose(...), rotate_joint(...),
    gripper(...), stop(). Every motion still passes through `kinova.motion` and `kinova.safety`.
    """

    def __init__(self, arm, env: Envelope, cap_lin: float, cap_ang: float, assume_yes: bool = False,
                 clock: Callable[[], float] = time.time):
        env.check_caps(cap_lin, cap_ang)
        if arm.arm_state() == "ARMSTATE_IN_FAULT":
            raise safety.SafetyError("Arm is IN_FAULT. Inspect the arm, then `kinova clear-faults`.")
        p = arm.tool_pose()
        env.check_pose(p["x"], p["y"], p["z"], p["theta_x"], p["theta_y"])   # must start inside the envelope
        safety.confirm(env.summary(), assume_yes)
        self.arm, self.env, self.clock = arm, env, clock
        self.t0 = clock()
        self.n_commands = 0
        self.stopped = None           # type: Optional[str]
        self.history = []             # type: List[Dict]

    # ---- bookkeeping -----------------------------------------------------------
    def _halt(self, reason: str) -> None:
        if self.stopped is None:
            self.stopped = reason
            try:
                self.arm.stop()
            except Exception as e:                         # the stop itself failing must not hide the reason
                self.stopped += " (and Stop failed: %s)" % e

    def _begin(self) -> None:
        if self.stopped is not None:
            raise RoutineStopped("Routine %r has ended: %s. A human must approve a new one." % (self.env.name, self.stopped))
        if self.clock() - self.t0 > self.env.max_duration_s:
            self._halt("time limit reached")
        elif self.n_commands >= self.env.max_commands:
            self._halt("command limit reached")
        if self.stopped is not None:
            raise RoutineStopped("Routine %r has ended: %s." % (self.env.name, self.stopped))
        self.n_commands += 1

    def _run(self, what: str, check: Callable[[], None], send: Callable[[], Dict]) -> Dict:
        self._begin()
        try:
            check()
            res = send()
        except RoutineStopped:
            raise
        except Exception as e:                             # rejected by a check, or the arm/connection failed
            self._halt("%s failed: %s" % (what, e))
            raise RoutineStopped("Routine %r stopped: %s" % (self.env.name, self.stopped))
        self.history.append({"t": self.clock() - self.t0, "cmd": what, "ok": bool(res.get("ok")), "event": res.get("event")})
        if not res.get("ok"):
            self._halt("%s ended with %s" % (what, res.get("event")))
        return res

    # ---- commands --------------------------------------------------------------
    def move_to_pose(self, x, y, z, theta_x, theta_y, theta_z, lin_speed=None, ang_speed=None) -> Dict:
        lin = min(lin_speed or self.env.max_lin_speed, self.env.max_lin_speed)
        ang = min(ang_speed or self.env.max_ang_speed, self.env.max_ang_speed)

        def check():
            cur = self.arm.tool_pose()
            self.env.check_pose(x, y, z, theta_x, theta_y, theta_z,
                                current=tuple(cur[k] for k in ("x", "y", "z", "theta_x", "theta_y", "theta_z")))

        return self._run("move_to_pose(%.3f, %.3f, %.3f)" % (x, y, z), check,
                         lambda: self.arm.move_to_pose(x, y, z, theta_x, theta_y, theta_z, lin, ang))

    def rotate(self, delta_deg: float, speed_dps=None) -> Dict:
        speed = min(speed_dps or self.env.max_ang_speed, self.env.max_ang_speed)

        def check():
            self.env.check_rotation(delta_deg)
            p = self.arm.tool_pose()                       # spinning the wrist is only safe with the tool vertical
            self.env.check_pose(p["x"], p["y"], p["z"], p["theta_x"], p["theta_y"])
            tilt = tilt_from_down_deg(p["theta_x"], p["theta_y"])
            if tilt > self.env.upright_limit():
                raise safety.SafetyError("Outside envelope %r: rotation needs the tool within %.1f deg of straight "
                                         "down, it is tilted %.1f" % (self.env.name, self.env.upright_limit(), tilt))

        return self._run("rotate(J%d, %.1f deg)" % (self.env.rotate_joint, delta_deg), check,
                         lambda: self.arm.rotate_joint(self.env.rotate_joint - 1, delta_deg, speed,
                                                       max_torque_nm=self.env.max_joint_torque_nm))

    def gripper(self, position: float) -> Dict:
        return self._run("gripper(%.2f)" % position, lambda: None, lambda: self.arm.gripper(position))

    def stop(self, reason: str = "stop requested") -> None:
        self._halt(reason)
