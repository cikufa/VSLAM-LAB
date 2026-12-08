# VSLAM-LAB agent harness

Start at [docs/agent_harness/START_HERE.md](docs/agent_harness/START_HERE.md).
Read [L1 memory](docs/agent_harness/L1.md) for current context, then the relevant
[L2 memory](docs/agent_harness/L2.md), dated notes, and source before acting.
Project structure and CLI conventions are in [CLAUDE.md](CLAUDE.md).

## Branches, approvals, and existing work

- Preserve `main` and its existing renderer. The user has kept the combined
  NightHawk and motion-blur work on `feat/clid-nighthawk`; merging those features
  together did not authorize merging into `main`. Verify the current checkpoints
  in L1 and Git before choosing a branch or merge target.
- Ask before committing or pushing, with the proposed scope and checks ready
  for review. Commit and push approvals are separate. Approval for one merge
  target does not authorize another merge target or publication.
- Check `git status --short` before editing. Preserve unrelated user changes,
  untracked outputs, stashes, running services, and other agents' work. Scope
  edits and staging to the task; the known trajectory/workspace outputs are
  listed in L1.
- When the user defers a decision, record the context and revisit trigger in L2
  and a dated note. Do not resolve it implicitly or repeatedly ask about it.

## Hard rule: sequential SLAM execution

- Run at most one native SLAM job at a time on this machine, across repositories,
  sequences, methods, repeats, tuning trials, sessions, and agents. Separate
  output directories do not isolate compute contention.
- Inspect active processes and experiment queues before launching SLAM. Wait
  for an active run to exit; hold queue advancement before a separate experiment.
  Never freeze an active SLAM process or resume a user-held batch without approval.
- Cooperate with the permanent host lock at
  `/mnt/share/local/eph/lightning/locks/slam.lock` for the entire native process
  lifetime, including backend descendants. Never unlink the lock file.
  [The supervisor](Utilities/clid_slam_guard.py) is automatically used by
  `clid-stereo --nighthawk`; other paths need explicit coordination. Do not
  assume every runner already enforces this rule.
- Coefficient-only preparation may run concurrently for distinct sequences
  when resources permit. Never run two writers for the same export. Close
  inference/scoring workers before starting native SLAM.

## Scientific data and implementation

- Treat NAS input datasets and pinned release artifacts as read-only. Verify
  absolute input paths and manifests before use; select a machine-local output
  root. Do not overwrite historical results or immutable release files.
- Verify equations, calibration, units, array shapes, and timestamp semantics
  against code and real metadata. Before changing optimization math, show the
  complete plain-text formulation with terms, units, ranges, normalization, and
  sources. Preserve scientific caveats and label approximations.
- Keep renderer, coefficient, flow, policy, and runtime provenance checks strict.
  Source changes can invalidate Lightning caches and ongoing preparation.
  Coordinate shared-renderer changes with sibling users; never bypass hashes,
  relabel old outputs, or silently substitute a different renderer.
- Write readable source with normal spacing, meaningful names, cohesive
  functions, and useful contracts. Use focused automated tests for the actual
  risk. A unit test or synthetic render is not evidence of native SLAM quality.
- Keep user-facing responses succinct. Link to files and use full verified
  absolute paths when discussing local data or artifacts.
- For visualizations and experiment results, prefer an interactive HTML viewer
  served on this machine's Tailscale `100.x` IPv4 address. Discover it with
  `tailscale ip -4`, use an available port, and provide a clickable URL. Keep a
  requested server running in a durable background session. Preserve units and
  label independent display exposures and diagnostic-only feature overlays.

## Memory protocol

After meaningful investigation or changes, write a dated note under
[docs/agent_harness/notes/](docs/agent_harness/notes/) with verified facts,
source links, full data paths, changes, checks, open questions, and next action.
Update L2 for durable decisions or deferred work, then keep L1 short and current.
Do this before ending the task. Distinguish observed facts, historical evidence,
proposals, and approvals; verify live Git/process/service state again next time.
Keep large logs and secrets out of memory files. Sibling harnesses provide
context, not authorization to change their repositories or resume their jobs.
