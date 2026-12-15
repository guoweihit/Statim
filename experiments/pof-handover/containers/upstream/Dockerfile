FROM ubuntu:18.04@sha256:152dc042452c496007f07ca9127571cb9c29697f42acbfad72324b2bb2e43c98
ARG DEBIAN_FRONTEND=noninteractive
RUN --mount=type=bind,source=debs,target=/debs,readonly --network=none \
    (cd /debs && sha256sum -c SHA256SUMS) && \
    apt-get -y --no-install-recommends install /debs/*.deb && \
    gcc --version && make --version && python2.7 --version && python3 --version
ENV LANG=C.UTF-8
WORKDIR /tmp
