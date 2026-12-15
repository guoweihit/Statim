"""Prepare the local, Linux/amd64 build of the external POFSwitch experiment."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from containers import endpoint_sources
from run import CONTROL_IMAGE, DEVICE_IMAGE, NATIVE, PUBLIC, ROOT, bind, local_files, sha, switch_recipe

CONTAINERS = ROOT / "containers"
POF_SOURCES = CONTAINERS / "upstream"

NATIVE_BASE = "statim-reader-audit:20260923"
SWITCH_TAR = "62b79d227c1436bbc17da290e3466e1b4b0a6612a8ba160e364e32987fd9e481"
SWITCH_BINARY = "86f308ea96ff631ee1194dcb34b6ff5719416808992022efcd837b95c01b6931"
# The two previous Python-generated controller tar formats contain the same 52 locked files.
CONTROLLER_TARS = {
    "62618a69c559b763d3a21238611e5a43a4dee02c4f8c3884083ac43ae8d22aa7",
    "e84487dd3c356bb3968bb8df6de8a39a2335067b19b7bbc6b8555992d755f90d",
    "7cced702fe90d742bddb9216288e51aba3574e0d2de6ab685bb894e1648b614e",
}


def run(*args):
    subprocess.run([str(s) for s in args], check=True)


def image_exists(tag):
    return subprocess.run(["docker", "image", "inspect", tag], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def build_image(tag, recipe, context):
    run("docker", "build", "--platform", "linux/amd64", "-t", tag, "-f", recipe, context)


def verify_exports(directory):
    for filename, digests in (("switch.tgz", {SWITCH_TAR}), ("controller.tgz", CONTROLLER_TARS)):
        digest = hashlib.sha256()
        with gzip.open(directory / filename, "rb") as archive:
            for chunk in iter(lambda: archive.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() not in digests:
            raise ValueError("build source tar hash mismatch: " + filename)


def verify_inputs(directory):
    switch_recipe(directory)
    hashes = {name: sha(directory / name) for name in ("pofswitch", "pctrl.tar")}
    if hashes["pofswitch"] != SWITCH_BINARY or hashes["pctrl.tar"] not in CONTROLLER_TARS:
        raise ValueError("switch binary or controller tar hash mismatch")
    return hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="local build directory outside the source checkout")
    opt = parser.parse_args()
    build = opt.directory.resolve()
    if PUBLIC == build or PUBLIC in build.parents:
        parser.error("choose an external directory for the locally fetched source and binaries")
    build.mkdir(parents=True, exist_ok=True)
    upstream, inputs = build / "upstream-download", build / "pof-inputs"
    with TemporaryDirectory(dir=build) as tmp:
        tmp = Path(tmp)
        if not upstream.exists():
            staged = tmp / "sources"
            run(sys.executable, "-B", POF_SOURCES/"fetch_public_sources.py", staged)
            verify_exports(staged)
            staged.rename(upstream)
        else:
            verify_exports(upstream)
        if not image_exists(CONTROL_IMAGE):
            deps = build / "pof-build-context"
            run(sys.executable, "-B", POF_SOURCES/"fetch-debs.py", deps / "debs")
            build_image(CONTROL_IMAGE, POF_SOURCES/"Dockerfile", deps)
        if not inputs.exists():
            staged = tmp / "inputs"
            staged.mkdir()
            run("docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none",
                *bind(upstream, "/upstream"), *bind(POF_SOURCES, "/recipes"),
                "--mount", "type=bind,source={},target=/out".format(staged), CONTROL_IMAGE,
                "sh", "/recipes/build-inputs.sh")
            verify_inputs(staged)
            staged.rename(inputs)
        hashes = verify_inputs(inputs)
        if not image_exists(DEVICE_IMAGE):
            build_image(DEVICE_IMAGE, CONTAINERS/"Dockerfile.device", tmp)
        if not image_exists(NATIVE_BASE):
            build_image(NATIVE_BASE, PUBLIC/"Dockerfile.environment", tmp)
        endpoint_context = build / "endpoint-sources"
        endpoint_sources.prepare(endpoint_context)
        endpoint_tag = endpoint_sources.image_tag()
        sdk_tag = endpoint_tag + "-sdk"
        if not image_exists(sdk_tag):
            run("docker", "build", "--platform", "linux/amd64", "--target", "sdk", "-t", sdk_tag,
                "-f", CONTAINERS/"Dockerfile.endpoints", endpoint_context)
        if not image_exists(endpoint_tag):
            build_image(endpoint_tag, CONTAINERS/"Dockerfile.endpoints", endpoint_context)
        runtime = build / "runtime"
        if not runtime.exists():
            staged = tmp / "runtime"
            staged.mkdir()
            run("docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none",
                *bind(PUBLIC / "src/ndnSIM/statim", "/src/src/ndnSIM/statim"),
                *bind(NATIVE, "/src/experiments/pof-handover"), "--mount", "type=bind,source={},target=/out".format(staged),
                sdk_tag, "sh", "/src/experiments/pof-handover/build-module.sh")
            local_files(inputs, staged)
            staged.rename(runtime)
    local_files(inputs, runtime)
    tags = [CONTROL_IMAGE, DEVICE_IMAGE, sdk_tag, endpoint_tag]
    images = {tag: subprocess.check_output(["docker", "image", "inspect", "-f", "{{.Id}}", tag],
                                           text=True).strip() for tag in tags}
    (build/"build-provenance.json").write_text(json.dumps(dict(images=images, ndn_cxx=endpoint_sources.SOURCES["kite-ndn-cxx"][1], endpoint_upstreams=endpoint_sources.SOURCES,
        upstream=json.loads((upstream/"fetch-provenance.json").read_text()),
        pof_inputs=hashes, switch_lease_recipe=switch_recipe(inputs)), indent=2) + "\n")
    print("Verified switch, controller and native C++ runtime in " + str(build))


if __name__ == "__main__":
    main()
