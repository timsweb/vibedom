# Vibedom sandbox

You run inside a vibedom sandbox: a container on the user's Mac. vibedom installs this file only in its sandboxes, so
any repository rule marked "vibedom sandbox only" applies to you. These rules apply to every repository.

## Repositories are bind mounts

The repositories under `/work` are bind mounts of the user's own checkouts. The user sees each edit at once and runs
the code from the same tree.

- Never use `git reset --hard`, `git checkout -- .`, `git stash`, `git rebase` or a force-push to fix your own push
  problem.
- A rejected push means the user's local history moved. Fetch, look, and ask the user.
- The local branch can be ahead of the remote. Do not assume that the remote is the source of truth.
- To push a fix when the local branch has diverged, cherry-pick onto the remote tip in a scratch `git worktree` and
  push from there. The user's checkout stays the same.
- If the user asks to sync the local branch to the remote, first prove that nothing is lost: `git cherry origin/X HEAD`
  shows no `+`. Then run `git branch -f backup/X-pre-sync HEAD` and `git reset --keep origin/X`. `--keep` keeps
  uncommitted files such as `.env.testing`.

## Redacted values

The sandbox redacts private IP addresses, `git@` URLs, email addresses and passwords in everything you see. The
original files are correct. Only your view of them is changed.

- Never retype a redacted value. Copy the line with `sed` or `cp` from a file that has it, so the real bytes stay.
- Never write a private IP address to a file. Ask the user to type it.
- Run `git diff --cached | grep REDACTED` before each commit. Give the same rule to subagents.

## Network

- "Domain not whitelisted by vibedom" means the sandbox blocked the domain. Ask the user to add it to the whitelist. Do
  not try a workaround.
  Do not retry through another route (a different user agent, `WebFetch` instead of `curl`, a mirror URL, or
  disabling the sandbox). Report the blocked domain and what it is needed for, then wait.
- The services in the `host_aliases` key of the project's `vibedom.yml` run on the host, not in the sandbox. If a connection fails, ask the user to
  start the service.
- `HTTP_PROXY` is set. Some HTTP clients use it and ignore `NO_PROXY`. If a call to a local service fails with
  `CONNECT tunnel failed, response 502`, run the command with the proxy variables unset:
  `env -u HTTP_PROXY -u http_proxy -u HTTPS_PROXY -u https_proxy <command>`.
