import importlib.util
import json
import subprocess
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "ops" / "k8s" / "release_images.py"
OLD = "ghcr.io/example-org/vibe-code:sha-" + "a" * 40
NEW = "ghcr.io/example-org/vibe-code:sha-" + "b" * 40
DIGEST = "sha256:" + "c" * 64


@pytest.fixture
def release():
    spec = importlib.util.spec_from_file_location("release_images", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Host:
    def __init__(self, *, fail_ready=False):
        self.deployments = {"vibe-code-worker": OLD, "vibe-code-api": OLD}
        self.docker = {OLD, NEW, "postgres:16"}
        self.containerd = self.docker.copy()
        self.workloads = []
        self.cri_containers = []
        self.calls = []
        self.fail_ready = fail_ready
        self.fail_docker = False

    def __call__(self, *argv):
        self.calls.append(argv)
        if argv[:2] == ("kubectl", "get") and "--all-namespaces" in argv:
            return json.dumps({"items": self.workloads})
        if argv[:3] == ("kubectl", "get", "deployment"):
            name = argv[3]
            item = {"spec": {"template": {"spec": {"containers": [
                {"name": name.rsplit("-", 1)[-1], "image": self.deployments[name]}
            ]}}}}
            return json.dumps(item)
        if argv[:3] == ("kubectl", "set", "image"):
            self.deployments[argv[3].split("/")[1]] = argv[4].split("=", 1)[1]
        if argv[:2] == ("kubectl", "exec") and self.fail_ready:
            raise subprocess.CalledProcessError(1, argv)
        if argv[:5] == ("docker", "--host", "unix:///var/run/docker.sock", "image", "ls"):
            return "\n".join(self.docker)
        if argv[:5] == ("docker", "--host", "unix:///var/run/docker.sock", "image", "rm"):
            if self.fail_docker:
                raise subprocess.CalledProcessError(1, argv)
            self.docker.remove(argv[-1])
        if argv[:7] == ("ctr", "--address", "/run/containerd/containerd.sock", "-n", "k8s.io", "images", "ls"):
            return "REF TYPE DIGEST SIZE PLATFORMS LABELS\n" + "\n".join(
                f"{image} application/vnd.oci.image.manifest.v1+json "
                f"{DIGEST if image == OLD else 'sha256:' + 'd' * 64} 1 linux/amd64 -" for image in self.containerd)
        if argv[:7] == ("ctr", "--address", "/run/containerd/containerd.sock", "-n", "k8s.io", "images", "rm"):
            self.containerd.remove(argv[-1])
        if argv[0] == "crictl":
            if "images" in argv:
                return json.dumps({"images": [{"id": DIGEST, "repoTags": [OLD], "repoDigests": []}]})
            return json.dumps({"containers": self.cri_containers})
        return ""


def test_ghcr_image_tag_is_owner_agnostic_but_repository_scoped(release):
    assert release.IMAGE_TAG.fullmatch("ghcr.io/example-org/vibe-code:sha-" + "a" * 40)
    assert release.IMAGE_TAG.fullmatch("ghcr.io/another-team/vibe-code:sha-" + "b" * 40)
    assert not release.IMAGE_TAG.fullmatch("ghcr.io/example-org/another-project:sha-" + "a" * 40)
    assert not release.IMAGE_TAG.fullmatch("ghcr.io/example-org/vibe-code:latest")


def test_successful_rollout_starts_24_hour_clock_and_expires_exact_old_tag(release, tmp_path):
    host, state = Host(), tmp_path / "releases.json"
    release.deploy(host, state, NEW, now=lambda: 1000)
    assert json.loads(state.read_text()) == {OLD: 87400}
    release.cleanup(host, state, now=87399)
    assert OLD in host.docker and OLD in host.containerd
    release.cleanup(host, state, now=87400)
    assert host.docker == host.containerd == {NEW, "postgres:16"}
    assert json.loads(state.read_text()) == {}


def test_failed_release_does_not_mark_old_version_for_removal(release, tmp_path):
    host, state = Host(fail_ready=True), tmp_path / "releases.json"
    with pytest.raises(subprocess.CalledProcessError):
        release.deploy(host, state, NEW, now=lambda: 1000)
    assert not state.exists()


@pytest.mark.parametrize("source", ["running_pod", "other_deployment", "runtime_digest"])
def test_active_image_is_kept_across_rollbacks_and_namespaces(release, tmp_path, source):
    host, state = Host(), tmp_path / "releases.json"
    release.deploy(host, state, NEW, retention_hours=1, now=lambda: 1000)
    if source == "running_pod":
        host.workloads = [{"kind": "Pod", "spec": {"initContainers": [{"image": OLD}]}, "status": {"phase": "Pending"}}]
    elif source == "other_deployment":
        host.workloads = [{"kind": "Deployment", "spec": {"template": {"spec": {"containers": [{"image": OLD}]}}}}]
    else:
        host.cri_containers = [{"image": {"image": "image-alias"}, "imageRef": DIGEST}]
    release.cleanup(host, state, now=4600)
    assert OLD in host.docker and OLD in host.containerd
    assert json.loads(state.read_text()) == {OLD: 4600}


def test_finished_jobs_and_scaled_down_revision_do_not_keep_local_copies(release, tmp_path):
    host, state = Host(), tmp_path / "releases.json"
    release.deploy(host, state, NEW, now=lambda: 0)
    host.workloads = [
        {"kind": "Pod", "spec": {"containers": [{"image": OLD}]}, "status": {"phase": "Succeeded"}},
        {"kind": "Job", "spec": {"template": {"spec": {"containers": [{"image": OLD}]}}},
         "status": {"conditions": [{"type": "Complete", "status": "True"}]}},
        {"kind": "ReplicaSet", "metadata": {"ownerReferences": [{"kind": "Deployment", "controller": True}]},
         "spec": {"replicas": 0, "template": {"spec": {"containers": [{"image": OLD}]}}}},
    ]
    release.cleanup(host, state, now=86400)
    assert OLD not in host.docker and OLD not in host.containerd


def test_partial_cleanup_retries_without_force_or_touching_new_version(release, tmp_path):
    host, state = Host(), tmp_path / "releases.json"
    release.deploy(host, state, NEW, now=lambda: 0)
    host.fail_docker = True
    assert release.cleanup(host, state, now=86400) is False
    assert OLD in host.docker and OLD not in host.containerd
    assert json.loads(state.read_text()) == {OLD: 86400}
    host.fail_docker = False
    assert release.cleanup(host, state, now=86401) is True
    assert host.docker == host.containerd == {NEW, "postgres:16"}
    assert all("--force" not in call and "prune" not in call for call in host.calls)


def test_malformed_k8s_usage_snapshot_prevents_any_deletion(release, tmp_path):
    host, state = Host(), tmp_path / "releases.json"
    release.deploy(host, state, NEW, now=lambda: 0)

    def broken(*argv):
        if "--all-namespaces" in argv:
            return "{}"
        return host(*argv)

    with pytest.raises((KeyError, ValueError)):
        release.cleanup(broken, state, now=86400)
    assert OLD in host.docker and OLD in host.containerd
