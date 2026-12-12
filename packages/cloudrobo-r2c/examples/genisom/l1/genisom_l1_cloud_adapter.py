"""Cloud-side R2C 0.2.8 subscription/response example for a dedicated L1 review.

From the installed project, preview the wire messages without opening a socket:
  python examples/genisom/l1/genisom_l1_cloud_adapter.py --rounds 2

For local peer testing, start this listener with --mode dry-run --exclusive-session
before starting the robot-side cloudroboclient with the same project/device,
TCP endpoint and read-only Genisom L1 safety configuration (markers only).
For signed tests start genisom-l1-vln safety with the same manifest on the edge.
For CloudRobo, use --bundle with the authorized test-side credentials and specify
the matching --project-id and --device-id. An encrypted key can be unlocked
interactively with --prompt-password. Stop other policy/keyboard publishers
for this device first. The SDK does not arbitrate between action publishers.

With no reviewed manifest only unmapped correlation markers are available.
Pass --manifest with the signed site action list to exercise its exact payloads
in dry-run. Verify edge receipt and the SDK's dry-run skip in the edge log.
--mode approved requires that same manifest and a separately enabled edge.
It verifies posture feedback between signed actions. Setup arm and final stop
are logged separately. Capture the platform and physical robot for acceptance.
"""

import argparse
import json
import math
import time
from getpass import getpass
from pathlib import Path
from threading import Event, Lock

from cloudrobo_r2c import ClientConfig, R2CClient
from cloudrobo_r2c.common.models import Actions, ExtensionValue, Observations
from cloudrobo_r2c.robots.genisom.l1.safety_plan import Plan, Step, load_signed_plan

PRIMITIVE = "genisom_l1_primitive"
MARKER = "genisom_l1_review_marker"  # Intentionally absent from r2c_to_device.


def load_plan(args):
    if args.manifest:
        return load_signed_plan(args.manifest, args.project_id, args.device_id)
    if args.mode == "approved":
        raise ValueError("approved mode requires a signed --manifest")
    return Plan(tuple(Step(f"DEMO-{i}", f"demo-{i}") for i in "ABC"), None)


def log(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False, allow_nan=False), flush=True)


def action(obs_id, field, value, digest=None, label=None):
    extensions = {field: ExtensionValue.from_string(value)}
    if digest:
        extensions["genisom_l1_review_sha256"] = ExtensionValue.from_string(digest)
        extensions["genisom_l1_review_action_id"] = ExtensionValue.from_string(label)
    return Actions(
        id=obs_id, timestamp=time.time_ns() // 1_000_000, chunk_size=1, extensions=extensions
    )


