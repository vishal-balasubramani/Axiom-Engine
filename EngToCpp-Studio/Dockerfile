# EngToCpp Studio - web IDE + API.
#
# This container compiles and executes arbitrary, untrusted C++ generated
# from whatever .eng source a client submits. The security model is
# layered:
#   1. eng_driver.py: wall-clock timeouts on compile and run, plus POSIX
#      RLIMIT_CPU / RLIMIT_AS / RLIMIT_FSIZE on the *running* program.
#   2. This image: a non-root user, so a compiled program can't touch
#      anything outside its own permissions even if it tries.
#   3. `docker run` flags (see bottom of this file): no network, a
#      read-only filesystem outside of /tmp, and container-wide
#      pids/memory/CPU ceilings -- catching anything (2) alone wouldn't
#      stop, like a fork bomb that stays within its own resource limits.

FROM python:3.12-slim

# g++ compiles the transpiled C++. build-essential brings the headers/libc
# g++ needs; apt lists are dropped right after to keep the image small.
RUN apt-get update && \
    apt-get install -y --no-install-recommends g++ build-essential && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Never run as root: this process's entire job is compiling and running
# code it did not write.
RUN useradd --create-home --shell /usr/sbin/nologin runner && \
    chown -R runner:runner /app
USER runner

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]

# ---------------------------------------------------------------------
# Recommended `docker run` hardening (defense in depth on top of the
# layers above):
#
#   docker run \
#     --network none \                 # no network access for anything
#                                       #   compiled/run inside
#     --read-only \                    # immutable root filesystem
#     --tmpfs /tmp \                   # ...except a writable scratch
#                                       #   /tmp, where eng_driver.py
#                                       #   actually compiles and runs
#     --pids-limit 64 \                # caps fork-bomb-style abuse
#     --memory 512m \                  # container-wide memory ceiling
#     --cpus 1 \                       # container-wide CPU ceiling
#     --security-opt no-new-privileges \
#     -p 8000:8000 \
#     engtocpp-studio
# ---------------------------------------------------------------------
