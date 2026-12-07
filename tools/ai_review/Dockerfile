# Step 2: the analyser image.
#
# Pinned versions, so the same commit always gets the same findings (that is
# what makes "cache by SHA" honest). The code is mounted read-only at /src
# and the container runs with no network: it only reads and reports.
FROM python:3.12-slim

RUN pip install --no-cache-dir ruff==0.14.0 bandit==1.8.6

# Not root: the analysers need nothing more than read access to /src.
RUN useradd --create-home reviewer
USER reviewer
WORKDIR /src
