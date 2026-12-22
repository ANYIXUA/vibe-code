"""Roll out vibe-code and retire replaced image tags on the single-node release host."""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path


NAMESPACE = "vibe-code"
DEPLOYMENTS = (("vibe-code-worker", "worker"), ("vibe-code-api", "api"))
IMAGE_TAG = re.compile(r"ghcr\.io/[a-z0-9][a-z0-9._-]*/vibe-code:sha-[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
STATE_PATH = Path("/var/lib/vibe-code-release/images.json")
TIMER = "vibe-code-image-cleanup.timer"
CONTAINERD_SOCKET = "/run/containerd/containerd.sock"
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock", "image")
CTR = ("ctr", "--address", CONTAINERD_SOCKET, "-n", "k8s.io", "images")
CRI = ("crictl", "--runtime-endpoint", f"unix://{CONTAINERD_SOCKET}",
       "--image-endpoint", f"unix://{CONTAINERD_SOCKET}")
WORKLOADS = "pods,deployments,statefulsets,daemonsets,replicasets,replicationcontrollers,jobs,cronjobs"


def run(*argv):
    result = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            encoding="utf-8", text=True, timeout=315)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, argv, stderr=result.stderr)
    return result.stdout


def load_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict) or any(
        not IMAGE_TAG.fullmatch(image) or type(due) is not int or due < 0
        for image, due in state.items()
    ):
        raise ValueError("Invalid image retirement state")
    return state


def save_state(path, state):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".images-", delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(state, output, indent=2, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        except Exception:
            output.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def deployment_image(command, deployment, container):
    item = json.loads(command("kubectl", "get", "deployment", deployment, "-n", NAMESPACE, "-o", "json"))
    containers = item["spec"]["template"]["spec"]["containers"]
    return next(entry["image"] for entry in containers if entry["name"] == container)


def deploy(command, path, image, *, retention_hours=24, now=time.time):
    if not IMAGE_TAG.fullmatch(image):
        raise ValueError("Expected a full GHCR vibe-code image tag with a 40-digit commit SHA")
    if retention_hours <= 0:
        raise ValueError("Image retention hours must be positive")
    command("systemctl", "is-active", "--quiet", TIMER)
    pending = load_state(path)
    old_images = {deployment_image(command, *target) for target in DEPLOYMENTS}
    for deployment, container in DEPLOYMENTS:
        target = f"deployment/{deployment}"
        print(f"Rolling out {deployment} at {image}", flush=True)
        command("kubectl", "set", "image", target, f"{container}={image}", "-n", NAMESPACE)
        command("kubectl", "rollout", "status", target, "-n", NAMESPACE, "--timeout=300s")
    command("kubectl", "exec", "-n", NAMESPACE, "deployment/vibe-code-api", "--", "python", "-c",
            "import urllib.request; "
            "r = urllib.request.urlopen('http://127.0.0.1:8000/api/v1/ready', timeout=5); "
            "assert r.status == 200")
    if any(deployment_image(command, *target) != image for target in DEPLOYMENTS):
        raise ValueError("Deployment images changed during release verification")
    pending.pop(image, None)
    due = math.ceil(now()) + retention_hours * 3600
    retired = {old: due for old in old_images if old != image and IMAGE_TAG.fullmatch(old)}
    pending.update(retired)
    save_state(path, pending)
    print(f"Release ready. Scheduled {len(retired)} retired image tag(s) after {retention_hours} hours.")


def image_references(value):
    if isinstance(value, dict):
        for field, entry in value.items():
            if field in {"image", "imageID", "imageRef", "imageId"} and isinstance(entry, str):
                yield entry
            else:
                yield from image_references(entry)
    elif isinstance(value, list):
        for entry in value:
            yield from image_references(entry)


def retired_workload(item):
    status = item.get("status", {})
    kind = item["kind"]
    if kind == "Pod":
        return status.get("phase") in {"Succeeded", "Failed"}
    if kind == "Job":
        return any(condition["status"] == "True" and condition["type"] in {"Complete", "Failed"}
                   for condition in status.get("conditions", []))
    if kind == "ReplicaSet":
        owners = item["metadata"].get("ownerReferences", [])
        return (item["spec"].get("replicas") == 0 and status.get("replicas", 0) == 0
                and any(owner["kind"] == "Deployment" and owner.get("controller") for owner in owners))
    return False


def active_images(command):
    resources = json.loads(command("kubectl", "get", WORKLOADS, "--all-namespaces",
                                   "--request-timeout=30s", "-o", "json"))["items"]
    containers = json.loads(command(*CRI, "ps", "-o", "json"))["containers"]
    if containers is None:
        containers = []
    if not isinstance(resources, list) or not isinstance(containers, list):
        raise ValueError("Invalid workload or container list")
    references = set(image_references(containers))
    for item in resources:
        if not retired_workload(item):
            references.update(image_references(item))
    return references, {digest for ref in references for digest in DIGEST.findall(ref)}


def cached_containerd_images(command):
    lines = command(*CTR, "ls").splitlines()
    if not lines or lines[0].split()[:3] != ["REF", "TYPE", "DIGEST"]:
        raise ValueError("Invalid containerd image listing")
    images = {}
    for line in lines[1:]:
        ref, _, digest, *_ = line.split()
        if IMAGE_TAG.fullmatch(ref):
            if not DIGEST.fullmatch(digest):
                raise ValueError(f"Unexpected containerd digest for {ref}")
            images[ref] = {digest}
    cri_images = json.loads(command(*CRI, "images", "-o", "json"))["images"]
    if not isinstance(cri_images, list):
        raise ValueError("Invalid CRI image list")
    for item in cri_images:
        digests = DIGEST.findall(item["id"])
        for ref in item.get("repoDigests") or []:
            digests.extend(DIGEST.findall(ref))
        for tag in item.get("repoTags") or []:
            if tag in images:
                images[tag].update(digests)
    return images


def cleanup(command, path, *, now=None):
    pending = load_state(path)
    current_time = time.time() if now is None else now
    expired = [image for image, due in pending.items() if due <= current_time]
    if not expired:
        return True
    containerd_images = cached_containerd_images(command)
    docker_images = set(command(*DOCKER, "ls", "--format", "{{.Repository}}:{{.Tag}}").splitlines())
    failed = False
    for image in expired:
        references, digests = active_images(command)
        if image in references or containerd_images.get(image, set()) & digests:
            print(f"Retaining referenced image {image}")
            continue
        commands = []
        if image in containerd_images:
            commands.append((*CTR, "rm", "--sync", image))
        if image in docker_images:
            commands.append((*DOCKER, "rm", image))
        removed = True
        for args in commands:
            try:
                command(*args)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                removed = False
                print(f"{image}: {error} {error.stderr or ''}", file=sys.stderr)
        if removed:
            del pending[image]
            print(f"Retired local image {image}")
        failed |= not removed
    save_state(path, pending)
    return not failed


def main():
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="operation", required=True)
    release = subcommands.add_parser("deploy")
    release.add_argument("image")
    release.add_argument("--retention-hours", type=int, default=24)
    subcommands.add_parser("cleanup")
    args = parser.parse_args()
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (STATE_PATH.parent / "release.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if args.operation == "deploy":
                deploy(run, STATE_PATH, args.image, retention_hours=args.retention_hours)
                return 0
            return 0 if cleanup(run, STATE_PATH) else 1
    except (OSError, ValueError, KeyError, TypeError, StopIteration, subprocess.SubprocessError) as error:
        print(f"Image release operation failed: {error} {getattr(error, 'stderr', '') or ''}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