class Review:
    def __init__(self, args, plan, publish):
        self.mode = args.mode
        self.field = PRIMITIVE if args.manifest else MARKER
        self.steps = plan.steps
        self.digest = plan.digest
        self.limit = args.rounds * len(self.steps)
        self.publish = publish
        self.sent = 0
        self.last_id = None
        self.pending = None
        self.arm_sent = False
        self.release_sent = False
        self.finished = Event()
        self.lock = Lock()
        self.error = None

    def send(self, obs, field, value, label):
        message = action(obs.id, field, value, self.digest, label)
        self.publish(message)
        log(
            "encoded" if self.mode == "preview" else "published",
            mode=self.mode,
            observation_id=obs.id,
            observation_ms=obs.timestamp,
            action_ms=message.timestamp,
            action_id=label,
            field=field,
            value=value,
            manifest_sha256=self.digest,
        )

    def handle(self, obs):
        with self.lock:
            if self.finished.is_set() or (self.last_id is not None and obs.id <= self.last_id):
                return
            self.last_id = obs.id
            try:
                self.respond(obs)
            except Exception as exc:
                # R2C 0.2.8 logs and swallows subscriber exceptions; surface them to main.
                self.error = exc
                self.finished.set()

    def respond(self, obs):
        if self.mode != "preview":
            state = json.loads(obs.extensions["genisom_l1_status"].to_string())
            age = time.time_ns() // 1_000_000 - obs.timestamp
            if not -500 <= age <= 1500 or state.get("connected") is not True:
                raise ValueError("stale observation or absent L1 feedback")
            if self.mode == "dry-run":
                if not (
                    state.get("backend") == "native"
                    and state.get("allow_motion") is False
                    and state.get("armed") is False
                ):
                    raise ValueError(
                        "dry-run requires native read-only feedback, allow_motion=false and armed=false"
                    )
                if self.field == PRIMITIVE and state.get("dry_run") is not True:
                    raise ValueError(
                        "signed dry-run requires explicit runtime.dry_run=true in edge feedback"
                    )
                if self.digest and state.get("safety_manifest_sha256") != self.digest:
                    raise ValueError("signed dry-run requires the same manifest on the edge")
            elif not self.ready_for_approved(obs, state):
                return
        step = self.steps[self.sent % len(self.steps)]
        self.send(obs, self.field, step.value, step.label)
        self.sent += 1
        if self.mode == "approved":
            self.pending = (step, obs.id, time.monotonic() + step.min_hold_s)
        elif self.sent == self.limit:
            self.finished.set()

    def ready_for_approved(self, obs, state):
        if (
            state.get("backend") != "native"
            or state.get("allow_motion") is not True
            or state.get("dry_run") is not False
        ):
            raise ValueError(
                "approved execution requires native allow_motion=true and runtime.dry_run=false"
            )
        if (
            state.get("safety_manifest_sha256") != self.digest
            or state.get("safety_phase") == "aborted"
        ):
            raise ValueError("device has a different signed plan or aborted this review")
        if (
            not isinstance(state.get("safety_index"), int)
            or isinstance(state.get("safety_index"), bool)
            or not isinstance(state.get("safety_ready"), bool)
        ):
            raise ValueError("missing device-side safety review status")
        mode, armed = state.get("control_mode"), state.get("armed")
        if not isinstance(mode, int) or isinstance(mode, bool) or not isinstance(armed, bool):
            raise ValueError("missing control-mode or arming feedback")
        if (armed or state.get("arm_requested") is True) and not self.arm_sent:
            raise ValueError("edge already armed outside this review session")
        if self.pending:
            previous, obs_id, hold_until = self.pending
            if (
                not state["safety_ready"]
                or state["safety_index"] != self.sent
                or time.monotonic() < hold_until
                or mode not in previous.expected_modes
                or armed != (previous.value != "stop")
            ):
                log(
                    "waiting_for_feedback",
                    action_id=previous.label,
                    sent_on=obs_id,
                    observation_id=obs.id,
                    control_mode=mode,
                    armed=armed,
                )
                self.send(obs, MARKER, "waiting", "feedback")
                return False
            log(
                "mode_feedback",
                action_id=previous.label,
                sent_on=obs_id,
                observation_id=obs.id,
                control_mode=mode,
                armed=armed,
            )
            self.pending = None
            if previous.value == "stop":
                self.arm_sent = False
        if self.sent == self.limit:
            if armed and not self.release_sent:
                self.send(obs, PRIMITIVE, "stop", "release")
                self.release_sent = True
            elif not armed and state.get("arm_requested") is False:
                self.arm_sent = False
                log("disarmed", observation_id=obs.id)
                self.finished.set()
            else:
                self.send(obs, MARKER, "waiting", "disarm-feedback")
            return False
        step = self.steps[self.sent % len(self.steps)]
        if state["safety_index"] != self.sent:
            raise ValueError("device and cloud disagree on the approved action index")
        if mode not in step.initial_modes:
            raise ValueError(f"{step.label} is not approved from control mode {mode}")
        if not armed and step.value != "stop":
            if not self.arm_sent:
                self.arm_sent = True
                self.send(obs, PRIMITIVE, "arm", "acquire")
            else:
                self.send(obs, MARKER, "waiting", "arm-feedback")
            return False
        return True

    def close(self):
        with self.lock:
            self.finished.set()
            if self.arm_sent:
                # SDK preemptive ID; only stop may bypass observation pairing.
                self.publish(action(-1, PRIMITIVE, "stop", self.digest, "interrupt"))
                log("stop_requested", confirmation="check edge and field operator")


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--mode", choices=("preview", "dry-run", "approved"), default="preview")
    parser.add_argument("--project-id", default="r2c")
    parser.add_argument("--device-id", default="local")
    parser.add_argument("--client-id", default="genisom-l1-cloud-review")
    parser.add_argument("--manifest", type=Path, help="site-approved JSON action manifest")
    parser.add_argument(
        "--exclusive-session",
        action="store_true",
        help="operator confirms sole test action publisher",
    )
    conn = parser.add_mutually_exclusive_group()
    conn.add_argument(
        "--bundle", type=Path, help="authorized review session credentials, with matching IDs"
    )
    conn.add_argument(
        "--endpoint", help="local TCP peer listen endpoint, default tcp/127.0.0.1:7447"
    )
    parser.add_argument(
        "--prompt-password", action="store_true", help="prompt on terminal for encrypted bundle key"
    )
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument(
        "--duration", type=float, default=60, help="network session timeout (seconds)"
    )
    return parser


