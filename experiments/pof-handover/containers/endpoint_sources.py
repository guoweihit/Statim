"""Prepare checksum-pinned, public NDN dependencies for the host-side forwarders and tools."""
import hashlib
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.request import urlopen

RECIPES_DIR = Path(__file__).resolve().parent

SOURCES = {
    "kite-ndn-cxx": ("KITE-2018/kite-ndn-cxx", "2a674e2bab42a39d0731b0a30c4d49369b084c1c", "4570ad43a34260e7ad725cf62a5bd9929dcb118ebff54c342cab103b2546746a"),
    "kite-nfd": ("KITE-2018/kite-NFD", "d8bbeb43b4cf6e013b9543e2c91ae9375c4b65f9", "968570db031cb9e4244d3eb51ed36e436d7521f145e33f71b8cbe84bb08de12c"),
    "kite-tools": ("KITE-2018/kite-ndn-tools", "432ff9932b38599af933484c8b7c5f612ffe948b", "1926fac1d1d1af3db425e745bc096430fd0166e5abbe65d73668ac9e522cd57d"),
    "traffic": ("named-data/ndn-traffic-generator", "d2ef9a71745aed75e38453c1cd4903a4abe9dbb5", "5099c40f5d9afd663f9e922b600e062ad5fa627f8bfe2534bb2d685ce2d7fa2c"),
}
RECIPES = ("Dockerfile.endpoints", "instrument-traffic.py", "traffic-observer.hpp")


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def image_tag():
    fingerprint = hashlib.sha256()
    for name in RECIPES:
        fingerprint.update((RECIPES_DIR/name).read_bytes())
    for _, _, digest in SOURCES.values():
        fingerprint.update(digest.encode("ascii"))
    return "statim-nfd-endpoints:" + fingerprint.hexdigest()[:16]


def prepare(directory):
    directory.mkdir(exist_ok=True)
    for name,(repo,commit,digest) in SOURCES.items():
        dest=directory/(name+".tar.gz")
        if not dest.exists():
            with TemporaryDirectory(dir=directory) as tmp:
                staged=Path(tmp)/dest.name
                with urlopen("https://codeload.github.com/{}/tar.gz/{}".format(repo,commit),timeout=90) as response, staged.open("wb") as target:
                    shutil.copyfileobj(response,target)
                if sha(staged)!=digest:
                    raise ValueError("unexpected upstream archive: "+name)
                staged.replace(dest)
        if sha(dest)!=digest:
            raise ValueError("upstream archive SHA-256 mismatch: "+str(dest))
    for name in RECIPES[1:]:
        shutil.copyfile(RECIPES_DIR/name,directory/name)
