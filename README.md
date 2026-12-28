# code-cleanup

Agent-neutral cleanup skill: one run reads one slice of code or docs, simplifies it and opens at most one small pull
request. It remembers what it read and what the team refused.

Works in any Agent Skills client. Needs Python 3.11+, git, and a tracker adapter (`github` needs `gh`; `forgejo` needs
`fgj`; `local` needs only git and Python).

## Install in a repository

1. Copy this folder to `.agents/skills/code-cleanup/` (or the client's own skills directory).
2. Copy `config.example.toml` to the repository root as `code-cleanup.config.toml` and edit the paths, checks, docs
   layout, protected paths and screenshot setup.
3. From the repository root:

   ```bash
   python3 .agents/skills/code-cleanup/slices.py setup
   ```

4. Schedule a run with cron, a CI job or the agent's scheduler. Prompt:
   `Run the code-cleanup skill and open its pull request.`

The installed skill refuses to run until `code-cleanup.config.toml` exists at the repository root.

## Tracker adapters

`tracker.type` in the config selects one:

- `github`: uses the `gh` CLI and its REST API. The repository is detected with `gh repo view` unless `tracker.repo`
  (`owner/name`) is set. Labels, pull requests and proposals are opened through the API; setup creates the label and the
  ledger issue when missing.
- `forgejo`: uses the `fgj` CLI and its REST API. Run `fgj auth` for the host first. Host and repository are detected
  from the `origin` remote unless `tracker.host` and `tracker.repo` are set. Setup creates the label and the ledger issue
  when missing. Team comments are filtered to `tracker.team` when set, otherwise to the repository owner and its
  collaborators.
- `local`: writes the ledger and draft pull requests/proposals as markdown files under `tracker.stateDir`
  (default `.code-cleanup/`). No network and no forge CLI. Delete a draft file to close it.
- `./path/to/adapter.py`: a custom module, resolved from the repository root. It defines either a module-level
  `tracker` object or a `create_tracker(context)` function returning one, with these methods:

  ```python
  class Tracker:
      def setup(self, *, today): ...                  # create label/ledger if missing; return a message
      def read_memory(self): ...                      # {"ledgerIssue", "proposals", "pullRequests"}
      def summarize(self, item): ...                  # add teamComments; return the item
      def files_of(self, item): ...                   # file paths changed by a pull request
      def active_files(self, *, today, busy_days): ...  # set of files owned by active pull requests
      def record(self, *, commit, keys, notes, today): ...  # update the ledger; return a message
      def create_pull_request(self, *, title, body, base, head): ...  # return a URL or path
      def create_proposal(self, *, title, body): ...  # return a URL or path
  ```

  `context` is `{"config": ..., "repo_root": ..., "run": ...}`. Items passed to `summarize`, `files_of` and
  `active_files` are dicts with keys `number`, `title`, `url`, `body`, `state`, `reason` (optional) and `pullRequest`.
  `summarize` adds `teamComments` as a list of strings.

## Commands

```bash
python3 <skill-dir>/slices.py pick [mode]
python3 <skill-dir>/slices.py record <commit> [--note "<text>"]... <key>...
python3 <skill-dir>/slices.py links
python3 <skill-dir>/slices.py setup
python3 <skill-dir>/slices.py pull-request --title "<t>" --body-file <f> [--base <b>] [--head <h>]
python3 <skill-dir>/slices.py proposal --title "<t>" --body-file <f>
python3 <skill-dir>/slices.py empty-ledger
```

`pick`, `links` and `empty-ledger` change nothing. `setup`, `record`, `pull-request` and `proposal` are the only
commands with side effects; a dry run skips them.

## Tests

```bash
python3 -m unittest discover -s <skill-dir> -p 'test_*.py'
```

or:

```bash
python3 <skill-dir>/test_slices.py
```

The suite runs the local adapter end to end in a temporary repository and the GitHub adapter against a fake `gh`.