def run(args):
    if args.rounds < 1 or not math.isfinite(args.duration) or args.duration <= 0:
        raise ValueError("rounds and duration must be positive")
    if args.prompt_password and not args.bundle:
        raise ValueError("--prompt-password requires --bundle")
    plan = load_plan(args)
    if args.mode == "approved" and args.duration <= args.rounds * sum(
        s.min_hold_s for s in plan.steps
    ):
        raise ValueError("duration must allow all signed hold times and feedback")
    if args.mode == "preview":
        if args.bundle or args.endpoint:
            raise ValueError("preview has no network connection")
        review = Review(
            args, plan, lambda msg: Actions.from_protobuf(msg.to_protobuf().SerializeToString())
        )
        for i in range(1, review.limit + 1):
            review.handle(
                Observations(id=i, timestamp=time.time_ns() // 1_000_000, task="offline-review")
            )
        if review.error:
            raise review.error
        log("preview_complete", count=review.sent, hardware=False)
        return
    if not args.exclusive_session:
        raise ValueError(
            "stop other action publishers and confirm --exclusive-session before subscribing"
        )
    if args.bundle:
        bundle_passphrase = (
            getpass("Passphrase for the encrypted device bundle: ")
            if args.prompt_password
            else None
        )
        session = R2CClient.connect(
            args.bundle, client_id=args.client_id, private_key_password=bundle_passphrase
        )
    else:
        session = R2CClient.connect(
            ClientConfig(
                project_id=args.project_id,
                device_id=args.device_id,
                client_id=args.client_id,
                mode="peer",
                endpoint_role="listen",
                endpoints=[args.endpoint or "tcp/127.0.0.1:7447"],
            )
        )
    try:
        if (session.project_id, session.device_id) != (args.project_id, args.device_id):
            raise ValueError("session identity differs from the requested project/device")
        review = Review(args, plan, session.publish_actions)
        try:
            log(
                "subscribing",
                project=args.project_id,
                device=args.device_id,
                mode=args.mode,
                signed_actions=bool(args.manifest),
                rounds=args.rounds,
            )
            session.subscribe_observations(
                review.handle, target_device_id=args.device_id, decode_images=False
            )
            if not review.finished.wait(args.duration):
                raise TimeoutError(
                    f"review timed out after publishing {review.sent} review actions"
                )
            if review.error:
                raise review.error
            log("sequence_complete", count=review.sent, mode=args.mode)
        finally:
            review.close()
    finally:
        session.close()


if __name__ == "__main__":
    parser = build_parser()
    try:
        run(parser.parse_args())
    except (OSError, KeyError, ValueError, RuntimeError) as error:
        parser.exit(1, f"Review stopped: {error}\n")
