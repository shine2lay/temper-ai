"""Point one standee environment's image tag at an image that is already built, keeping what runs as the
environment's rollback first, the way `standee up` does before it builds (Shine e645366 Fix 3).

    <standee's python> standee_put_image.py ENV SERVICE CANDIDATE_ID RUNNING_ID

Run by epd_loop.put_candidate with the interpreter of the installed standee (the `standee` script's
shebang), so it uses standee's own record, tags and lock, never a copy of them:

  * under standee's host lock (lock.held: the one every `standee up`/`rollback`/`backup` takes; busy for
    60 s = "another standee command holds the lock", which the caller waits out);
  * the environment's record must say SERVICE runs RUNNING_ID (what the live container runs), else nothing
    is changed: the rollback kept would not be the release before;
  * compose.keep_previous tags RUNNING_ID as <repository>:<env>-standee-prev and the record's `previous`
    becomes {commit, images, at} of what runs now, exactly as `standee up` records it before a build;
  * then <repository>:<env> is tagged to CANDIDATE_ID (the image the gate passed, by id), so the
    `standee up --no-build` that follows starts those bytes, and its own failure path, `standee rollback`
    and epd_loop's undo all return to RUNNING_ID.

Prints one JSON line {target, kept, previous_id, candidate_id}. Exit 0 done; 3 refused before any change
(the record does not match); anything else (a StandeeError, a failed docker tag) is a failure.
"""

from __future__ import annotations

import json
import subprocess
import sys

from standee import (  # standee's own modules: this runs in standee's interpreter
    compose,
    lock,
    state,
)
from standee.errors import StandeeError

REFUSED = 3


def main(argv: list[str]) -> int:
    if len(argv) != 4 or not all(a.startswith("sha256:") for a in argv[2:]):
        print("usage: standee_put_image.py ENV SERVICE CANDIDATE_ID RUNNING_ID (ids sha256:...)", file=sys.stderr)
        return 2
    name, service, candidate, running = argv
    with lock.held(f"putting {candidate[:19]} up for {name}"):
        env = state.load(name)
        rows = [img for img in env.images if img.get("service") == service]
        if len(rows) != 1 or rows[0].get("id") != running:
            print(f"refused: {name}'s record says {service} runs "
                  f"{', '.join(str(r.get('id')) for r in rows) or 'nothing'}, not {running}; nothing was changed",
                  file=sys.stderr)
            return REFUSED
        repository = str(rows[0].get("repository") or str(rows[0].get("image") or "").rpartition(":")[0])
        if not repository:
            print(f"refused: {name}'s record names no repository for {service}; nothing was changed", file=sys.stderr)
            return REFUSED
        target = f"{repository}:{compose.env_tag(name)}"
        before = env.updated_at
        kept = compose.keep_previous(env, {service: target})
        if [k.get("id") for k in kept if k.get("service") == service] != [running]:
            print(f"failed: could not keep {running} as {repository}:{compose.prev_tag(name)}", file=sys.stderr)
            return 1
        env.previous = {"commit": env.commit, "images": kept, "at": before}
        state.save(env)  # the rollback is recorded before the tag moves: a failed tag leaves what runs as both
        subprocess.run(["docker", "tag", candidate, target], check=True, capture_output=True, text=True)
    print(json.dumps({"target": target, "kept": f"{repository}:{compose.prev_tag(name)}",
                      "previous_id": running, "candidate_id": candidate}))
    return 0


def run(argv: list[str]) -> int:
    try:
        return main(argv)
    except StandeeError as e:  # its lock stayed taken ("another standee command holds the lock"), a bad record
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:
        print(f"Error: {' '.join(e.cmd)} exited {e.returncode}: {(e.stderr or '').strip()[-300:]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
