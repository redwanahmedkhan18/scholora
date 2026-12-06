"""Which build is actually running, in a form an operator can read and a probe can assert.

Every campaign since 63A has ended with the same unprovable question: *is the running service
the revision I just merged?* The application had no answer, so "deployed" meant "a deploy
trigger fired", and a stale worker, a failed deploy or a rollback left behind by the platform
looked identical to a successful release.

This module answers it with the one fact a process can know about itself: the commit it was
built from. The hosting platform injects it - Render sets ``RENDER_GIT_COMMIT``, Vercel sets
``VERCEL_GIT_COMMIT_SHA``, Heroku/other buildpacks set ``SOURCE_VERSION`` - and a CI-built
image can bake ``BUILD_REVISION`` itself.

What this deliberately is *not*
------------------------------
* **Not a secret.** The value names a commit in a public repository. It is safe to publish on
  an unauthenticated liveness endpoint, which is where a release check needs it to be, because
  the checker has no credentials and the platform has no authenticated surface.
* **Not a fingerprint of the signing key.** A key fingerprint would be a standing oracle for
  guessing the key an operator was told to rotate, and it answers a question the commit SHA
  already answers ("did the new configuration take effect?") only when the key is *also* known
  to be new. Rotation is verified by behaviour - the old token is refused, the new one is
  accepted - not by a public hash.
* **Not free-form environment echo.** Only a hex commit id is accepted. Anything else becomes
  ``"unknown"``, so a variable that was accidentally set to a token, a password or an arbitrary
  string can never be reflected back to the caller through this path.
"""
from __future__ import annotations

import os
import re

#: Ordered by how specific the platform is. ``RENDER_GIT_COMMIT`` is set by Render itself for
#: every service built from a Git repository, which is the deployment this project uses.
REVISION_ENV_KEYS = (
    "RENDER_GIT_COMMIT",
    "VERCEL_GIT_COMMIT_SHA",
    "SOURCE_VERSION",
    "GIT_COMMIT",
    "BUILD_REVISION",
)

UNKNOWN = "unknown"

#: An abbreviated or full git object id: 7-40 hexadecimal characters. Nothing else.
_SHA = re.compile(r"^[0-9a-f]{7,40}$")


def sanitize(value: object) -> str:
    """The commit id in ``value``, or ``"unknown"``.

    Deliberately total and silent: a malformed value is not an error - an unbuilt local checkout
    legitimately has none - and the caller must never be handed back raw environment content.
    """
    text = str(value or "").strip().lower()
    return text if _SHA.match(text) else UNKNOWN


def current() -> str:
    """The revision this process is running, or ``"unknown"`` when the platform set none."""
    for key in REVISION_ENV_KEYS:
        candidate = sanitize(os.environ.get(key))
        if candidate != UNKNOWN:
            return candidate
    return UNKNOWN


def describe() -> dict[str, str]:
    """A small, safe identity block for health and version responses."""
    return {"revision": current()}
